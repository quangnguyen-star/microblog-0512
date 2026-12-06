"""A creator's earnings: pending, available and paid out, read from the ledger
and nowhere else.

Every figure is a sum over the rows of the creator's `user:<id>` ledger
account, in integer cents. The rows that make up earnings are `earning` and
`fee` (the creator's share of a charge or a settlement, net of the platform's
10%), `refund` (a refund takes that share back) and `payout`. A brand top-up
credits the same account, so it is not earnings: nothing here counts a
`topup`, `campaign_launch` or `unspent_return` row as money that can be paid
out.

    earned     = sum of earning, fee and refund rows
    paid out   = minus the sum of payout rows
    pending    = what the charges credited in the last 7 days still hold
    available  = max(0, min(balance, earned - paid out) - pending)

Pending is the net earnings credited in the last 7 days: the earning and fee
rows of the groups whose earning row is newer than that, plus the refund rows
of those same charges (they share the charge's provider_ref), so refunding a
tip that was still pending takes it out of pending and does not also eat into
the older money that is available. A refund of an older charge is not in
pending: it lowers the balance and so lowers what is available.

The weeks are ISO weeks in UTC, Monday to Sunday.
"""
import csv
from datetime import timedelta
import io
import sqlalchemy as sa
from app import db
from app.models import LedgerEntry, Payment
from app.moderation import utcnow
from app.payments import ledger

MIN_PAYOUT_CENTS = 2000
PENDING_DAYS = 7
PAYOUT_HOUR = 6
RECENT_PAYMENTS = 20
WEEKS_SHOWN = 52
EARNED_TYPES = (ledger.EARNING, ledger.FEE)
CSV_COLUMNS = ('week', 'week_start', 'earned_cents', 'refunded_cents',
               'paid_out_cents')


def week_start(moment):
    """Monday 00:00 UTC of the ISO week `moment` (a naive UTC datetime) falls
    in."""
    return (moment - timedelta(days=moment.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)


def week_label(moment):
    """The ISO week of `moment` as '2026-W49'."""
    year, week, _ = moment.isocalendar()
    return '%d-W%02d' % (year, week)


def payout_due_at(moment):
    """Monday 06:00 UTC of the ISO week `moment` falls in: from then on the
    week's payouts are due."""
    return week_start(moment) + timedelta(hours=PAYOUT_HOUR)


def next_payout_at(now):
    """The next Monday 06:00 UTC after `now`, this week's if it is still
    ahead."""
    due = payout_due_at(now)
    return due if now < due else due + timedelta(days=7)


def account_rows(account):
    """(created_at, type, amount_cents, provider_ref, group_key) of every
    row of `account` that counts toward earnings or payouts, oldest first."""
    return db.session.execute(
        sa.select(LedgerEntry.created_at, LedgerEntry.type,
                  LedgerEntry.amount_cents, LedgerEntry.provider_ref,
                  LedgerEntry.group_key)
        .where(LedgerEntry.account == account,
               LedgerEntry.type.in_(
                   EARNED_TYPES + (ledger.REFUND, ledger.PAYOUT)))
        .order_by(LedgerEntry.id)).all()


def empty_week():
    return {'earned_cents': 0, 'refunded_cents': 0, 'paid_out_cents': 0}


def summary(creator_id, now=None):
    """The earnings of the creator `creator_id` at `now` (now when None):
    balance, earned, pending, available and paid out in cents, and `weeks`,
    one dict per ISO week that had a row, newest first, with the week's
    label, its Monday, what was earned (net of the fee, before refunds), what
    was refunded and what was paid out.

    `balance_cents` is the ledger account's own balance; it equals the sum of
    all its rows, which also holds the top-ups and campaign money that are
    not earnings."""
    now = now or utcnow()
    account = ledger.user_account(creator_id)
    cutoff = now - timedelta(days=PENDING_DAYS)
    rows = account_rows(account)
    recent = [(ref, group) for created_at, kind, _, ref, group in rows
              if kind == ledger.EARNING and created_at > cutoff]
    recent_refs = {ref for ref, _ in recent if ref is not None}
    recent_groups = {group for _, group in recent}
    earned = paid_out = pending = 0
    weeks = {}
    for created_at, kind, amount, ref, group in rows:
        week = weeks.setdefault(week_start(created_at), empty_week())
        if kind == ledger.PAYOUT:
            paid_out -= amount
            week['paid_out_cents'] -= amount
            continue
        earned += amount
        if kind == ledger.REFUND:
            week['refunded_cents'] -= amount
            if ref in recent_refs:
                pending += amount
        else:
            week['earned_cents'] += amount
            if group in recent_groups:
                pending += amount
    balance = ledger.balance(account)
    pending = max(0, pending)
    available = max(0, min(balance, earned - paid_out) - pending)
    return {
        'balance_cents': balance,
        'earned_cents': earned,
        'pending_cents': pending,
        'available_cents': available,
        'paid_out_cents': paid_out,
        'weeks': [
            {'week': week_label(start), 'week_start': start.date(),
             **week, 'net_cents': week['earned_cents']
             - week['refunded_cents']}
            for start, week in sorted(weeks.items(), reverse=True)]}


def recent_payments(creator_id, limit=RECENT_PAYMENTS):
    """The newest charges that credited the creator, as dicts with the
    payment id the refund endpoint takes: tips and subscription charges, with
    the gross amount and whether the charge was refunded. A settlement has no
    payment and is left out."""
    refs = db.session.scalars(
        sa.select(LedgerEntry.provider_ref)
        .where(LedgerEntry.account == ledger.user_account(creator_id),
               LedgerEntry.type == ledger.EARNING,
               LedgerEntry.provider_ref.is_not(None))
        .order_by(LedgerEntry.id.desc()).limit(limit)).all()
    payments = db.session.scalars(
        sa.select(Payment).where(Payment.provider_ref.in_(refs))
        .order_by(Payment.id.desc())).all()
    return [{'payment_id': payment.id,
             'kind': 'tip' if payment.kind == 'tip' else 'subscription',
             'amount_cents': payment.amount_cents,
             'refunded': payment.refunded_cents > 0,
             'created_at': payment.created_at} for payment in payments]


def overview(creator_id, now=None):
    """What the Earnings page and GET /api/me/earnings show: the summary with
    the newest WEEKS_SHOWN weeks, when the next payout is due, the minimum
    payout and the recent charges."""
    now = now or utcnow()
    figures = summary(creator_id, now)
    figures['weeks'] = figures['weeks'][:WEEKS_SHOWN]
    figures['min_payout_cents'] = MIN_PAYOUT_CENTS
    figures['next_payout_at'] = next_payout_at(now)
    figures['payments'] = recent_payments(creator_id)
    return figures


def weeks_csv(creator_id, now=None):
    """The weekly figures of the creator, every week there is a row for, as
    CSV text with a header: the same numbers as `summary`. The cells are
    numbers and week labels only, never text a person typed."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator='\n')
    writer.writerow(CSV_COLUMNS)
    for week in summary(creator_id, now)['weeks']:
        writer.writerow([week['week'], week['week_start'].isoformat(),
                         week['earned_cents'], week['refunded_cents'],
                         week['paid_out_cents']])
    return out.getvalue()
