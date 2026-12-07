"""Weekly payouts.

The `payouts` job runs every few minutes but is due once per ISO week: from
Monday 06:00 UTC on, the runs that find the week not done pay every creator
whose available balance (see app/creator/earnings.py) is at least 20 USD, and
a creator under that is skipped until a later week. Only users with `earning`
rows are candidates, so a brand that only topped up is never looked at.

A run is bounded: it handles at most RUN_LIMIT creators and stops, cleanly,
once RUN_SECONDS of the injected monotonic clock have passed. A creator who
was handled (paid, or found with nothing to pay) is marked for the week in a
usage counter of their own, in the same commit as their payout, and the week
itself is marked done only when no candidate is left unmarked, so the next
tick continues with the creators not reached, lowest id (oldest account)
first, and nobody is paid twice. A creator who failed is not marked: the
failure is counted, the rest of the run goes on, and the next tick tries them
again. The payout key `payout:<creator id>:<ISO week>` is what keeps a creator
from being paid twice in a week by a repeat or by two runners at once.

A payout follows docs/payments.md: `ledger.lock_for_payout` first (it locks
`external` and the creator's account in sorted order), then the availability
check, then `provider.payout` and `ledger.post_payout`, then one commit per
creator, so one creator's failure never holds back or rolls back another's. A
negative balance is netted by construction: the creator's balance is what is
paid out of, so earnings that mature first cover what a refund took back.

Every figure comes from the ledger. The job returns a dict of counts.
"""
import time
from flask import current_app
import sqlalchemy as sa
from app import db, usage
from app.creator import earnings
from app.models import (
    AuditLog, LedgerAccount, LedgerEntry, Notice, UsageCounter, User)
from app.moderation import utcnow
from app.payments import ledger, provider

WEEK_SCOPE = 'payouts_week'
CREATOR_SCOPE = 'payout_done'
USER_ACCOUNTS = 'user:%'
RUN_LIMIT = 200
RUN_SECONDS = 300


def week_done(bucket):
    """Whether a run already handled every creator of the week `bucket`."""
    return bool(db.session.scalar(sa.select(UsageCounter.count).where(
        *usage.counter_key(WEEK_SCOPE, 0, bucket))))


def set_marker(scope, subject_id, bucket):
    """Set the counter of (`scope`, `subject_id`, `bucket`) to 1 in the
    caller's transaction. Nothing is committed here."""
    usage.ensure_counter(scope, subject_id, bucket)
    db.session.execute(
        sa.update(UsageCounter)
        .where(*usage.counter_key(scope, subject_id, bucket))
        .values(count=1).execution_options(synchronize_session=False))


def mark_week_done(bucket):
    set_marker(WEEK_SCOPE, 0, bucket)
    db.session.commit()


def has_earnings():
    """A condition on `ledger_account`: the account has an `earning` row, so
    its owner is somebody who earned money and not only a brand with a
    balance."""
    return sa.exists().where(LedgerEntry.account == LedgerAccount.account,
                             LedgerEntry.type == ledger.EARNING)


def candidates(bucket):
    """The conditions on `ledger_account` of a creator this week's payout
    still has to look at: an earner whose ledger balance is at least the
    minimum payout (nobody with less can have that much available) and who
    was not handled yet in the week `bucket`."""
    handled = sa.select(sa.literal_column("'user:'", sa.String) + sa.cast(
        UsageCounter.subject_id, sa.String)).where(
        UsageCounter.scope == CREATOR_SCOPE, UsageCounter.bucket == bucket,
        UsageCounter.count > 0)
    return (LedgerAccount.account.like(USER_ACCOUNTS),
            LedgerAccount.balance_cents >= earnings.MIN_PAYOUT_CENTS,
            has_earnings(), LedgerAccount.account.not_in(handled))


def candidate_ids(bucket, limit):
    """At most `limit` ids of the creators still to handle in the week
    `bucket`, the lowest ids (the oldest accounts) first."""
    accounts = db.session.scalars(
        sa.select(LedgerAccount.account).where(*candidates(bucket))
        .order_by(sa.func.length(LedgerAccount.account),
                  LedgerAccount.account).limit(limit)).all()
    return [int(account[len('user:'):]) for account in accounts]


def remaining(bucket):
    """How many creators the week `bucket` still has to handle."""
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(LedgerAccount)
        .where(*candidates(bucket)))


def small_balances():
    """How many earners hold something, but less than the minimum payout."""
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(LedgerAccount)
        .where(LedgerAccount.account.like(USER_ACCOUNTS),
               LedgerAccount.balance_cents > 0,
               LedgerAccount.balance_cents < earnings.MIN_PAYOUT_CENTS,
               has_earnings()))


def pay_creator(creator_id, week, now):
    """Pay the creator `creator_id` what is available to them, once for the
    ISO week label `week`, mark them handled for that week and commit, all in
    one transaction. Returns the cents paid, 0 when nothing was due (the
    week's payout was made already, they are under the minimum, or the user
    is gone): only the mark is written then."""
    key = 'payout:%d:%s' % (creator_id, week)
    ledger.lock_for_payout(creator_id)
    available = earnings.summary(creator_id, now, weeks=0)['available_cents']
    user = db.session.get(User, creator_id)
    paid = 0
    if (user is not None and available >= earnings.MIN_PAYOUT_CENTS
            and provider.payment_for(key) is None):
        provider.payout(user, available, key)
        payment = provider.payment_for(key)
        ledger.post_payout(key, creator_id, available,
                           provider_ref=payment.provider_ref,
                           related_id=payment.id)
        AuditLog.record(None, 'payment_payout_paid', target=payment,
                        amount_cents=available, week=week)
        Notice.send(user, 'payment_payout_paid',
                    text='Your weekly payout was sent.',
                    payment_id=payment.id)
        paid = available
    set_marker(CREATOR_SCOPE, creator_id, 'week:' + week)
    db.session.commit()
    return paid


def payouts_job(now=None, clock=time.monotonic, limit=RUN_LIMIT,
                seconds=RUN_SECONDS):
    """Pay each creator's available balance once per ISO week and return
    counts: `due` (1 when this run was in the week's payout window), `paid`
    creators, `paid_cents`, `skipped` (balances under the minimum, or with
    nothing available), `failed` and `deferred` (creators left for the next
    tick because this run reached `limit` creators or `seconds` on `clock`, a
    monotonic clock). Nothing is due before Monday 06:00 UTC, and a week that
    was handled is not run again.

    The week is marked done only when no creator is left unhandled; a creator
    who failed stays unhandled, so the next tick retries them along with the
    ones this run did not reach."""
    now = now or utcnow()
    counts = {'due': 0, 'paid': 0, 'paid_cents': 0, 'skipped': 0,
              'failed': 0, 'deferred': 0}
    week = earnings.week_label(now)
    bucket = 'week:' + week
    if now < earnings.payout_due_at(now) or week_done(bucket):
        return counts
    counts['due'] = 1
    counts['skipped'] = small_balances()
    started = clock()
    for creator_id in candidate_ids(bucket, limit):
        if clock() - started >= seconds:
            break
        try:
            cents = pay_creator(creator_id, week, now)
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error('payout of user %d failed: %s',
                                     creator_id, type(exc).__name__)
            counts['failed'] += 1
            continue
        if cents:
            counts['paid'] += 1
            counts['paid_cents'] += cents
        else:
            counts['skipped'] += 1
    left = remaining(bucket)
    counts['deferred'] = max(0, left - counts['failed'])
    if not left:
        mark_week_done(bucket)
    return counts
