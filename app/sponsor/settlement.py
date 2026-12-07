"""Paying a creator when a sponsored post goes live.

The creator's rate moves from the campaign's account to the creator's, less
the platform fee, once: campaign -R, creator +R, creator -F, platform +F, under
the group key `settle:<offer id>`. The key names the action, so a retry after
a crash posts the same group and writes nothing, and `offer.settled_at` says
the same from the offer's side. Like the rest of the package, nothing here
commits.

Call `settle` with the campaign row locked (`campaigns.locked`) and the offer
read fresh under its own lock (see `offers.locked`), in that order, before any
ledger account is locked: the order every offer approval, settlement and
campaign end takes.
"""
from flask_babel import lazy_gettext as _l
from app import db
from app.models import AuditLog, Notice, Post, User
from app.moderation import utcnow
from app.payments import ledger
from app.sponsor import SponsorError
from app.sponsor.budget import usd

CREATOR_URL = '/creator'


def group_key(offer_id):
    return 'settle:%d' % offer_id


def settle(campaign, offer, now=None):
    """Pay the creator of `offer`, whose post is live, the rate less the fee.
    Returns the fee in cents, or None when the offer was settled before:
    nothing is written then, though an offer whose ledger group is there but
    whose `settled_at` is not gets it set. An offer whose post is not live is
    a 409."""
    now = now or utcnow()
    if offer.settled_at is not None:
        return None
    if offer.status != 'posted' or offer.post_id is None:
        raise SponsorError(409, _l('This offer has no live post to pay for.'))
    rate = offer.rate_cents
    fee = ledger.fee_for(rate)
    key = group_key(offer.id)
    fresh = not ledger.group_entries(key)
    ledger.post_settlement(key, campaign.id, offer.creator_id, rate,
                           related_id=offer.id)
    offer.settled_at = now
    if not fresh:
        return None
    campaign.settled_cents += rate
    AuditLog.record(None, 'offer_settled', target=offer, rate_cents=rate,
                    fee_cents=fee, campaign_id=campaign.id)
    creator = db.session.get(User, offer.creator_id)
    post = db.session.get(Post, offer.post_id)
    Notice.send(
        creator, 'offer_settled', post=post, url=CREATOR_URL,
        offer_id=offer.id,
        text='You earned $%s for your sponsored post: $%s less the $%s '
             'fee.' % (usd(rate - fee), usd(rate), usd(fee)))
    return fee
