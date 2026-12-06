"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp
from app.api.bookmarks import MAX_POST_ID


@bp.route('/audio-rooms/<int:id>/signal', methods=['GET', 'POST'])
def audio_room_signal(id):
    if not 0 < id <= MAX_POST_ID:
        abort(404)
    abort(501)
