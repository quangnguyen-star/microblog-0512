"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp
from app.api.bookmarks import MAX_POST_ID


@bp.route('/subscriptions', methods=['GET', 'POST'])
def subscriptions():
    abort(501)


@bp.route('/subscriptions/<int:id>/retry', methods=['POST'])
def retry_subscription(id):
    if not 0 < id <= MAX_POST_ID:
        abort(404)
    abort(501)
