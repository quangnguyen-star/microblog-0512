"""Audio rooms: scheduling, the lifecycle, roles and membership.

Every function that writes commits once and raises RoomError. Nothing here
uses request, current_user or url_for, so it runs the same from a view, the
API, the rooms job or a test. Messages use lazy_gettext, because an eager
gettext raises outside a request; the text of a notice is stored data, so it
is plain. The check order is 404, 403, 409, then 400, except that raising or
lowering a hand checks the state first, so that the answer for a room that is
over names its state.

A room is public or followers-only. A followers-only room is a 404 to
everyone but the host, the host's followers and the speakers and co-hosts the
host has on stage, so its existence is not told to anyone else: a listener who
joined and then stopped following loses it, and so does anyone in a block with
the host, whichever of the two made it. Every write that decides
on a count or a state takes the room row first (`locked_room`), so two
requests for the same room take turns, and moves the state with one
conditional UPDATE (`transition`). The one exception to the 404 is leaving:
a user who holds a member row can always leave. A notice about a room is not
sent to a user who cannot see the room (`told_clause`).

A member is active while `left_at` and `removed_at` are both empty. Only an
active member counts towards a limit. A speaker or co-host who leaves goes
back to listener, so a role is never held by someone who is gone, and the
change is audited like any other.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import unicodedata
from flask import current_app
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.feed.tags import bad_tag_name, tag_name_of
from app.models import (
    AudioRoom, AudioRoomInterest, AudioRoomMember, AudioRoomToken, AuditLog,
    Notice, User, UserBlock, followers)
from app.moderation import utcnow
from app.moderation.rules import NOTICE_KINDS
from app.rooms import RoomError
from app.rooms.rules import (
    AUDIENCES, COHOSTS_MAX, ID_MAX, INVITE_ROLES, LATE_CANCEL_AFTER,
    LISTENERS_MAX, SCHEDULE_DAYS_MAX, SPEAKERS_MAX, STAFF_ABSENT_AFTER,
    STAFF_ROLES, STAGE_ROLES, START_GRACE, TAGS_MAX, TITLE_MAX,
    CANCEL_BY_HOST, CANCEL_LATE, END_BY_HOST, END_NO_STAFF, can_move)

OPEN_STATUSES = ('scheduled', 'live')


def not_found():
    return RoomError(404, _l('This room does not exist.'))


def user_not_found():
    return RoomError(404, _l('This user does not exist.'))


def not_staff():
    return RoomError(403, _l('Only the host or a co-host can do this.'))


def room_url(room):
    """The site-relative page of a room, which a notice links to."""
    return '/live/%d' % room.id


# Field validation

def clean_title(value):
    """The title, trimmed. It cannot hold a control character, a NUL above
    all: PostgreSQL cannot store one. Nor can it hold a lone surrogate, which
    does not encode to UTF-8, so the database driver would fail on it."""
    title = value.strip() if isinstance(value, str) else ''
    categories = {unicodedata.category(char) for char in title}
    if 'Cc' in categories:
        raise RoomError(400, _l(
            'The title cannot contain control characters.'))
    if 'Cs' in categories:
        raise RoomError(400, _l(
            'The title cannot contain a lone surrogate character.'))
    if not title:
        raise RoomError(400, _l('Enter a title.'))
    if len(title) > TITLE_MAX:
        raise RoomError(400, _l(
            'The title can be at most %(max)d characters.', max=TITLE_MAX))
    return title


def clean_tags(value):
    """The list of tags: at most TAGS_MAX different ones, each in the stored
    form of a post's tag (`tag_name_of`: lower-case, one leading # dropped, 2
    to 30 letters, digits or underscores). Two spellings of one tag are kept
    once."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise RoomError(400, _l('The tags must be a list.'))
    tags = []
    for item in value:
        if not isinstance(item, str):
            raise RoomError(400, _l('A tag must be text.'))
        tag = tag_name_of(item)
        if tag is None:
            raise RoomError(400, bad_tag_name().message)
        if tag not in tags:
            tags.append(tag)
    if len(tags) > TAGS_MAX:
        raise RoomError(400, _l(
            'A room can have at most %(max)d tags.', max=TAGS_MAX))
    return tags


def clean_audience(value):
    if value is None:
        return 'public'
    if value not in AUDIENCES:
        raise RoomError(400, _l('The audience must be public or followers.'))
    return value


