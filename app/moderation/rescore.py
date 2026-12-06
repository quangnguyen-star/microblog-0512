"""Re-scoring: queue the posts of recent decisions for the current rubric.

Nothing here touches a decision, report, post, warning or notice. A re-score
only creates queued ModerationScore rows and a RescoreBatch row, and the
scoring engine, which runs elsewhere, claims the rows.
"""
from datetime import timezone
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError
from app import db
from app.models import AuditLog, Decision, ModerationScore, RescoreBatch
from app.moderation import ModerationError
from app.moderation.rubric import current_rubric
from app.moderation.rules import PROMPT_VERSION, RESCORE_LIMIT_MAX

MAX_BATCH_ID = 2 ** 31 - 1
ACTIVE_STATUSES = ('running', 'paused')
PENDING_ROW_STATUSES = ('queued', 'scoring')
# The key of the advisory lock every start takes, and the longest a start
# waits on any lock before it answers 409.
START_LOCK_KEY = 8721891
START_LOCK_TIMEOUT = '5s'
# deadlock_detected, lock_not_available and serialization_failure.
LOCK_FAILURE_CODES = ('40P01', '55P03', '40001')


def require_admin(admin):
    if not getattr(admin, 'is_admin', False):
        raise ModerationError(403, _l('Only admins can re-score decisions.'))


def clean_limit(limit):
    """The limit when it is an integer from 1 to RESCORE_LIMIT_MAX, else a
    400. A boolean is not a number of decisions."""
    if (not isinstance(limit, int) or isinstance(limit, bool)
            or not 1 <= limit <= RESCORE_LIMIT_MAX):
        raise ModerationError(
            400, _l('Enter a whole number of decisions from 1 to '
                    '%(max)d.', max=RESCORE_LIMIT_MAX))
    return limit


def active_batch():
    return db.session.scalar(
        sa.select(RescoreBatch)
        .where(RescoreBatch.status.in_(ACTIVE_STATUSES)).limit(1))


def latest_batch():
    """The newest batch, or None when nothing was ever re-scored."""
    return db.session.scalar(
        sa.select(RescoreBatch).order_by(RescoreBatch.id.desc()).limit(1))


def get_batch(batch_id):
    if (not isinstance(batch_id, int) or isinstance(batch_id, bool)
            or not 0 < batch_id <= MAX_BATCH_ID):
        raise ModerationError(404, _l('There is no such re-score.'))
    batch = db.session.get(RescoreBatch, batch_id)
    if batch is None:
        raise ModerationError(404, _l('There is no such re-score.'))
    return batch


def recent_post_ids(limit):
    """The posts of the last `limit` decisions, newest decision first, each
    post once."""
    post_ids = db.session.scalars(
        sa.select(Decision.post_id).order_by(Decision.id.desc()).limit(limit))
    return list(dict.fromkeys(post_ids))


def queue_row(post_id, version, batch):
    """Add a queued row for the post, or say False when it already has one at
    this version. The savepoint keeps a lost race on the unique key from
    taking the rows added so far with it."""
    try:
        with db.session.begin_nested():
            db.session.add(ModerationScore(
                post_id=post_id, rubric_version_id=version.id,
                prompt_version=PROMPT_VERSION, source='rescore',
                batch_id=batch.id, status='queued'))
    except IntegrityError:
        return False
    return True


def lock_starts():
    """Make concurrent starts take turns. Postgres only: SQLite has one
    writer at a time.

    The lock is a transaction-level advisory lock on a fixed key, so it is
    not a row. A publish of the next rubric version leaves it where it was,
    and it conflicts with no row lock, in particular not with the FOR KEY
    SHARE that every ModerationScore insert takes on its version row, which
    is what lets the scoring engine run while a start is open. The commit or
    rollback of the start releases it. SET LOCAL keeps the wait short.
    """
    if db.session.get_bind().dialect.name != 'postgresql':
        return
    db.session.execute(
        sa.text(f"SET LOCAL lock_timeout = '{START_LOCK_TIMEOUT}'"))
    db.session.execute(sa.select(sa.func.pg_advisory_xact_lock(
        START_LOCK_KEY)))


def is_lock_failure(error):
    """Whether the database refused for lack of a lock: a deadlock, a wait
    that timed out or a serialization failure."""
    code = (getattr(error.orig, 'pgcode', None)
            or getattr(error.orig, 'sqlstate', None))
    return code in LOCK_FAILURE_CODES


