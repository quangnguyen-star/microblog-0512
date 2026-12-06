"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/feed/for-you')
def for_you_feed():
    abort(501)
