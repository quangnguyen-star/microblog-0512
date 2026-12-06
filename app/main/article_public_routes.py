"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp


@bp.route('/article/<slug>')
def article_page(slug):
    abort(501)
