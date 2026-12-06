"""Raw analytics events: one row for each thing that happened to a creator's
account or posts, kept for RAW_DAYS days and rolled up per creator and day by
app/analytics/rollup.py.

Recording an event also marks the creator's day dirty (rollup_dirty) in the
same transaction, so the rollup job recomputes that day, however late the
event is.
"""
from datetime import timedelta, timezone
import pytz
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import AnalyticsEvent, RollupDirty, User
from app.moderation import utcnow

EVENT_KINDS = ('post_view', 'profile_visit', 'follow', 'unfollow', 'like',
               'reply', 'repost', 'link_click', 'tip', 'subscriber_new')
# Days a raw event is kept; a day that is not wholly inside the window is
# frozen: its rollup stays as it was.
RAW_DAYS = 90
# Counted once per viewer, target and hour.
HOURLY_KINDS = ('post_view', 'profile_visit')
# Counted once per actor and post, however often it is undone and redone.
ONCE_KINDS = ('like',)
# The product has no way to reply or repost yet: they are accepted and count 0.
UNCOUNTED_KINDS = ('reply', 'repost')
# The audience of an account is everybody but its owner.
AUDIENCE_KINDS = ('post_view', 'profile_visit', 'link_click', 'like')
ANONYMOUS = 'anon'
KNOWN_KEYS_CHUNK = 500


def as_utc(moment):
    """`moment` as the naive UTC datetime the database holds."""
    if moment.tzinfo is not None:
        return moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def local_day(moment, zone_name):
    """The calendar day of the naive UTC `moment` in the zone `zone_name`."""
    return pytz.utc.localize(moment).astimezone(
        pytz.timezone(zone_name)).date()


def dedupe_key(kind, creator_id, post_id, actor_id, occurred_at):
    """The key two events share when they are the same fact, or None for a
    kind that is counted every time. An anonymous viewer shares one key, so
    nobody can inflate a count without signing in."""
    actor = ANONYMOUS if actor_id is None else actor_id
    hour = occurred_at.strftime('%Y%m%d%H')
    if kind == 'post_view':
        return 'post_view:%s:%s:%s' % (actor, post_id, hour)
    if kind == 'profile_visit':
        return 'profile_visit:%s:%s:%s' % (actor, creator_id, hour)
    if kind in ONCE_KINDS:
        return '%s:%s:%s' % (kind, actor, post_id)
    return None


def counts(kind, creator_id, actor_id):
    """Whether an event of `kind` is worth a row: replies and reposts are
    not, and neither is the owner looking at their own account."""
    if kind in UNCOUNTED_KINDS:
        return False
    return not (kind in AUDIENCE_KINDS and actor_id is not None
                and actor_id == creator_id)


def mark_dirty(pairs, now):
    """Mark each (creator id, day) of `pairs` dirty at `now`, or mark it
    again when it already is: the rollup job deletes a marker only while its
    marked_at is the one it read, so an event that arrives while the day is
    recomputed keeps it dirty."""
    rows = [{'creator_id': creator_id, 'day': day, 'marked_at': now}
            for creator_id, day in sorted(set(pairs))]
    if not rows:
        return
    insert = (postgresql.insert
              if db.session.get_bind().dialect.name == 'postgresql'
              else sqlite.insert)
    statement = insert(RollupDirty.__table__)
    db.session.execute(statement.on_conflict_do_update(
        index_elements=['creator_id', 'day'],
        set_={'marked_at': statement.excluded.marked_at}), rows)


def known_keys(keys):
    """The ones of `keys` that an event already holds."""
    keys = sorted(keys)
    found = set()
    for start in range(0, len(keys), KNOWN_KEYS_CHUNK):
        found.update(db.session.scalars(sa.select(
            AnalyticsEvent.dedupe_key).where(AnalyticsEvent.dedupe_key.in_(
                keys[start:start + KNOWN_KEYS_CHUNK]))))
    return found


def insert_events(rows, days, now):
    """Add the events `rows` (dicts of columns) and mark their `days` dirty,
    in the caller's transaction and under a savepoint, so a failure takes
    only these rows with it."""
    with db.session.begin_nested():
        events = [AnalyticsEvent(**row) for row in rows]
        db.session.add_all(events)
        db.session.flush()
        mark_dirty(days, now)
    return events


def record_events(items):
    """Store many events with a constant number of queries and return the
    AnalyticsEvent rows that are new.

    `items` are (kind, creator_id, post_id, actor_id, occurred_at) tuples,
    with the arguments of record_event. An event that is not worth a row, one
    for a creator who does not exist and one that an event with its dedupe
    key already holds are left out. Nothing is committed: the caller's
    transaction takes the events and their dirty days.
    """
    now = utcnow()
    wanted = []
    for kind, creator_id, post_id, actor_id, occurred_at in items:
        if kind not in EVENT_KINDS:
            raise ValueError('unknown analytics event kind: %s' % kind)
        if counts(kind, creator_id, actor_id):
            moment = as_utc(occurred_at) if occurred_at else now
            wanted.append((kind, creator_id, post_id, actor_id, moment))
    if not wanted:
        return []
    creator_ids = sorted({item[1] for item in wanted})
    creators = {user.id: user for user in db.session.scalars(
        sa.select(User).where(User.id.in_(creator_ids)))}
    rows, days, seen = [], [], set()
    for kind, creator_id, post_id, actor_id, moment in wanted:
        creator = creators.get(creator_id)
        key = dedupe_key(kind, creator_id, post_id, actor_id, moment)
        if creator is None or (key is not None and key in seen):
            continue
        seen.add(key)
        rows.append({'kind': kind, 'creator_id': creator_id,
                     'post_id': post_id, 'actor_id': actor_id,
                     'occurred_at': moment, 'recorded_at': now,
                     'dedupe_key': key})
        days.append((creator_id, local_day(
            moment, creator.effective_timezone())))
    keyed = {row['dedupe_key'] for row in rows if row['dedupe_key']}
    taken = known_keys(keyed) if keyed else set()
    fresh = [index for index, row in enumerate(rows)
             if row['dedupe_key'] is None or row['dedupe_key'] not in taken]
    if not fresh:
        return []
    try:
        return insert_events([rows[i] for i in fresh],
                             [days[i] for i in fresh], now)
    except IntegrityError:
        # A concurrent request stored one of them between our look and our
        # insert. The savepoint is rolled back, so the session is clean:
        # store the others one at a time, and skip the one that is there.
        if len(fresh) == 1:
            return []
    stored = []
    for index in fresh:
        try:
            stored += insert_events([rows[index]], [days[index]], now)
        except IntegrityError:
            continue
    return stored


def record_event(kind, creator_id, post_id=None, actor_id=None,
                 occurred_at=None):
    """Note that `kind`, one of EVENT_KINDS, happened to `creator_id`'s
    account or to their post `post_id`, done by `actor_id` at `occurred_at`
    (a datetime in UTC, now when None). Return the new AnalyticsEvent, or
    None when it adds nothing: a view, profile visit or like that an event
    already holds (post_view and profile_visit are counted once per viewer
    and hour, like once per actor and post), the owner's own visit or click,
    a reply or repost (accepted, counted 0), or an unknown creator.

    The event and its dirty day are staged in the caller's transaction, which
    the caller commits. A ValueError is raised for a kind that is not in
    EVENT_KINDS.
    """
    stored = record_events(
        [(kind, creator_id, post_id, actor_id, occurred_at)])
    return stored[0] if stored else None


def raw_cutoff(now):
    """The oldest moment a raw event is still kept at `now`."""
    return as_utc(now) - timedelta(days=RAW_DAYS)
