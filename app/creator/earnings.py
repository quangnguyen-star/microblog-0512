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

The weeks are ISO weeks in UTC, Monday to Sunday. Nothing here reads an
account's rows into Python: the totals, the pending sum and the weekly figures
are grouped sums in the database, the weekly list is cut to the last 52 weeks
(104 for the CSV) in SQL, and the totals that available is made of always
cover the whole history.
"""
import csv
from datetime import timedelta
import io
import sqlalchemy as sa
import sqlalchemy.orm as so
from app import db
from app.models import LedgerEntry, Payment
from app.moderation import utcnow
from app.payments import ledger

MIN_PAYOUT_CENTS = 2000
PENDING_DAYS = 7
PAYOUT_HOUR = 6
RECENT_PAYMENTS = 20
WEEKS_SHOWN = 52
CSV_WEEKS = 104
EARNED_TYPES = (ledger.EARNING, ledger.FEE)
ROW_TYPES = EARNED_TYPES + (ledger.REFUND, ledger.PAYOUT)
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


def empty_week():
    return {'earned_cents': 0, 'refunded_cents': 0, 'paid_out_cents': 0}


def week_column():
    """SQL for the Monday (a date) of the ISO week a ledger row was written
    in, so the database groups by week. The constants are literal columns, not
    bound values, so the select list and the GROUP BY are the same text for a
    driver that binds on the server."""
    created = LedgerEntry.created_at
    if db.session.get_bind().dialect.name == 'postgresql':
        return sa.cast(
            sa.func.date_trunc(sa.literal_column("'week'"), created), sa.Date)
    return sa.func.date(created, sa.literal_column("'-6 days'"),
                        sa.literal_column("'weekday 1'"), type_=sa.Date)


def type_totals(account):
    """The sum of every earnings-related row of `account` for all time, by row
    type: one grouped query, never the rows."""
    return {kind: int(total) for kind, total in db.session.execute(
        sa.select(LedgerEntry.type, sa.func.sum(LedgerEntry.amount_cents))
        .where(LedgerEntry.account == account,
               LedgerEntry.type.in_(ROW_TYPES))
        .group_by(LedgerEntry.type)).all()}


def pending_cents(account, cutoff):
    """The net earnings credited after `cutoff` and still held: the `earning`
    and `fee` rows of the groups whose `earning` row is newer than that, and
    the `refund` rows of those same charges (they share the charge's
    provider_ref). One aggregate over the account's rows, in the database."""
    recent = so.aliased(LedgerEntry)
    fresh = (recent.account == account, recent.type == ledger.EARNING,
             recent.created_at > cutoff)
    groups = sa.select(recent.group_key).where(*fresh)
    refs = sa.select(recent.provider_ref).where(
        *fresh, recent.provider_ref.is_not(None))
    total = db.session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(LedgerEntry.amount_cents), 0))
        .where(LedgerEntry.account == account,
               sa.or_(sa.and_(LedgerEntry.type.in_(EARNED_TYPES),
                              LedgerEntry.group_key.in_(groups)),
                      sa.and_(LedgerEntry.type == ledger.REFUND,
                              LedgerEntry.provider_ref.in_(refs)))))
    return max(0, int(total))


def weekly_figures(account, now, weeks):
    """One dict per ISO week of the last `weeks` weeks (this one included) that
    has a row, newest first: the week's label and Monday, what was earned
    (net of the fee, before refunds), what was refunded and what was paid out.
    The rows are summed by week and type in the database and the older weeks
    are cut off in SQL, so the work does not grow with the account's
    history."""
    if weeks <= 0:
        return []
    since = week_start(now) - timedelta(weeks=weeks - 1)
    week = week_column()
    found = {}
    for start, kind, total in db.session.execute(
            sa.select(week, LedgerEntry.type,
                      sa.func.sum(LedgerEntry.amount_cents))
            .where(LedgerEntry.account == account,
                   LedgerEntry.type.in_(ROW_TYPES),
                   LedgerEntry.created_at >= since)
            .group_by(week, LedgerEntry.type)).all():
        figures = found.setdefault(start, empty_week())
        if kind == ledger.PAYOUT:
            figures['paid_out_cents'] -= int(total)
        elif kind == ledger.REFUND:
            figures['refunded_cents'] -= int(total)
        else:
            figures['earned_cents'] += int(total)
    return [{'week': week_label(start), 'week_start': start, **figures,
             'net_cents': figures['earned_cents'] - figures['refunded_cents']}
            for start, figures in sorted(found.items(), reverse=True)]


def summary(creator_id, now=None, weeks=WEEKS_SHOWN):
    """The earnings of the creator `creator_id` at `now` (now when None):
    balance, earned, pending, available and paid out in cents, and `weeks`,
    the weekly figures of the last `weeks` ISO weeks (none for 0, which is
    all a payout needs). The totals cover the whole history whatever `weeks`
    is: only the weekly list is cut.

    `balance_cents` is the ledger account's own balance; it equals the sum of
    all its rows, which also holds the top-ups and campaign money that are
    not earnings."""
    now = now or utcnow()
    account = ledger.user_account(creator_id)
    totals = type_totals(account)
    earned = sum(totals.get(kind, 0)
                 for kind in EARNED_TYPES + (ledger.REFUND,))
    paid_out = -totals.get(ledger.PAYOUT, 0)
    pending = pending_cents(account, now - timedelta(days=PENDING_DAYS))
    balance = ledger.balance(account)
    available = max(0, min(balance, earned - paid_out) - pending)
    return {
        'balance_cents': balance,
        'earned_cents': earned,
        'pending_cents': pending,
        'available_cents': available,
        'paid_out_cents': paid_out,
        'weeks': weekly_figures(account, now, weeks)}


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
    the last WEEKS_SHOWN weeks, when the next payout is due, the minimum
    payout and the recent charges."""
    now = now or utcnow()
    figures = summary(creator_id, now, WEEKS_SHOWN)
    figures['min_payout_cents'] = MIN_PAYOUT_CENTS
    figures['next_payout_at'] = next_payout_at(now)
    figures['payments'] = recent_payments(creator_id)
    return figures


def weeks_csv(creator_id, now=None):
    """The weekly figures of the creator for the last CSV_WEEKS weeks that
    have a row, as CSV text with a header: the same numbers as `summary`. The
    cells are numbers and week labels only, never text a person typed."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator='\n')
    writer.writerow(CSV_COLUMNS)
    for week in summary(creator_id, now, CSV_WEEKS)['weeks']:
        writer.writerow([week['week'], week['week_start'].isoformat(),
                         week['earned_cents'], week['refunded_cents'],
                         week['paid_out_cents']])
    return out.getvalue()
