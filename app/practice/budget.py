"""Waiting on Gemini without holding on to anything.

A request that calls Gemini more than once (a room opens with up to three
calls, an answer with up to two) has to end before gunicorn gives up on it,
so it carries a Budget: a deadline on a monotonic clock. Each call is given
the time that is left, up to a cap of its own, and a call that has no time
worth giving is skipped, which the callers treat like a call that failed.

While a call is out the request holds no database connection: the pool has
15 of them, and a call can take a minute. `release_connection` ends the
session's transaction first, so what a call needs is read as plain values
beforehand and what comes after is read again.
"""
import time
from app import db

REQUEST_SECONDS = 75
PLAN_SECONDS = 30
QUESTION_SECONDS = 30
FOLLOW_UP_SECONDS = 15
# A call is not made with less than this left, and a follow-up decision,
# which is only a bonus, not with less than FOLLOW_UP_LEAST_SECONDS left.
CALL_LEAST_SECONDS = 5
FOLLOW_UP_LEAST_SECONDS = 20


class Budget:
    """The seconds a request may spend waiting on Gemini, counted from the
    moment the Budget is made. `clock` is a monotonic clock in seconds; a
    test passes its own."""

    def __init__(self, seconds=REQUEST_SECONDS, clock=time.monotonic):
        self.clock = clock
        self.ends = clock() + seconds

    def remaining(self):
        """The seconds left, never below 0."""
        return max(0.0, self.ends - self.clock())

    def timeout(self, cap, least=CALL_LEAST_SECONDS):
        """The timeout to give a call that may take up to `cap` seconds:
        `cap`, or what is left when that is less. None when fewer than
        `least` seconds are left, which means: do without the call."""
        left = self.remaining()
        if left < least:
            return None
        return min(cap, left)


def release_connection():
    """End the session's transaction, so that no pooled connection is held
    while a Gemini call is out. It rolls back, and everything the session
    loaded is expired: read what the call needs as plain values first, and
    read the models again afterwards."""
    db.session.rollback()
