"""Weekly payouts.

The `payouts` job runs every few minutes but is due once per ISO week: from
Monday 06:00 UTC on, the first run that finds the week not done pays every
creator whose available balance (see app/creator/earnings.py) is at least 20
USD, and a creator under that is skipped until a later week. A week is marked
done in a usage counter only when every creator was handled, so a run that
failed part-way is repeated on the next tick; the payout key
`payout:<creator id>:<ISO week>` is what keeps a creator from being paid twice
in a week by that repeat or by two runners at once.

A payout follows docs/payments.md: `ledger.lock_for_payout` first (it locks
`external` and the creator's account in sorted order), then the availability
check, then `provider.payout` and `ledger.post_payout`, then one commit per
creator, so one creator's failure never holds back or rolls back another's. A
negative balance is netted by construction: the creator's balance is what is
paid out of, so earnings that mature first cover what a refund took back.

Every figure comes from the ledger. The job returns a dict of counts.
"""
from flask import current_app
import sqlalchemy as sa
from app import db, usage
from app.creator import earnings
from app.models import AuditLog, LedgerAccount, Notice, UsageCounter, User
from app.moderation import utcnow
from app.payments import ledger, provider

WEEK_SCOPE = 'payouts_week'
USER_ACCOUNTS = 'user:%'


def week_done(bucket):
    """Whether a run already handled every creator of the week `bucket`."""
    return bool(db.session.scalar(sa.select(UsageCounter.count).where(
        *usage.counter_key(WEEK_SCOPE, 0, bucket))))


def mark_week_done(bucket):
    usage.ensure_counter(WEEK_SCOPE, 0, bucket)
    db.session.execute(
        sa.update(UsageCounter)
        .where(*usage.counter_key(WEEK_SCOPE, 0, bucket))
        .values(count=1).execution_options(synchronize_session=False))
    db.session.commit()


def candidate_ids():
    """The users whose ledger balance is at least the minimum payout: nobody
    with less can have that much available."""
    accounts = db.session.scalars(
        sa.select(LedgerAccount.account)
        .where(LedgerAccount.account.like(USER_ACCOUNTS),
               LedgerAccount.balance_cents >= earnings.MIN_PAYOUT_CENTS)
        .order_by(LedgerAccount.account)).all()
    return [int(account[len('user:'):]) for account in accounts]


def small_balances():
    """How many accounts hold something, but less than the minimum payout."""
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(LedgerAccount)
        .where(LedgerAccount.account.like(USER_ACCOUNTS),
               LedgerAccount.balance_cents > 0,
               LedgerAccount.balance_cents < earnings.MIN_PAYOUT_CENTS))


def pay_creator(creator_id, week, now):
    """Pay the creator `creator_id` what is available to them, once for the
    ISO week label `week`, and commit. Returns the cents paid, 0 when
    nothing was due (the week's payout was made already, they are under the
    minimum, or the user is gone); nothing is written then."""
    key = 'payout:%d:%s' % (creator_id, week)
    ledger.lock_for_payout(creator_id)
    available = earnings.summary(creator_id, now)['available_cents']
    user = db.session.get(User, creator_id)
    if (user is None or available < earnings.MIN_PAYOUT_CENTS
            or provider.payment_for(key) is not None):
        db.session.rollback()
        return 0
    provider.payout(user, available, key)
    payment = provider.payment_for(key)
    ledger.post_payout(key, creator_id, available,
                       provider_ref=payment.provider_ref,
                       related_id=payment.id)
    AuditLog.record(None, 'payment_payout_paid', target=payment,
                    amount_cents=available, week=week)
    Notice.send(user, 'payment_payout_paid',
                text='Your weekly payout was sent.', payment_id=payment.id)
    db.session.commit()
    return available


def payouts_job(now=None):
    """Pay each creator's available balance once per ISO week and return
    counts: `due` (1 when this run handled the week), `paid` creators,
    `paid_cents`, `skipped` (balances under the minimum, or with nothing
    available) and `failed`. Nothing is due before Monday 06:00 UTC, and a
    week that was handled is not run again."""
    now = now or utcnow()
    counts = {'due': 0, 'paid': 0, 'paid_cents': 0, 'skipped': 0,
              'failed': 0}
    week = earnings.week_label(now)
    bucket = 'week:' + week
    if now < earnings.payout_due_at(now) or week_done(bucket):
        return counts
    counts['due'] = 1
    counts['skipped'] = small_balances()
    for creator_id in candidate_ids():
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
    if not counts['failed']:
        mark_week_done(bucket)
    return counts
