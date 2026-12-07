"""What the admin Digest page and its API show for one ISO week: the stored
figures of week_metrics, the click-through of every link position, and the
weeks either side."""
from datetime import date, timedelta
import re
import sqlalchemy as sa
import sqlalchemy.orm as so
from flask_babel import lazy_gettext as _l
from app import db
from app.digest import DigestError
from app.digest.metrics import week_metrics
from app.digest.tracking import LINK_COUNT
from app.models import Digest, DigestClick, DigestLink
from app.moderation import utcnow

WEEK_KEY = re.compile(r'([0-9]{4})-W([0-9]{2})')


def week_key_of(day):
    """The key of the ISO week `day` falls in, as 'YYYY-Www'."""
    iso = day.isocalendar()
    return f'{iso.year}-W{iso.week:02d}'


def current_week(now=None):
    return week_key_of((now or utcnow()).date())


def requested_week(args):
    """The `week` of a request's query string: None, which is this week, for
    one that is missing or blank."""
    return args.get('week', '').strip() or None


def week_start(week_key):
    """The Monday of the week `week_key` names. A key that is not 'YYYY-Www'
    for a week that exists (week 53 only in the years that have one) is a
    400."""
    match = WEEK_KEY.fullmatch(week_key) if isinstance(week_key, str) \
        else None
    try:
        if match is None:
            raise ValueError(week_key)
        return date.fromisocalendar(int(match.group(1)),
                                    int(match.group(2)), 1)
    except ValueError:
        raise DigestError(400, _l(
            'week must be an ISO week such as 2026-W49.')) from None


def neighbour_week(week_key, weeks):
    """The key of the week `weeks` weeks after (or, negative, before)
    `week_key`, None past the years dates can name."""
    try:
        return week_key_of(week_start(week_key) + timedelta(weeks=weeks))
    except OverflowError:
        return None


def percent(part, whole):
    """`part` as a percentage of `whole` to one decimal, None for no whole."""
    return round(100 * part / whole, 1) if whole else None


def click_positions(week_key, sent):
    """Click-through of the links of the digests of the week, as the pair
    (positions, for_you). `positions` is one entry for each post link number
    1 to LINK_COUNT - 1 and `for_you` the link to the For you page; each is
    the digests with a counted click on it, the counted clicks, and the
    digests as a percentage of those sent. A link nobody clicked is there with
    zeros.

    The For you link is the one with no post that comes last in its digest:
    the service numbers it after the posts, so in a digest of 3 posts it is 4,
    not 6. A post link whose post was deleted has no post either (post_id is
    set to NULL), and is told apart by not being the last."""
    week_ids = sa.select(Digest.id).where(Digest.week_key == week_key)
    last = so.aliased(DigestLink)
    last_n = (sa.select(sa.func.max(last.n))
              .where(last.digest_id == DigestLink.digest_id)
              .correlate(DigestLink).scalar_subquery())
    clicks = (
        sa.select(DigestClick.digest_id, DigestClick.link_n,
                  sa.and_(DigestLink.post_id.is_(None),
                          DigestLink.n == last_n).label('for_you'))
        .select_from(DigestClick)
        .join(DigestLink,
              sa.and_(DigestLink.digest_id == DigestClick.digest_id,
                      DigestLink.n == DigestClick.link_n))
        .where(DigestClick.digest_id.in_(week_ids),
               DigestClick.counted.is_(True))
        .subquery())
    rows = db.session.execute(
        sa.select(clicks.c.link_n, clicks.c.for_you,
                  sa.func.count(sa.distinct(clicks.c.digest_id)),
                  sa.func.count())
        .group_by(clicks.c.link_n, clicks.c.for_you)).all()
    found = {}
    for_you = [0, 0]
    for link_n, is_for_you, clicked, count in rows:
        if is_for_you:
            # One For you link to a digest, so the digests of each number add.
            for_you[0] += clicked
            for_you[1] += count
        else:
            found[link_n] = (clicked, count)
    positions = []
    for n in range(1, LINK_COUNT):
        clicked, count = found.get(n, (0, 0))
        positions.append({'n': n, 'clicked': clicked, 'clicks': count,
                          'click_through': percent(clicked, sent)})
    return positions, {'clicked': for_you[0], 'clicks': for_you[1],
                       'click_through': percent(for_you[0], sent)}


def week_report(week_key=None, now=None):
    """The figures of ISO week `week_key` (this week when None) as the
    admin sees them: week_metrics plus click_through, the share of sent
    digests with a counted click, `positions`, the click-through of each post
    link, and `for_you`, that of the link to the For you page. A malformed
    week is a DigestError."""
    week_key = week_key or current_week(now)
    week_start(week_key)
    report = dict(week_metrics(week_key))
    report['click_through'] = percent(report['clicked'], report['sent'])
    report['positions'], report['for_you'] = click_positions(
        week_key, report['sent'])
    return report
