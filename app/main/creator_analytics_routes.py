"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp


@bp.route('/creator/analytics')
def creator_analytics():
    abort(501)
