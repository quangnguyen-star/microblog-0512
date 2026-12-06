"""The events background job: end past events, fill the waitlists, remind."""
from datetime import timedelta
from threading import Event as StopSignal, Lock, Thread
import sqlalchemy as sa
import sqlalchemy.orm as so
from app import db
from app.events import service
from app.models import Event, EventRsvp, User
from app.moderation import utcnow

REMINDER_HOURS = 24

_scheduler_lock = Lock()
_scheduler_started = False


def end_past_events(now):
    """Mark every published event whose end has passed as ended. Returns how
    many rows this run changed."""
    result = db.session.execute(
        sa.update(Event)
        .where(Event.status == 'published', Event.ends_at <= now)
        .values(status='ended', updated_at=now)
        .execution_options(synchronize_session=False))
    return result.rowcount


def waitlisted_event_ids(now):
    """The ids of published events that have not ended, have someone on the
    waitlist and have a free place."""
    going = so.aliased(EventRsvp)
    waiting = sa.exists().where(EventRsvp.event_id == Event.id,
                                EventRsvp.status == 'waitlist')
    free = sa.or_(
        Event.capacity.is_(None),
        sa.select(sa.func.count(going.id)).where(
            going.event_id == Event.id, going.status == 'going'
        ).scalar_subquery() < Event.capacity)
    return db.session.scalars(
        sa.select(Event.id)
        .where(Event.status == 'published', Event.ends_at > now, waiting,
               free)
        .order_by(Event.id)).all()


def promote_waitlists(now):
    """Fill the free places of every event that has a waitlist, with the
    service's own rule, inside this run's transaction. Returns how many
    people moved up."""
    promoted = 0
    for event_id in waitlisted_event_ids(now):
        event = db.session.get(Event, event_id)
        if event is not None:
            promoted += service.promote_in_place(
                service.lock_event(event), now)
    return promoted


def reminder_events(now):
    """The ids of published events that start within REMINDER_HOURS and have
    not started yet."""
    return sa.select(Event.id).where(
        Event.status == 'published', Event.starts_at > now,
        Event.starts_at <= now + timedelta(hours=REMINDER_HOURS))


def in_reminder_window(event, now):
    """The same rule as reminder_events, judged on a loaded (locked) event."""
    return (event.status == 'published'
            and now < event.starts_at <= now + timedelta(hours=REMINDER_HOURS))


def due_reminders(now):
    """The (rsvp id, event id, user id) of going RSVPs inside the reminder
    window that have not been reminded for the current start time."""
    return db.session.execute(
        sa.select(EventRsvp.id, EventRsvp.event_id, EventRsvp.user_id)
        .where(EventRsvp.status == 'going',
               EventRsvp.reminded_at.is_(None),
               EventRsvp.event_id.in_(reminder_events(now)))
        .order_by(EventRsvp.id)).all()


def stamp_reminder(rsvp_id, now):
    """Set reminded_at on a going RSVP that has none and whose event is still
    inside the window. True only when this run set it, so an answer or a
    schedule changed since the read, or a run that got there first, is left
    alone."""
    result = db.session.execute(
        sa.update(EventRsvp)
        .where(EventRsvp.id == rsvp_id, EventRsvp.status == 'going',
               EventRsvp.reminded_at.is_(None),
               EventRsvp.event_id.in_(reminder_events(now)))
        .values(reminded_at=now, updated_at=now)
        .execution_options(synchronize_session=False))
    return result.rowcount == 1


def send_reminders(now):
    """Remind each going guest once per start time. Returns how many reminders
    this run sent.

    The due list is only a lead. Each event is locked, in id order, and judged
    again on the locked row before any of its RSVPs is stamped, so a start
    moved or an event cancelled after the read gets no reminder and keeps its
    re-armed one. The notice is built from the locked row. The conditional
    UPDATE in stamp_reminder stays as the second line."""
    due = {}
    for rsvp_id, event_id, user_id in due_reminders(now):
        due.setdefault(event_id, []).append((rsvp_id, user_id))
    sent = 0
    for event_id in sorted(due):
        event = db.session.get(Event, event_id)
        if event is None:
            continue
        event = service.lock_event(event)
        if not in_reminder_window(event, now):
            continue
        for rsvp_id, user_id in due[event_id]:
            if stamp_reminder(rsvp_id, now):
                service.notify(db.session.get(User, user_id),
                               'event_reminder', event)
                sent += 1
    return sent


def run_events_job(now=None):
    """Run the job once and commit. Safe to repeat or to overlap: each change
    is a conditional UPDATE, and a notice is written only for the rows this
    run changed."""
    if now is None:
        now = utcnow()
    try:
        counts = {'ended': end_past_events(now),
                  'promoted': promote_waitlists(now),
                  'reminders': send_reminders(now)}
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return counts


def events_loop(app, interval, stop):
    """Sleep `interval` seconds, then run the job, until `stop` is set. A
    failed run is logged by exception class name only and the loop goes on."""
    while not stop.wait(interval):
        try:
            with app.app_context():
                run_events_job()
        except Exception as exc:
            app.logger.error('events job failed: %s', type(exc).__name__)


def start_events_scheduler(app):
    """Start the background events thread, once per process. Returns the
    thread, or None when nothing was started: under TESTING, with an interval
    of 0 or less, or when this scheduler already runs in this process."""
    global _scheduler_started
    interval = app.config['EVENTS_JOB_SECONDS']
    if app.testing or interval <= 0:
        return None
    with _scheduler_lock:
        if _scheduler_started:
            return None
        thread = Thread(target=events_loop, args=(app, interval, StopSignal()),
                        daemon=True)
        thread.start()
        _scheduler_started = True
    return thread