def clean_starts_at(value, now):
    """The naive-UTC start time of an ISO 8601 string or a datetime (a time
    without a zone is UTC), which must not be in the past or more than
    SCHEDULE_DAYS_MAX days ahead."""
    wrong = RoomError(400, _l('Enter the start time as a date and time.'))
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            raise wrong
    if not isinstance(value, datetime):
        raise wrong
    if value.tzinfo is not None:
        try:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        except (OverflowError, ValueError):
            raise wrong
    if value < now - START_GRACE:
        raise RoomError(400, _l('The start must be in the future.'))
    if value > now + timedelta(days=SCHEDULE_DAYS_MAX):
        raise RoomError(400, _l(
            'The start can be at most %(days)d days ahead.',
            days=SCHEDULE_DAYS_MAX))
    return value


def valid_id(value):
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 < value <= ID_MAX)


# Members

def active_members():
    return (AudioRoomMember.left_at.is_(None),
            AudioRoomMember.removed_at.is_(None))


def is_active(member):
    return (member is not None and member.left_at is None
            and member.removed_at is None)


def get_member(room, user_id):
    if not valid_id(user_id):
        return None
    return db.session.scalar(sa.select(AudioRoomMember).where(
        AudioRoomMember.room_id == room.id,
        AudioRoomMember.user_id == user_id))


def count_role(room, role, excluding=None):
    """How many active members have `role`, not counting user `excluding`."""
    query = sa.select(sa.func.count()).select_from(AudioRoomMember).where(
        AudioRoomMember.room_id == room.id, AudioRoomMember.role == role,
        *active_members())
    if excluding is not None:
        query = query.where(AudioRoomMember.user_id != excluding)
    return db.session.scalar(query)


def members_of(room):
    """The (member, user) pairs of the active members: the stage first (host,
    co-hosts, speakers), then the listeners in the order they joined."""
    stage = sa.case(
        (AudioRoomMember.role == 'host', 0),
        (AudioRoomMember.role == 'cohost', 1),
        (AudioRoomMember.role == 'speaker', 2), else_=3)
    return db.session.execute(
        sa.select(AudioRoomMember, User)
        .join(User, User.id == AudioRoomMember.user_id)
        .where(AudioRoomMember.room_id == room.id, *active_members())
        .order_by(stage, AudioRoomMember.joined_at, AudioRoomMember.id)
    ).all()


def counts_for(room_ids):
    """{room id: {'cohosts', 'speakers', 'listeners', 'hands'}} for the
    active members of each room."""
    counts = {room_id: {'cohosts': 0, 'speakers': 0, 'listeners': 0,
                        'hands': 0} for room_id in room_ids}
    if not counts:
        return counts
    rows = db.session.execute(
        sa.select(AudioRoomMember.room_id, AudioRoomMember.role,
                  sa.func.count(),
                  sa.func.count(AudioRoomMember.hand_raised_at))
        .where(AudioRoomMember.room_id.in_(list(counts)),
               *active_members())
        .group_by(AudioRoomMember.room_id, AudioRoomMember.role))
    for room_id, role, number, hands in rows:
        if role != 'host':
            counts[room_id][role + 's'] = number
        counts[room_id]['hands'] += hands
    return counts


def staff_role(room, user):
    """'host' for the host, 'cohost' for an active co-host, else None."""
    if user.id == room.host_id:
        return 'host'
    member = get_member(room, user.id)
    if is_active(member) and member.role == 'cohost':
        return 'cohost'
    return None


def require_staff(room, user):
    role = staff_role(room, user)
    if role is None:
        raise not_staff()
    return role


def require_host(room, user):
    if user.id != room.host_id:
        raise RoomError(403, _l('Only the host can do this.'))


def require_target(room, user_id):
    """The active member `user_id`, or the 404 for someone not in the room."""
    member = get_member(room, user_id)
    if not is_active(member):
        raise RoomError(404, _l('This user is not in this room.'))
    return member


# Visibility and locking

def block_between(first, second):
    """The condition that one of the two users (ids or columns) blocked the
    other."""
    return sa.or_(
        sa.and_(UserBlock.blocker_id == first, UserBlock.blocked_id == second),
        sa.and_(UserBlock.blocker_id == second, UserBlock.blocked_id == first))