def start_rescore(admin, limit):
    """Queue the posts of the last `limit` decisions for the current rubric.

    A post that already has any row at that version is skipped. Answers the
    new batch, which is done at once when there was nothing to queue. A lock
    or deadlock error is a 409: the admin presses the button again.
    """
    require_admin(admin)
    limit = clean_limit(limit)
    # The first call on an empty table creates version 1 and commits, which
    # would release the lock, so it is made before the lock is taken.
    current_rubric()
    try:
        return queue_batch(admin, limit)
    except DBAPIError as error:
        db.session.rollback()
        if not is_lock_failure(error):
            raise
        raise ModerationError(
            409, _l('The re-score could not be started just now. Try '
                    'again in a moment.')) from None


def queue_batch(admin, limit):
    """The body of start_rescore, run under the start lock.

    Whoever holds the lock sees every batch committed before it, whatever
    rubric version they were made for, and reads the target version only now,
    so a version published while this start waited is the one it scores.
    """
    lock_starts()
    version = current_rubric()
    if active_batch() is not None:
        db.session.rollback()
        raise ModerationError(
            409, _l('A re-score is already running or paused.'))

    post_ids = recent_post_ids(limit)
    scored = set(db.session.scalars(
        sa.select(ModerationScore.post_id).where(
            ModerationScore.rubric_version_id == version.id,
            ModerationScore.post_id.in_(post_ids))))
    batch = RescoreBatch(rubric_version_id=version.id, requested_limit=limit,
                         created_by=admin)
    db.session.add(batch)
    db.session.flush()
    total = 0
    skipped = 0
    for post_id in post_ids:
        if post_id not in scored and queue_row(post_id, version, batch):
            total += 1
        else:
            skipped += 1
    batch.total = total
    batch.skipped = skipped
    batch.status = 'running' if total else 'done'
    AuditLog.record(admin, 'rescore_started', batch=batch.id, limit=limit,
                    total=total, skipped=skipped)
    db.session.commit()
    return batch


def change_status(admin, batch, before, after, action):
    """Move a batch from `before` to `after`, once.

    A batch with nothing left pending is settled as done first, so it cannot
    be paused or resumed. The WHERE clause is the guard: of two admins
    pressing the button at once only one UPDATE finds the batch in `before`,
    and only that one writes the audit row. The other finds it in `after` and
    changes nothing, or finds it done and gets a 409.
    """
    require_admin(admin)
    rescore_status(batch)
    changed = db.session.execute(
        sa.update(RescoreBatch)
        .where(RescoreBatch.id == batch.id, RescoreBatch.status == before)
        .values(status=after)
        .execution_options(synchronize_session=False)).rowcount
    if changed:
        AuditLog.record(admin, action, batch=batch.id)
        db.session.commit()
        return batch
    db.session.refresh(batch)
    if batch.status == 'done':
        raise ModerationError(409, _l('This re-score is already done.'))
    return batch


def pause_rescore(admin, batch):
    return change_status(admin, batch, 'running', 'paused', 'rescore_paused')


def resume_rescore(admin, batch):
    return change_status(admin, batch, 'paused', 'running', 'rescore_resumed')


CONTROLS = {'pause': pause_rescore, 'resume': resume_rescore}


def control_rescore(admin, batch, action):
    """Pause or resume the batch; any other action is a 400."""
    if not isinstance(action, str) or action not in CONTROLS:
        raise ModerationError(400, _l('Pick pause or resume.'))
    return CONTROLS[action](admin, batch)


def rescore_status(batch):
    """The progress of a batch, counted from its rows.

    A batch with nothing left pending is marked done here: the engine only
    works on rows and never touches the batch. The UPDATE is conditional, so
    two callers settling it at once agree.
    """
    counts = dict(db.session.execute(
        sa.select(ModerationScore.status, sa.func.count())
        .where(ModerationScore.batch_id == batch.id)
        .group_by(ModerationScore.status)).all())
    pending = sum(counts.get(status, 0) for status in PENDING_ROW_STATUSES)
    if not pending and batch.status != 'done':
        db.session.execute(
            sa.update(RescoreBatch)
            .where(RescoreBatch.id == batch.id, RescoreBatch.status != 'done')
            .values(status='done')
            .execution_options(synchronize_session=False))
        db.session.commit()
        db.session.refresh(batch)
    return {
        'id': batch.id,
        'status': batch.status,
        'rubric_version': batch.rubric_version_id,
        'requested_limit': batch.requested_limit,
        'total': batch.total,
        'skipped': batch.skipped,
        'done': counts.get('scored', 0),
        'failed': counts.get('not_scored', 0),
        'created_at': batch.created_at.replace(
            tzinfo=timezone.utc).isoformat(),
    }
