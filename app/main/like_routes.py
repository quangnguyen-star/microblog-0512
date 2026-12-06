"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp


@bp.route('/post/<int:post_id>/like', methods=['POST'])
def like_post(post_id):
    abort(501)
