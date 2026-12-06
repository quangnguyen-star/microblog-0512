"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/me/analytics')
def my_analytics():
    abort(501)
