"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/brand/apply', methods=['POST'])
def apply_brand():
    abort(501)
