"""Offers from a brand to a creator, from the offer to the live post.

A brand sends an offer at the creator's own rate (the rate on the creator's
marketplace profile when it is sent); it is refused (409) when the rate is
more than the campaign has left to promise, `remaining = reserved - settled -
committed offers - view spend`, where the committed offers are every open one
and the approved ones not settled yet (`budget.committed_cents`). The creator
has 72 hours to accept or decline (the `sponsor_offers` job expires a sent
offer after that), then writes the post and submits it, within 7 days (an
accepted offer expires after that too, and so does one the creator was asked
to change and did not):

    sent -> accepted | declined | expired
    accepted, changes_requested -> submitted | in_review | expired
    in_review -> submitted (an admin passes it)
              -> accepted or changes_requested (an admin rejects it)
    submitted -> changes_requested (the brand, at most twice) | posted
    sent, accepted, in_review, changes_requested -> cancelled (the brand
              withdraws the offer)

The 7 days run from `responded_at`, the last time the offer came to the
creator to act on: when they accepted it, when the brand asked for changes and
when an admin sent the post back. The time a post waits for the brand or for
an admin is therefore not the creator's.

A post is checked before the brand reads it (see `checks`): one that misses a
required word is a 409 and stores nothing, one that is risky, off brief or
could not be checked waits in `in_review` for an admin, and the brand cannot
see it there (it sees the offer as it was before the submission). Only the
brand's approval creates the post, with `sponsor_offer_id` set, which is what
makes it carry "Sponsored by @brand"; the creator is paid in the same
transaction (see `settlement`), so an approved offer is never left holding
money: `approved` is never stored, and an offer that is not live stops being
committed when it ends (declined, expired, withdrawn).

Every action locks the campaign row first and the offer row after, before any
ledger account (`locked`), so an approval cannot race the campaign's end.
Like the rest of the package, nothing here commits, except that a
safety check's Gemini call commits the session (see `checks.check_post`).
Messages are lazy; notices carry plain text.
"""
from datetime import timedelta
import json
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from app import db
from app.agents.publishing import language_of
from app.gifs import is_giphy_url
from app.models import (
    AuditLog, Campaign, Notice, OPEN_OFFER_STATUSES, Offer, Post,
    SponsorReview, User)
from app.moderation import utcnow
from app.payments import ledger
from app.sponsor import (
    SponsorError, budget, campaigns, checks, market, settlement)
from app.sponsor.brands import require_approved
from app.sponsor.budget import usd
from app.sponsor.text import clean_text

OFFER_TTL = timedelta(hours=72)
# How long an accepted offer waits for its post, and an offer the brand asked
# changes to for the changed post, counted from `responded_at`. A submitted or
# in_review offer waits for the brand or an admin, so it has no TTL.
ACCEPTED_TTL = timedelta(days=7)
CHANGES_TTL = timedelta(days=7)
CREATOR_TTLS = {'accepted': ACCEPTED_TTL, 'changes_requested': CHANGES_TTL}
CHANGE_ROUNDS_MAX = 2
NOTE_MAX = 500
# The width of post.body.
BODY_MAX = 140
SUBMIT_FROM = ('accepted', 'changes_requested')
# An offer in_review is `accepted` or `changes_requested` to its brand, which
# cannot tell the difference, so the brand can take it back too.
WITHDRAW_FROM = ('sent', 'accepted', 'in_review', 'changes_requested')
CREATOR_URL = '/creator'
BRAND_URL = '/brand'


def not_found():
    return SponsorError(404, _l('Offer not found.'))


def brand_label(brand):
    return brand.brand_name or brand.username


def shown_status(offer, as_brand):
    """The status of `offer` as its brand may see it. A post that waits for an
    admin is invisible to the brand: it sees the offer as it was before the
    creator submitted."""
    if as_brand and offer.status == 'in_review':
        return 'changes_requested' if offer.change_rounds else 'accepted'
    return offer.status


def shown_status_column(brand_id):
    """The SQL of `shown_status` for the offers of brand `brand_id` (for any
    other user an offer shows its own status)."""
    waiting = sa.case((Offer.change_rounds > 0, 'changes_requested'),
                      else_='accepted')
    masked = sa.case((Offer.status == 'in_review', waiting),
                     else_=Offer.status)
    return sa.case((Offer.brand_id == brand_id, masked), else_=Offer.status)


def refuse_state(offer, verb, as_brand=False):
    return SponsorError(409, _l(
        'This offer is %(status)s and cannot be %(verb)s.',
        status=shown_status(offer, as_brand), verb=verb))


