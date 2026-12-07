"""API endpoints for subscriptions.

All of them take the bearer token and are about the caller's own
subscriptions as a subscriber; another user's subscription is a 404. A
CreatorError and a PaymentError are answered by the handler of RetryableError
in app/api/errors.py. A card is only ever named by its token, never by its
number, and no answer carries a token: `card_last4` is all that shows of it.
"""
import sqlalchemy as sa
from flask import request, url_for
from flask_babel import lazy_gettext as _l
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import iso, json_object
from app.creator import CreatorError, subscriptions
from app.models import (
    PaginatedAPIMixin, PaymentMethod, Subscription, Tier, User)
from app.pagination import requested_page

STATUSES = ('active', 'past_due', 'cancelled')


def when(moment):
    return None if moment is None else iso(moment)


def whole_id(data, field):
    value = data.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CreatorError(400, _l('%(field)s must be a whole number.',
                                   field=field))
    return value


def card_token_of(data, required):
    token = data.get('card_token')
    if token is None and not required:
        return None
    if not isinstance(token, str) or not token:
        raise CreatorError(400, _l('card_token must be text.'))
    return token


def subscription_items(subs):
    """The API form of `subs`, with the creators, tiers and cards they name
    read in three queries."""
    creators = {user.id: user for user in db.session.scalars(
        sa.select(User).where(User.id.in_({s.creator_id for s in subs})))}
    tier_ids = ({s.tier_id for s in subs}
                | {s.pending_tier_id for s in subs if s.pending_tier_id})
    tiers = {tier.id: tier for tier in db.session.scalars(
        sa.select(Tier).where(Tier.id.in_(tier_ids)))}
    card_ids = {s.payment_method_id for s in subs if s.payment_method_id}
    last4 = dict(db.session.execute(
        sa.select(PaymentMethod.id, PaymentMethod.last4)
        .where(PaymentMethod.id.in_(card_ids))).all())

    def tier_ref(tier_id):
        if tier_id is None or tier_id not in tiers:
            return None
        return {'id': tier_id, 'name': tiers[tier_id].name}

    return [{
        'id': sub.id,
        'creator': {'id': sub.creator_id,
                    'username': creators[sub.creator_id].username},
        'tier': tier_ref(sub.tier_id),
        'pending_tier': tier_ref(sub.pending_tier_id),
        'status': sub.status,
        'cancel_at_period_end': sub.cancel_at_period_end,
        'price': sub.price_cents // 100,
        'price_cents': sub.price_cents,
        'current_period_start': when(sub.current_period_start),
        'current_period_end': when(sub.current_period_end),
        'grace_until': when(sub.grace_until),
        'cancelled_at': when(sub.cancelled_at),
        'card_last4': last4.get(sub.payment_method_id),
        'created_at': when(sub.created_at),
        '_links': {'self': url_for('api.get_subscription', id=sub.id)},
    } for sub in subs]


def subscription_item(sub):
    return subscription_items([sub])[0]


@bp.route('/subscriptions', methods=['GET'])
@token_auth.login_required
def list_subscriptions():
    """The caller's subscriptions, newest first, optionally of one `status`."""
    user = token_auth.current_user()
    status = request.args.get('status') or None
    if status is not None and status not in STATUSES:
        raise CreatorError(400, _l('status must be one of: %(statuses)s.',
                                   statuses=', '.join(STATUSES)))
    page = requested_page()
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    query = sa.select(Subscription).where(
        Subscription.subscriber_id == user.id)
    filters = {}
    if status is not None:
        query = query.where(Subscription.status == status)
        filters['status'] = status
    query = query.order_by(Subscription.created_at.desc(),
                           Subscription.id.desc())
    resources = db.paginate(query, page=page, per_page=per_page,
                            error_out=False)
    return PaginatedAPIMixin.collection_dict(
        resources, subscription_items(resources.items), page, per_page,
        'api.list_subscriptions', **filters)


@bp.route('/subscriptions', methods=['POST'])
@token_auth.login_required
def create_subscription():
    """Subscribe: {creator_id, tier_id, card_token}. 201 with the subscription;
    a declined card is a 402 and creates nothing; a second subscription to the
    same creator is a 409."""
    data = json_object()
    sub = subscriptions.subscribe(
        token_auth.current_user(), whole_id(data, 'creator_id'),
        whole_id(data, 'tier_id'), card_token_of(data, required=True))
    return subscription_item(sub), 201


@bp.route('/subscriptions/<int:id>', methods=['GET'])
@token_auth.login_required
def get_subscription(id):
    return subscription_item(
        subscriptions.get_own(token_auth.current_user(), id))


@bp.route('/subscriptions/<int:id>', methods=['PUT'])
@token_auth.login_required
def change_subscription_tier(id):
    """Change tier: {tier_id} and optionally {card_token} to pay the prorated
    difference of an upgrade with (a 400 with a downgrade, which is paid with
    the card on file at the renewal). The optional Idempotency-Key header
    makes the charge a replay only when the first try did not commit (a crash
    between the charge and the commit): after a change that went through, a
    repeat is a 409 'You are already on this tier.' and charges nothing. A
    downgrade shows as `pending_tier` until the next renewal."""
    subscriptions.check_id(id)
    data = json_object()
    sub = subscriptions.change_tier(
        token_auth.current_user(), id, whole_id(data, 'tier_id'),
        card_token_of(data, required=False),
        idem_key=request.headers.get('Idempotency-Key'))
    return subscription_item(sub)


@bp.route('/subscriptions/<int:id>', methods=['DELETE'])
@token_auth.login_required
def cancel_subscription(id):
    """Cancel at the end of the paid period (`cancel_at_period_end`); a past
    due subscription ends at once. Answers with the subscription."""
    return subscription_item(
        subscriptions.cancel(token_auth.current_user(), id))


@bp.route('/subscriptions/<int:id>/retry', methods=['POST'])
@token_auth.login_required
def retry_subscription(id):
    """Pay an overdue period with the card {card_token}; the subscription is
    active again, or a 402 leaves it past due. An active subscription whose
    latest paid period was paid with that card answers 200 with the
    subscription and charges nothing: a repeat of a retry that worked, or the
    same call on a healthy subscription with the card it already pays with."""
    subscriptions.check_id(id)
    data = json_object()
    sub = subscriptions.retry(token_auth.current_user(), id,
                              card_token_of(data, required=True))
    return subscription_item(sub)