def can_see(viewer, room):
    """Whether `viewer` may see the room. A public room and the host's own are
    open. A followers-only room is open to a current follower and to a user the
    host has on stage (a speaker or co-host who was not removed), unless the
    viewer and the host are in a block. A listener who is not a follower, or no
    longer is, is not let in by the member row they hold."""
    if room.audience == 'public' or room.host_id == viewer.id:
        return True
    if db.session.scalar(sa.select(sa.exists().where(
            block_between(viewer.id, room.host_id)))):
        return False
    if db.session.scalar(sa.select(sa.exists().where(
            followers.c.follower_id == viewer.id,
            followers.c.followed_id == room.host_id))):
        return True
    return bool(db.session.scalar(sa.select(sa.exists().where(
        AudioRoomMember.room_id == room.id,
        AudioRoomMember.user_id == viewer.id,
        AudioRoomMember.role.in_(STAGE_ROLES),
        AudioRoomMember.removed_at.is_(None)))))


def visible_clause(viewer):
    """The condition for the rooms `viewer` may see, as can_see decides."""
    follows = sa.select(followers.c.followed_id).where(
        followers.c.follower_id == viewer.id)
    on_stage_of = sa.select(AudioRoomMember.room_id).where(
        AudioRoomMember.user_id == viewer.id,
        AudioRoomMember.role.in_(STAGE_ROLES),
        AudioRoomMember.removed_at.is_(None))
    in_block = sa.exists().where(block_between(viewer.id, AudioRoom.host_id))
    return sa.or_(AudioRoom.audience == 'public',
                  AudioRoom.host_id == viewer.id,
                  sa.and_(sa.or_(AudioRoom.host_id.in_(follows),
                                 AudioRoom.id.in_(on_stage_of)),
                          ~in_block))


def told_clause(room, user_id):
    """The condition that the user `user_id` (a column) may be told about
    `room`. Never a user in a block with the host, whichever of the two made
    it, in a public room too. For a followers-only room also only those
    can_see lets in: a current follower, or a speaker or co-host who was not
    removed. A notice names the title, the host and the page of the room, so
    what the user asked for before does not make up for losing sight of it."""
    clause = ~sa.exists().where(block_between(user_id, room.host_id))
    if room.audience == 'public':
        return clause
    follows = sa.exists().where(followers.c.follower_id == user_id,
                                followers.c.followed_id == room.host_id)
    on_stage = sa.exists().where(
        AudioRoomMember.room_id == room.id,
        AudioRoomMember.user_id == user_id,
        AudioRoomMember.role.in_(STAGE_ROLES),
        AudioRoomMember.removed_at.is_(None))
    return sa.and_(clause, sa.or_(follows, on_stage))


def lock_room(room_id):
    """Take the room row for the rest of the transaction and reload it. An id
    beyond the database range cannot match a row, and sqlite raises instead
    of answering for it, so it is a 404 here."""
    if not valid_id(room_id):
        raise not_found()
    room = db.session.scalar(
        sa.select(AudioRoom).where(AudioRoom.id == room_id).with_for_update()
        .execution_options(populate_existing=True))
    if room is None:
        raise not_found()
    return room


@contextmanager
def locked_room(viewer, room_id):
    """The locked room, once `viewer` is known to be allowed to see it (else
    404). A failure rolls back, so the row lock is let go."""
    try:
        room = lock_room(room_id)
        if not can_see(viewer, room):
            raise not_found()
        yield room
    except Exception:
        db.session.rollback()
        raise


def visible_room(viewer, room_id):
    """The room `viewer` may see, or None."""
    if not valid_id(room_id):
        return None
    room = db.session.get(AudioRoom, room_id)
    if room is None or not can_see(viewer, room):
        return None
    return room


def get_room_for(viewer, room_id):
    """The room `viewer` may see, or the 404."""
    room = visible_room(viewer, room_id)
    if room is None:
        raise not_found()
    return room


def visit_room(viewer, room_id, now=None):
    """get_room_for, and a poll of the room's state: when `viewer` is the
    host or a co-host of a live room, the room has seen its staff just now."""
    room = get_room_for(viewer, room_id)
    if room.status == 'live' and staff_role(room, viewer) is not None:
        db.session.execute(
            sa.update(AudioRoom)
            .where(AudioRoom.id == room.id, AudioRoom.status == 'live')
            .values(last_staff_seen_at=now or utcnow())
            .execution_options(synchronize_session=False))
        db.session.commit()
    return room


