"""Atomic usage counters: how many times one subject used one scope in an hour,
a day or a month (UTC). A scope with no subject of its own, such as a global
quota, passes 0 as `subject_id`."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from app import db
from app.models import UsageCounter
from app.moderation import utcnow

BUCKETS = {
    'hour': 'hour:%Y-%m-%dT%H',
    'day': 'day:%Y-%m-%d',
    'month': 'month:%Y-%m',
}
SCOPE_MAX = 32


def current_bucket(window):
    """The bucket name of the current `window` in UTC. A window rolls over
    when the name changes, so every window starts at a UTC boundary with a
    count of 0."""
    try:
        pattern = BUCKETS[window]
    except KeyError:
        raise ValueError('unknown usage window: %s' % window) from None
    return utcnow().strftime(pattern)


def check_subject(scope, subject_id):
    """Refuse a scope or a subject that no counter row can hold, before
    anything is written: a blank scope, one longer than the column, or a
    subject that is not an integer (0 is the subject of a global scope)."""
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError('a usage scope is a non-blank string')
    if len(scope) > SCOPE_MAX:
        raise ValueError('a usage scope is at most %d characters' % SCOPE_MAX)
    if not isinstance(subject_id, int) or isinstance(subject_id, bool):
        raise ValueError('a usage subject is an integer, 0 for none')


def counter_key(scope, subject_id, bucket):
    return (UsageCounter.scope == scope,
            UsageCounter.subject_id == subject_id,
            UsageCounter.bucket == bucket)


def ensure_counter(scope, subject_id, bucket):
    """Create the counter row of the bucket at 0 unless it exists. One
    INSERT ... ON CONFLICT DO NOTHING in the caller's transaction: a row a
    concurrent call created first is the one we use, nothing is committed or
    rolled back here, and any other database error is raised as it is."""
    insert = (postgresql.insert
              if db.session.get_bind().dialect.name == 'postgresql'
              else sqlite.insert)
    db.session.execute(
        insert(UsageCounter)
        .values(scope=scope, subject_id=subject_id, bucket=bucket, count=0)
        .on_conflict_do_nothing(
            index_elements=['scope', 'subject_id', 'bucket']))


def reserve(scope, subject_id, cap, window):
    """Count one use of `scope` by `subject_id` in the current `window`
    (hour, day or month, in UTC) and return True, or return False without
    counting when `cap` is already reached or is below 1.

    Raises ValueError for a blank or missing scope, a subject that is not an
    integer or an unknown window, before the session is touched.

    The counter row is created with INSERT ... ON CONFLICT DO NOTHING and one
    conditional UPDATE takes the slot, so two callers racing for the last one
    cannot both get it. Whichever way it goes, reserve then COMMITS THE
    CALLER'S SESSION with whatever is staged in it, and the same way on every
    path: the slot is taken for good and the row released before the caller
    goes on, so reserve before the work it pays for and before staging
    changes you may still drop. A database error is raised with the session
    left as it is for the caller to roll back.
    """
    check_subject(scope, subject_id)
    bucket = current_bucket(window)
    taken = False
    if cap >= 1:
        ensure_counter(scope, subject_id, bucket)
        taken = db.session.execute(
            sa.update(UsageCounter)
            .where(*counter_key(scope, subject_id, bucket),
                   UsageCounter.count < cap)
            .values(count=UsageCounter.count + 1)
            .execution_options(synchronize_session=False)
        ).rowcount == 1
    db.session.commit()
    return taken


def used(scope, subject_id, window):
    """How many uses of `scope` by `subject_id` the current `window` has."""
    count = db.session.scalar(
        sa.select(UsageCounter.count).where(
            *counter_key(scope, subject_id, current_bucket(window))))
    return count or 0
