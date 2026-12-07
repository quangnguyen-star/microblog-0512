"""WebRTC signalling relay and join tokens.

The server does not touch the audio: it only passes the offers, answers and
ICE candidates that members of a live room send each other, as rows of
`audio_room_signal`, which a client polls by id. A message goes to one member
(`to_user_id`) or, with none, to everyone else in the room.

Each user has one join token per room (a UNIQUE row of `audio_room_token`),
minted the first time they use the signalling of a room they are in. Every
call can present it, and one that presents a token that is not the caller's,
or is revoked, is refused. The token stops working when the room ends or the
user is removed (the room services revoke it), and a room that is over refuses
all signalling with the 403 whether a token is presented or not.

The relay is bounded against a flood: one user sends at most RATE_LIMIT
messages a minute, a room takes at most BACKLOG_MAX messages in any
BACKLOG_WINDOW, and the messages of a room that is over are deleted soon after
it ends (a step of `rooms_tick`), not only with the daily purge.
"""
from datetime import timedelta
import hmac
import json
import math
import secrets
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import AudioRoom, AudioRoomSignal, AudioRoomToken, User
from app.moderation import utcnow
from app.rooms import RoomError, service
from app.rooms.rules import ID_MAX

KINDS = ('offer', 'answer', 'candidate', 'ice')
PAYLOAD_MAX = 16 * 1024
# What a browser sends (an SDP in a field, a candidate with a few fields) is
# two or three levels deep.
PAYLOAD_DEPTH_MAX = 8
POLL_LIMIT = 100
SIGNAL_KEEP = timedelta(days=1)
PURGE_BATCH = 1000
# One user sends at most RATE_LIMIT messages in any RATE_WINDOW, in all rooms
# together, and a room takes at most BACKLOG_MAX messages in any
# BACKLOG_WINDOW, whether they were read or not; beyond either the answer is a
# 429. A listener who joins a stage of SPEAKERS_MAX answers every speaker and
# sends its candidates inside the first minute, and RATE_LIMIT leaves room
# enough. A busy room frees up as the window moves on, so the retry_after of
# its 429 is only a pause. The messages themselves stay SIGNAL_KEEP, until the
# purge.
RATE_LIMIT = 240
RATE_WINDOW = timedelta(minutes=1)
BACKLOG_MAX = 2000
BACKLOG_WINDOW = timedelta(minutes=10)
BACKLOG_RETRY = 60


def mint_token(room, user, now):
    """The user's token row in the room, made when there is none. Two
    requests racing to make it end up with the one that won the UNIQUE key."""
    row = get_token(room, user)
    if row is None:
        try:
            with db.session.begin_nested():
                row = AudioRoomToken(room_id=room.id, user_id=user.id,
                                     token=secrets.token_urlsafe(32),
                                     created_at=now)
                db.session.add(row)
        except IntegrityError:
            row = get_token(room, user)
    return row


def get_token(room, user):
    return db.session.scalar(sa.select(AudioRoomToken).where(
        AudioRoomToken.room_id == room.id,
        AudioRoomToken.user_id == user.id))


def token_matches(presented, token):
    """Whether the token a caller presented is `token`. Anything that is not
    pure ASCII text (a lone surrogate cannot be encoded at all) is not it, and
    is refused before the comparison."""
    return (isinstance(presented, str) and presented.isascii()
            and hmac.compare_digest(presented.encode('ascii'),
                                    token.encode('ascii')))


def check_not_over(room):
    if room.status in ('ended', 'cancelled'):
        raise RoomError(403, _l('This room is over, so its join token no '
                                'longer works.'))


def open_channel(user, room_id, presented=None, now=None):
    """Check that `user` may use the signalling of the room and return
    (room, token row). 404 for a room the user cannot see; 403 for a room that
    is over (a token it gave no longer works), for a user who is not in it or
    was removed, and for a presented token that is not the user's own or is
    revoked; 409 for a room that has not started.

    The join token is a proof the client holds for its RTC layer, bound to
    this room and this user. It is not the gate: the bearer token and the
    membership of the room are."""
    now = now or utcnow()
    room = service.get_room_for(user, room_id)
    check_not_over(room)
    service.check_live(room)
    if not service.is_active(service.get_member(room, user.id)):
        raise RoomError(403, _l('Join the room first.'))
    row = mint_token(room, user, now)
    db.session.commit()
    if row.revoked_at is not None:
        raise RoomError(403, _l('Your join token no longer works.'))
    if presented is not None and not token_matches(presented, row.token):
        raise RoomError(403, _l('This join token is not yours.'))
    return room, row


