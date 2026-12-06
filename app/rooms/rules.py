"""Limits and states of audio rooms."""
from datetime import timedelta

# The largest id a database integer holds; a bigger one cannot match a row.
ID_MAX = 2 ** 63 - 1

TITLE_MAX = 80
TAGS_MAX = 3
SCHEDULE_DAYS_MAX = 14
# A start time a moment in the past still counts as now: the client's clock
# and the request's travel time are not exact.
START_GRACE = timedelta(minutes=1)

COHOSTS_MAX = 2
SPEAKERS_MAX = 10
LISTENERS_MAX = 500

LATE_CANCEL_AFTER = timedelta(minutes=30)
STAFF_ABSENT_AFTER = timedelta(minutes=5)

# What one run of the rooms job takes on: at most this many rooms moved in each
# of its two steps, and no new room started once the run is this old. The first
# step stops at half the budget, so the second always has at least half. The
# rest wait for the next run. The budget stays well under the job lease.
TICK_BATCH = 200
TICK_BUDGET_SECONDS = 240

AUDIENCES = ('public', 'followers')
STATUSES = ('scheduled', 'live', 'ended', 'cancelled')
ROLES = ('host', 'cohost', 'speaker', 'listener')
# The roles that speak: the stage.
STAGE_ROLES = ('host', 'cohost', 'speaker')
STAFF_ROLES = ('host', 'cohost')
# What an invite can make a user.
INVITE_ROLES = ('speaker', 'cohost')

# The moves a room can make: the state it is in and the states it can go to.
# ended and cancelled are final.
TRANSITIONS = {
    'scheduled': ('live', 'cancelled'),
    'live': ('ended',),
    'ended': (),
    'cancelled': (),
}

END_BY_HOST = 'host'
END_NO_STAFF = 'no_staff'
CANCEL_BY_HOST = 'host'
CANCEL_LATE = 'not_started'


def can_move(status, target):
    """Whether a room in state `status` may go to state `target`."""
    return target in TRANSITIONS.get(status, ())
