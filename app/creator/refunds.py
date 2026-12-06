"""Refunds of tips and subscription charges.

A refund is always the whole charge. The creator who earned it may refund a
tip, or the last subscription charge of that subscriber, within 14 days of the
charge; after that it is a 409. An admin may refund any tip or subscription
charge at any time. A second refund of one payment is a 409.

The refund reverses the charge as new ledger rows (external +A, creator
-(A - fee), platform -fee) and never edits one, so a creator who was already
paid out is left with a negative balance, which the next payout nets. Anyone
who is neither the creator nor an admin gets a 404, the same as for a payment
that does not exist, so the answer does not say whose payment it is.

The refund key is `refund:<payment id>`: a payment is refunded once, so its
key is fixed, and the provider and the ledger group both use it. The call
order is the one docs/payments.md gives: the charge's `payment` row is locked
first, then the provider refund, then the ledger group, then one commit.

Messages use lazy_gettext, because service code runs without a request, so
str() them only inside one. The text of a notice is plain, because it is
stored.
"""
from datetime import timedelta
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.creator import CreatorError
from app.models import AuditLog, LedgerEntry, Notice, Payment, Tip, User
from app.moderation import utcnow
from app.payments import errors, ledger, provider

REFUND_DAYS = 14
SUBSCRIPTION_KINDS = ('initial', 'renewal', 'change')
REFUNDABLE_KINDS = ('tip',) + SUBSCRIPTION_KINDS
CHARGED = ('succeeded', 'refunded')


def creator_of(payment):
    """The id of the creator the charge `payment` credited: the owner of the
    `earning` row that carries its provider_ref, None for a payment that
    credited nobody (a top-up, a payout, a refund, a declined charge). The
    ledger does not index provider_ref, so this scans the earning rows; a
    refund is rare."""
    if payment.provider_ref is None:
        return None
    account = db.session.scalar(
        sa.select(LedgerEntry.account)
        .where(LedgerEntry.type == ledger.EARNING,
               LedgerEntry.provider_ref == payment.provider_ref,
               LedgerEntry.account.like('user:%')).limit(1))
    return None if account is None else int(account[len('user:'):])


def is_last_subscription_charge(payment, creator_id):
    """Whether `payment` is the newest subscription charge its payer made to
    the creator, refunded ones included: once a later charge exists, an
    earlier one is no longer the last."""
    if payment.user_id is None:
        return True
    refs = (sa.select(LedgerEntry.provider_ref)
            .where(LedgerEntry.account == ledger.user_account(creator_id),
                   LedgerEntry.type == ledger.EARNING,
                   LedgerEntry.provider_ref.is_not(None)))
    last_id = db.session.scalar(
        sa.select(sa.func.max(Payment.id))
        .where(Payment.user_id == payment.user_id,
               Payment.kind.in_(SUBSCRIPTION_KINDS),
               Payment.status.in_(CHARGED),
               Payment.provider_ref.in_(refs)))
    return last_id == payment.id


def refund_payment(actor, payment_id):
    """Refund the whole of the payment `payment_id` for `actor` and return the
    refund's Payment row.

    A payment that is not found, or that `actor` neither earned nor may
    refund as an admin, is a 404. A payment that is not a tip or a
    subscription charge, or was refunded already, is a 409, and so is one the
    creator may no longer refund: older than 14 days, or not the last
    subscription charge. The refund, its ledger rows, the tip's status, the
    audit row and the notice to the payer stand or fall in one commit."""
    now = utcnow()
    is_admin = bool(actor.is_admin)
    payment = (db.session.get(Payment, payment_id)
               if 0 < payment_id <= ledger.MAX_ROW_ID else None)
    creator_id = None if payment is None else creator_of(payment)
    if payment is None or not (is_admin or actor.id == creator_id):
        raise errors.payment_not_found()
    if (creator_id is None or payment.kind not in REFUNDABLE_KINDS
            or payment.status not in CHARGED):
        raise CreatorError(409, _l('That payment cannot be refunded.'))
    charged = db.session.scalar(provider.locked_charge_query(
        payment.provider_ref))
    if charged.refunded_cents or charged.status == 'refunded':
        raise CreatorError(409, _l('That payment was already refunded.'))
    if not is_admin:
        if now - charged.created_at > timedelta(days=REFUND_DAYS):
            raise CreatorError(409, _l(
                'A payment can be refunded within %(days)d days.',
                days=REFUND_DAYS))
        if (charged.kind != 'tip'
                and not is_last_subscription_charge(charged, creator_id)):
            raise CreatorError(409, _l(
                'Only the last subscription charge can be refunded.'))
    key = 'refund:%d' % charged.id
    cents = charged.amount_cents
    provider.refund(charged.provider_ref, cents, key)
    refund = provider.payment_for(key)
    ledger.post_refund(key, creator_id, cents, payer_id=charged.user_id,
                       provider_ref=charged.provider_ref,
                       related_id=refund.id)
    tip = db.session.scalar(sa.select(Tip).where(Tip.payment_id == charged.id))
    if tip is not None:
        tip.status = 'refunded'
        tip.refunded_at = now
    AuditLog.record(actor, 'payment_refunded', target=charged,
                    amount_cents=cents, by='admin' if is_admin else 'creator')
    payer = (None if charged.user_id is None
             else db.session.get(User, charged.user_id))
    if payer is not None:
        Notice.send(payer, 'payment_refunded',
                    text='A payment you made was refunded.',
                    payment_id=charged.id)
    db.session.commit()
    return refund
