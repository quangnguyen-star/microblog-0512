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
"""
from datetime import timedelta
import hmac
import json
import secrets
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import AudioRoomSignal, AudioRoomToken
from app.moderation import utcnow
from app.rooms import RoomError, service
from app.rooms.rules import ID_MAX

KINDS = ('offer', 'answer', 'candidate', 'ice')
PAYLOAD_MAX = 16 * 1024
POLL_LIMIT = 100
SIGNAL_KEEP = timedelta(days=1)
PURGE_BATCH = 1000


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


def open_channel(user, room_id, presented=None, now=None):
    """Check that `user` may use the signalling of the room and return
    (room, token row). 404 for a room the user cannot see; 403 for a room that
    is over (a token it gave no longer works), for a user who is not in it or
    was removed, and for a presented token that is not the user's own or is
    revoked; 409 for a room that has not started."""
    now = now or utcnow()
    room = service.get_room_for(user, room_id)
    if room.status in ('ended', 'cancelled'):
        raise RoomError(403, _l('This room is over, so its join token no '
                                'longer works.'))
    service.check_live(room)
    if not service.is_active(service.get_member(room, user.id)):
        raise RoomError(403, _l('Join the room first.'))
    row = mint_token(room, user, now)
    db.session.commit()
    if row.revoked_at is not None:
        raise RoomError(403, _l('Your join token no longer works.'))
    if presented is not None and not (
            isinstance(presented, str) and hmac.compare_digest(
                presented.encode(), row.token.encode())):
        raise RoomError(403, _l('This join token is not yours.'))
    return room, row


def clean_payload(value):
    """The payload as the JSON text to store. It is a JSON object (the offer,
    answer or candidate the browser made) of at most PAYLOAD_MAX characters.
    The text is pure ASCII, so no character in it can fail the database."""
    if not isinstance(value, dict):
        raise RoomError(400, _l('payload must be a JSON object'))
    try:
        text = json.dumps(value, separators=(',', ':'))
    except (TypeError, ValueError, RecursionError):
        raise RoomError(400, _l('payload must be a JSON object')) from None
    if len(text) > PAYLOAD_MAX:
        raise RoomError(400, _l(
            'payload can be at most %(max)d characters.', max=PAYLOAD_MAX))
    return text


def send(user, room_id, kind, payload, to_user_id=None, presented=None,
         now=None):
    """Relay a message from `user` to another member of the room, or to
    everyone else in it. Returns the stored AudioRoomSignal. The order of the
    refusals is the one of the room services: 404, 403, 409, then 400, then
    the 404 for a recipient who is not in the room."""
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
        if not service.is_active(service.get_member(room, to_user_id)):
            raise RoomError(404, _l('This user is not in this room.'))
    message = AudioRoomSignal(
        room_id=room.id, from_user_id=user.id, to_user_id=to_user_id,
        kind=kind, payload=text, created_at=now)
    db.session.add(message)
    db.session.commit()
    return message


def poll(user, room_id, since=0, presented=None, now=None):
    """The messages for `user` after the id `since`, oldest first, at most
    POLL_LIMIT: the ones sent to them and the ones sent to everyone, never
    their own. Returns (messages, the user's join token)."""
    room, token = open_channel(user, room_id, presented, now)
    messages = list(db.session.scalars(
        sa.select(AudioRoomSignal)
        .where(AudioRoomSignal.room_id == room.id,
               AudioRoomSignal.id > min(max(since, 0), ID_MAX),
               AudioRoomSignal.from_user_id != user.id,
               sa.or_(AudioRoomSignal.to_user_id.is_(None),
                      AudioRoomSignal.to_user_id == user.id))
        .order_by(AudioRoomSignal.id).limit(POLL_LIMIT)))
    return messages, token.token


def purge_signals(now=None):
    """Delete the signalling messages older than SIGNAL_KEEP, in batches that
    are committed one by one. Returns how many."""
    now = now or utcnow()
    cutoff = now - SIGNAL_KEEP
    deleted = 0
    while True:
        ids = list(db.session.scalars(
            sa.select(AudioRoomSignal.id)
            .where(AudioRoomSignal.created_at < cutoff)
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
