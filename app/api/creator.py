"""API endpoints for Creator mode, tiers and the tier writing helper."""
from flask_babel import lazy_gettext as _l
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import iso, json_object
from app.creator import CreatorError, helper, profile, tiers
from app.roles import creator_required


def profile_item(user):
    data = profile.profile_of(user)
    terms_at = data['terms_at']
    data['terms_at'] = None if terms_at is None else iso(terms_at)
    return data


def tier_item(tier):
    pending = tier.pending_price_cents
    return {
        'id': tier.id,
        'name': tier.name,
        'description': tier.description,
        'price': tier.price_cents // 100,
        'price_cents': tier.price_cents,
        'pending_price': None if pending is None else pending // 100,
        'pending_price_cents': pending,
        'pending_from': (None if tier.pending_from is None
                         else iso(tier.pending_from)),
        'perks': tiers.tier_perks(tier),
        'position': tier.position,
    }


def changed_fields(data):
    """The tier fields `data` names, as the keyword arguments of
    update_tier. A key that is not a tier field is a 400 that names it, so a
    misspelt `prise` is never taken for an edit that changed nothing."""
    unknown = sorted(set(data) - set(tiers.FIELDS))
    if unknown:
        raise CreatorError(
            400, _l('There is no tier field called %(field)s.',
                    field=unknown[0]))
    return dict(data)


@bp.route('/me/creator', methods=['GET'])
@token_auth.login_required
def get_creator_profile():
    return profile_item(token_auth.current_user())


@bp.route('/me/creator', methods=['PUT'])
@token_auth.login_required
def put_creator_profile():
    data = json_object()
    user = token_auth.current_user()
    profile.update_profile(user, is_creator=data.get('is_creator'),
                           accept_terms=data.get('accept_terms'))
    return profile_item(user)


@bp.route('/me/tiers', methods=['GET'])
@creator_required
def my_tiers():
    creator = token_auth.current_user()
    return {'items': [tier_item(tier) for tier in tiers.tiers_of(creator)],
            'max_tiers': tiers.MAX_TIERS}


@bp.route('/me/tiers', methods=['POST'])
@creator_required
def create_tier():
    data = json_object()
    tier = tiers.create_tier(
        token_auth.current_user(), data.get('name'), data.get('price'),
        description=data.get('description'), perks=data.get('perks'))
    return tier_item(tier), 201


@bp.route('/me/tiers/<int:id>', methods=['PUT'])
@creator_required
def update_tier(id):
    data = json_object()
    tier = tiers.update_tier(token_auth.current_user(), id,
                             **changed_fields(data))
    return tier_item(tier)


@bp.route('/me/tiers/<int:id>', methods=['DELETE'])
@creator_required
def delete_tier(id):
    tiers.delete_tier(token_auth.current_user(), id)
    return '', 204


@bp.route('/me/tiers/help', methods=['POST'])
@creator_required
def tier_help():
    data = json_object()
    return helper.suggest(token_auth.current_user(), perks=data.get('perks'),
                          bullets=data.get('bullets'))
