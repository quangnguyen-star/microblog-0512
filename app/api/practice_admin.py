"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/practice/quota')
def practice_quota():
    abort(501)