def nested_beyond(value, limit):
    """Whether `value` holds a list or object more than `limit` levels deep,
    the value itself being level 1. Counted level by level, not by recursion,
    so a value nested to the limit of the parser is not a way to crash."""
    level = [value]
    for _ in range(limit):
        level = [child for node in level
                 for child in (node.values() if isinstance(node, dict)
                               else node if isinstance(node, list) else ())
                 if isinstance(child, (dict, list))]
        if not level:
            return False
    return True


def clean_payload(value):
    """The payload as the JSON text to store. It is a JSON object (the offer,
    answer or candidate the browser made) at most PAYLOAD_DEPTH_MAX levels
    deep, with no NaN or Infinity (they are not JSON, and a client could not
    read them back), of at most PAYLOAD_MAX characters. The text is pure
    ASCII, so no character in it can fail the database."""
    if not isinstance(value, dict) or nested_beyond(value, PAYLOAD_DEPTH_MAX):
        raise RoomError(400, _l('payload must be a JSON object'))
    try:
        text = json.dumps(value, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise RoomError(400, _l('payload must be a JSON object')) from None
    if len(text) > PAYLOAD_MAX:
        raise RoomError(400, _l(
            'payload can be at most %(max)d characters.', max=PAYLOAD_MAX))
    return text


def in_block(first, second):
    """Whether the users `first` and `second` (ids or columns) are in a block,
    whichever of the two made it."""
    return sa.exists().where(service.block_between(first, second))


def lock_for_send(user, room):
    """Hold the room, then the user's row, until the message is stored: the
    room first, as the chat does, so that the two can never wait on each
    other. The room is taken shared, so members still send side by side, and
    read again, so a message never lands in a room that ended meanwhile.
    Returns the room."""
    room = db.session.scalar(
        sa.select(AudioRoom).where(AudioRoom.id == room.id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True))
    check_not_over(room)
    db.session.execute(sa.select(User.id).where(User.id == user.id)
                       .with_for_update())
    return room


def check_flood(user, room, now):
    """Refuse with a 429 when `user` already sent RATE_LIMIT messages in the
    last RATE_WINDOW, in any room, or when the room already took BACKLOG_MAX
    messages in the last BACKLOG_WINDOW. Both say how long to wait."""
    recent = list(db.session.scalars(
        sa.select(AudioRoomSignal.created_at)
        .where(AudioRoomSignal.from_user_id == user.id,
               AudioRoomSignal.created_at > now - RATE_WINDOW)
        .order_by(AudioRoomSignal.created_at.desc()).limit(RATE_LIMIT)))
    if len(recent) >= RATE_LIMIT:
        wait = math.ceil((recent[-1] + RATE_WINDOW - now).total_seconds())
        raise RoomError(429, _l(
            'You can send at most %(max)d signalling messages a minute.',
            max=RATE_LIMIT),
            retry_after=min(max(wait, 1), int(RATE_WINDOW.total_seconds())))
    in_window = db.session.scalar(
        sa.select(sa.func.count()).select_from(AudioRoomSignal)
        .where(AudioRoomSignal.room_id == room.id,
               AudioRoomSignal.created_at >= now - BACKLOG_WINDOW))
    if in_window >= BACKLOG_MAX:
        raise RoomError(429, _l('This room is busy, try again in a minute.'),
                        retry_after=BACKLOG_RETRY)


def send(user, room_id, kind, payload, to_user_id=None, presented=None,
         now=None):
    """Relay a message from `user` to another member of the room, or to
    everyone else in it. Returns the stored AudioRoomSignal. The order of the
    refusals is the one of the room services: 404, 403, 409, then 400, then
    the 404 for a recipient who is not in the room (or is in a block with the
    sender, which looks the same), then the 429 of the flood limits."""
    now = now or utcnow()
    room = open_channel(user, room_id, presented, now)[0]
    if kind not in KINDS:
        raise RoomError(400, _l('kind must be one of: %(kinds)s',
                                kinds=', '.join(KINDS)))
    text = clean_payload(payload)
    if to_user_id is not None:
        if not isinstance(to_user_id, int) or isinstance(to_user_id, bool):
            raise RoomError(400, _l('to_user_id must be an integer'))
        if to_user_id == user.id:
            raise RoomError(400, _l('You cannot signal yourself.'))
        if (not service.is_active(service.get_member(room, to_user_id))
                or db.session.scalar(sa.select(
                    in_block(user.id, to_user_id)))):
            raise RoomError(404, _l('This user is not in this room.'))
    room = lock_for_send(user, room)
    check_flood(user, room, now)
    message = AudioRoomSignal(
        room_id=room.id, from_user_id=user.id, to_user_id=to_user_id,
        kind=kind, payload=text, created_at=now)
    db.session.add(message)
    db.session.commit()
    return message


def clamp_id(model, since):
    """The id to hand back to a client that asked after `since` and got
    nothing: `since`, or the newest id of the `model` table when that is
    lower, so a number the table never reached is not echoed as a place to
    resume from (0 for an empty table). The chat uses it too."""
    newest = db.session.scalar(sa.select(sa.func.max(model.id))) or 0
    return min(max(since, 0), newest)


def poll(user, room_id, since=0, presented=None, now=None):
    """The messages for `user` after the id `since`, oldest first, at most
    POLL_LIMIT: the ones sent to them and the ones sent to everyone, never
    their own and never one from a user in a block with them. Returns
    (messages, the user's join token)."""
    room, token = open_channel(user, room_id, presented, now)
    messages = list(db.session.scalars(
        sa.select(AudioRoomSignal)
        .where(AudioRoomSignal.room_id == room.id,
               AudioRoomSignal.id > min(max(since, 0), ID_MAX),
               AudioRoomSignal.from_user_id != user.id,
               sa.or_(AudioRoomSignal.to_user_id.is_(None),
                      AudioRoomSignal.to_user_id == user.id),
               ~in_block(user.id, AudioRoomSignal.from_user_id))
        .order_by(AudioRoomSignal.id).limit(POLL_LIMIT)))
    return messages, token.token


def delete_in_batches(*conditions):
    """Delete the signalling messages that match `conditions`, in batches of
    PURGE_BATCH that are committed one by one. Returns how many."""
    deleted = 0
    while True:
        ids = list(db.session.scalars(
            sa.select(AudioRoomSignal.id).where(*conditions)
            .order_by(AudioRoomSignal.id).limit(PURGE_BATCH)))
        if not ids:
            break
        db.session.execute(
            sa.delete(AudioRoomSignal).where(AudioRoomSignal.id.in_(ids))
            .execution_options(synchronize_session=False))
        db.session.commit()
        deleted += len(ids)
        if len(ids) < PURGE_BATCH:
            break
    return deleted


def purge_signals(now=None):
    """Delete the signalling messages older than SIGNAL_KEEP, in batches that
    are committed one by one. Returns how many."""
    now = now or utcnow()
    return delete_in_batches(AudioRoomSignal.created_at < now - SIGNAL_KEEP)


def over_room_ids(now, after=0, limit=None):
    """The ids, in order and above `after`, of the rooms that are over (ended
    or cancelled) and still hold signalling messages; at most `limit`. `now`
    is only there for the signature of a step of the rooms job."""
    return list(db.session.scalars(
        sa.select(AudioRoomSignal.room_id).distinct()
        .join(AudioRoom, AudioRoom.id == AudioRoomSignal.room_id)
        .where(AudioRoom.status.in_(('ended', 'cancelled')),
               AudioRoomSignal.room_id > after)
        .order_by(AudioRoomSignal.room_id).limit(limit)))


def purge_room(room_id):
    """Delete every signalling message of a room that is over: nobody can use
    one once the room has ended. Returns how many."""
    return delete_in_batches(AudioRoomSignal.room_id == room_id)
