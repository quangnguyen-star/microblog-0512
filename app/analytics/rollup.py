"""Daily rollups recomputed from raw events.

A rollup is never incremented. Recording an event marks the creator's day
dirty (rollup_dirty); the job recomputes each dirty day from the raw events
whose time falls in that day, in the creator's time zone, and writes the
result into rollup_day (the creator's totals) and rollup_post_day (one row per
post that had events). A day is written only when its numbers differ from
what is stored, so running the job again changes nothing, and a late event
marks its day dirty again and updates it. A day that is not wholly inside the
raw window of RAW_DAYS days is frozen: the raw events it was made from may be
gone, so it is left as it is.

Replies and reposts have no way to happen yet and count 0. earnings_cents of
rollup_day is not made from events and is not touched here.
"""
from datetime import datetime, time, timedelta
import pytz
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.analytics.events import UNCOUNTED_KINDS, as_utc, raw_cutoff
from app.models import (
    AnalyticsEvent, RollupDay, RollupDirty, RollupPostDay, User)
from app.moderation import utcnow

BATCH = 2000
# raw event kind: rollup_day column
DAY_COLUMNS = {
    'post_view': 'post_views', 'profile_visit': 'profile_visits',
    'follow': 'followers_gained', 'unfollow': 'followers_lost',
    'like': 'likes', 'link_click': 'link_clicks', 'tip': 'tips',
    'subscriber_new': 'new_subscribers'}
# raw event kind: rollup_post_day column
POST_COLUMNS = {
    'post_view': 'views', 'like': 'likes', 'link_click': 'link_clicks',
    'tip': 'tips'}
ZERO_DAY = {'replies': 0, 'reposts': 0}


def day_bounds(day, zone_name):
    """[start, end) of the calendar day `day` in the zone `zone_name`, as
    naive UTC datetimes."""
    zone = pytz.timezone(zone_name)

    def midnight(date):
        return zone.localize(datetime.combine(date, time.min),
                             is_dst=False).astimezone(
            pytz.utc).replace(tzinfo=None)

    return midnight(day), midnight(day + timedelta(days=1))


def day_totals(creator_id, start, end):
    """The creator's totals and the totals of each post for the raw events
    from `start` up to `end`: ({rollup_day column: n}, {post id:
    {rollup_post_day column: n}})."""
    window = (AnalyticsEvent.creator_id == creator_id,
              AnalyticsEvent.occurred_at >= start,
              AnalyticsEvent.occurred_at < end,
              AnalyticsEvent.kind.not_in(UNCOUNTED_KINDS))
    per_kind = dict(db.session.execute(
        sa.select(AnalyticsEvent.kind, sa.func.count())
        .where(*window).group_by(AnalyticsEvent.kind)).all())
    totals = {column: per_kind.get(kind, 0)
              for kind, column in DAY_COLUMNS.items()}
    totals.update(ZERO_DAY)
    per_post = {}
    for post_id, kind, number in db.session.execute(
            sa.select(AnalyticsEvent.post_id, AnalyticsEvent.kind,
                      sa.func.count())
            .where(*window, AnalyticsEvent.post_id.is_not(None),
                   AnalyticsEvent.kind.in_(tuple(POST_COLUMNS)))
            .group_by(AnalyticsEvent.post_id, AnalyticsEvent.kind)):
        per_post.setdefault(post_id, dict.fromkeys(
            POST_COLUMNS.values(), 0))[POST_COLUMNS[kind]] = number
    return totals, per_post


def differs(row, values):
    return any(getattr(row, column) != value
               for column, value in values.items())


def store_day(creator_id, day, totals, per_post, now):
    """Make rollup_day and rollup_post_day say `totals` and `per_post` for the
    creator's `day`, touching only what differs. True when anything changed."""
    changed = False
    row = db.session.get(RollupDay, (creator_id, day))
    if row is None:
        if any(totals.values()):
            db.session.add(RollupDay(creator_id=creator_id, day=day,
                                     computed_at=now, **totals))
            changed = True
    elif differs(row, totals):
        for column, value in totals.items():
            setattr(row, column, value)
        row.computed_at = now
        changed = True
    stored = {row.post_id: row for row in db.session.scalars(
        sa.select(RollupPostDay).where(RollupPostDay.creator_id == creator_id,
                                       RollupPostDay.day == day))}
    for post_id, values in per_post.items():
        row = stored.pop(post_id, None)
        if row is None:
            db.session.add(RollupPostDay(
                post_id=post_id, day=day, creator_id=creator_id,
                computed_at=now, **values))
            changed = True
        elif differs(row, values):
            for column, value in values.items():
                setattr(row, column, value)
            row.computed_at = now
            changed = True
    for row in stored.values():
        db.session.delete(row)
        changed = True
    return changed


def clear_marker(creator_id, day, marked_at):
    """Delete the dirty marker, unless an event marked the day again since
    `marked_at`."""
    db.session.execute(sa.delete(RollupDirty).where(
        RollupDirty.creator_id == creator_id, RollupDirty.day == day,
        RollupDirty.marked_at == marked_at))


def rollup_job(now=None):
    """Recompute the rollups of the dirty days, the oldest marks first and at
    most BATCH days in a run (the rest wait for the next one), committing each
    day on its own. `now` is the current time when None.

    Returns {'changed': days written, 'unchanged': days that came out as they
    were, 'frozen': days outside the raw window, whose marks were dropped,
    'skipped': days that lost a race and stay dirty}.
    """
    now = as_utc(now) if now else utcnow()
    cutoff = raw_cutoff(now)
    result = {'changed': 0, 'unchanged': 0, 'frozen': 0, 'skipped': 0}
    dirty = db.session.execute(
        sa.select(RollupDirty.creator_id, RollupDirty.day,
                  RollupDirty.marked_at)
        .order_by(RollupDirty.marked_at, RollupDirty.creator_id,
                  RollupDirty.day).limit(BATCH)).all()
    if not dirty:
        return result
    zones = {user.id: user.effective_timezone() for user in
             db.session.scalars(sa.select(User).where(
                 User.id.in_(sorted({row.creator_id for row in dirty}))))}
    for creator_id, day, marked_at in dirty:
        zone_name = zones.get(creator_id)
        if zone_name is None:
            clear_marker(creator_id, day, marked_at)
            db.session.commit()
            continue
        start, end = day_bounds(day, zone_name)
        if start < cutoff:
            clear_marker(creator_id, day, marked_at)
            db.session.commit()
            result['frozen'] += 1
            continue
        try:
            totals, per_post = day_totals(creator_id, start, end)
            changed = store_day(creator_id, day, totals, per_post, now)
            clear_marker(creator_id, day, marked_at)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            result['skipped'] += 1
            continue
        result['changed' if changed else 'unchanged'] += 1
    return result
