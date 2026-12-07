"""API endpoints for the chat and the recap of an audio room.

A chat line is `{id, user {id, username}, body, created_at}`. Every refusal is
a RoomError, which the handler of RetryableError in app/api/errors.py answers
(a 429 carries its Retry-After).
"""
import re
from flask import current_app, request
from app.api import bp
from app.api.audio_rooms import user_ref, when
from app.api.auth import token_auth
from app.models import AudioRoomChat
from app.rooms import RoomError, chat, recap, signal

# A whole number of at most 19 digits, as in app/api/audio_rooms.py.
NUMBER_ARGUMENT = re.compile(r'[0-9]{1,19}')


def json_object():
    """The JSON object in the body, or the 400. A body nested too deeply to
    parse is a 400 too, not an error."""
    try:
        data = request.get_json(silent=True)
    except RecursionError:
        data = None
    if not isinstance(data, dict):
        raise RoomError(400, 'the body must be a JSON object')
    return data


def line_item(line, author):
    return {'id': line.id, 'user': user_ref(author), 'body': line.body,
            'created_at': when(line.created_at)}


def number_argument(name, default=None):
    """The whole number in the query string argument `name`, `default` when
    there is none, or the 400 for text that is not a whole number."""
    text = request.args.get(name)
    if text is None:
        return default
    if NUMBER_ARGUMENT.fullmatch(text) is None:
        raise RoomError(400, '%s must be a whole number' % name)
    return int(text)


def list_lines(viewer, id):
    """The chat, oldest first: the last `limit` lines (50 by default, 100 at
    most), or the lines after the id `since`. `last_id` is the id to ask
    after next: the newest line returned, else `since` (no higher than the
    newest line there is)."""
    since = number_argument('since')
    limit = number_argument('limit', chat.LIST_DEFAULT)
    pairs = chat.lines_of(viewer, id, since, limit)
    items = [line_item(line, author) for line, author in pairs]
    return {'items': items,
            'last_id': (items[-1]['id'] if items
                        else signal.clamp_id(AudioRoomChat, since or 0))}


def add_line(viewer, id):
    line = chat.post_line(viewer, id, json_object().get('body'))
    return line_item(line, viewer), 201


@bp.route('/audio-rooms/<int:id>/chat', methods=['GET', 'POST'])
@token_auth.login_required
def audio_room_chat(id):
    viewer = token_auth.current_user()
    if request.method == 'POST':
        return add_line(viewer, id)
    return list_lines(viewer, id)


@bp.route('/audio-rooms/<int:id>/chat/<int:line_id>', methods=['DELETE'])
@token_auth.login_required
def delete_audio_room_chat_line(id, line_id):
    line = chat.delete_line(token_auth.current_user(), id, line_id)
    return {'id': line.id, 'deleted': True}


def recap_item(view):
    return {'status': view['status'], 'summary': view['summary'],
            'topics': view['topics'], 'post_id': view['post_id'],
            'generated_at': when(view['generated_at'])}


@bp.route('/audio-rooms/<int:id>/recap')
@token_auth.login_required
def get_audio_room_recap(id):
    return recap_item(recap.get_recap(token_auth.current_user(), id))


@bp.route('/audio-rooms/<int:id>/recap-post', methods=['POST'])
@token_auth.login_required
def post_audio_room_recap(id):
    """Post about an ended room as its host: `{text}` is the short text in
    front of the address of the ended page (one made from the title of a
    public room when there is none). The room's recap must be settled. The
    address is on PUBLIC_BASE_URL, or on the address of this request when
    that is not set."""
    viewer = token_auth.current_user()
    data = json_object() if request.data else {}
    base_url = current_app.config.get('PUBLIC_BASE_URL') or request.host_url
    post = recap.post_recap(viewer, id, base_url, data.get('text'))
    return {'post_id': post.id, 'body': post.body}, 201
