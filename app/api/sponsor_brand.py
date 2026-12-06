"""API endpoints for brands, campaigns, the creator marketplace and topics."""
import json
from flask import abort, request, url_for
from app import db
from app.api import bp
from app.api.admin_ai import require_admin
from app.api.auth import token_auth
from app.api.bookmarks import MAX_POST_ID
from app.api.moderation import iso, json_object
from app.models import PaginatedAPIMixin
from app.pagination import requested_page
from app.roles import brand_required, creator_required
from app.sponsor import brands, budget, campaigns, market, topics


def checked_id(id):
    if not 0 < id <= MAX_POST_ID:
        abort(404)
    return id


def stamp(moment):
    return iso(moment) if moment else None


def brand_dict(user):
    return {'id': user.id, 'username': user.username,
            'brand_status': user.brand_status,
            'brand_name': user.brand_name}


def marketplace_dict(profile):
    return {'enabled': bool(profile and profile.enabled),
            'rate_cents': profile.rate_cents if profile else None,
            'topics': market.profile_topics(profile)}


def campaign_dict(campaign):
    return {
        'id': campaign.id, 'name': campaign.name, 'brief': campaign.brief,
        'topics': json.loads(campaign.topics_json),
        'required_words': json.loads(campaign.required_words_json),
        'status': campaign.status,
        'budget_cents': campaign.budget_cents,
        'daily_cap_cents': campaign.daily_cap_cents,
        'starts_on': campaign.starts_on.isoformat(),
        'ends_on': campaign.ends_on.isoformat(),
        'reserved_cents': campaign.reserved_cents,
        'spent_cents': campaign.spent_cents,
        'settled_cents': campaign.settled_cents,
        'returned_cents': campaign.returned_cents,
        'launched_at': stamp(campaign.launched_at),
        'paused_at': stamp(campaign.paused_at),
        'cancelled_at': stamp(campaign.cancelled_at),
        'completed_at': stamp(campaign.completed_at),
        'created_at': stamp(campaign.created_at)}


def paged(query, serialize, endpoint, **link_args):
    """The items/_meta/_links shape of a query, paged by the request."""
    page = requested_page()
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    resources = db.paginate(query, page=page, per_page=per_page,
                            error_out=False)
    return PaginatedAPIMixin.collection_dict(
        resources, serialize(resources.items), page, per_page, endpoint,
        **link_args)


@bp.route('/brand', methods=['GET'])
@token_auth.login_required
def get_brand():
    user = token_auth.current_user()
    return {**brand_dict(user), 'balance_cents': budget.balance(user)}


@bp.route('/brand/apply', methods=['POST'])
@token_auth.login_required
def apply_brand():
    data = json_object()
    user = brands.apply(token_auth.current_user(), data.get('brand_name'))
    db.session.commit()
    return brand_dict(user)


@bp.route('/admin/brands/<int:id>/approve', methods=['POST'])
@token_auth.login_required
def approve_brand(id):
    admin = require_admin()
    brand = brands.approve(admin, checked_id(id))
    db.session.commit()
    return brand_dict(brand)


@bp.route('/admin/brands/<int:id>/reject', methods=['POST'])
@token_auth.login_required
def reject_brand(id):
    admin = require_admin()
    brand = brands.reject(admin, checked_id(id))
    db.session.commit()
    return brand_dict(brand)


@bp.route('/brand/topup', methods=['POST'])
@brand_required
def topup_brand():
    """Add {amount_cents} to the brand's balance by charging the card
    {card_token}. An Idempotency-Key header (or an `idempotency_key` in the
    body) is required, a 400 without one: a repeat of the request with the
    same key charges once, and a second top-up sends a new key."""
    data = json_object()
    cents = data.get('amount_cents')
    key = request.headers.get('Idempotency-Key')
    if key is None:
        key = data.get('idempotency_key')
    balance = budget.topup(token_auth.current_user(), cents,
                           data.get('card_token'), key)
    db.session.commit()
    return {'amount_cents': cents, 'balance_cents': balance}, 201


@bp.route('/me/marketplace', methods=['GET'])
@creator_required
def get_marketplace():
    return marketplace_dict(market.profile_of(token_auth.current_user()))


@bp.route('/me/marketplace', methods=['PUT'])
@creator_required
def put_marketplace():
    profile = market.save_profile(token_auth.current_user(), json_object())
    db.session.commit()
    return marketplace_dict(profile)


@bp.route('/me/topics', methods=['GET'])
@token_auth.login_required
def get_topics():
    return {'topics': topics.user_topics(token_auth.current_user()),
            'available': list(topics.TOPICS)}


@bp.route('/me/topics', methods=['PUT'])
@token_auth.login_required
def put_topics():
    chosen = topics.set_user_topics(token_auth.current_user(),
                                    json_object().get('topics'))
    db.session.commit()
    return {'topics': chosen, 'available': list(topics.TOPICS)}


@bp.route('/brand/creators', methods=['GET'])
@brand_required
def get_creators():
    """The opted-in creators, optionally those with any of the `topic`
    parameters (repeated or comma-separated)."""
    brand = token_auth.current_user()
    names = [name for value in request.args.getlist('topic')
             for name in value.split(',') if name]
    chosen = topics.clean_topics(names)

    def serialize(users):
        profiles = market.profiles_of(users)
        return [market.creator_dict(user, profiles[user.id])
                for user in users]
    return paged(market.creators_query(chosen, brand.id), serialize,
                 'api.get_creators', topic=chosen or None)


@bp.route('/brand/campaigns', methods=['GET'])
@brand_required
def get_campaigns():
    status = request.args.get('status')
    query = campaigns.campaigns_query(token_auth.current_user(), status)
    return paged(query, lambda items: [campaign_dict(c) for c in items],
                 'api.get_campaigns', status=status)


@bp.route('/brand/campaigns', methods=['POST'])
@brand_required
def create_campaign():
    campaign = campaigns.create(token_auth.current_user(), json_object())
    db.session.commit()
    return campaign_dict(campaign), 201, {
        'Location': url_for('api.get_campaign', id=campaign.id)}


@bp.route('/brand/campaigns/<int:id>', methods=['GET'])
@brand_required
def get_campaign(id):
    campaign = campaigns.get_for_brand(token_auth.current_user(),
                                       checked_id(id))
    return campaign_dict(campaign)


@bp.route('/brand/campaigns/<int:id>', methods=['PUT'])
@brand_required
def put_campaign(id):
    campaign = campaigns.update(token_auth.current_user(), checked_id(id),
                                json_object())
    db.session.commit()
    return campaign_dict(campaign)


@bp.route('/brand/campaigns/<int:id>', methods=['DELETE'])
@brand_required
def delete_campaign(id):
    """Delete a draft campaign. Any other state is a 409 that names it."""
    campaigns.delete(token_auth.current_user(), checked_id(id))
    db.session.commit()
    return '', 204


@bp.route('/brand/campaigns/<int:id>/<any(launch,pause,resume,cancel):action>',
          methods=['POST'])
@brand_required
def move_campaign(id, action):
    """Launch, pause, resume or cancel a campaign (a draft may be cancelled
    too). A move the state table does not allow is a 409 that names the state
    the campaign is in."""
    moves = {'launch': campaigns.launch_campaign, 'pause': campaigns.pause,
             'resume': campaigns.resume, 'cancel': campaigns.cancel}
    campaign = moves[action](token_auth.current_user(), checked_id(id))
    db.session.commit()
    return campaign_dict(campaign)
