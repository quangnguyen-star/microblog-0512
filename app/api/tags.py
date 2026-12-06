"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/tags/<name>/posts')
def tag_posts(name):
    abort(501)
