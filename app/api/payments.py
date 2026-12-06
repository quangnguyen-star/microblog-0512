"""API endpoints for payments."""
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import iso, json_object
from app.payments import cards


def card_dict(card):
    return {'id': card.id, 'token': card.token, 'last4': card.last4,
            'created_at': iso(card.created_at)}


@bp.route('/payments/cards', methods=['POST'])
@token_auth.login_required
def add_card():
    """Add a card from {number, exp_month, exp_year, cvc}. The number is read
    once, by the provider, and kept nowhere: the answer carries the token and
    the last four digits only."""
    data = json_object()
    card = cards.add_card(
        token_auth.current_user(), data.get('number'),
        data.get('exp_month'), data.get('exp_year'), data.get('cvc'))
    db.session.commit()
    return card_dict(card), 201
