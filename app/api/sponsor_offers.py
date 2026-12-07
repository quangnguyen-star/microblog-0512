"""API endpoints for sponsored offers and the admin review of sponsored posts."""
from flask import abort, request, url_for
from flask_babel import lazy_gettext as _l
from app import db
from app.agents.publishing import index_post
from app.api import bp
from app.api.admin_ai import require_admin
from app.api.auth import token_auth
from app.api.moderation import json_object
from app.api.sponsor_brand import paged, stamp
from app.models import Post
from app.payments.ledger import MAX_ROW_ID
from app.roles import brand_required, creator_required
from app.sponsor import SponsorError, checks, offers, review


def checked_id(id):
    """An id the database cannot hold is a 404, like one that does not
    exist."""
    if not 0 < id <= MAX_ROW_ID:
        abort(404)
    return id


def offer_dict(offer, user):
    """`offer` as `user`, its brand or its creator, may read it. The brand
    reads the text of a post only while it is submitted to it or live, so a
    post that waits for an admin, or that an admin returned, is never shown
    to it, and the offer carries the status it had before the creator
    submitted."""
    as_brand = offer.brand_id == user.id
    hidden = as_brand and offer.status not in ('submitted', 'posted')
    return {
        'id': offer.id, 'campaign_id': offer.campaign_id,
        'role': 'brand' if as_brand else 'creator',
        'brand_id': offer.brand_id, 'creator_id': offer.creator_id,
        'rate_cents': offer.rate_cents,
        'status': offers.shown_status(offer, as_brand),
        'expires_at': stamp(offer.expires_at),
        'responded_at': stamp(offer.responded_at),
        'body': None if hidden else offer.submitted_body,
        'gif_url': None if hidden else offer.submitted_gif_url,
        'change_rounds': offer.change_rounds,
        'change_note': offer.change_note,
        'post_id': offer.post_id,
        'settled_at': stamp(offer.settled_at),
        'created_at': stamp(offer.created_at)}


def review_dict(item, info):
    offer = info['offer']
    verdict = review.verdict_of(item)
    return {
        'review_id': item.id, 'offer_id': offer.id, 'status': item.status,
        'campaign': {'id': info['campaign'].id,
                     'name': info['campaign'].name,
                     'brief': info['campaign'].brief},
        'brand': info['brand'].username,
        'creator': info['creator'].username,
        'body': offer.submitted_body, 'gif_url': offer.submitted_gif_url,
        'check': verdict,
        'check_message': (
            str(checks.UNAVAILABLE) if verdict is None else None),
        'note': item.note, 'reviewer_id': item.reviewer_id,
        'created_at': stamp(item.created_at),
        'decided_at': stamp(item.decided_at)}


def clean_creator_id(value):
    """The creator an offer goes to: a whole number, and one the database
    cannot hold is a creator that does not exist."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise SponsorError(400, _l('creator_id is a whole number.'))
    if not 0 < value <= MAX_ROW_ID:
        raise SponsorError(404, _l('Creator not found.'))
    return value


@bp.route('/offers', methods=['GET'])
@token_auth.login_required
def get_offers():
    """The offers the user sent as a brand or was sent as a creator, newest
    first; `status` and `campaign_id` narrow them down."""
    user = token_auth.current_user()
    status = request.args.get('status')
    campaign_id = request.args.get('campaign_id', type=int)
    query = offers.offers_query(user, status, campaign_id)
    return paged(query, lambda items: [offer_dict(o, user) for o in items],
                 'api.get_offers', status=status, campaign_id=campaign_id)


@bp.route('/offers/<int:id>', methods=['GET'])
@token_auth.login_required
def get_offer(id):
    user = token_auth.current_user()
    return offer_dict(offers.get_for(user, checked_id(id)), user)


@bp.route('/brand/campaigns/<int:id>/offers', methods=['POST'])
@brand_required
def send_offer(id):
    """Offer the creator `creator_id` the campaign's sponsored post at their
    rate. A rate above what the campaign has left is a 409."""
    brand = token_auth.current_user()
    creator_id = clean_creator_id(json_object().get('creator_id'))
    offer = offers.send(brand, checked_id(id), creator_id)
    db.session.commit()
    return offer_dict(offer, brand), 201, {
        'Location': url_for('api.get_offer', id=offer.id)}


@bp.route('/offers/<int:id>/<any(accept,decline):action>', methods=['POST'])
@creator_required
def answer_offer(id, action):
    creator = token_auth.current_user()
    answer = offers.accept if action == 'accept' else offers.decline
    offer = answer(creator, checked_id(id))
    db.session.commit()
    return offer_dict(offer, creator)


@bp.route('/offers/<int:id>/submit', methods=['POST'])
@creator_required
def submit_offer(id):
    """Submit the post {body, gif_url} for an accepted offer. A post that
    misses a required word is a 409. The answer is `submitted` (the brand has
    it) or `in_review` (an admin reads it first)."""
    creator = token_auth.current_user()
    data = json_object()
    offer = offers.submit(creator, checked_id(id), data.get('body'),
                          data.get('gif_url'))
    db.session.commit()
    return offer_dict(offer, creator)


@bp.route('/offers/<int:id>/request-changes', methods=['POST'])
@brand_required
def request_offer_changes(id):
    """Ask for changes to a submitted post with {note}. A third request is a
    409."""
    brand = token_auth.current_user()
    offer = offers.request_changes(brand, checked_id(id),
                                   json_object().get('note'))
    db.session.commit()
    return offer_dict(offer, brand)


@bp.route('/offers/<int:id>/withdraw', methods=['POST'])
@brand_required
def withdraw_offer(id):
    """Take back an offer that is sent, accepted or waits for changes; its rate
    stops being committed. Any other offer is a 409 that names its state."""
    brand = token_auth.current_user()
    offer = offers.withdraw(brand, checked_id(id))
    db.session.commit()
    return offer_dict(offer, brand)


@bp.route('/offers/<int:id>/approve', methods=['POST'])
@brand_required
def approve_offer(id):
    """Approve the submitted post: it is created and the creator is paid."""
    brand = token_auth.current_user()
    offer = offers.approve(brand, checked_id(id))
    db.session.commit()
    index_post(db.session.get(Post, offer.post_id), offer.post_id)
    return offer_dict(offer, brand)


@bp.route('/admin/sponsor-review', methods=['GET'])
@token_auth.login_required
def get_sponsor_reviews():
    """The sponsored posts that wait for an admin, the oldest first; `status`
    (pending, passed, rejected or void) lists the others instead. Each item
    has its own `review_id` and the `offer_id` the decision routes take."""
    require_admin()
    status = request.args.get('status', 'pending')

    def serialize(items):
        info = review.details(items)
        return [review_dict(item, info[item.id]) for item in items]
    return paged(review.queue_query(status), serialize,
                 'api.get_sponsor_reviews', status=status)


@bp.route('/admin/sponsor-review/<int:offer_id>/<any(pass,reject):action>',
          methods=['POST'])
@token_auth.login_required
def decide_sponsor_review(offer_id, action):
    """Pass the post of offer `offer_id` (not the review's own id) on to the
    brand, or reject it back to the creator with an optional {note}; a
    rejection does not use a change round. An admin cannot decide a post of
    their own (403)."""
    admin = require_admin()
    data = json_object() if request.data else {}
    item = review.decide(admin, checked_id(offer_id), action == 'pass',
                         data.get('note'))
    db.session.commit()
    return review_dict(item, review.details([item])[item.id])
