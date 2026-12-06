"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/payments/cards', methods=['POST'])
def add_card():
    abort(501)
