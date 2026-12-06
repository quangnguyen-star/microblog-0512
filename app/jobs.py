"""The background job registry and its scheduler.

A job is `fn(now=None)` returning a dict of counts or None. It commits itself
and is idempotent through conditional UPDATEs or UNIQUE keys. What the
`job_run` row guarantees is narrower: no two runners run the same job at once
(the lease), and the scheduler of every process together starts a job about
once per interval (the row's last start). It is not what makes a job safe to
repeat. `fn` may be a dotted path (`module:attr`), resolved when the job
runs so that a stub or a broken module cannot stop the app from starting, and
`seconds` may be the name of the config key that holds the interval: the
scheduler reads it again on every poll, and once at start to decide whether
there is anything to run.
"""
from dataclasses import dataclass
from datetime import timedelta
import importlib
import time
from threading import Event, Lock, Thread
from typing import Callable, Union
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import JobRun
from app.moderation import utcnow

NAME_MAX = 32
LEASE_SECONDS = 600
POLL_SECONDS = 5
DUE_SLACK_SECONDS = 1

_scheduler_lock = Lock()
_scheduler_started = False


@dataclass(frozen=True)
class Job:
    name: str
    fn: Union[Callable, str]
    seconds: Union[int, str]


_jobs = {}


def register_job(name, fn, seconds):
    """Register `fn(now=None)` to run every `seconds` under `name`. A second
    registration of a name replaces the first. A value of 0 or less turns the
    job off on its own; `run_job` still runs it."""
    if not name or len(name) > NAME_MAX:
        raise ValueError('a job name is 1 to %d characters' % NAME_MAX)
    _jobs[name] = Job(name, fn, seconds)


def list_jobs():
    """The names of the registered jobs, in the order they were registered."""
    return list(_jobs)


def interval_of(app, job):
    """The seconds between two runs of `job`; 0 when its config key is
    unset."""
    seconds = job.seconds
    if isinstance(seconds, str):
        seconds = app.config.get(seconds)
    return int(seconds or 0)


def resolve(fn):
    """The callable behind a job's `fn`: itself, or the one a `module:attr`
    path names."""
    if not isinstance(fn, str):
        return fn
    module, _, attr = fn.partition(':')
    return getattr(importlib.import_module(module), attr)


def claim_lease(name, interval=None):
    """Take the lease of job `name`. Returns the time it runs out, which is
    also the token `release_lease` matches, or None when another runner holds
    it. A lease whose holder died runs out by itself.

    With an `interval` in seconds the same conditional UPDATE also refuses
    the claim, and gives None, when the job last started less than `interval`
    seconds ago (less DUE_SLACK_SECONDS, so that a clock a hair behind does
    not cost a whole interval). Deciding it in the claim is what lets two
    processes that both think the job is due start it only once."""
    now = utcnow()
    until = (now + timedelta(seconds=LEASE_SECONDS)).replace(microsecond=0)
    if db.session.scalar(
            sa.select(JobRun.name).where(JobRun.name == name)) is None:
        db.session.add(JobRun(name=name))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
    conditions = [JobRun.name == name,
                  sa.or_(JobRun.locked_until.is_(None),
                         JobRun.locked_until <= now)]
    if interval:
        wait = interval - min(DUE_SLACK_SECONDS, interval / 2)
        conditions.append(sa.or_(
            JobRun.last_started_at.is_(None),
            JobRun.last_started_at <= now - timedelta(seconds=wait)))
    result = db.session.execute(
        sa.update(JobRun)
        .where(*conditions)
        .values(locked_until=until, last_started_at=now)
        .execution_options(synchronize_session=False))
    db.session.commit()
    return until if result.rowcount == 1 else None


def release_lease(name, until, error):
    """Free the lease taken until `until` and note how the run ended: `error`
    is the exception class name, or None. A lease that ran out and was taken
    by another runner is left alone. The session is rolled back first, so
    that a job that left it failed (a flush error it swallowed, which on
    Postgres aborts the transaction) cannot keep the lease: a job commits
    what it means to keep."""
    db.session.rollback()
    db.session.execute(
        sa.update(JobRun)
        .where(JobRun.name == name, JobRun.locked_until == until)
        .values(locked_until=None, last_finished_at=utcnow(),
                last_error=error)
        .execution_options(synchronize_session=False))
    db.session.commit()


def attempt_job(name, now=None, interval=None):
    """Run the job once and return (True, what it returned), or (False, None)
    without running it when another runner holds its lease or, with an
    `interval` in seconds, when it started less than that ago (see
    `claim_lease`). The caller checks the name against list_jobs() first; a
    KeyError raised inside a job is the job's own.

    A job that raises, SystemExit and KeyboardInterrupt included, has the
    exception class name noted on its job_run row and raises to the caller;
    the lease is released on every path."""
    job = _jobs[name]
    until = claim_lease(name, interval)
    if until is None:
        return False, None
    error = None
    try:
        return True, resolve(job.fn)(now=now)
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        release_lease(name, until, error)


