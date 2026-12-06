"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/articles/<int:id>/stats')
def article_stats(id):
    abort(501)
