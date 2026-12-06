"""API endpoints for audio rooms.

Every answer about a room is the same detail: the room, who is in it with
their roles and mute flags, the raised hands and the viewer's own place. A
RoomError is answered by the handler of RetryableError in app/api/errors.py.
"""
import json
import re
from flask import request, url_for
import sqlalchemy as sa
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import iso
from app.models import User
from app.pagination import requested_page
from app.rooms import RoomError, service
from app.rooms.rules import STATUSES

# A whole number of at most 19 digits: no sign but a minus, no spaces and only
# the ASCII digits, so that int() cannot fail or be made to work for long.
USER_ID_ARGUMENT = re.compile(r'-?[0-9]{1,19}')


def user_ref(user):
    return {'id': user.id, 'username': user.username}


def when(moment):
    return iso(moment) if moment is not None else None


def json_object():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise RoomError(400, 'the body must be a JSON object')
    return data


def user_id_of(data):
    user_id = data.get('user_id')
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        raise RoomError(400, 'user_id must be an integer')
    return user_id


def user_id_argument(text):
    """The user id in the query string, or the 400 for text that is not a whole
    number."""
    if USER_ID_ARGUMENT.fullmatch(text) is None:
        raise RoomError(400, 'user_id must be an integer')
    return int(text)


def room_item(room, host, counts):
    return {
        'id': room.id,
        'title': room.title,
        'tags': json.loads(room.tags_json),
        'audience': room.audience,
        'status': room.status,
        'starts_at': when(room.starts_at),
        'started_at': when(room.started_at),
        'ended_at': when(room.ended_at),
        'cancelled_at': when(room.cancelled_at),
        'end_reason': room.end_reason,
        'host': user_ref(host),
        'counts': counts,
        '_links': {'self': url_for('api.get_audio_room', id=room.id)}
    }


def room_detail(room, viewer):
    """The room with its members: the active ones, stage first, each with
    role, mute flag and whether their hand is up; `hands` has the raised ones
    in the order they went up."""
    item = room_item(room, db.session.get(User, room.host_id),
                     service.counts_for([room.id])[room.id])
    pairs = service.members_of(room)
    item['members'] = [
        {'user': user_ref(user), 'role': member.role, 'muted': member.muted,
         'hand_raised': member.hand_raised_at is not None}
        for member, user in pairs]
    raised = sorted((pair for pair in pairs
                     if pair[0].hand_raised_at is not None),
                    key=lambda pair: (pair[0].hand_raised_at, pair[0].id))
    item['hands'] = [
        {'user': user_ref(user), 'raised_at': when(member.hand_raised_at)}
        for member, user in raised]
    mine = next((member for member, user in pairs
                 if user.id == viewer.id), None)
    item['my_role'] = mine.role if mine else None
    item['my_hand_raised'] = bool(mine and mine.hand_raised_at)
    item['interested'] = service.is_interested(viewer, room)
    return item


def answer(viewer, room_id, status=200):
    return room_detail(service.get_room_for(viewer, room_id), viewer), status


def list_rooms(viewer):
    status = request.args.get('status') or None
    if status is not None and status not in STATUSES:
        raise RoomError(400, 'status must be one of: ' + ', '.join(STATUSES))
    page = requested_page()
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    resources = db.paginate(service.visible_rooms_query(viewer, status),
                            page=page, per_page=per_page, error_out=False)
    rooms = resources.items
    hosts = {user.id: user for user in db.session.scalars(
        sa.select(User).where(
            User.id.in_(sorted({r.host_id for r in rooms}))))}
    counts = service.counts_for([room.id for room in rooms])
    filters = {'status': status} if status else {}

    def link(number):
        return url_for('api.audio_rooms', page=number, per_page=per_page,
                       **filters)

    return {
        'items': [room_item(room, hosts[room.host_id], counts[room.id])
                  for room in rooms],
        '_meta': {
            'page': page,
            'per_page': per_page,
            'total_pages': resources.pages,
            'total_items': resources.total
        },
        '_links': {
            'self': link(page),
            'next': link(page + 1) if resources.has_next else None,
            'prev': link(page - 1) if resources.has_prev else None
        }
    }


