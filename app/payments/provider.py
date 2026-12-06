"""The test-mode payment provider.

It stands in for a card processor and talks to nobody. A card number is
checked and turned into a token in `tokenize` and is never kept: the token
and the last four digits are all that reach a table, and nothing here logs or
puts a number in an error. Three numbers are known:

    4242 4242 4242 4242   works
    4000 0000 0000 0002   is declined when the card is added (402)
    4000 0000 0000 0341   works for initial and change charges and is
                          declined for a renewal

Any other number is a 400. The token says how its card behaves (`tok_ok_...`
or `tok_norenew_...`), so no number or card table is needed to decide a charge.

Every charge, refund and payout is a `Payment` row with a UNIQUE idem_key. A
key repeated for the same request (same amount, kind, card or charge, user)
returns the first result without doing anything again; a key repeated for a
different request is a 409 `key_in_use` and writes nothing. A refund also adds
to `refunded_cents` of the charge it refunds. Payment.kind is the charge kind,
`refund` or `payout`. Like the rest of the package this writes in the caller's
transaction and never commits; the Payment row is flushed before the function
returns.

`charge` takes any card by its token and does not ask whose card it is: the
caller must resolve the token with `cards.card_for(user, token)` first, which
is what keeps one user from charging another's card. A refund locks the
charge's `payment` row (FOR UPDATE) before anything else; that is the first
lock of a refund, ahead of the ledger accounts (see `app/payments/ledger.py`).

A ChargeResult status is `succeeded` or `declined`; a declined result has no
provider_ref and its reason is the Payment row's `error` code.
"""
from dataclasses import dataclass
import hashlib
import re
import secrets
from typing import Optional
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import Payment, PaymentMethod
from app.moderation import utcnow
from app.payments import errors
from app.payments.ledger import check_cents

CARDS = {
    '4242424242424242': 'ok',
    '4000000000000002': 'declined',
    '4000000000000341': 'norenew',
}
CHARGE_KINDS = ('initial', 'renewal', 'change', 'tip', 'topup')
REFUND_KIND = 'refund'
PAYOUT_KIND = 'payout'
TOKEN_PATTERN = re.compile(r'tok_(ok|norenew)_[0-9a-f]{24}')
NUMBER_PATTERN = re.compile(r'[0-9]{12,19}')
CVC_PATTERN = re.compile(r'[0-9]{3,4}')
KEY_MAX = 96
REF_MAX = 64
# What a stored Payment.status means to the caller of the operation: a fully
# refunded charge still succeeded when it was made.
RESULT_STATUS = {'succeeded': 'succeeded', 'refunded': 'succeeded',
                 'declined': 'declined'}


@dataclass
class CardToken:
    token: str
    last4: str


@dataclass
class ChargeResult:
    status: str
    provider_ref: Optional[str]


