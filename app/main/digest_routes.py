"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp


@bp.route('/d/<token>/<int:n>')
def digest_click(token, n):
    abort(501)
