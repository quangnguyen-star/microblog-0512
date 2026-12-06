"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp


@bp.route('/posts/<int:id>/translate', methods=['POST'])
def translate_post(id):
    abort(501)