def whole_number(value):
    """`value` as an int when it is a JSON integer or a string of digits."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,4}', value):
        return int(value)
    return None


def check_number(number):
    """The digits of a card number written with spaces or dashes."""
    if not isinstance(number, str):
        raise errors.bad_card_number()
    digits = re.sub(r'[ -]', '', number)
    if not NUMBER_PATTERN.fullmatch(digits):
        raise errors.bad_card_number()
    return digits


def check_expiry(exp_month, exp_year):
    month = whole_number(exp_month)
    year = whole_number(exp_year)
    if month is None or year is None or not 1 <= month <= 12:
        raise errors.bad_expiry()
    if year < 100:
        year += 2000
    if not 2000 <= year <= 2999:
        raise errors.bad_expiry()
    now = utcnow()
    if (year, month) < (now.year, now.month):
        raise errors.expired_card()


def check_cvc(cvc):
    if isinstance(cvc, int) and not isinstance(cvc, bool) and cvc >= 0:
        cvc = str(cvc).zfill(3)
    if not isinstance(cvc, str) or not CVC_PATTERN.fullmatch(cvc):
        raise errors.bad_cvc()


def tokenize(number, exp_month, exp_year, cvc, user):
    """Exchange a card for a CardToken. The number is checked and dropped:
    nothing is written, so a declined or unknown card creates nothing. A
    malformed number, expiry or CVC and an unknown number are a 400, and the
    declined test card is a 402. The test provider keeps no customer, so
    `user` is not used."""
    digits = check_number(number)
    check_expiry(exp_month, exp_year)
    check_cvc(cvc)
    behaviour = CARDS.get(digits)
    if behaviour is None:
        raise errors.unknown_card_number()
    if behaviour == 'declined':
        raise errors.declined()
    issued = 'tok_%s_%s' % (behaviour, secrets.token_hex(12))
    return CardToken(issued, digits[-4:])


def new_ref(prefix):
    return '%s_%s' % (prefix, secrets.token_hex(10))


def ref_tag(charge_ref):
    """Ten hex digits that stand for the charge `charge_ref`."""
    return hashlib.sha256(charge_ref.encode()).hexdigest()[:10]


def refund_ref(charged):
    """A new refund ref, `re_` and twenty hex digits like every ref, the first
    ten of which are the tag of the charge it refunds. The payment table has
    no column that links a refund to its charge, so this is the link: it is
    what tells a repeat of a refund key that names another charge from a true
    repeat."""
    return 're_%s%s' % (ref_tag(charged.provider_ref), secrets.token_hex(5))


def refund_of(payment, charged):
    """Whether the refund row `payment` refunded the charge `charged`."""
    return (payment.provider_ref or '')[3:13] == ref_tag(charged.provider_ref)


def check_key(idem_key):
    """A key is text a caller or a client may have supplied, so it is refused
    here (ValueError) rather than failing in the database: PostgreSQL cannot
    store a NUL character."""
    if (not isinstance(idem_key, str) or not idem_key.strip()
            or len(idem_key) > KEY_MAX or '\x00' in idem_key):
        raise ValueError('an idempotency key is a non-blank string of at '
                         'most %d characters, without NUL' % KEY_MAX)


def payment_for(idem_key):
    """The Payment row an idempotency key already holds, or None. A card
    that charges, refunds or pays out finds its row to link here."""
    return db.session.scalar(
        sa.select(Payment).where(Payment.idem_key == idem_key))


def replay(payment, **asked):
    """The ChargeResult of the Payment that holds an idempotency key, for a
    request that repeats the key. `asked` are the Payment fields the request
    would write (amount_cents, kind, payment_method_id, user_id): a key reused
    for anything else, another amount, another kind of operation or another
    card, is a 409 `key_in_use` and nothing is done, not a silent success with
    the first request's result."""
    for field, value in asked.items():
        if getattr(payment, field) != value:
            raise errors.key_in_use()
    return ChargeResult(
        status=RESULT_STATUS.get(payment.status, 'declined'),
        provider_ref=payment.provider_ref)


def store(payment):
    """Add `payment` under a savepoint and return it, or the row that won the
    UNIQUE idem_key when a concurrent request wrote the same key first."""
    try:
        with db.session.begin_nested():
            db.session.add(payment)
    except IntegrityError:
        winner = payment_for(payment.idem_key)
        if winner is None:
            raise
        return winner
    return payment


def card_for_token(token):
    """The PaymentMethod a token belongs to. A token the provider never
    issued, in shape or in the card table, is a 404."""
    if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
        raise errors.card_not_found()
    card = db.session.scalar(
        sa.select(PaymentMethod).where(PaymentMethod.token == token))
    if card is None:
        raise errors.card_not_found()
    return card


def charge(token, cents, idem_key, kind):
    """Charge `cents` to the card `token`. `kind` is initial, renewal or
    change (a tip or a top-up may say so too). A repeated `idem_key` with the
    same amount, kind and card returns the first ChargeResult and charges
    nothing; with any of those different it is a 409 `key_in_use`. A declined
    charge is a result, not an error: the caller decides what a failed renewal
    means. A removed card is declined; an unknown token is a 404.

    The token is not checked against a user. The caller MUST first resolve it
    with `cards.card_for(user, token)` and charge only the token that returns,
    or any user who learns another's token can charge that card."""
    check_cents(cents)
    check_key(idem_key)
    if kind not in CHARGE_KINDS:
        raise ValueError('a charge is one of: %s' % ', '.join(CHARGE_KINDS))
    card = card_for_token(token)
    asked = {'kind': kind, 'amount_cents': cents,
             'payment_method_id': card.id}
    existing = payment_for(idem_key)
    if existing is not None:
        return replay(existing, **asked)
    error = None
    if card.deleted_at is not None:
        error = errors.CARD_REMOVED
    elif kind == 'renewal' and token.startswith('tok_norenew_'):
        error = errors.CARD_DECLINED
    stored = store(Payment(
        user_id=card.user_id, kind=kind, amount_cents=cents,
        idem_key=idem_key, payment_method_id=card.id,
        status='declined' if error else 'succeeded', error=error,
        provider_ref=None if error else new_ref('ch')))
    return replay(stored, **asked)