def remaining_cents(campaign, excluding=None):
    """What `campaign` can still promise to creators: reserved - settled -
    committed offers - view spend. The campaign's ledger account holds
    reserved - settled - view spend, so what is committed to offers (every
    open one, and the unsettled approved ones: `budget.committed_cents`)
    comes off that. `excluding` is the offer being approved, which is already
    committed and must not count against itself. Read it with the campaign
    locked."""
    return (ledger.balance(ledger.campaign_account(campaign.id))
            - budget.committed_cents(campaign, excluding))


def locked(offer_id):
    """The campaign of offer `offer_id` and the offer itself, locked until the
    transaction ends and read fresh, the campaign first. (None, None) when
    there is no such offer."""
    campaign_id = db.session.scalar(
        sa.select(Offer.campaign_id).where(Offer.id == offer_id))
    if campaign_id is None:
        return None, None
    campaign = campaigns.locked(campaign_id)
    offer = db.session.scalar(
        sa.select(Offer).where(Offer.id == offer_id).with_for_update()
        .execution_options(populate_existing=True))
    if campaign is None or offer is None:
        return None, None
    return campaign, offer


def locked_for(user_id, offer_id, field):
    """`locked`, for the party of the offer named by `field` (creator_id or
    brand_id). Another user's offer is a 404, so the answer does not say it
    exists."""
    campaign, offer = locked(offer_id)
    if offer is None or getattr(offer, field) != user_id:
        raise not_found()
    return campaign, offer


def get_for(user, offer_id):
    """The offer, for its creator or its brand; anyone else gets a 404."""
    offer = db.session.get(Offer, offer_id)
    if offer is None or user.id not in (offer.creator_id, offer.brand_id):
        raise not_found()
    return offer


def offers_query(user, status=None, campaign_id=None):
    """The offers `user` sent as a brand or was sent as a creator, newest
    first. `status` is read as the user sees it: a brand cannot find an offer
    by `in_review`."""
    query = sa.select(Offer).where(
        sa.or_(Offer.creator_id == user.id, Offer.brand_id == user.id))
    if status is not None:
        query = query.where(shown_status_column(user.id) == status)
    if campaign_id is not None:
        query = query.where(Offer.campaign_id == campaign_id)
    return query.order_by(Offer.id.desc())


def notify(user_id, kind, text, url, post=None, **data):
    Notice.send(db.session.get(User, user_id), kind, post=post, url=url,
                text=text, **data)


def clean_gif(url):
    if url is None or url == '':
        return None
    if not is_giphy_url(url):
        raise SponsorError(400, _l('The GIF must be a GIPHY link.'))
    return url


def send(brand, campaign_id, creator_id, now=None):
    """Send an offer for campaign `campaign_id` of `brand` to creator
    `creator_id` at the rate on the creator's marketplace profile, which is
    kept on the offer. Only a running campaign takes offers (409). A creator
    who is not opted in, who is the brand, or who blocked or was blocked by
    the brand is a 404, as they are not listed to the brand; a creator who
    already has an open offer for the campaign, or a rate above what the
    campaign has left to promise, is a 409."""
    now = now or utcnow()
    require_approved(brand)
    campaign = campaigns.locked(campaign_id)
    if campaign is None or campaign.brand_id != brand.id:
        raise campaigns.not_found()
    if campaign.status != 'running':
        raise SponsorError(409, _l(
            'This campaign is %(status)s, and only a running campaign takes '
            'offers.', status=campaign.status))
    creator = db.session.get(User, creator_id)
    profile = market.profile_of(creator) if creator is not None else None
    if (creator is None or creator.id == brand.id or not creator.is_creator
            or profile is None or not profile.enabled
            or profile.rate_cents is None
            or db.session.scalar(sa.select(sa.or_(
                market.blocks(brand.id, creator.id),
                market.blocks(creator.id, brand.id))))):
        raise SponsorError(404, _l('Creator not found.'))
    if db.session.scalar(
            sa.select(Offer.id)
            .where(Offer.campaign_id == campaign.id,
                   Offer.creator_id == creator.id,
                   sa.text(OPEN_OFFER_STATUSES)).limit(1)) is not None:
        raise SponsorError(409, _l(
            'This creator already has an open offer for this campaign.'))
    rate = profile.rate_cents
    left = max(remaining_cents(campaign), 0)
    if rate > left:
        raise SponsorError(409, _l(
            'The campaign has $%(left)s left to promise, less than the '
            'creator\'s rate of $%(rate)s.', left=usd(left), rate=usd(rate)))
    offer = Offer(campaign_id=campaign.id, brand_id=brand.id,
                  creator_id=creator.id, rate_cents=rate, status='sent',
                  expires_at=now + OFFER_TTL, created_at=now)
    db.session.add(offer)
    db.session.flush()
    AuditLog.record(brand, 'offer_sent', target=offer,
                    campaign_id=campaign.id, creator_id=creator.id,
                    rate_cents=rate)
    notify(creator.id, 'offer_received',
           '%s offered you $%s for a sponsored post in "%s". The offer '
           'expires in 72 hours.' % (brand_label(brand), usd(rate),
                                     campaign.name),
           CREATOR_URL, offer_id=offer.id)
    return offer


