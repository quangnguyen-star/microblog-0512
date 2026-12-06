"""The overdue and escalation sweep over open reports."""
from datetime import timedelta
from threading import Event, Lock, Thread
import sqlalchemy as sa
from app import db
from app.models import AuditLog, Notice, Post, Report, User
from app.moderation import utcnow
from app.moderation.rules import ESCALATE_HOURS, TARGET_HOURS

_scheduler_lock = Lock()
_scheduler_started = False


def expired_blocks(now):
    """The ids of users whose posting block has run out."""
    return db.session.scalars(
        sa.select(User.id).where(User.posting_blocked_until <= now)
        .order_by(User.id)).all()


def unblock_expired(now):
    """Clear every posting block that has run out. Returns how many this run
    cleared; a user another run cleared first is skipped."""
    cleared = 0
    for user_id in expired_blocks(now):
        result = db.session.execute(
            sa.update(User)
            .where(User.id == user_id, User.posting_blocked_until <= now)
            .values(posting_blocked_until=None)
            .execution_options(synchronize_session=False))
        if result.rowcount != 1:
            continue
        user = db.session.get(User, user_id)
        Notice.send(user, 'posting_unblocked')
        AuditLog.record(None, 'posting_unblocked', target=user)
        cleared += 1
    return cleared


def stamp_report(report_id, flag, now):
    """Set `flag` on an open report that does not have it yet. True only when
    this run set it, so a closed or already stamped report is left alone."""
    result = db.session.execute(
        sa.update(Report)
        .where(Report.id == report_id, Report.status == 'open',
               flag.is_(None))
        .values({flag.key: now})
        .execution_options(synchronize_session=False))
    return result.rowcount == 1


def unstamped_reports(flag, hours, now):
    """The (id, post_id) of open reports older than `hours` without `flag`."""
    cutoff = now - timedelta(hours=hours)
    return db.session.execute(
        sa.select(Report.id, Report.post_id)
        .where(Report.status == 'open', flag.is_(None),
               Report.created_at < cutoff)
        .order_by(Report.id)).all()


def flag_overdue(now):
    """Flag open reports past TARGET_HOURS and tell every admin once per post.
    Returns how many posts newly went overdue."""
    due = unstamped_reports(Report.overdue_flagged_at, TARGET_HOURS, now)
    if not due:
        return 0
    already = set(db.session.scalars(
        sa.select(Report.post_id).where(
            Report.post_id.in_(sorted({post_id for _, post_id in due})),
            Report.status == 'open',
            Report.overdue_flagged_at.is_not(None))))
    flagged = set()
    for report_id, post_id in due:
        if stamp_report(report_id, Report.overdue_flagged_at, now):
            flagged.add(post_id)
    newly_overdue = sorted(flagged - already)
    if newly_overdue:
        admins = db.session.scalars(
            sa.select(User).where(User.is_admin.is_(True))
            .order_by(User.id)).all()
        for post_id in newly_overdue:
            post = db.session.get(Post, post_id)
            for admin in admins:
                Notice.send(admin, 'report_overdue', post=post)
    return len(newly_overdue)


def escalate_stale(now):
    """Escalate open reports past ESCALATE_HOURS, with one audit row per post.
    Returns how many reports this run escalated."""
    escalated = {}
    for report_id, post_id in unstamped_reports(
            Report.escalated_at, ESCALATE_HOURS, now):
        if stamp_report(report_id, Report.escalated_at, now):
            escalated.setdefault(post_id, []).append(report_id)
    for post_id, report_ids in escalated.items():
        AuditLog.record(None, 'report_escalated',
                        post=db.session.get(Post, post_id),
                        report_ids=report_ids)
    return sum(len(report_ids) for report_ids in escalated.values())


def run_sweep(now=None):
    """Run the sweep once and commit. Safe to repeat or to overlap: each change
    is a conditional UPDATE, and a notice or audit row is written only for the
    rows this run changed."""
    if now is None:
        now = utcnow()
    try:
        counts = {'unblocked': unblock_expired(now),
                  'overdue_posts': flag_overdue(now),
                  'escalated_reports': escalate_stale(now)}
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return counts


def sweep_loop(app, interval, stop):
    """Sleep `interval` seconds, then sweep, until `stop` is set. A failed
    sweep is logged by exception class name only and the loop goes on."""
    while not stop.wait(interval):
        try:
            with app.app_context():
                run_sweep()
        except Exception as exc:
            app.logger.error('moderation sweep failed: %s',
                             type(exc).__name__)


def start_scheduler(app):
    """Start the background sweep thread, once per process. Returns the thread,
    or None when nothing was started: under TESTING, with an interval of 0 or
    less, or when a scheduler already runs in this process."""
    global _scheduler_started
    interval = app.config['MODERATION_SWEEP_SECONDS']
    if app.testing or interval <= 0:
        return None
    with _scheduler_lock:
        if _scheduler_started:
            return None
        thread = Thread(target=sweep_loop, args=(app, interval, Event()),
                        daemon=True)
        thread.start()
        _scheduler_started = True
    return thread
