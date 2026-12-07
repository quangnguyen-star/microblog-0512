"""API endpoints for practice interview rooms: open one, read it, answer its
open question, finish it, read its report, share and unshare the report, and
the caller's own Practice page.

Every endpoint is the owner's: a room that does not exist, an id past the
database integer range and someone else's room (an administrator's too) are
the same 404, and no endpoint shows answer text to anyone but the owner.
Errors of the practice services come back through the RetryableError handler
as {"error": <status text>, "message": <the service's message>}, with
Retry-After on a 429: 409 for a move the room's state does not allow, and the
quota message when the month is used up.

Gemini takes 30 to 50 seconds for each call, and opening a room or answering
makes up to three, so POST /rooms and POST /rooms/<id>/answer can take over a
minute (the server stops asking after 75 seconds): a client has to wait for
them longer than that.
"""
from flask import request
from flask_babel import lazy_gettext as _l
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import json_object
from app.feed.serialize import iso_z
from app.practice import OK, OPEN_STATUSES, PracticeError, rooms, share
from app.practice.bank import DEFAULT_LANGUAGE
from app.practice.interview import pending_question, quick_seconds_left, \
    turns_of
from app.practice.report import get_report
from app.practice.summary import practice_summary


def plain(value):
    """`value` with every lazy message turned into text: this request can
    translate them, and the JSON encoder cannot."""
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def turn_dict(turn):
    return {
        'number': turn.number,
        'speaker': turn.speaker,
        'text': turn.text,
        'skill': turn.skill,
        'question_index': turn.question_index,
        'follow_up': turn.follow_up,
        'quick': turn.quick,
        'asked_at': iso_z(turn.asked_at),
    }


def question_dict(turn):
    """The question to answer now. `seconds_left` is the clock of a quick
    question (60 seconds, 0 once they are used up), null for one with no
    clock."""
    return {
        'number': turn.number,
        'text': turn.text,
        'skill': turn.skill,
        'question_index': turn.question_index,
        'follow_up': turn.follow_up,
        'quick': turn.quick,
        'seconds_left': quick_seconds_left(turn),
        'asked_at': iso_z(turn.asked_at),
    }


def room_dict(room):
    """A room as its owner reads it: its settings and state, `question` (the
    open question, null when there is none), `working` (true while the room
    is open and the interviewer has not asked the next question yet: read
    the room again in a few seconds), `message` (why a room that is not open
    takes no answers) and every turn so far."""
    is_open = room.status in OPEN_STATUSES
    question = pending_question(room)
    return {
        'id': room.id,
        'role': room.role,
        'level': room.level,
        'skills': rooms.skills_of(room),
        'language': room.language,
        'length': rooms.question_count(room),
        'status': room.status,
        'source': room.source,
        'created_at': iso_z(room.created_at),
        'last_activity_at': iso_z(room.last_activity_at),
        'completed_at': iso_z(room.completed_at),
        'question': None if question is None else question_dict(question),
        'working': is_open and question is None,
        'message': None if is_open else plain(rooms.closed_message(room)),
        'turns': [turn_dict(turn) for turn in turns_of(room)],
    }


@bp.route('/rooms', methods=['GET'])
@token_auth.login_required
def list_practice_rooms():
    user = token_auth.current_user()
    return {'items': plain(practice_summary(user)['rooms'])}


@bp.route('/rooms', methods=['POST'])
@token_auth.login_required
def create_practice_room():
    user = token_auth.current_user()
    data = json_object()
    room = rooms.create_room(
        user, data.get('role'), data.get('level'), data.get('skills'),
        data.get('language', DEFAULT_LANGUAGE), data.get('length'))
    return room_dict(room), 201


@bp.route('/rooms/<int:id>', methods=['GET'])
@token_auth.login_required
def get_practice_room(id):
    user = token_auth.current_user()
    return room_dict(rooms.get_room(user, id))


@bp.route('/rooms/<int:id>/answer', methods=['POST'])
@token_auth.login_required
def answer_practice_room(id):
    user = token_auth.current_user()
    data = json_object()
    room = rooms.submit_answer(
        user, id, data.get('text'),
        question_number=data.get('question_number'))
    return room_dict(room)


@bp.route('/rooms/<int:id>/finish', methods=['POST'])
@token_auth.login_required
def finish_practice_room(id):
    user = token_auth.current_user()
    return room_dict(rooms.finish_room(user, id))


@bp.route('/rooms/<int:id>/report', methods=['GET'])
@token_auth.login_required
def get_practice_report(id):
    user = token_auth.current_user()
    report = get_report(user, id)
    report['share'] = (share.get_share(user, id)
                       if report['status'] == OK else None)
    return plain(report)


@bp.route('/rooms/<int:id>/share', methods=['POST'])
@token_auth.login_required
def share_practice_report(id):
    """Share the report by link. {"as_post": true} also posts the link as the
    caller. The same room keeps one live link, so a second call answers 200
    with the same one; the first answers 201."""
    user = token_auth.current_user()
    data = json_object() if request.data else {}
    as_post = data.get('as_post', False)
    if not isinstance(as_post, bool):
        raise PracticeError(400, _l('as_post must be true or false.'))
    existed = share.get_share(user, id) is not None
    post = share.share_as_post(user, id) if as_post else None
    link = share.create_share(user, id)
    return plain({**link, 'post_id': None if post is None else post.id}), \
        200 if existed else 201


@bp.route('/rooms/<int:id>/share', methods=['DELETE'])
@token_auth.login_required
def unshare_practice_report(id):
    share.revoke_share(token_auth.current_user(), id)
    return '', 204


@bp.route('/me/practice', methods=['GET'])
@token_auth.login_required
def get_my_practice():
    """The caller's Practice page: the quota left this month, the newest
    rooms and the scores of each skill over time."""
    return plain(practice_summary(token_auth.current_user()))
