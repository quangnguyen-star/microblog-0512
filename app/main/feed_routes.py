"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp


@bp.route('/for-you')
def for_you():
    abort(501)