def run_job(name, now=None):
    """Run the job once, whatever its interval, and return what it returned,
    or None when another runner holds its lease. A job that returned nothing
    gives None too: `attempt_job` tells the two apart. A job that raises
    gives up its lease and the exception reaches the caller."""
    return attempt_job(name, now)[1]


def job_report(app):
    """One dict per registered job, in registration order: its name, its
    interval in seconds (0 when it does not run on its own) and the last
    started and finished times and the last error class from its job_run row
    (None for a job that never ran)."""
    rows = {row.name: row for row in db.session.scalars(sa.select(JobRun))}
    report = []
    for name, job in _jobs.items():
        row = rows.get(name)
        report.append({
            'name': name, 'seconds': interval_of(app, job),
            'last_started_at': row.last_started_at if row else None,
            'last_finished_at': row.last_finished_at if row else None,
            'last_error': row.last_error if row else None})
    return report


def run_due_jobs(app, last_run, clock=time.monotonic):
    """Run every enabled job whose interval has passed since this process
    last tried it, unless another process started it within the interval
    (decided by the claim of the lease, see `claim_lease`). `last_run` maps a
    job name to the clock time of this process's last try and is filled in
    the first time a job is seen, so a job first runs one interval after
    that. A failed job is logged by exception class name only and the others
    still run."""
    for name in list_jobs():
        seconds = interval_of(app, _jobs[name])
        if seconds <= 0:
            continue
        now = clock()
        if now - last_run.setdefault(name, now) < seconds:
            continue
        last_run[name] = now
        try:
            with app.app_context():
                attempt_job(name, interval=seconds)
        except Exception as exc:
            app.logger.error('background job %s failed: %s', name,
                             type(exc).__name__)


def jobs_loop(app, poll, stop):
    """Wake every `poll` seconds and run the jobs that are due, until `stop`
    is set."""
    last_run = {}
    while not stop.wait(poll):
        run_due_jobs(app, last_run)


def start_job_scheduler(app):
    """Start the one scheduler thread of this process. Returns the thread, or
    None when nothing was started: under TESTING, when no registered job has
    an interval above 0, or when a scheduler already runs in this process."""
    global _scheduler_started
    if app.testing:
        return None
    intervals = [interval_of(app, job) for job in list(_jobs.values())]
    enabled = [seconds for seconds in intervals if seconds > 0]
    if not enabled:
        return None
    with _scheduler_lock:
        if _scheduler_started:
            return None
        thread = Thread(
            target=jobs_loop, args=(app, min(POLL_SECONDS, min(enabled)),
                                    Event()),
            daemon=True)
        thread.start()
        _scheduler_started = True
    return thread


register_job('trending', 'app.feed.trending:trending_job',
             'TRENDING_JOB_SECONDS')
register_job('for_you', 'app.feed.for_you:for_you_job',
             'FOR_YOU_JOB_SECONDS')
register_job('digest', 'app.digest.jobs:digest_tick', 'DIGEST_JOB_SECONDS')
register_job('articles', 'app.articles.publish:articles_job',
             'ARTICLES_JOB_SECONDS')
register_job('agents', 'app.agents.drafting:agents_tick',
             'AGENTS_JOB_SECONDS')
register_job('practice', 'app.practice.jobs:practice_job',
             'PRACTICE_JOB_SECONDS')
register_job('rooms_tick', 'app.rooms.jobs:rooms_tick',
             'ROOMS_TICK_JOB_SECONDS')
register_job('room_recaps', 'app.rooms.recap:room_recaps_job',
             'ROOM_RECAPS_JOB_SECONDS')
register_job('chat_purge', 'app.rooms.chat:chat_purge_job',
             'CHAT_PURGE_JOB_SECONDS')
register_job('renewals', 'app.creator.jobs:renewals_job',
             'RENEWALS_JOB_SECONDS')
register_job('payouts', 'app.creator.payouts:payouts_job',
             'PAYOUTS_JOB_SECONDS')
register_job('sponsor_offers', 'app.sponsor.offer_jobs:sponsor_offers_job',
             'SPONSOR_OFFERS_JOB_SECONDS')
register_job('sponsor_pacing', 'app.sponsor.pacing:sponsor_pacing_job',
             'SPONSOR_PACING_JOB_SECONDS')
register_job('analytics_rollup', 'app.analytics.rollup:rollup_job',
             'ANALYTICS_ROLLUP_JOB_SECONDS')
register_job('analytics_purge', 'app.analytics.jobs:purge_job',
             'ANALYTICS_PURGE_JOB_SECONDS')
register_job('analytics_exports', 'app.analytics.exports:exports_job',
             'ANALYTICS_EXPORTS_JOB_SECONDS')
register_job('analytics_insights', 'app.analytics.insights:insights_job',
             'ANALYTICS_INSIGHTS_JOB_SECONDS')
