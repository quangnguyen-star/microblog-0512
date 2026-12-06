"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp


@bp.route('/creator')
def creator():
    abort(501)
