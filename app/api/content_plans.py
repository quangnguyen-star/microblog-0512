"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/content-plans')
def list_content_plans():
    abort(501)