def visible_rooms_query(viewer, status=None):
    """The rooms `viewer` may see: live ones first, then the scheduled ones
    soonest first. With a `status` only that state, and an ended or
    cancelled room newest first."""
    query = sa.select(AudioRoom).where(visible_clause(viewer))
    if status in ('ended', 'cancelled'):
        return query.where(AudioRoom.status == status).order_by(
            AudioRoom.starts_at.desc(), AudioRoom.id.desc())
    if status is None:
        query = query.where(AudioRoom.status.in_(OPEN_STATUSES))
    else:
        query = query.where(AudioRoom.status == status)
    return query.order_by(
        sa.case((AudioRoom.status == 'live', 0), else_=1),
        AudioRoom.starts_at, AudioRoom.id)


def is_interested(user, room):
    return db.session.get(AudioRoomInterest, (room.id, user.id)) is not None


# State checks

def wrong_state(room, action):
    return RoomError(409, _l(
        'This room is %(state)s, so it cannot be %(action)s.',
        state=room.status, action=action))


def check_open(room):
    if room.status not in OPEN_STATUSES:
        raise RoomError(409, _l('This room is %(state)s.', state=room.status))


def check_live(room):
    if room.status != 'live':
        raise RoomError(409, _l('This room is %(state)s.', state=room.status))


def transition(room, target, now, reason=None):
    """Move the locked room to `target` with one conditional UPDATE and reload
    it. A move the table does not allow, or one another writer made first, is
    the 409 that names the state the room is in."""
    action = {'live': 'started', 'ended': 'ended',
              'cancelled': 'cancelled'}[target]
    if not can_move(room.status, target):
        raise wrong_state(room, action)
    values = {'status': target, 'updated_at': now}
    if target == 'live':
        values.update(started_at=now, last_staff_seen_at=now)
    elif target == 'ended':
        values.update(ended_at=now, end_reason=reason)
    else:
        values.update(cancelled_at=now, end_reason=reason)
    result = db.session.execute(
        sa.update(AudioRoom)
        .where(AudioRoom.id == room.id, AudioRoom.status == room.status)
        .values(**values).execution_options(synchronize_session=False))
    db.session.refresh(room)
    if result.rowcount != 1:
        raise wrong_state(room, action)


# Notices

def send_notice(user, kind, room, text, **data):
    return Notice.send(user, kind, room_id=room.id, title=room.title,
                       text=text, url=room_url(room), **data)


def send_notices(kind, room, text, recipients, **data):
    """One notice of `kind` for each user id the one-column select
    `recipients` yields, written by a single INSERT ... SELECT: the number of
    recipients sets neither the number of statements, nor the size of one, nor
    what the request holds in memory. The same data goes to each. Returns how
    many notices were written."""
    if kind not in NOTICE_KINDS:
        raise ValueError(f'unknown notice kind: {kind!r}')
    data_json = json.dumps(dict(
        room_id=room.id, title=room.title, text=text, url=room_url(room),
        **data))
    return db.session.execute(
        sa.insert(Notice).from_select(
            ['user_id', 'kind', 'data_json', 'created_at'],
            recipients.add_columns(
                sa.literal(kind), sa.literal(data_json),
                sa.literal(utcnow())))).rowcount


def asked_to_be_told(room):
    """The ids of the users who asked to be told about the room and have not
    been told."""
    return sa.select(AudioRoomInterest.user_id).where(
        AudioRoomInterest.room_id == room.id,
        AudioRoomInterest.notified_at.is_(None))


def mark_interested_told(room, now):
    """Mark every user who asked to be told about the room as told. Every
    caller holds the room row and has just won the move of its state or the
    claim on followers_notified_at, so the users it sent a notice to are
    exactly the ones this marks, and none is told twice."""
    db.session.execute(
        sa.update(AudioRoomInterest)
        .where(AudioRoomInterest.room_id == room.id,
               AudioRoomInterest.notified_at.is_(None))
        .values(notified_at=now).execution_options(synchronize_session=False))


