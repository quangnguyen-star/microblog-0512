"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp
from app.api.bookmarks import MAX_POST_ID


@bp.route('/out/<int:post_id>/<int:n>')
def out(post_id, n):
    if not 0 < post_id <= MAX_POST_ID:
        abort(404)
    abort(501)
