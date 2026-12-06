"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/me/exports', methods=['GET', 'POST'])
def my_exports():
    abort(501)
