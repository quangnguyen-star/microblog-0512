"""What the ended page of an audio room says about the room: how long it ran,
the most listeners it had at once and how many people were on stage.

Nothing is stored for these, so they are read from the member rows and the
audit log. A member who left and came back counts from the first time they
joined, so the peak can be a little high for a room people drifted in and out
of."""
from datetime import timedelta
import json
import sqlalchemy as sa
from app import db
from app.models import AudioRoomMember, AuditLog
from app.rooms.rules import STAGE_ROLES

STAGE_GAINED = ('speaker', 'cohost')


def peak_present(spans):
    """The most (start, end) spans that overlap at one moment. A span that
    ends at the instant another starts does not overlap it."""
    changes = []
    for start, end in spans:
        changes.append((start, 1))
        changes.append((max(end, start), -1))
    changes.sort()
    peak = present = 0
    for _moment, change in changes:
        present += change
        peak = max(peak, present)
    return peak


def duration_of(room):
    """How long the room was live, or None when it never was."""
    if room.started_at is None or room.ended_at is None:
        return None
    return max(room.ended_at - room.started_at, timedelta(0))


def listener_peak(room):
    """The most listeners the ended room had at once. A listener is a member
    who is one when the room ends: a speaker who left went back to listener
    first, and a speaker who stayed is not counted."""
    if room.ended_at is None:
        return 0
    rows = db.session.execute(
        sa.select(AudioRoomMember.joined_at, AudioRoomMember.left_at)
        .where(AudioRoomMember.room_id == room.id,
               AudioRoomMember.role == 'listener')).all()
    return peak_present(
        [(joined, left or room.ended_at) for joined, left in rows])


def speaker_count(room):
    """How many people were on stage: the host, everyone on stage when the room
    ended and everyone who was given a speaker or co-host role on the way."""
    people = {room.host_id}
    people.update(db.session.scalars(
        sa.select(AudioRoomMember.user_id).where(
            AudioRoomMember.room_id == room.id,
            AudioRoomMember.role.in_(STAGE_ROLES))))
    entries = db.session.scalars(
        sa.select(AuditLog.detail_json).where(
            AuditLog.action == 'room_role_changed',
            AuditLog.target_type == 'audioroom',
            AuditLog.target_id == room.id))
    for text in entries:
        detail = json.loads(text)
        user_id = detail.get('user_id')
        if (detail.get('to_role') in STAGE_GAINED
                and isinstance(user_id, int)):
            people.add(user_id)
    return len(people)


def ended_summary(room):
    """{duration, peak_listeners, speakers} of an ended room."""
    return {'duration': duration_of(room),
            'peak_listeners': listener_peak(room),
            'speakers': speaker_count(room)}
