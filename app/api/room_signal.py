"""API endpoints for the WebRTC signalling of an audio room.

`GET /api/audio-rooms/<id>/signal?since=` returns the caller's messages with
an id above `since` and the caller's join token; `POST` sends one. A call can
present the join token in the `X-Room-Token` header (a POST also in a `token`
field), and one that presents a token that is not the caller's is a 403, as is
every call about a room that has ended. Too many messages are a 429 with a
Retry-After, through the handler of RetryableError.
"""
import json
from flask import request
from app.api import bp
from app.api.audio_rooms import when
from app.api.auth import token_auth
from app.api.room_chat import json_object, number_argument
from app.models import AudioRoomSignal
from app.rooms import signal


def signal_item(message):
    return {'id': message.id, 'from_user_id': message.from_user_id,
            'to_user_id': message.to_user_id, 'kind': message.kind,
            'payload': json.loads(message.payload),
            'created_at': when(message.created_at)}


def read_messages(viewer, id):
    since = number_argument('since', 0)
    messages, token = signal.poll(
        viewer, id, since, request.headers.get('X-Room-Token'))
    return {'token': token,
            'items': [signal_item(message) for message in messages],
            'last_id': (messages[-1].id if messages
                        else signal.clamp_id(AudioRoomSignal, since))}


def send_message(viewer, id):
    data = json_object()
    presented = request.headers.get('X-Room-Token')
    if presented is None:
        presented = data.get('token')
    message = signal.send(viewer, id, data.get('kind'), data.get('payload'),
                          data.get('to_user_id'), presented)
    return signal_item(message), 201


@bp.route('/audio-rooms/<int:id>/signal', methods=['GET', 'POST'])
@token_auth.login_required
def audio_room_signal(id):
    viewer = token_auth.current_user()
    if request.method == 'POST':
        return send_message(viewer, id)
    return read_messages(viewer, id)
