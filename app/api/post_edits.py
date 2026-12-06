"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/posts/<int:id>/edits')
def list_post_edits(id):
    abort(501)
