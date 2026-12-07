"""The trending tags: a job that scores the tags of the last day and stores
the top of the list, the read of that list for one viewer, and the admin's
block of a tag."""
from datetime import timedelta, timezone
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from app import db
from app.feed import FeedError
from app.feed.tags import insert_ignoring_duplicates, resolve_tag
from app.feed.visibility import feed_filter, viewer_id_of
from app.models import (
    AuditLog, JobRun, MutedTerm, Post, PostTag, Tag, TrendingEntry)
from app.moderation import utcnow

WINDOW_HOURS = 24
HALF_LIFE_HOURS = 6
STORED = 30
SHOWN = 10
# the job_run row that holds when the list was last computed. The list can
# be empty, and then no trending_entry row is left to say it; the job's own
# row will not do, because the scheduler stamps it when a run fails too.
COMPUTED_ROW = 'trending_computed'


def naive_utc(moment):
    """`moment` as the naive UTC datetime the database holds; now when it is
    None."""
    if moment is None:
        return utcnow()
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def trending_scores(now):
    """{tag_id: (score, post_count)} for the posts of the 24 hours up to
    `now` that may be counted: not hidden, not stamped after `now`, not the
    announcement of an article that is not published, not a subscriber-only
    post (the list is shown to everyone) and not carrying a tag an admin
    blocked. Each post counts once for each of its tags, and the less old it
    is the more it counts: half as much for every 6 hours of age."""
    since = now - timedelta(hours=WINDOW_HOURS)
    rows = db.session.execute(
        sa.select(PostTag.tag_id, Post.timestamp)
        .select_from(Post)
        .join(PostTag, PostTag.post_id == Post.id)
        .join(Tag, Tag.id == PostTag.tag_id)
        .where(Post.timestamp > since, Post.timestamp <= now,
               Tag.trend_blocked_at.is_(None),
               Post.required_tier_id.is_(None),
               *feed_filter(None, strict=True, mutes=False)))
    scores = {}
    for tag_id, timestamp in rows:
        age_hours = (now - naive_utc(timestamp)).total_seconds() / 3600
        score, count = scores.get(tag_id, (0.0, 0))
        scores[tag_id] = (score + 0.5 ** (age_hours / HALF_LIFE_HOURS),
                          count + 1)
    return scores


def mark_computed(now):
    """Note in the same transaction as the list that it was computed at
    `now`."""
    insert_ignoring_duplicates(
        db.session.connection(), JobRun.__table__, [{'name': COMPUTED_ROW}],
        ['name'])
    db.session.execute(
        sa.update(JobRun).where(JobRun.name == COMPUTED_ROW)
        .values(last_finished_at=now)
        .execution_options(synchronize_session=False))


def trending_job(now=None):
    """Recompute the trending list: the STORED best-scoring tags replace the
    stored list in one transaction, so running it twice leaves one
    consistent list, and a run that fails leaves the old list. Two runs at
    once (the job lease normally prevents it) do not collide on the rank: a
    row the other run stored first stays. Returns the counts of tags stored
    and tags scored."""
    now = naive_utc(now)
    try:
        scores = trending_scores(now)
        best = sorted(scores.items(),
                      key=lambda item: (-item[1][0], -item[1][1], item[0]))
        db.session.execute(sa.delete(TrendingEntry))
        insert_ignoring_duplicates(
            db.session.connection(), TrendingEntry.__table__, [
                {'rank': rank, 'tag_id': tag_id, 'score': score,
                 'post_count': count, 'computed_at': now}
                for rank, (tag_id, (score, count))
                in enumerate(best[:STORED], 1)], ['rank'])
        mark_computed(now)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return {'stored': min(len(best), STORED), 'scored': len(best)}


def muted_by(viewer):
    """The viewer's muted tags and muted words, lower-case."""
    viewer_id = viewer_id_of(viewer)
    if viewer_id is None:
        return set(), set()
    tags, words = set(), set()
    for kind, value in db.session.execute(
            sa.select(MutedTerm.kind, MutedTerm.value)
            .where(MutedTerm.user_id == viewer_id)):
        (tags if kind == 'tag' else words).add(value.lower())
    return tags, words


def trending_for(viewer):
    """The trending list as `viewer` sees it, and when the job last computed
    it: None before the first run, and a time after it even when the list
    came out empty. At most SHOWN entries, each a dict with its rank,
    tag_id, name, score and post_count. A tag an admin blocked is left out
    at once, not at the next run, and so is a tag the viewer muted or whose
    name contains a word they muted. A tag that two overlapping runs left at
    two ranks shows once, at its best. The ranks run on from 1 without
    gaps."""
    computed_at = db.session.scalar(
        sa.select(JobRun.last_finished_at).where(JobRun.name == COMPUTED_ROW))
    if computed_at is None:
        computed_at = db.session.scalar(
            sa.select(sa.func.max(TrendingEntry.computed_at)))
    rows = db.session.execute(
        sa.select(TrendingEntry.tag_id, Tag.name, TrendingEntry.score,
                  TrendingEntry.post_count)
        .join(Tag, Tag.id == TrendingEntry.tag_id)
        .where(Tag.trend_blocked_at.is_(None))
        .order_by(TrendingEntry.rank))
    muted_tags, muted_words = muted_by(viewer)
    shown, seen = [], set()
    for row in rows:
        name = row.name.lower()
        if (row.tag_id in seen or name in muted_tags
                or any(word in name for word in muted_words)):
            continue
        seen.add(row.tag_id)
        shown.append(row)
    return [{'rank': rank, 'tag_id': row.tag_id, 'name': row.name,
             'score': row.score, 'post_count': row.post_count}
            for rank, row in enumerate(shown[:SHOWN], 1)], computed_at


def set_trend_block(admin, tag, blocked):
    if not getattr(admin, 'is_admin', False):
        raise FeedError(403, _l('Only admins can block a tag from trending.'))
    tag = resolve_tag(tag, create=blocked)
    if (tag.trend_blocked_at is not None) == blocked:
        return tag
    tag.trend_blocked_at = utcnow() if blocked else None
    tag.trend_blocked_by_id = admin.id if blocked else None
    AuditLog.record(admin, 'tag_blocked' if blocked else 'tag_unblocked',
                    target=tag, tag=tag.name)
    db.session.commit()
    return tag


def block_tag(admin, tag):
    """Keep `tag`, a Tag or its name, out of the trending list. Admins only;
    one audit entry, tag_blocked. Blocking a blocked tag changes nothing.
    Answers the Tag."""
    return set_trend_block(admin, tag, True)


def unblock_tag(admin, tag):
    """Let a blocked tag trend again. Admins only; one audit entry,
    tag_unblocked. Answers the Tag."""
    return set_trend_block(admin, tag, False)