def respond(creator, offer_id, status, now=None):
    """The creator's answer to a sent offer: `status` is accepted or
    declined. An offer that is not sent, or whose 72 hours are over (even if
    the job has not expired it yet), is a 409."""
    now = now or utcnow()
    creator_id = creator.id
    campaign, offer = locked_for(creator_id, offer_id, 'creator_id')
    if offer.status != 'sent':
        raise refuse_state(offer, status)
    if offer.expires_at <= now:
        raise SponsorError(409, _l('This offer has expired.'))
    offer.status = status
    offer.responded_at = now
    AuditLog.record(creator, 'offer_' + status, target=offer,
                    campaign_id=campaign.id)
    notify(offer.brand_id, 'offer_' + status,
           '@%s %s your offer for "%s".' % (
               creator.username, status, campaign.name),
           BRAND_URL, offer_id=offer.id)
    return offer


def accept(creator, offer_id, now=None):
    return respond(creator, offer_id, 'accepted', now)


def decline(creator, offer_id, now=None):
    return respond(creator, offer_id, 'declined', now)


def submit(creator, offer_id, body, gif_url=None, now=None):
    """The creator submits the post for an accepted offer, or again after a
    change was asked for. A post that misses a required word is a 409 and
    stores nothing. A post that passes the safety check goes to the brand
    (`submitted`); one that is risky, off brief or could not be checked waits
    for an admin (`in_review`) and the brand is not told."""
    now = now or utcnow()
    creator_id = creator.id
    offer = get_for(creator, offer_id)
    if offer.creator_id != creator_id:
        raise not_found()
    if offer.status not in SUBMIT_FROM:
        raise refuse_state(offer, 'submitted')
    body = clean_text(body, 'post', BODY_MAX)
    gif_url = clean_gif(gif_url)
    campaign = db.session.get(Campaign, offer.campaign_id)
    words = json.loads(campaign.required_words_json)
    checks.require_words(words, body)
    verdict = checks.check_post(campaign.brief, words, body, creator_id)
    campaign, offer = locked_for(creator_id, offer_id, 'creator_id')
    if offer.status not in SUBMIT_FROM:
        raise refuse_state(offer, 'submitted')
    offer.submitted_body = body
    offer.submitted_gif_url = gif_url
    waits = verdict is None or not verdict.clean
    creator = db.session.get(User, creator_id)
    AuditLog.record(creator, 'offer_submitted', target=offer,
                    campaign_id=campaign.id, in_review=waits)
    if waits:
        offer.status = 'in_review'
        db.session.add(SponsorReview(
            offer_id=offer.id, created_at=now,
            check_json=None if verdict is None
            else json.dumps(verdict.to_dict())))
    else:
        offer.status = 'submitted'
        notify_submitted(offer, campaign, creator.username)
    db.session.flush()
    return offer


def notify_submitted(offer, campaign, creator_name):
    """Tell the brand that a post waits for it."""
    notify(offer.brand_id, 'offer_submitted',
           '@%s submitted a post for "%s". Approve it or ask for '
           'changes.' % (creator_name, campaign.name),
           BRAND_URL, offer_id=offer.id)


def request_changes(brand, offer_id, note, now=None):
    """The brand asks for changes to a submitted post. A brand may ask twice;
    a third request is a 409. The creator has CHANGES_TTL from now to send
    the changed post."""
    now = now or utcnow()
    note = clean_text(note, 'note', NOTE_MAX, line_breaks=True)
    brand_id = brand.id
    campaign, offer = locked_for(brand_id, offer_id, 'brand_id')
    if offer.status != 'submitted':
        raise refuse_state(offer, 'changed', as_brand=True)
    if offer.change_rounds >= CHANGE_ROUNDS_MAX:
        raise SponsorError(409, _l(
            'You have already asked for changes %(count)d times. Approve '
            'the post as it is.', count=CHANGE_ROUNDS_MAX))
    offer.change_rounds += 1
    offer.change_note = note
    offer.status = 'changes_requested'
    offer.responded_at = now
    AuditLog.record(db.session.get(User, brand_id), 'offer_changes_requested',
                    target=offer, campaign_id=campaign.id,
                    round=offer.change_rounds)
    notify(offer.creator_id, 'offer_changes_requested',
           'The brand asked for changes to your post for "%s": %s'
           % (campaign.name, note), CREATOR_URL, offer_id=offer.id)
    return offer


