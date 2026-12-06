"""Routes answer 501 until their card fills them in."""
from flask import abort
from app.main import bp


@bp.route('/trending')
def trending():
    abort(501)


@bp.route('/tag/<name>')
def tag_page(name):
    abort(501)
