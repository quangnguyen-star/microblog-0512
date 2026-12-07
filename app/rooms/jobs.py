"""The audio rooms job: cancel the rooms nobody started, end the ones nobody
runs, and clear the signalling messages of the rooms that are over."""
import time
from flask import current_app
from app import db
from app.moderation import utcnow
from app.rooms import service, signal
from app.rooms.rules import TICK_BATCH, TICK_BUDGET_SECONDS


def cancel_late(room_id, now, counts):
    told = service.cancel_if_late(room_id, now)
    if told is None:
        return False
    counts['cancelled'] += 1
    counts['notified'] += told
    return True


def end_unattended(room_id, now, counts):
    if not service.end_if_unattended(room_id, now):
        return False
    counts['ended'] += 1
    return True


def purge_over_signals(room_id, now, counts):
    """Delete the signalling messages of a room that is over, which nobody can
    use any more. They are not counted: this step only tidies."""
    try:
        signal.purge_room(room_id)
    except Exception:
        db.session.rollback()
        raise
    return 1


def sweep(find, act, now, counts, expired):
    """Hand the rooms `find(now, after, limit)` returns, in id order, to
    `act(room_id, now, counts)`, until TICK_BATCH rooms were moved, the budget
    is spent or there are none left. A room that fails is counted and logged,
    and does not use up the batch, so rooms that keep failing cannot keep the
    others waiting. Returns True when it stopped with rooms possibly left."""
    after = 0
    moved = 0
    while moved < TICK_BATCH:
        room_ids = find(now, after, TICK_BATCH - moved)
        if not room_ids:
            return False
        for room_id in room_ids:
            if expired():
                return True
            after = room_id
            try:
                moved += act(room_id, now, counts)
            except Exception as exc:
                service.log_failure('rooms_tick', room_id, exc)
                counts['failed'] += 1
    return True


def rooms_tick(now=None, clock=time.monotonic):
    """Cancel scheduled rooms that are 30 minutes late, end live rooms whose
    host and co-hosts were last seen 5 minutes ago, and delete the signalling
    messages of the rooms that are over (this third step has no count of its
    own). Returns a dict of counts: the rooms cancelled, the users told about
    them, the rooms ended and the rooms that failed.

    Safe to run again at any moment: each room is locked, checked again and
    moved by a conditional UPDATE, so a room already cancelled or ended is
    skipped, and each interested user is told once. A room that fails is
    logged by exception class and left for the next run.

    One run is bounded: it moves at most TICK_BATCH rooms in each step and
    starts no room once it has run for TICK_BUDGET_SECONDS on `clock` (a
    function that returns seconds). The first step stops at half of that, so a
    slow first step leaves the second at least half. What is left waits for
    the next run; the third step runs last, within the same budget as the
    second, so a run that was busy ending rooms leaves it to the next."""
    now = now or utcnow()
    started = clock()

    def expires_after(seconds):
        return lambda: clock() - started >= seconds

    counts = {'cancelled': 0, 'notified': 0, 'ended': 0, 'failed': 0}
    left = sweep(service.late_room_ids, cancel_late, now, counts,
                 expires_after(TICK_BUDGET_SECONDS / 2))
    left = sweep(service.unattended_room_ids, end_unattended, now, counts,
                 expires_after(TICK_BUDGET_SECONDS)) or left
    left = sweep(signal.over_room_ids, purge_over_signals, now, counts,
                 expires_after(TICK_BUDGET_SECONDS)) or left
    if left:
        current_app.logger.info(
            'rooms_tick stopped at its limit, the rest wait for the next run')
    return counts
