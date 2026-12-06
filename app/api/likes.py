"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/posts/<int:id>/like', methods=['POST'])
def like_post(id):
    abort(501)