def locked_charge_query(provider_ref):
    """The charge `provider_ref` names, locked FOR UPDATE and read fresh: the
    row every refund of that charge queues on."""
    return (sa.select(Payment)
            .where(Payment.provider_ref == provider_ref,
                   Payment.kind.in_(CHARGE_KINDS))
            .with_for_update().execution_options(populate_existing=True))


def refund(provider_ref, cents, idem_key):
    """Give `cents` of the charge `provider_ref` back. A repeated `idem_key`
    for the same charge and amount returns the first result and refunds
    nothing; for another charge or amount it is a 409 `key_in_use`. A charge
    that is unknown is a 404 and `cents` beyond what is left to refund is a
    409. The charge row is locked, so two refunds of one charge cannot both
    spend the same cents.

    The charge's `payment` row is locked first, here, and the ledger accounts
    after it (`ledger.post_refund` takes them), in one transaction that the
    caller commits. `post_refund` reads what was refunded before from the
    ledger, so it gives the same rows whether it runs before or after this
    call; it is given the CHARGE's `provider_ref`, not the refund's."""
    check_cents(cents)
    check_key(idem_key)
    if (not isinstance(provider_ref, str) or not provider_ref
            or len(provider_ref) > REF_MAX or '\x00' in provider_ref):
        raise errors.payment_not_found()
    charged = db.session.scalar(locked_charge_query(provider_ref))
    if charged is None:
        raise errors.payment_not_found()
    existing = payment_for(idem_key)
    if existing is not None:
        return replay_refund(existing, charged, cents)
    if cents > charged.amount_cents - charged.refunded_cents:
        raise errors.refund_too_large()
    refund_row = Payment(
        user_id=charged.user_id, kind=REFUND_KIND, status='succeeded',
        amount_cents=cents, idem_key=idem_key,
        provider_ref=refund_ref(charged),
        payment_method_id=charged.payment_method_id)
    stored = store(refund_row)
    if stored is refund_row:
        charged.refunded_cents += cents
        if charged.refunded_cents == charged.amount_cents:
            charged.status = 'refunded'
    return replay_refund(stored, charged, cents)


def replay_refund(payment, charged, cents):
    """`replay` for a refund of `cents` of `charged`: the key must hold a
    refund of that charge (the ref tag), by that user, to that card."""
    if not refund_of(payment, charged):
        raise errors.key_in_use()
    return replay(payment, kind=REFUND_KIND, amount_cents=cents,
                  user_id=charged.user_id,
                  payment_method_id=charged.payment_method_id)


def payout(user, cents, idem_key):
    """Pay `cents` out to `user`. The test provider always pays. A repeated
    `idem_key` for the same user and amount returns the first result and pays
    nothing; for another user or amount it is a 409 `key_in_use`.

    Nothing here checks that `user` has the money. The caller that decides a
    payout is due (the payouts job) locks the creator's ledger account first
    (`ledger.lock_account`), checks what is available, and only then calls
    this and `ledger.post_payout`: a check made before the lock lets two
    payouts both pass it."""
    check_cents(cents)
    check_key(idem_key)
    asked = {'kind': PAYOUT_KIND, 'amount_cents': cents, 'user_id': user.id}
    existing = payment_for(idem_key)
    if existing is not None:
        return replay(existing, **asked)
    stored = store(Payment(
        user_id=user.id, kind=PAYOUT_KIND, status='succeeded',
        amount_cents=cents, idem_key=idem_key, provider_ref=new_ref('po')))
    return replay(stored, **asked)
