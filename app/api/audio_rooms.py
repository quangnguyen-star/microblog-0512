"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp
from app.api.bookmarks import MAX_POST_ID


@bp.route('/audio-rooms', methods=['GET', 'POST'])
def audio_rooms():
    abort(501)


@bp.route('/audio-rooms/<int:id>')
def get_audio_room(id):
    if not 0 < id <= MAX_POST_ID:
        abort(404)
    abort(501)


@bp.route('/audio-rooms/<int:id>/interest', methods=['POST', 'DELETE'])
def audio_room_interest(id):
    if not 0 < id <= MAX_POST_ID:
        abort(404)
    abort(501)