def withdraw(brand, offer_id, now=None):
    """The brand takes back an offer it sent: its rate stops being committed,
    and the creator can no longer answer or submit it and is told. Allowed
    while the offer is sent, accepted or waits for changes; one whose post
    waits for an admin looks like one of the last two to its brand, so it can
    be withdrawn too, which closes the review. Any other offer is a 409 that
    names its state as the brand sees it. The offer ends `cancelled`, the
    status a campaign's end gives the offers it withdraws."""
    now = now or utcnow()
    brand_id = brand.id
    campaign, offer = locked_for(brand_id, offer_id, 'brand_id')
    if offer.status not in WITHDRAW_FROM:
        raise refuse_state(offer, 'withdrawn', as_brand=True)
    offer.status = 'cancelled'
    campaigns.void_reviews([offer.id], now)
    notify(offer.creator_id, 'offer_expired',
           'The brand withdrew its offer for "%s".' % campaign.name,
           CREATOR_URL, offer_id=offer.id)
    db.session.flush()
    return offer


def approve(brand, offer_id, now=None):
    """The brand approves the submitted post: the post is created now, with
    the offer on it, and the creator is paid. The campaign must still be able
    to cover the rate (409 otherwise), and a creator who is blocked from
    posting is a 409 and nothing changes. Returns the offer, `posted` and
    settled."""
    now = now or utcnow()
    brand_id = brand.id
    campaign, offer = locked_for(brand_id, offer_id, 'brand_id')
    if offer.status != 'submitted':
        raise refuse_state(offer, 'approved', as_brand=True)
    creator = db.session.get(User, offer.creator_id)
    if creator.is_posting_blocked():
        raise SponsorError(409, _l(
            'The creator cannot post right now. Try again later.'))
    ledger.lock_account(ledger.campaign_account(campaign.id))
    left = remaining_cents(campaign, excluding=offer.id)
    if offer.rate_cents > left:
        raise SponsorError(409, _l(
            'The campaign has $%(left)s left to promise, less than the '
            'rate of $%(rate)s.', left=usd(max(left, 0)),
            rate=usd(offer.rate_cents)))
    post = Post(body=offer.submitted_body, user_id=creator.id,
                language=language_of(offer.submitted_body),
                gif_url=offer.submitted_gif_url, timestamp=now,
                sponsor_offer_id=offer.id)
    db.session.add(post)
    db.session.flush()
    offer.post_id = post.id
    offer.status = 'posted'
    AuditLog.record(db.session.get(User, brand_id), 'offer_approved',
                    post=post, target=offer, campaign_id=campaign.id)
    notify(creator.id, 'offer_approved',
           'Your sponsored post for "%s" was approved and is live.'
           % campaign.name, '/post/%d' % post.id, post=post,
           offer_id=offer.id)
    settlement.settle(campaign, offer, now)
    db.session.flush()
    return offer


def is_due(offer, now):
    """Whether `offer` has run out of time: a sent offer at its `expires_at`
    (72 hours after it was sent), an accepted one or one the brand asked
    changes to at its TTL (`CREATOR_TTLS`) after `responded_at`, the last time
    it came back to the creator. Any other offer never expires."""
    if offer.status == 'sent':
        return offer.expires_at <= now
    ttl = CREATOR_TTLS.get(offer.status)
    return (ttl is not None and offer.responded_at is not None
            and offer.responded_at + ttl <= now)


def expire(offer_id, now):
    """Expire offer `offer_id` when it is still sent, accepted or waiting for
    changes and its time is over (see `is_due`), close any review of it that
    still waits and tell both sides. Returns True when it did; an offer that
    was answered, submitted, expired or withdrawn in the meantime is left as
    it is."""
    campaign, offer = locked(offer_id)
    if offer is None or not is_due(offer, now):
        return False
    was = offer.status
    offer.status = 'expired'
    campaigns.void_reviews([offer.id], now)
    AuditLog.record(None, 'offer_expired', target=offer,
                    campaign_id=campaign.id, from_status=was)
    name = db.session.get(User, offer.creator_id).username
    if was == 'sent':
        brand_text = ('Your offer to @%s for "%s" expired without an answer.'
                      % (name, campaign.name))
        creator_text = 'The offer for "%s" expired.' % campaign.name
    else:
        brand_text = ('Your offer to @%s for "%s" expired: the post was not '
                      'submitted within 7 days.' % (name, campaign.name))
        creator_text = ('The offer for "%s" expired: you did not submit the '
                        'post within 7 days.' % campaign.name)
    notify(offer.brand_id, 'offer_expired', brand_text, BRAND_URL,
           offer_id=offer.id)
    notify(offer.creator_id, 'offer_expired', creator_text, CREATOR_URL,
           offer_id=offer.id)
    db.session.flush()
    return True
