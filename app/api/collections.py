"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/collections', methods=['GET', 'POST'])
def collections():
    abort(501)
