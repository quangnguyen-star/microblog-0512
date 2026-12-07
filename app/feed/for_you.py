"""The For you feed: each user's stored list, the job that rebuilds it and
the reader that pages through it.

The job keeps the top 200 posts of every user seen in the last week in
for_you_entry, replacing a user's list in one transaction, the users whose
list is oldest first, and stops when its time budget is spent so the rest
wait for the next run. The reader never trusts the stored list: it applies
the feed filter again, so a post hidden, muted or blocked since the last run
does not show.

The cursor names the last post a page showed by its score and its id, and the
next page is what comes strictly after that pair in the list order (score
descending, then post id descending), not what has a higher rank. A rebuild
between two pages renumbers every rank, so a rank would repeat or skip posts;
the pair does not move. A post that now scores above the cursor is left for
the next first page, and as scores also fall with a post's age, a rebuild long
after the first page can show a post of that page again.
"""
import base64
from datetime import timedelta
import math
import re
import time
from flask import current_app
from flask_babel import gettext as _, lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.creator.gating import readable_by
from app.feed import FeedError
from app.feed.ranking import TOP_N, WINDOW_DAYS, WeekLikes, rank_for_user
from app.feed.serialize import post_dicts
from app.feed.signals import naive_utc, record_signal
from app.feed.visibility import feed_filter
from app.models import ForYouEntry, ForYouRun, Post, Tag, TagFollow, User

# The job stops starting new users after this long; the platform lease is
# twice as long, so a run always ends well inside it.
JOB_BUDGET_SECONDS = 300
MAX_PER_PAGE = 50


def refresh_user(user, now=None, week_likes=None):
    """Replace `user`'s list with a fresh ranking, in one transaction, and
    return how many posts it holds. `week_likes` is the WeekLikes of `now` a
    caller refreshing many users counted once."""
    now = naive_utc(now)
    user_id = user.id
    ranked = rank_for_user(user, now, TOP_N, week_likes)
    db.session.execute(sa.delete(ForYouEntry).where(
        ForYouEntry.user_id == user_id))
    if ranked:
        db.session.execute(sa.insert(ForYouEntry), [{
            'user_id': user_id, 'rank': rank, 'post_id': entry.post.id,
            'score': entry.score, 'factor': entry.factor,
            'factor_ref': entry.factor_ref,
        } for rank, entry in enumerate(ranked, 1)])
    run = db.session.get(ForYouRun, user_id)
    if run is None:
        db.session.add(ForYouRun(user_id=user_id, computed_at=now))
    else:
        run.computed_at = now
    db.session.commit()
    return len(ranked)


def for_you_job(now=None, *, clock=time.monotonic,
                budget=JOB_BUDGET_SECONDS):
    """Rebuild the list of every user seen in the last 7 days, the user whose
    list is oldest first (one never built comes before all), committing after
    each. It starts no new user once `budget` seconds of `clock` have passed:
    the rest are skipped and come first in the next run. The week's like counts
    are grouped once for the whole run and shared by every user. One user's
    failure is logged by exception class only and leaves the rest running.
    Returns {'processed', 'skipped', 'entries', 'failed'}."""
    now = naive_utc(now)
    started = clock()
    user_ids = db.session.scalars(
        sa.select(User.id).select_from(User)
        .outerjoin(ForYouRun, ForYouRun.user_id == User.id)
        .where(User.last_seen >= now - timedelta(days=WINDOW_DAYS))
        .order_by(sa.case((ForYouRun.computed_at.is_(None), 0), else_=1),
                  ForYouRun.computed_at, User.id)).all()
    counts = {'processed': 0, 'skipped': 0, 'entries': 0, 'failed': 0}
    week_likes = WeekLikes(now) if user_ids else None
    for index, user_id in enumerate(user_ids):
        if clock() - started >= budget:
            counts['skipped'] = len(user_ids) - index
            break
        try:
            counts['entries'] += refresh_user(db.session.get(User, user_id),
                                              now, week_likes)
            counts['processed'] += 1
        except Exception as error:
            db.session.rollback()
            counts['failed'] += 1
            current_app.logger.error('for_you failed for user %s: %s',
                                     user_id, type(error).__name__)
    return counts