def notify_started(room, host, now):
    """Tell the host's followers, and the users who asked to be told, that the
    room is live. Once per room: the claim on followers_notified_at is a
    conditional UPDATE. A user `told_clause` rules out is not told, and
    neither is the host. Returns how many were."""
    claimed = db.session.execute(
        sa.update(AudioRoom)
        .where(AudioRoom.id == room.id,
               AudioRoom.followers_notified_at.is_(None))
        .values(followers_notified_at=now)
        .execution_options(synchronize_session=False)).rowcount
    if claimed != 1:
        return 0
    db.session.expire(room, ['followers_notified_at'])
    following = sa.select(followers.c.follower_id.label('user_id')).where(
        followers.c.followed_id == host.id)
    candidates = sa.union(following, asked_to_be_told(room)).subquery()
    recipients = sa.select(candidates.c.user_id).where(
        candidates.c.user_id != host.id,
        told_clause(room, candidates.c.user_id))
    told = send_notices(
        'room_started', room, '%s is live: %s' % (host.username, room.title),
        recipients, host_id=host.id)
    mark_interested_told(room, now)
    return told


def notify_cancelled(room, now):
    """Tell the users who asked to be told that the room was cancelled, once
    each, except those `told_clause` rules out. Returns how many were told."""
    recipients = asked_to_be_told(room).where(
        told_clause(room, AudioRoomInterest.user_id))
    told = send_notices(
        'room_cancelled', room, 'The room "%s" was cancelled.' % room.title,
        recipients)
    mark_interested_told(room, now)
    return told


# Creating and moving a room

def create_room(host, title, tags, audience, starts_at, now):
    room = AudioRoom(
        host_id=host.id, title=clean_title(title),
        tags_json=json.dumps(clean_tags(tags)),
        audience=clean_audience(audience), status='scheduled',
        starts_at=starts_at, created_at=now, updated_at=now)
    db.session.add(room)
    db.session.flush()
    db.session.add(AudioRoomMember(room_id=room.id, user_id=host.id,
                                   role='host', joined_at=now,
                                   last_seen_at=now))
    return room


def go_live(room, actor, host, now):
    transition(room, 'live', now)
    member = get_member(room, host.id)
    member.left_at = None
    member.last_seen_at = now
    AuditLog.record(actor, 'room_started', target=room)
    notify_started(room, host, now)


def schedule_room(host, title, tags, starts_at, audience='public', now=None):
    """Schedule a room for `starts_at`, up to SCHEDULE_DAYS_MAX days ahead."""
    now = now or utcnow()
    moment = clean_starts_at(starts_at, now)
    room = create_room(host, title, tags, audience, moment, now)
    db.session.commit()
    return room


def start_room_now(host, title, tags, audience='public', now=None):
    """Open a live room at once. The host's followers are told once."""
    now = now or utcnow()
    room = create_room(host, title, tags, audience, now, now)
    try:
        go_live(room, host, host, now)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return room


def start_room(host, room_id, now=None):
    """Move a scheduled room to live. Only the host can."""
    now = now or utcnow()
    with locked_room(host, room_id) as room:
        require_host(room, host)
        if room.status != 'scheduled':
            raise wrong_state(room, 'started')
        go_live(room, host, host, now)
        db.session.commit()
    return room


def close_room(room, actor, reason, now):
    """Move the locked live room to ended: everyone in it has left, the join
    tokens stop working and the end is audited."""
    transition(room, 'ended', now, reason)
    db.session.execute(
        sa.update(AudioRoomMember)
        .where(AudioRoomMember.room_id == room.id,
               AudioRoomMember.left_at.is_(None))
        .values(left_at=now, hand_raised_at=None)
        .execution_options(synchronize_session=False))
    db.session.execute(
        sa.update(AudioRoomToken)
        .where(AudioRoomToken.room_id == room.id,
               AudioRoomToken.revoked_at.is_(None))
        .values(revoked_at=now).execution_options(synchronize_session=False))
    AuditLog.record(actor, 'room_ended', target=room, reason=reason)


def end_room(host, room_id, now=None):
    """Move a live room to ended. Only the host can."""
    now = now or utcnow()
    with locked_room(host, room_id) as room:
        require_host(room, host)
        close_room(room, host, END_BY_HOST, now)
        db.session.commit()
    return room


def cancel_in_place(room, actor, reason, now):
    """Move the locked scheduled room to cancelled, tell the users who asked
    to be told, once, and audit it. Returns how many were told."""
    transition(room, 'cancelled', now, reason)
    AuditLog.record(actor, 'room_cancelled', target=room, reason=reason)
    return notify_cancelled(room, now)


