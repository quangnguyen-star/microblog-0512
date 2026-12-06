"""An author's publishing cadence: how many articles a week, and on which
weekdays, and the times those put an article out at.

A cadence is 1 to 3 articles a week on exactly that many chosen weekdays,
numbered 1 (Monday) to 7 (Sunday) like `User.digest_day`. An article goes out
at 09:00 on a chosen weekday in the author's own time zone (`User.timezone`,
UTC when it is blank or unknown). Times are naive UTC datetimes, the shape
`schedule_article` takes.
"""
from datetime import datetime, time, timedelta, timezone
from itertools import islice
import json
from flask_babel import lazy_gettext as _l
import pytz
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.articles import ArticleError, service
from app.articles.planner import load_ideas, require_owner
from app.models import Article, AuthorCadence
from app.moderation import utcnow

PER_WEEK_MIN = 1
PER_WEEK_MAX = 3
WEEKDAYS = tuple(range(1, 8))
SLOT_TIME = time(9, 0)
SLOTS_MAX = 52
LOOKAHEAD_DAYS = 800


def is_number(value):
    return isinstance(value, int) and not isinstance(value, bool)


def clean_per_week(value):
    if not is_number(value) or not PER_WEEK_MIN <= value <= PER_WEEK_MAX:
        raise ArticleError(400, _l(
            'Choose %(min)d to %(max)d articles a week.',
            min=PER_WEEK_MIN, max=PER_WEEK_MAX))
    return value


def clean_weekdays(value, per_week):
    """The weekdays, sorted: `per_week` distinct numbers from 1 to 7."""
    if not isinstance(value, (list, tuple)):
        raise ArticleError(400, _l('The weekdays must be a list.'))
    if not all(is_number(day) and day in WEEKDAYS for day in value):
        raise ArticleError(400, _l(
            'A weekday is a number from 1 (Monday) to 7 (Sunday).'))
    days = sorted(set(value))
    if len(days) != len(value) or len(days) != per_week:
        raise ArticleError(400, _l(
            'Pick %(n)d different weekdays for %(n)d articles a week.',
            n=per_week))
    return days


def get_cadence(user):
    """The author's cadence row, or None when none is set."""
    return db.session.get(AuthorCadence, user.id)


def cadence_weekdays(cadence):
    """The weekdays of a cadence row; empty when it holds none that make
    sense, which reads as no cadence."""
    if cadence is None:
        return []
    try:
        days = json.loads(cadence.weekdays_json or '[]')
    except ValueError:
        return []
    if not isinstance(days, list):
        return []
    return sorted({day for day in days if is_number(day) and day in WEEKDAYS})


def store_cadence(user_id, per_week, encoded):
    """Write the cadence row of `user_id`, creating it if there is none. The
    UPDATE comes first; an INSERT that loses a race for the row, which is
    the primary key, is undone with its savepoint and turned into an UPDATE
    of the row that won."""
    values = {'per_week': per_week, 'weekdays_json': encoded}
    update = (sa.update(AuthorCadence)
              .where(AuthorCadence.user_id == user_id).values(**values)
              .execution_options(synchronize_session=False))
    if db.session.execute(update).rowcount:
        return
    try:
        with db.session.begin_nested():
            db.session.add(AuthorCadence(user_id=user_id, **values))
    except IntegrityError:
        db.session.execute(update)


def set_cadence(user, per_week, weekdays):
    """Save how often `user` publishes, replacing any earlier cadence, and
    return the row. `per_week` is 1 to 3 and `weekdays` has that many
    different numbers from 1 (Monday) to 7 (Sunday)."""
    user_id = user.id
    per_week = clean_per_week(per_week)
    days = clean_weekdays(weekdays, per_week)
    store_cadence(user_id, per_week, json.dumps(days))
    db.session.commit()
    return db.session.get(AuthorCadence, user_id)


def require_weekdays(user):
    days = cadence_weekdays(get_cadence(user))
    if not days:
        raise ArticleError(409, _l(
            'Choose how often you publish first.'))
    return days


# Slots

def user_zone(user):
    try:
        return pytz.timezone(user.timezone or 'UTC')
    except pytz.UnknownTimeZoneError:
        return pytz.utc