def create_room(host):
    """Schedule a room with `starts_at`, or open one at once with `start_now`
    set to true. Asking for neither is a 400, so that a missing field does not
    tell all the host's followers that a room is live."""
    data = json_object()
    start_now = data.get('start_now', False)
    if not isinstance(start_now, bool):
        raise RoomError(400, 'start_now must be true or false')
    starts_at = data.get('starts_at')
    if start_now == (starts_at is not None):
        raise RoomError(400, 'send either starts_at or start_now: true')
    if start_now:
        room = service.start_room_now(
            host, data.get('title'), data.get('tags'), data.get('audience'))
    else:
        room = service.schedule_room(
            host, data.get('title'), data.get('tags'), starts_at,
            data.get('audience'))
    return answer(host, room.id, 201)


@bp.route('/audio-rooms', methods=['GET', 'POST'])
@token_auth.login_required
def audio_rooms():
    viewer = token_auth.current_user()
    if request.method == 'POST':
        return create_room(viewer)
    return list_rooms(viewer)


@bp.route('/audio-rooms/<int:id>')
@token_auth.login_required
def get_audio_room(id):
    viewer = token_auth.current_user()
    return room_detail(service.visit_room(viewer, id), viewer)


@bp.route('/audio-rooms/<int:id>/start', methods=['POST'])
@token_auth.login_required
def start_audio_room(id):
    viewer = token_auth.current_user()
    service.start_room(viewer, id)
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/end', methods=['POST'])
@token_auth.login_required
def end_audio_room(id):
    viewer = token_auth.current_user()
    service.end_room(viewer, id)
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/cancel', methods=['POST'])
@token_auth.login_required
def cancel_audio_room(id):
    viewer = token_auth.current_user()
    service.cancel_room(viewer, id)
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/join', methods=['POST'])
@token_auth.login_required
def join_audio_room(id):
    viewer = token_auth.current_user()
    service.join_room(viewer, id)
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/leave', methods=['POST'])
@token_auth.login_required
def leave_audio_room(id):
    """Leave the room. The detail when the caller can still see the room, and
    otherwise only `{id, left}`, which tells nothing about it."""
    viewer = token_auth.current_user()
    service.leave_room(viewer, id)
    room = service.visible_room(viewer, id)
    if room is None:
        return {'id': id, 'left': True}
    return room_detail(room, viewer)


@bp.route('/audio-rooms/<int:id>/hand', methods=['POST'])
@token_auth.login_required
def raise_audio_room_hand(id):
    viewer = token_auth.current_user()
    service.raise_hand(viewer, id)
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/hand', methods=['DELETE'])
@token_auth.login_required
def lower_audio_room_hand(id):
    """Lower the viewer's own hand, or, for the host or a co-host, the hand of
    the user in `user_id` (a query parameter or a JSON field)."""
    viewer = token_auth.current_user()
    user_id = request.args.get('user_id')
    if user_id is not None:
        user_id = user_id_argument(user_id)
    else:
        data = request.get_json(silent=True)
        if isinstance(data, dict) and data.get('user_id') is not None:
            user_id = user_id_of(data)
    service.lower_hand(viewer, id, user_id)
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/invite', methods=['POST'])
@token_auth.login_required
def invite_to_audio_room(id):
    viewer = token_auth.current_user()
    data = json_object()
    service.invite(viewer, id, user_id_of(data), data.get('role'))
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/mute', methods=['POST'])
@token_auth.login_required
def mute_in_audio_room(id):
    viewer = token_auth.current_user()
    service.set_muted(viewer, id, user_id_of(json_object()), True)
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/unmute', methods=['POST'])
@token_auth.login_required
def unmute_in_audio_room(id):
    viewer = token_auth.current_user()
    service.set_muted(viewer, id, user_id_of(json_object()), False)
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/move-to-listener', methods=['POST'])
@token_auth.login_required
def move_to_audio_room_listeners(id):
    viewer = token_auth.current_user()
    service.move_to_listener(viewer, id, user_id_of(json_object()))
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/remove', methods=['POST'])
@token_auth.login_required
def remove_from_audio_room(id):
    viewer = token_auth.current_user()
    service.remove_member(viewer, id, user_id_of(json_object()))
    return answer(viewer, id)


@bp.route('/audio-rooms/<int:id>/interest', methods=['POST', 'DELETE'])
@token_auth.login_required
def audio_room_interest(id):
    viewer = token_auth.current_user()
    if request.method == 'POST':
        interested = service.add_interest(viewer, id)
    else:
        interested = service.remove_interest(viewer, id)
    return {'interested': interested}