def cancel_room(host, room_id, now=None):
    """Move a scheduled room to cancelled. Only the host can."""
    now = now or utcnow()
    with locked_room(host, room_id) as room:
        require_host(room, host)
        cancel_in_place(room, host, CANCEL_BY_HOST, now)
        db.session.commit()
    return room


# The rooms job

def late_room_ids(now, after=0, limit=None):
    """The ids, in order and above `after`, of the scheduled rooms that are
    LATE_CANCEL_AFTER late or more; at most `limit` of them."""
    return list(db.session.scalars(
        sa.select(AudioRoom.id).where(
            AudioRoom.status == 'scheduled', AudioRoom.id > after,
            AudioRoom.starts_at <= now - LATE_CANCEL_AFTER)
        .order_by(AudioRoom.id).limit(limit)))


def unattended_room_ids(now, after=0, limit=None):
    """The ids, in order and above `after`, of the live rooms whose host or
    co-host was last seen STAFF_ABSENT_AFTER ago or longer (the start of the
    room when none was seen); at most `limit` of them."""
    seen = sa.func.coalesce(AudioRoom.last_staff_seen_at,
                            AudioRoom.started_at, AudioRoom.starts_at)
    return list(db.session.scalars(
        sa.select(AudioRoom.id).where(
            AudioRoom.status == 'live', AudioRoom.id > after,
            seen <= now - STAFF_ABSENT_AFTER)
        .order_by(AudioRoom.id).limit(limit)))


def cancel_if_late(room_id, now):
    """Cancel the room if it is still scheduled and started 30 minutes ago or
    more. Returns the number of users told, or None when nothing was done, so
    a second run of the job on the same room does nothing."""
    try:
        room = lock_room(room_id)
        if (room.status != 'scheduled'
                or room.starts_at > now - LATE_CANCEL_AFTER):
            db.session.rollback()
            return None
        told = cancel_in_place(room, None, CANCEL_LATE, now)
        db.session.commit()
        return told
    except Exception:
        db.session.rollback()
        raise


def end_if_unattended(room_id, now):
    """End the room if it is still live and its staff were last seen 5
    minutes ago or more. Returns True when it was ended."""
    try:
        room = lock_room(room_id)
        seen = (room.last_staff_seen_at or room.started_at
                or room.starts_at)
        if room.status != 'live' or seen > now - STAFF_ABSENT_AFTER:
            db.session.rollback()
            return False
        close_room(room, None, END_NO_STAFF, now)
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        raise


# Membership

def join_room(user, room_id, now=None):
    """Join a live room as a listener (as the host when `user` is the host).
    A user who was removed gets the 403, and the 501st listener the 409 "Room
    is full". Joining again while in the room changes nothing. Returns the
    member."""
    now = now or utcnow()
    with locked_room(user, room_id) as room:
        member = get_member(room, user.id)
        if member is not None and member.removed_at is not None:
            raise RoomError(403, _l('You were removed from this room.'))
        check_live(room)
        if not is_active(member):
            role = 'host' if user.id == room.host_id else 'listener'
            if role == 'listener' and count_role(
                    room, 'listener') >= LISTENERS_MAX:
                raise RoomError(409, _l('Room is full'))
            if member is None:
                member = AudioRoomMember(room_id=room.id, user_id=user.id,
                                         joined_at=now)
                db.session.add(member)
            member.role = role
            member.muted = False
            member.hand_raised_at = None
            member.left_at = None
        member.last_seen_at = now
        if member.role in STAFF_ROLES:
            room.last_staff_seen_at = now
        db.session.commit()
    return member


def leave_room(user, room_id, now=None):
    """Leave the room. A speaker or co-host goes back to listener first, with
    an audit row. Leaving when not in the room changes nothing. Whoever has a
    member row can leave without the room being visible to them any more: a
    follower who stopped following, a speaker who is not a follower and a user
    in a block with the host must be able to give up their place, which counts
    towards the limits. A user with no member row who cannot see the room gets
    the 404, as everywhere. Returns the member, or None when there was none to
    leave."""
    now = now or utcnow()
    try:
        room = lock_room(room_id)
        member = get_member(room, user.id)
        if member is None and not can_see(user, room):
            raise not_found()
        if not is_active(member):
            db.session.rollback()
            return None
        if member.role in ('cohost', 'speaker'):
            AuditLog.record(user, 'room_role_changed', target=room,
                            user_id=user.id, from_role=member.role,
                            to_role='listener', reason='left')
            member.role = 'listener'
        member.muted = False
        member.hand_raised_at = None
        member.left_at = now
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return member


