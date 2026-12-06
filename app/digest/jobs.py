"""The weekly digest job: who is due, how fast to send, and the tick."""
from collections import namedtuple
from datetime import timedelta
import pytz
import sqlalchemy as sa
from flask import current_app
from app import db, holidays
from app.digest.service import as_utc, send_digest, week_key
from app.models import Digest, User

SEND_HOUR = 9
RATE_LIMIT = 200
RATE_WINDOW = timedelta(seconds=60)
STALE_AFTER = timedelta(minutes=10)

# The local day the digest of a user goes out, and the day it was chosen for:
# they differ when the chosen day was a public holiday.
SendDay = namedtuple('SendDay', ['sent_on', 'chosen'])


def local_time(timezone_name, now):
    """`now` (naive UTC) on the clock of a time zone; UTC for a name pytz
    does not know."""
    try:
        zone = pytz.timezone(timezone_name)
    except pytz.UnknownTimeZoneError:
        zone = pytz.utc
    return pytz.utc.localize(now).astimezone(zone)


def is_holiday(day, country):
    """True when `day` is a public holiday in `country`. A lookup that fails
    says no, so a digest goes out on its day rather than not at all."""
    try:
        return holidays.holiday_on(day, country) is not None
    except Exception as exc:
        current_app.logger.warning('Digest holiday lookup failed: %s',
                                   type(exc).__name__)
        return False


def send_day(user, now):
    """The SendDay this moment belongs to for `user`, or None when it is not
    the time to send. The digest is due from 09:00 local time on the chosen
    weekday until that day ends. A chosen day that is a public holiday in the
    user's country moves the digest one day later, and only one."""
    local = local_time(user.timezone, now)
    if local.hour < SEND_HOUR:
        return None
    today = local.date()
    if today.isoweekday() == user.digest_day:
        if is_holiday(today, user.country):
            return None
        return SendDay(today, today)
    yesterday = today - timedelta(days=1)
    if yesterday.isoweekday() == user.digest_day and is_holiday(
            yesterday, user.country):
        return SendDay(today, yesterday)
    return None


def due_users(now):
    """[(user id, week key)] of the users whose digest is due and not yet
    claimed, in id order. The week key is the ISO week of the day it is sent,
    which for a Sunday moved to Monday is the next week's. A digest claimed
    for the week of either the sent-on day or the chosen day counts, so a
    holiday lookup that answered differently an hour ago cannot make a second
    digest."""
    users = db.session.execute(
        sa.select(User.id, User.timezone, User.digest_day, User.country)
        .where(User.digest_enabled.is_(True)).order_by(User.id)).all()
    candidates = []
    for user in users:
        day = send_day(user, now)
        if day is not None:
            candidates.append((user.id, day))
    if not candidates:
        return []
    keys = {week_key(date) for _, day in candidates for date in day}
    claimed = {(user_id, key) for user_id, key in db.session.execute(
        sa.select(Digest.user_id, Digest.week_key)
        .where(Digest.week_key.in_(sorted(keys))))}
    return [(user_id, week_key(day.sent_on)) for user_id, day in candidates
            if not any((user_id, week_key(date)) in claimed for date in day)]


def sends_in_window(now):
    """How many digests were claimed for sending in the RATE_WINDOW that ends
    at `now`. One with nothing to send is not a send."""
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(Digest)
        .where(Digest.status.in_(('sending', 'sent', 'failed')),
               Digest.created_at > now - RATE_WINDOW,
               Digest.created_at <= now))


def fail_interrupted(now):
    """Mark the digests left in sending by a run that died as failed, so the
    week's figures add up. Returns how many. They are not sent again."""
    result = db.session.execute(
        sa.update(Digest)
        .where(Digest.status == 'sending',
               Digest.created_at < now - STALE_AFTER)
        .values(status='failed', error='interrupted')
        .execution_options(synchronize_session=False))
    db.session.commit()
    return result.rowcount


def digest_tick(now=None):
    """Send the digests that are due and return the counts: sent, failed,
    skipped (nothing to put in them), deferred (left for the next tick
    because RATE_LIMIT sends were already made in the last minute) and
    interrupted (claims an earlier run never finished).

    Each digest is claimed before it is sent, so a run that dies half way
    loses at most the email it was on, and the next run carries on with the
    rest without repeating any. Passing `now` fixes the clock for the whole
    run; without it every step reads the real one."""
    counts = {'sent': 0, 'failed': 0, 'skipped': 0, 'deferred': 0,
              'interrupted': fail_interrupted(as_utc(now))}
    due = due_users(as_utc(now))
    for index, (user_id, key) in enumerate(due):
        stamp = as_utc(now)
        if sends_in_window(stamp) >= RATE_LIMIT:
            counts['deferred'] = len(due) - index
            break
        try:
            outcome = send_digest(user_id, key, stamp)
        except Exception as exc:
            db.session.rollback()
            current_app.logger.warning('Digest for user %s failed: %s',
                                       user_id, type(exc).__name__)
            counts['failed'] += 1
            continue
        if outcome is not None:
            counts[outcome] += 1
    return counts
