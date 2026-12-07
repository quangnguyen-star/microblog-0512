"""API endpoints for the account suggestions of a list: ask for up to ten
accounts to add (owner only), or read the "Popular with members" fallback
without asking. Nothing here adds an account to the list."""
from flask import request
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import json_object
from app.lists import lists as list_service
from app.lists import suggest as suggest_service


def suggestions_json(result):
    """The answer as JSON. The lazy label and message are made into text here,
    which a request can do."""
    return {
        'items': [{'id': account_id, 'username': username}
                  for account_id, username in result.items],
        'source': result.source,
        'label': None if result.label is None else str(result.label),
        'unavailable': result.unavailable,
        'message': (str(suggest_service.UNAVAILABLE)
                    if result.unavailable else None),
        'requests_left': result.requests_left,
    }


@bp.route('/lists/<int:id>/suggestions', methods=['GET'])
@token_auth.login_required
def get_list_suggestions(id):
    user = token_auth.current_user()
    user_list = list_service.get_owned_list(id, user)
    return suggestions_json(suggest_service.overview(user_list, user))


@bp.route('/lists/<int:id>/suggestions', methods=['POST'])
@bp.route('/lists/<int:id>/suggest', methods=['POST'])
@token_auth.login_required
def list_suggestions(id):
    user = token_auth.current_user()
    user_list = list_service.get_owned_list(id, user)
    if request.get_data():
        json_object()
    return suggestions_json(suggest_service.suggest(user_list, user))