def raise_hand(user, room_id, now=None):
    """A listener asks to speak. Raising it again changes nothing. A room that
    is not live is the 409 that names its state, whether the user was in it or
    not."""
    now = now or utcnow()
    with locked_room(user, room_id) as room:
        check_live(room)
        member = get_member(room, user.id)
        if not is_active(member):
            raise RoomError(403, _l('Join the room first.'))
        if member.role != 'listener':
            raise RoomError(409, _l('You are already on stage.'))
        if member.hand_raised_at is None:
            member.hand_raised_at = now
        db.session.commit()
    return member


def lower_hand(actor, room_id, user_id=None):
    """Lower a raised hand: one's own, or, for the host or a co-host, anyone's.
    Lowering a hand that is not raised changes nothing. A room that is not live
    is the 409 that names its state."""
    user_id = actor.id if user_id is None else user_id
    with locked_room(actor, room_id) as room:
        check_live(room)
        if user_id == actor.id:
            member = get_member(room, user_id)
            if not is_active(member):
                raise RoomError(403, _l('Join the room first.'))
        else:
            require_staff(room, actor)
            member = require_target(room, user_id)
        member.hand_raised_at = None
        db.session.commit()
    return member


def check_blocks(room, target):
    """The 409 when `target` blocked, or is blocked by, anyone on stage."""
    stage = set(db.session.scalars(
        sa.select(AudioRoomMember.user_id).where(
            AudioRoomMember.room_id == room.id,
            AudioRoomMember.role.in_(STAGE_ROLES), *active_members())))
    stage.add(room.host_id)
    stage.discard(target.id)
    blocked = db.session.scalar(sa.select(sa.exists().where(sa.or_(
        sa.and_(UserBlock.blocker_id == target.id,
                UserBlock.blocked_id.in_(sorted(stage))),
        sa.and_(UserBlock.blocker_id.in_(sorted(stage)),
                UserBlock.blocked_id == target.id)))))
    if blocked:
        raise RoomError(409, _l("This user can't be invited to this room."))


def change_role(room, actor, member, role, **detail):
    """Give `member` a new role and audit it. A new role clears the raised
    hand and the mute."""
    AuditLog.record(actor, 'room_role_changed', target=room,
                    user_id=member.user_id, from_role=member.role,
                    to_role=role, **detail)
    member.role = role
    member.muted = False
    member.hand_raised_at = None


def invite(actor, room_id, user_id, role, now=None):
    """Put a user on stage as a speaker or, when the host asks, a co-host. The
    user need not be in the room yet. The 11th speaker and the 3rd co-host are
    a 409, and so is a user who blocked or is blocked by anyone on stage.
    Inviting a user to the role they have changes nothing. Returns the
    member."""
    now = now or utcnow()
    with locked_room(actor, room_id) as room:
        acting = require_staff(room, actor)
        target = (db.session.get(User, user_id) if valid_id(user_id)
                  else None)
        if target is None:
            raise user_not_found()
        if role not in INVITE_ROLES:
            raise RoomError(400, _l('The role must be speaker or cohost.'))
        member = get_member(room, target.id)
        was = member.role if is_active(member) else None
        if acting != 'host' and 'cohost' in (role, was):
            raise RoomError(403, _l('Only the host can do this.'))
        check_open(room)
        if target.id == room.host_id:
            raise RoomError(409, _l('The host is already on stage.'))
        if member is not None and member.removed_at is not None:
            raise RoomError(409, _l('This user was removed from this room.'))
        if was == role:
            db.session.rollback()
            return member
        if role == 'speaker' and count_role(
                room, 'speaker', excluding=target.id) >= SPEAKERS_MAX:
            raise RoomError(409, _l(
                'The room already has %(max)d speakers.', max=SPEAKERS_MAX))
        if role == 'cohost' and count_role(
                room, 'cohost', excluding=target.id) >= COHOSTS_MAX:
            raise RoomError(409, _l(
                'The room already has %(max)d co-hosts.', max=COHOSTS_MAX))
        check_blocks(room, target)
        if member is None:
            member = AudioRoomMember(room_id=room.id, user_id=target.id,
                                     joined_at=now, role='listener')
            db.session.add(member)
        elif was is None:
            member.left_at = None
            member.role = 'listener'
        change_role(room, actor, member, role)
        if was not in STAGE_ROLES:
            send_notice(
                target, 'room_invite', room,
                '%s invited you to %s "%s".' % (
                    actor.username,
                    'co-host' if role == 'cohost' else 'speak in',
                    room.title),
                role=role)
        db.session.commit()
    return member


