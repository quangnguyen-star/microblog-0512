"""How many practice rooms a user may open a month.

The default is DEFAULT_QUOTA (3); `User.practice_quota` overrides it, and 0
closes the door. A month is a calendar month in UTC and a room belongs to the
month it was opened in. These rooms count:

- an open room (created or in_progress) that has been active in the last 30
  minutes: it is not abandoned yet;
- a completed room whose report is not `failed`, one that is still being
  scored and one completed without AI included.

An abandoned room does not count, and neither does one that failed to score,
so a user is never charged for a report they could not get.

`check_quota` runs before `rooms.create_room`, which does not look at the
quota itself. The two are not one transaction: two rooms opened by the same
person at the same moment can both pass the check.
"""
from datetime import datetime, timedelta
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.models import AuditLog, PracticeReport, PracticeRoom, User
from app.moderation import utcnow
from app.practice import (
    COMPLETED, IDLE_MINUTES, OPEN_STATUSES, PracticeError)
from app.practice.report import FAILED

DEFAULT_QUOTA = 3
QUOTA_MAX = 1000


def month_bounds(now):
    """The first moment of the month of `now` and of the month after it."""
    start = datetime(now.year, now.month, 1)
    following = start.replace(year=start.year + (start.month == 12),
                              month=start.month % 12 + 1)
    return start, following


def limit_of(user):
    """The rooms a month `user` may open."""
    if user.practice_quota is None:
        return DEFAULT_QUOTA
    return user.practice_quota


def counted_rooms(now):
    """A select of the (id, user_id) of every room that counts toward the
    month of `now`."""
    start, following = month_bounds(now)
    idle_cutoff = now - timedelta(minutes=IDLE_MINUTES)
    counts = sa.or_(
        sa.and_(PracticeRoom.status.in_(OPEN_STATUSES),
                PracticeRoom.last_activity_at > idle_cutoff),
        sa.and_(PracticeRoom.status == COMPLETED,
                sa.or_(PracticeReport.status.is_(None),
                       PracticeReport.status != FAILED)))
    return (sa.select(PracticeRoom.id, PracticeRoom.user_id)
            .outerjoin(PracticeReport,
                       PracticeReport.room_id == PracticeRoom.id)
            .where(PracticeRoom.created_at >= start,
                   PracticeRoom.created_at < following, counts))


def rooms_used(user_id, now=None):
    """How many rooms `user_id` has used this month."""
    counted = counted_rooms(now or utcnow()).subquery()
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(counted)
        .where(counted.c.user_id == user_id))


def iso(moment):
    return moment.isoformat() + 'Z'


def quota_status(user, now=None):
    """Where `user` stands this month: {limit, used, remaining, month (as
    YYYY-MM) and resets_at (ISO, UTC)}."""
    now = now or utcnow()
    limit = limit_of(user)
    used = rooms_used(user.id, now)
    return {'limit': limit, 'used': used,
            'remaining': max(0, limit - used),
            'month': now.strftime('%Y-%m'),
            'resets_at': iso(month_bounds(now)[1])}


def check_quota(user, now=None):
    """Raise PracticeError 429 when `user` has no room left this month."""
    now = now or utcnow()
    limit = limit_of(user)
    if rooms_used(user.id, now) >= limit:
        raise PracticeError(429, _l(
            'You have used your %(limit)d practice rooms for this month. '
            'Your quota starts again on %(date)s.',
            limit=limit, date=month_bounds(now)[1].strftime('%Y-%m-%d')))


def clean_limit(limit):
    """`limit` as a quota: a whole number from 0 to QUOTA_MAX, given as a
    number or as its digits, or None for the default."""
    if limit is None:
        return None
    if isinstance(limit, str) and limit.strip().isdecimal() \
            and len(limit.strip()) <= 4:
        limit = int(limit.strip())
    if (not isinstance(limit, int) or isinstance(limit, bool)
            or not 0 <= limit <= QUOTA_MAX):
        raise PracticeError(400, _l(
            'The quota is a whole number from 0 to %(max)d.',
            max=QUOTA_MAX))
    return limit


def set_quota(admin, user, limit):
    """Set how many rooms a month `user` may open to `limit` (None goes back
    to the default) and audit it as practice_quota_set. Only an
    administrator may: anyone else is a 403. Returns the new quota status.

    Raises PracticeError 403, 404 for a user that does not exist, 400 for a
    limit that is not a whole number from 0 to QUOTA_MAX."""
    if not getattr(admin, 'is_admin', False):
        raise PracticeError(403, _l('Only an administrator can do that.'))
    limit = clean_limit(limit)
    user_id = user.id
    previous = db.session.scalar(
        sa.select(User.practice_quota).where(User.id == user_id))
    changed = db.session.execute(
        sa.update(User).where(User.id == user_id)
        .values(practice_quota=limit)
        .execution_options(synchronize_session=False)).rowcount
    if changed != 1:
        db.session.rollback()
        raise PracticeError(404, _l('This user does not exist.'))
    AuditLog.record(admin, 'practice_quota_set', target=user,
                    limit=limit, previous=previous)
    db.session.commit()
    return quota_status(user)
