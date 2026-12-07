"""Room chat: a line of text in a live room, the limit of one line every 5
seconds for each user, the delete by the host or a co-host, and the purge of
lines older than 30 days.

Every function that writes commits once and raises RoomError, like the room
services (`app/rooms/service.py`), and uses no request. Posting takes the room
row (so a room that is ending and a line being posted take turns, and a line
never lands in a room that has ended) and then the user's row, so that two
requests of one user, in this room or another, cannot both pass the limit.
"""
from datetime import timedelta
import math
import unicodedata
from flask import current_app
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.models import AudioRoomChat, AuditLog, User
from app.moderation import utcnow
from app.rooms import RoomError, service, signal
from app.rooms.rules import ID_MAX

LINE_MAX = 280
LINE_GAP = timedelta(seconds=5)
CHAT_KEEP = timedelta(days=30)

LIST_DEFAULT = 50
LIST_MAX = 100
PURGE_BATCH = 1000


def clean_line(value):
    """The line, trimmed. It cannot be empty, hold a control character (a NUL
    above all: PostgreSQL cannot store one) or a lone surrogate, or be longer
    than LINE_MAX characters."""
    body = value.strip() if isinstance(value, str) else ''
    categories = {unicodedata.category(char) for char in body}
    if 'Cc' in categories:
        raise RoomError(400, _l('A chat line cannot contain control '
                                'characters.'))
    if 'Cs' in categories:
        raise RoomError(400, _l('A chat line cannot contain a lone '
                                'surrogate character.'))
    if not body:
        raise RoomError(400, _l('Write something to say.'))
    if len(body) > LINE_MAX:
        raise RoomError(400, _l(
            'A chat line can be at most %(max)d characters.', max=LINE_MAX))
    return body


def take_turn(user, now):
    """Hold the user's row, then refuse with a 429 that says how long to wait
    when the user's last line, in any room, is less than LINE_GAP old. A line
    that was deleted still counts, so deleting one does not give the turn
    back."""
    db.session.execute(sa.select(User.id).where(User.id == user.id)
                       .with_for_update())
    last = db.session.scalar(
        sa.select(sa.func.max(AudioRoomChat.created_at))
        .where(AudioRoomChat.user_id == user.id))
    if last is not None and now - last < LINE_GAP:
        wait = math.ceil((last + LINE_GAP - now).total_seconds())
        wait = min(max(wait, 1), int(LINE_GAP.total_seconds()))
        raise RoomError(429, _l(
            'You can post one line every %(seconds)d seconds.',
            seconds=int(LINE_GAP.total_seconds())), retry_after=wait)


def post_line(user, room_id, body, now=None):
    """Add a line from `user` to a live room they are in. A room that is not
    live is the 409 that names its state (even for a user who has left it, as
    for a raised hand), a user who is not in the room the 403, a line that is
    not valid the 400, and a second line within 5 seconds the 429 with its
    retry_after. Returns the line."""
    now = now or utcnow()
    with service.locked_room(user, room_id) as room:
        service.check_live(room)
        if not service.is_active(service.get_member(room, user.id)):
            raise RoomError(403, _l('Join the room first.'))
        body = clean_line(body)
        take_turn(user, now)
        line = AudioRoomChat(room_id=room.id, user_id=user.id, body=body,
                             created_at=now)
        db.session.add(line)
        db.session.commit()
    return line


def lines_of(viewer, room_id, since=None, limit=LIST_DEFAULT):
    """The (line, author) pairs of a room's chat that `viewer` can see, oldest
    first, without the deleted lines and without the lines of an author who is
    in a block with `viewer` (whichever of the two made it). With `since` (a
    line id) the lines after it, at most `limit`; without it the last `limit`
    lines. Anyone who may see the room may read its chat, which stays readable
    after the room ends, for 30 days."""
    room = service.get_room_for(viewer, room_id)
    limit = min(max(limit, 1), LIST_MAX)
    query = (sa.select(AudioRoomChat, User)
             .join(User, User.id == AudioRoomChat.user_id)
             .where(AudioRoomChat.room_id == room.id,
                    AudioRoomChat.deleted_at.is_(None),
                    ~signal.in_block(viewer.id, AudioRoomChat.user_id)))
    if since is None:
        rows = db.session.execute(
            query.order_by(AudioRoomChat.id.desc()).limit(limit)).all()
        return rows[::-1]
    return db.session.execute(
        query.where(AudioRoomChat.id > min(max(since, 0), ID_MAX))
        .order_by(AudioRoomChat.id).limit(limit)).all()


def delete_line(actor, room_id, line_id, now=None):
    """Delete a line of the room's chat. Only the host or a co-host can (a
    co-host only while still in the room). Deleting a line that was deleted
    changes nothing. The delete is audited. Returns the line."""
    now = now or utcnow()
    with service.locked_room(actor, room_id) as room:
        service.require_staff(room, actor)
        line = (db.session.get(AudioRoomChat, line_id)
                if service.valid_id(line_id) else None)
        if line is None or line.room_id != room.id:
            raise RoomError(404, _l('This chat line does not exist.'))
        if line.deleted_at is None:
            line.deleted_at = now
            line.deleted_by_id = actor.id
            AuditLog.record(actor, 'room_chat_deleted', target=room,
                            line_id=line.id, user_id=line.user_id)
        db.session.commit()
    return line


def purge_lines(now):
    """Delete the chat lines created before `now - CHAT_KEEP`, in batches that
    are committed one by one. Returns how many."""
    cutoff = now - CHAT_KEEP
    deleted = 0
    while True:
        ids = list(db.session.scalars(
            sa.select(AudioRoomChat.id)
            .where(AudioRoomChat.created_at < cutoff)
            .order_by(AudioRoomChat.id).limit(PURGE_BATCH)))
        if not ids:
            break
        db.session.execute(
            sa.delete(AudioRoomChat).where(AudioRoomChat.id.in_(ids))
            .execution_options(synchronize_session=False))
        db.session.commit()
        deleted += len(ids)
        if len(ids) < PURGE_BATCH:
            break
    return deleted


def chat_purge_job(now=None):
    """Delete the chat lines more than 30 days old and, with them, the
    signalling messages a day old (the ones of a room that ended go sooner,
    with `rooms_tick`), in batches that are committed one by one. Returns a
    dict of counts: the lines and the signals deleted.

    The two halves do not depend on each other: one that raises is logged by
    exception class and the other still runs, and then the first exception is
    raised, so that the job's run is noted as failed. Safe to run again at any
    moment: a deleted line is not found again."""
    now = now or utcnow()
    counts = {'deleted': 0, 'signals': 0}
    failure = None
    for key, purge in (('deleted', purge_lines),
                       ('signals', signal.purge_signals)):
        try:
            counts[key] = purge(now)
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error('chat_purge %s failed: %s', key,
                                     type(exc).__name__)
            failure = failure or exc
    if failure is not None:
        raise failure
    return counts