def clean_after(after):
    if after is None:
        return utcnow()
    if not isinstance(after, datetime):
        raise ArticleError(400, _l('Pick a date and time.'))
    if after.tzinfo is not None:
        after = after.astimezone(timezone.utc).replace(tzinfo=None)
    return after


def clean_count(count):
    if not is_number(count) or not 0 <= count <= SLOTS_MAX:
        raise ArticleError(400, _l(
            'Ask for 0 to %(max)d slots.', max=SLOTS_MAX))
    return count


def local_date(moment, zone):
    """The date in `zone` of a naive UTC datetime."""
    return pytz.utc.localize(moment).astimezone(zone).date()


def slot_on(day, zone):
    """09:00 of `day` in `zone` as a naive UTC datetime."""
    local = zone.localize(datetime.combine(day, SLOT_TIME))
    return local.astimezone(pytz.utc).replace(tzinfo=None)


def slot_stream(zone, weekdays, after):
    """Every slot later than `after`, in order: 09:00 on each of `weekdays`
    in `zone`, for the next LOOKAHEAD_DAYS days."""
    first = local_date(after, zone)
    for offset in range(LOOKAHEAD_DAYS):
        day = first + timedelta(days=offset)
        if day.isoweekday() not in weekdays:
            continue
        slot = slot_on(day, zone)
        if slot > after:
            yield slot


def next_slots(user, count, after=None):
    """The next `count` times, in order and all later than `after` (now when
    omitted), at which an article of `user` goes out under their cadence:
    09:00 on a chosen weekday in their time zone. A 409 says no cadence is
    set."""
    days = require_weekdays(user)
    count = clean_count(count)
    after = clean_after(after)
    return list(islice(slot_stream(user_zone(user), days, after), count))


# Scheduling the drafts of a plan

def taken_days(user, zone):
    """The dates in `zone` on which `user` already has an article
    scheduled."""
    times = db.session.scalars(
        sa.select(Article.scheduled_for).where(
            Article.author_id == user.id, Article.status == 'scheduled',
            Article.scheduled_for.is_not(None))).all()
    return {local_date(moment, zone) for moment in times}


def plan_drafts(user, plan):
    """The articles kept from the ideas of `plan` that are still drafts, in
    the order of the ideas."""
    ids = [idea['article_id'] for idea in load_ideas(plan)
           if idea.get('state') == 'kept' and idea.get('article_id')]
    if not ids:
        return []
    rows = db.session.scalars(
        sa.select(Article).where(
            Article.id.in_(ids), Article.author_id == user.id,
            Article.status == 'draft')).all()
    by_id = {article.id: article for article in rows}
    return [by_id[article_id] for article_id in ids if article_id in by_id]


def schedule_plan_drafts(user, plan, now=None):
    """Schedule the drafts that were kept from `plan` on the next free slots
    of the author's cadence after `now` (the present when omitted), one slot
    each and in the order of the ideas. A day on which the author already has
    a scheduled article is not a free slot.

    Returns `(scheduled, refused)`: the articles scheduled, and a list of
    `(article_id, status)` for the drafts `schedule_article` refused, status
    being the error's code (400 for a past time, a blank body or a link that
    is no longer on the allow-list, 409 for a draft changed meanwhile). A
    refused draft does not stop the others, and its slot stays open, so once
    the author has fixed it a second call schedules it on the day it would
    have had. A draft that is not still a draft is left alone, so the call
    can be repeated.

    Each article is scheduled, and committed, by `schedule_article`. A 409
    says no cadence is set, and a 404 that the plan is not the author's.
    """
    require_owner(user, plan)
    days = require_weekdays(user)
    after = clean_after(now)
    drafts = plan_drafts(user, plan)
    if not drafts:
        return [], []
    zone = user_zone(user)
    taken = taken_days(user, zone)
    free = (slot for slot in slot_stream(zone, days, after)
            if local_date(slot, zone) not in taken)
    scheduled = []
    refused = []
    for article, when in zip(drafts, free):
        article_id = article.id
        try:
            service.schedule_article(user, article, when)
        except ArticleError as error:
            refused.append((article_id, error.status))
            continue
        scheduled.append(article)
    return scheduled, refused
