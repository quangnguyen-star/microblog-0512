"""The subscription renewal job: charge each due period once and move failed
ones to past_due or cancelled."""
import time
from flask import current_app
from app import db
from app.creator import subscriptions
from app.moderation import utcnow

BATCH = 100
# One run stops starting subscriptions once it is this old, well under the job
# lease; what is left waits for the next run.
BUDGET_SECONDS = 240


def renewals_job(now=None, clock=time.monotonic):
    """Move every subscription the clock `now` makes due, the one that has
    waited longest first, and return a dict of counts: `renewed` (an active
    period charged and the next one begun), `past_due` (a renewal declined for
    the first time), `retried` (an overdue period tried again and declined),
    `recovered` (an overdue period paid), `ended` (cancelled at the end of its
    period or because it was not paid in time, which includes a renewal
    declined when the grace period was already over) and `failed` (an error,
    logged by class name; the subscription is left for the next run).

    A run looks at each subscription once: processing moves a subscription's
    due time, so one that is still due afterwards (an active one more than a
    period late, once renewed) would otherwise be picked up again by a later
    page of the same run. The ids handled are kept and a repeat is skipped;
    the next run takes them.

    Safe to run again at any moment, and from two runners at once: each
    subscription is locked, looked at again and committed on its own, and a
    period is charged only while it is unpaid (UNIQUE (subscription,
    period_start) is the guard, and every attempt has its own idempotency key).
    An overdue period is tried about once an hour, and one tried more recently
    is not looked at at all. One run is bounded by BUDGET_SECONDS on `clock`
    (a function that returns seconds); the subscriptions it did not reach are
    the first of the next run.

    A subscription that raises on every run stays as it is and is logged each
    time: there is no column to count the failures in, so it is not moved to
    past_due (see docs/subscriptions.md, Known limits)."""
    now = now or utcnow()
    started = clock()
    counts = {'renewed': 0, 'past_due': 0, 'retried': 0, 'recovered': 0,
              'ended': 0, 'failed': 0}
    after = None
    handled = set()
    while True:
        page = subscriptions.due_page(now, after, BATCH)
        if not page:
            return counts
        for due_at, sub_id in page:
            after = (due_at, sub_id)
            if sub_id in handled:
                continue
            if clock() - started >= BUDGET_SECONDS:
                current_app.logger.info(
                    'renewals stopped at its limit, the rest wait for the '
                    'next run')
                return counts
            handled.add(sub_id)
            try:
                outcome = subscriptions.process_due(sub_id, now)
            except Exception as exc:
                db.session.rollback()
                current_app.logger.error(
                    'renewal of subscription %d failed: %s', sub_id,
                    type(exc).__name__)
                counts['failed'] += 1
                continue
            if outcome:
                counts[outcome] += 1
