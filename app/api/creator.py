"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/me/tiers', methods=['GET', 'PUT'])
def my_tiers():
    abort(501)


@bp.route('/me/tiers/help', methods=['POST'])
def tier_help():
    abort(501)