def why_texts(entries, viewer):
    """The line of each of `entries` (Ranked or ForYouEntry), in order: one
    query for the authors they name and one for the tags, however many
    there are."""
    authors = {entry.factor_ref for entry in entries
               if entry.factor == 'author'}
    tag_ids = {entry.factor_ref for entry in entries
               if entry.factor == 'tag'}
    usernames = {}
    if authors:
        usernames = dict(db.session.execute(
            sa.select(User.id, User.username)
            .where(User.id.in_(authors))).all())
    tags = {}
    if tag_ids:
        followed = sa.false() if viewer is None else sa.exists().where(
            TagFollow.tag_id == Tag.id, TagFollow.user_id == viewer.id
        ).correlate(Tag)
        for tag_id, name, is_followed in db.session.execute(
                sa.select(Tag.id, Tag.name, followed.label('followed'))
                .where(Tag.id.in_(tag_ids))):
            tags[tag_id] = (name, bool(is_followed))
    lines = []
    for entry in entries:
        if entry.factor == 'author' and entry.factor_ref in usernames:
            lines.append(_('You often like posts from @%(username)s',
                           username=usernames[entry.factor_ref]))
        elif entry.factor == 'tag' and entry.factor_ref in tags:
            name, is_followed = tags[entry.factor_ref]
            if is_followed:
                lines.append(_('Tagged #%(tag)s, which you follow', tag=name))
            else:
                lines.append(_('You often like posts tagged #%(tag)s',
                               tag=name))
        else:
            lines.append(_('Popular this week'))
    return lines


def why_text(entry, viewer):
    """The line that says why `entry` (a Ranked or a ForYouEntry) is in
    `viewer`'s feed."""
    return why_texts([entry], viewer)[0]


def show_less(user, post):
    """Lower the author's and the tags' pull on `user`'s feed, and take the
    post out of the list now. The lower scores count at the next rebuild.

    Refuses with a 404 a post that is missing or that `user`'s feed could not
    show (hidden, blocked, an unpublished article's announcement), and with a
    400 one of `user`'s own. An affinity never falls below the floor in
    signals.py, so showing less again and again stops lowering."""
    visible = post is not None and db.session.scalar(
        sa.select(Post.id).where(
            Post.id == post.id, *feed_filter(user, blocks=True))) is not None
    if not visible:
        raise FeedError(404, _l('That post does not exist.'))
    if post.user_id == user.id:
        raise FeedError(400, _l('You cannot show less of your own posts.'))
    record_signal(user.id, 'show_less', post=post)
    db.session.execute(sa.delete(ForYouEntry).where(
        ForYouEntry.user_id == user.id, ForYouEntry.post_id == post.id))
    db.session.commit()


def encode_cursor(score, post_id):
    text = f's{score!r}:{post_id}'
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip('=')


def decode_cursor(cursor):
    """The (score, post_id) a cursor stands after, or None, the start, for no
    cursor and for anything that is not one of ours."""
    if not cursor:
        return None
    try:
        text = base64.urlsafe_b64decode(
            cursor + '=' * (-len(cursor) % 4)).decode()
    except ValueError:
        return None
    # Any score encode_cursor can print: repr(float) gives up to 16 digits
    # before the point, up to 20 after it and an exponent of up to 3 digits.
    match = re.fullmatch(
        r's(-?[0-9]{1,17}(?:\.[0-9]{1,20})?(?:e[-+][0-9]{1,3})?)'
        r':([0-9]{1,10})', text)
    if match is None:
        return None
    score = float(match.group(1))
    if not math.isfinite(score):
        return None
    return score, int(match.group(2))


def ensure_list(user):
    """Build `user`'s first list when the job has not reached them yet, so a
    new account does not meet an empty feed."""
    if db.session.get(ForYouRun, user.id) is not None:
        return
    try:
        refresh_user(user)
    except IntegrityError:
        # A second request built the first list a moment ago.
        db.session.rollback()


def read_page(user, cursor=None, per_page=None):
    """One page of `user`'s feed after `cursor`: (items, next_cursor). An item
    is the post as the API shows it with a 'why' line; next_cursor is None
    on the last page. `per_page` is kept between 1 and MAX_PER_PAGE.

    The page is what comes strictly after the cursor's (score, post id) in
    the list order, score descending then post id descending, so a rebuild
    between two pages cannot make it skip or repeat a post by shifting ranks.
    A cursor that is not ours, or none, is the first page."""
    after = decode_cursor(cursor)
    if per_page is None:
        per_page = current_app.config['POSTS_PER_PAGE']
    per_page = min(max(per_page, 1), MAX_PER_PAGE)
    ensure_list(user)
    query = (sa.select(ForYouEntry, Post)
             .join(Post, Post.id == ForYouEntry.post_id)
             .where(ForYouEntry.user_id == user.id, readable_by(user),
                    *feed_filter(user, blocks=True)))
    if after is not None:
        score, post_id = after
        query = query.where(sa.or_(
            ForYouEntry.score < score,
            sa.and_(ForYouEntry.score == score,
                    ForYouEntry.post_id < post_id)))
    rows = db.session.execute(
        query.order_by(ForYouEntry.score.desc(), ForYouEntry.post_id.desc())
        .limit(per_page + 1)).all()
    page = rows[:per_page]
    next_cursor = (encode_cursor(page[-1].ForYouEntry.score,
                                 page[-1].ForYouEntry.post_id)
                   if len(rows) > per_page else None)
    posts = post_dicts([row.Post for row in page], user)
    lines = why_texts([row.ForYouEntry for row in page], user)
    items = [dict(post, why=line) for post, line in zip(posts, lines)]
    return items, next_cursor
