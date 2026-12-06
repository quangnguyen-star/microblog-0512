"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp


@bp.route('/moderation/lists')
def moderation_lists():
    abort(501)
