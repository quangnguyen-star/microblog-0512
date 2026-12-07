"""Campaign budgets: a brand's top-up, the reserve at launch, the return.

A brand's money is its ledger account `user:<id>`: a top-up charges a card and
credits it, launching a campaign moves the whole budget from it to the
campaign's account `campaign:<id>` (once), and a campaign that ends gives
back what is left in its account except what creators are owed (once). A
top-up credits `user:<id>`, the account a creator's earnings and payouts use
too, so whatever reads a creator's earnings must read the `earning` rows and
not the balance. Nothing here commits; the account locks are held until the
caller does.
"""
import re
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from app import db
from app.models import AuditLog, OPEN_OFFER_STATES, Offer
from app.payments import cards, errors, ledger, provider
from app.sponsor import SponsorError
from app.sponsor.rules import (
    COMMITTED_OFFER_STATUSES, TOPUP_KEY_MAX, TOPUP_MAX_CENTS,
    TOPUP_MIN_CENTS)

KEY_PATTERN = re.compile(r'[A-Za-z0-9_.:-]+')


def usd(cents):
    """`cents` as dollars and cents for a message, 1255 as 12.55."""
    return '%d.%02d' % divmod(cents, 100)


def balance(brand):
    """What the brand has to launch campaigns with, in cents."""
    return ledger.balance(ledger.user_account(brand.id))


def clean_amount(cents):
    if (not isinstance(cents, int) or isinstance(cents, bool)
            or not TOPUP_MIN_CENTS <= cents <= TOPUP_MAX_CENTS):
        raise SponsorError(400, _l(
            'A top-up is a whole number of cents between %(low)d and '
            '%(high)d.', low=TOPUP_MIN_CENTS, high=TOPUP_MAX_CENTS))
    return cents


def clean_key(key):
    """The client's idempotency key. A top-up must carry one, so that a
    double click is one charge: a missing or blank key, one that is too long
    or one with a character other than a letter, a digit or `._:-` (a NUL
    character included) is a 400. A client that wants a second identical
    top-up sends a new key."""
    if (not isinstance(key, str) or len(key) > TOPUP_KEY_MAX
            or not KEY_PATTERN.fullmatch(key)):
        raise SponsorError(400, _l(
            'An Idempotency-Key is required: 1 to %(limit)d letters, digits '
            'or ._:- characters. Send a new one for each top-up.',
            limit=TOPUP_KEY_MAX))
    return key


def topup(brand, cents, card_token, key):
    """Charge the brand's card `card_token` for `cents` and credit the brand's
    balance with it: external -T, brand +T. `key` is the client's idempotency
    key and is required; a repeated one charges and credits nothing more, and
    writes no second audit row. A card that is not the brand's is a 404 and a
    declined charge a 402; either way nothing is credited. Returns the new
    balance."""
    cents = clean_amount(cents)
    key = clean_key(key)
    card = cards.card_for(brand, card_token)
    group_key = 'topup:%d:%s' % (brand.id, key)
    result = provider.charge(card.token, cents, group_key, 'topup')
    if result.status != 'succeeded':
        raise errors.declined()
    # Read after the charge, not before: a request of the same key that is
    # still open holds the payment row until it commits, so by here its group
    # is in the ledger, and only the request that posts it writes the audit
    # row.
    first = not ledger.group_entries(group_key)
    ledger.post_topup(group_key, brand.id, cents,
                      provider_ref=result.provider_ref)
    if first:
        AuditLog.record(brand, 'brand_topup', target=brand,
                        amount_cents=cents)
    db.session.flush()
    return balance(brand)


def reserve(campaign):
    """Move the whole budget of `campaign` from its brand's balance into the
    campaign's account: brand -B, campaign +B. A balance that is short is a
    409 and nothing moves. The group key belongs to the campaign, so the
    budget is reserved once however often this is called. Both accounts are
    locked, in sorted order, before the balance is read: the order
    `post_campaign_launch` takes them in."""
    account = ledger.user_account(campaign.brand_id)
    ledger.lock_accounts({ledger.campaign_account(campaign.id), account})
    short = campaign.budget_cents - ledger.balance(account)
    if short > 0:
        raise SponsorError(409, _l(
            'Your balance is $%(short)s short of the budget. Top up and '
            'launch again.', short=usd(short)))
    ledger.post_campaign_launch(
        'campaign:%d:launch' % campaign.id, campaign.brand_id, campaign.id,
        campaign.budget_cents, related_id=campaign.id)
    campaign.reserved_cents = campaign.budget_cents


def committed_cents(campaign, excluding=None):
    """What `campaign` has promised creators: the rates of its open offers
    (sent, accepted, submitted, in review or changes requested) and of its
    approved or posted offers that are not settled yet. A creator's rate is a
    commitment from the moment the offer is sent, so nothing may draw the
    campaign's account below this: a new offer, an approval and the pacing of
    views all read it. `excluding` is an offer id to leave out, the one an
    approval is about to pay, whose own rate the caller is checking."""
    query = (
        sa.select(sa.func.coalesce(sa.func.sum(Offer.rate_cents), 0))
        .where(Offer.campaign_id == campaign.id,
               sa.or_(Offer.status.in_(OPEN_OFFER_STATES),
                      sa.and_(Offer.status.in_(COMMITTED_OFFER_STATUSES),
                              Offer.settled_at.is_(None)))))
    if excluding is not None:
        query = query.where(Offer.id != excluding)
    return db.session.scalar(query)


def return_unspent(campaign):
    """Give what the campaign does not owe back to its brand: campaign -U,
    brand +U, and return U. U is the balance of the campaign's account less
    `committed_cents`, never below 0: what was spent on views and paid to
    creators is not in the account any more. Ending withdraws the open offers
    first (`campaigns.end`), so what stays is what approved or posted offers
    that are not settled are owed, which approval never leaves behind.
    Called again it finds nothing more to give back and returns 0, so the
    money goes back once."""
    account = ledger.campaign_account(campaign.id)
    ledger.lock_account(account)
    left = max(ledger.balance(account) - committed_cents(campaign), 0)
    if left > 0:
        ledger.post_unspent_return(
            'campaign:%d:return' % campaign.id, campaign.id,
            campaign.brand_id, left, related_id=campaign.id)
        campaign.returned_cents += left
    return left
