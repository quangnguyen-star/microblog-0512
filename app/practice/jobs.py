"""The practice job: the idle sweep, then the scoring of finished rooms."""
from flask import current_app
from app import db
from app.moderation import utcnow
from app.practice import rooms, scoring


def practice_job(now=None, clock=None):
    """Abandon the idle rooms (`rooms.sweep_idle`), then score the pending
    reports (`scoring.score_pending`), and return the counts of both in one
    dict. The two halves do not depend on each other: one that raises is
    logged by class name and does not stop the other, and the first error is
    raised once both have run, so the job_run row still notes it.

    `clock` is the monotonic clock the scoring run counts its wall-clock
    budget on; a test passes its own."""
    now = now or utcnow()
    counts = {}
    failure = None
    for step in (lambda: rooms.sweep_idle(now),
                 lambda: scoring.score_pending(now, clock=clock)):
        try:
            counts.update(step())
        except Exception as exc:
            db.session.rollback()
            current_app.logger.warning(
                'Practice job step failed: %s', type(exc).__name__)
            failure = failure or exc
    if failure is not None:
        raise failure
    return counts