def stage_target(room, acting, user_id):
    """The active member `user_id` for an action on a speaker or co-host. The
    host cannot be the target, and only the host acts on a co-host."""
    member = require_target(room, user_id)
    if member.role == 'host' or (member.role == 'cohost'
                                 and acting != 'host'):
        raise RoomError(403, _l('You cannot do this to this user.'))
    return member


def set_muted(actor, room_id, user_id, muted):
    """Mute or unmute a speaker or co-host. Only the host or a co-host can,
    and only the host can mute a co-host. A mute that is already in place
    changes nothing."""
    with locked_room(actor, room_id) as room:
        acting = require_staff(room, actor)
        member = stage_target(room, acting, user_id)
        check_live(room)
        if member.role == 'listener':
            raise RoomError(409, _l('Only a speaker can be muted.'))
        if member.muted != muted:
            member.muted = muted
            AuditLog.record(actor, 'room_muted' if muted else 'room_unmuted',
                            target=room, user_id=member.user_id)
        db.session.commit()
    return member


def move_to_listener(actor, room_id, user_id):
    """Send a speaker or co-host back to the listeners. The 409 "Room is full"
    when there is no place for another listener."""
    with locked_room(actor, room_id) as room:
        acting = require_staff(room, actor)
        member = stage_target(room, acting, user_id)
        check_open(room)
        if member.role == 'listener':
            raise RoomError(409, _l('This user is already a listener.'))
        if count_role(room, 'listener') >= LISTENERS_MAX:
            raise RoomError(409, _l('Room is full'))
        change_role(room, actor, member, 'listener', reason='moved')
        db.session.commit()
    return member


def remove_member(actor, room_id, user_id, now=None):
    """Remove a user from the room: they leave it and cannot join again. Only
    the host can remove a co-host. Removing a user who was removed changes
    nothing. The user may already have left."""
    now = now or utcnow()
    with locked_room(actor, room_id) as room:
        acting = require_staff(room, actor)
        member = get_member(room, user_id)
        if member is None:
            raise RoomError(404, _l('This user is not in this room.'))
        if member.role == 'host' or (member.role == 'cohost'
                                     and acting != 'host'):
            raise RoomError(403, _l('You cannot do this to this user.'))
        check_open(room)
        if member.removed_at is None:
            AuditLog.record(actor, 'room_member_removed', target=room,
                            user_id=member.user_id, role=member.role)
            member.removed_at = now
            member.left_at = member.left_at or now
            member.role = 'listener'
            member.muted = False
            member.hand_raised_at = None
            db.session.execute(
                sa.update(AudioRoomToken)
                .where(AudioRoomToken.room_id == room.id,
                       AudioRoomToken.user_id == member.user_id,
                       AudioRoomToken.revoked_at.is_(None))
                .values(revoked_at=now)
                .execution_options(synchronize_session=False))
            send_notice(db.session.get(User, member.user_id), 'room_removed',
                        room, 'You were removed from the room "%s".'
                        % room.title)
        db.session.commit()
    return member


# Interest

def add_interest(user, room_id, now=None):
    """Ask to be told about a scheduled room. Asking twice changes nothing."""
    now = now or utcnow()
    with locked_room(user, room_id) as room:
        if room.status != 'scheduled':
            raise RoomError(409, _l(
                'This room is %(state)s, not scheduled.', state=room.status))
        if not is_interested(user, room):
            db.session.add(AudioRoomInterest(room_id=room.id,
                                             user_id=user.id, created_at=now))
        db.session.commit()
    return True


def remove_interest(user, room_id):
    """Stop asking to be told about a room. Not having asked changes
    nothing."""
    with locked_room(user, room_id) as room:
        db.session.execute(sa.delete(AudioRoomInterest).where(
            AudioRoomInterest.room_id == room.id,
            AudioRoomInterest.user_id == user.id))
        db.session.commit()
    return False


def log_failure(name, room_id, exc):
    current_app.logger.error('%s failed for room %d: %s', name, room_id,
                             type(exc).__name__)
