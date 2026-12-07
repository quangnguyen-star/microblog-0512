"""Admin review of sponsored posts.

A post that the safety check found risky or off brief, or could not check at
all, waits here instead of going to the brand (see `offers.submit`). An admin
passes it, which forwards it to the brand, or rejects it, which returns it to
the creator to write again. A rejection does not use one of the brand's two
change rounds, and the brand never learns that the post existed: it sees the
offer as it was before the creator submitted.

Like the rest of the package, nothing here commits. Every decision locks the
campaign and the offer first (`offers.locked`), so two admins deciding one
post are taken one after the other.
"""
import json
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from app import db
from app.models import AuditLog, Campaign, Offer, SponsorReview, User
from app.moderation import utcnow
from app.sponsor import SponsorError, offers
from app.sponsor.offers import CREATOR_URL, NOTE_MAX
from app.sponsor.text import clean_text

# `void` is a review whose offer ended (the campaign was cancelled or
# completed, or the offer expired) before an admin decided it.
STATUSES = ('pending', 'passed', 'rejected', 'void')
RETURNED_NOTE = 'Your post did not pass review. Change it and send it again.'


def queue_query(status='pending'):
    """The reviews with `status`, the oldest first while they wait (an admin
    works through the queue in order) and the newest first otherwise. A
    review waits only while its offer is still `in_review`: one whose offer
    ended without it being closed is not in the queue, whatever it says."""
    if status not in STATUSES:
        raise SponsorError(400, _l('Unknown review status.'))
    query = sa.select(SponsorReview).where(SponsorReview.status == status)
    if status == 'pending':
        return (query.join(Offer, Offer.id == SponsorReview.offer_id)
                .where(Offer.status == 'in_review')
                .order_by(SponsorReview.id))
    return query.order_by(SponsorReview.id.desc())


def details(reviews):
    """For each of `reviews` the offer, campaign, brand and creator it is
    about, by review id, read in four queries."""
    offer_rows = {offer.id: offer for offer in db.session.scalars(
        sa.select(Offer).where(
            Offer.id.in_(list({review.offer_id for review in reviews}))))}
    campaign_rows = {campaign.id: campaign for campaign in db.session.scalars(
        sa.select(Campaign).where(
            Campaign.id.in_(list({offer.campaign_id
                                  for offer in offer_rows.values()}))))}
    user_ids = {user_id for offer in offer_rows.values()
                for user_id in (offer.brand_id, offer.creator_id)}
    user_rows = {user.id: user for user in db.session.scalars(
        sa.select(User).where(User.id.in_(list(user_ids))))}
    return {review.id: {
        'offer': offer_rows[review.offer_id],
        'campaign': campaign_rows[offer_rows[review.offer_id].campaign_id],
        'brand': user_rows[offer_rows[review.offer_id].brand_id],
        'creator': user_rows[offer_rows[review.offer_id].creator_id]}
        for review in reviews}


def verdict_of(review):
    """The check's verdict on the post, {risky, fits_brief, reason}, or None
    when it could not run."""
    return json.loads(review.check_json) if review.check_json else None


def decide(admin, offer_id, passed, note=None, now=None):
    """Pass or reject the post of offer `offer_id` that waits for review and
    return its review. Pass forwards the post to the brand. Reject returns the
    offer to the creator (`accepted`, or `changes_requested` when the brand
    already asked for changes) without using a change round, and tells them
    the optional `note`. The creator's 7 days to send the post again start
    from the return (`offers.is_due`), not from when they accepted or were
    asked for changes, as the post spent that time with the admin. An offer
    that waits for no review is a 409, and an admin who is the creator of the
    offer cannot decide it (403)."""
    now = now or utcnow()
    note = None if note is None else clean_text(
        note, 'note', NOTE_MAX, line_breaks=True)
    admin_id = admin.id
    campaign, offer = offers.locked(offer_id)
    if offer is None:
        raise offers.not_found()
    if offer.creator_id == admin_id:
        raise SponsorError(403, _l('You cannot review your own post.'))
    review = db.session.scalar(
        sa.select(SponsorReview)
        .where(SponsorReview.offer_id == offer.id,
               SponsorReview.status == 'pending')
        .order_by(SponsorReview.id.desc()).limit(1)
        .with_for_update().execution_options(populate_existing=True))
    if offer.status != 'in_review' or review is None:
        raise SponsorError(409, _l('No post of this offer waits for review.'))
    review.status = 'passed' if passed else 'rejected'
    review.reviewer_id = admin_id
    review.note = note
    review.decided_at = now
    admin = db.session.get(User, admin_id)
    if passed:
        offer.status = 'submitted'
        AuditLog.record(admin, 'offer_review_passed', target=offer,
                        campaign_id=campaign.id)
        creator = db.session.get(User, offer.creator_id)
        offers.notify_submitted(offer, campaign, creator.username)
    else:
        offer.status = 'changes_requested' if offer.change_rounds \
            else 'accepted'
        offer.responded_at = now
        AuditLog.record(admin, 'offer_review_rejected', target=offer,
                        campaign_id=campaign.id)
        offers.notify(
            offer.creator_id, 'offer_returned',
            'Your post for "%s" was returned: %s'
            % (campaign.name, note or RETURNED_NOTE),
            CREATOR_URL, offer_id=offer.id)
    db.session.flush()
    return review
