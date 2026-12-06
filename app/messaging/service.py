"""Conversations and direct messages: start, send, unsend, list, mark seen.

Every function that writes commits once and raises MessagingError. Nothing
here uses request, current_user or url_for, so it runs the same from a view,
the API or a test. Messages use lazy_gettext, because an eager gettext raises
outside a request. The check order is 404, 403, 409, 400, 413, then 429: a
rate limit is the last thing asked.
"""
from dataclasses import dataclass
from datetime import timedelta
import math
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.gifs import is_giphy_url
from app.messaging import MessagingError
from app.messaging.rules import (
    BODY_MAX, GENERIC_REFUSAL, RATE_CONVERSATIONS,
    RATE_CONVERSATIONS_WINDOW_HOURS, RATE_MESSAGES,
    RATE_MESSAGES_WINDOW_SECONDS, SLOW_DOWN, UNSEND_WINDOW_MINUTES)
from app.models import (
    Conversation, ConversationParticipant, DirectMessage, DirectMessageImage,
    User, UserBlock)
from app.moderation import utcnow
from app.pagination import MAX_PAGE

PRIVACY_NOBODY = 'nobody'


@dataclass
class Page:
    """One page of a list. `pages` is at least 1, even for an empty list."""
    items: list
    page: int
    per_page: int
    total: int
    pages: int
    has_next: bool
    has_prev: bool


@dataclass
class ConversationRow:
    conversation: Conversation
    other: User
    last_message: DirectMessage
    unread_count: int


def make_page(items, page, per_page, total):
    pages = max(math.ceil(total / per_page), 1)
    return Page(items=items, page=page, per_page=per_page, total=total,
                pages=pages, has_next=page < pages, has_prev=page > 1)


def clamp_paging(page, per_page):
    return min(max(page, 1), MAX_PAGE), max(per_page, 1)


def not_found():
    return MessagingError(404, _l('This conversation does not exist.'))


def message_not_found():
    return MessagingError(404, _l('This message does not exist.'))


def already_unsent():
    return MessagingError(409, _l('This message was already unsent.'))


# Who may message whom

def is_blocked_either_way(a, b):
    query = sa.select(UserBlock.blocker_id).where(sa.or_(
        sa.and_(UserBlock.blocker_id == a.id, UserBlock.blocked_id == b.id),
        sa.and_(UserBlock.blocker_id == b.id, UserBlock.blocked_id == a.id)
    )).limit(1)
    return db.session.scalar(query) is not None


def can_message(sender, recipient):
    """Whether `sender` may message `recipient`: two different users who
    follow each other, the recipient is open to messages, and neither has
    blocked the other."""
    if sender.id == recipient.id:
        return False
    if recipient.message_privacy == PRIVACY_NOBODY:
        return False
    if not (sender.is_following(recipient)
            and recipient.is_following(sender)):
        return False
    return not is_blocked_either_way(sender, recipient)


def check_can_message(sender, recipient):
    """Raise the one generic 403, whatever the reason, so a block never
    shows."""
    if not can_message(sender, recipient):
        raise MessagingError(403, GENERIC_REFUSAL)


# Rate limits

def check_rate(created_at, owner, limit, window, now):
    """Raise 429 when `limit` rows of the user already sit in the window.

    `created_at` is the timestamp column of the table counted and `owner` the
    clause that picks the user's rows. The rows that exist are counted,
    deleted ones too; two requests at the same moment may both pass, which is
    accepted. retry_after is the seconds until enough of them have aged out
    for one more to fit.
    """
    since = now - window
    recent = (owner, created_at > since)
    count = db.session.scalar(sa.select(sa.func.count()).where(*recent))
    if count < limit:
        return
    frees_a_place = db.session.scalar(
        sa.select(created_at).where(*recent).order_by(created_at)
        .offset(count - limit).limit(1))
    wait = (frees_a_place + window - now).total_seconds()
    raise MessagingError(429, SLOW_DOWN, retry_after=max(math.ceil(wait), 1))


# Participants

def participation(user, conversation):
    """The user's participant row in the conversation, or None."""
    for row in conversation.participants:
        if row.user_id == user.id:
            return row
    return None


def require_participant(user, conversation):
    row = participation(user, conversation)
    if row is None:
        raise MessagingError(
            403, _l('You are not part of this conversation.'))
    return row


def other_user_id(user, conversation):
    if user.id == conversation.user_low_id:
        return conversation.user_high_id
    return conversation.user_low_id


def refresh_unread(user):
    """Point the user's unread-count notification at the real count. Does not
    commit."""
    user.add_notification('unread_message_count', user.unread_message_count())


# Starting a conversation

def find_conversation(low, high):
    return db.session.scalar(sa.select(Conversation).where(
        Conversation.user_low_id == low, Conversation.user_high_id == high))


def start_conversation(sender, recipient):
    """The (conversation, created) for the pair.

    An existing pair comes back as (conversation, False) and never counts
    against the limit; a new one is created with both participants.
    """
    check_can_message(sender, recipient)
    low, high = Conversation.pair_ids(sender.id, recipient.id)
    existing = find_conversation(low, high)
    if existing is not None:
        return existing, False
    now = utcnow()
    check_rate(Conversation.created_at,
               Conversation.created_by_id == sender.id,
               RATE_CONVERSATIONS,
               timedelta(hours=RATE_CONVERSATIONS_WINDOW_HOURS), now)
    conversation = Conversation(
        user_low_id=low, user_high_id=high, created_by_id=sender.id,
        created_at=now)
    conversation.participants.append(ConversationParticipant(user_id=low))
    conversation.participants.append(ConversationParticipant(user_id=high))
    db.session.add(conversation)
    try:
        db.session.commit()
    except IntegrityError:
        # The other side started the same pair a moment ago.
        db.session.rollback()
        existing = find_conversation(low, high)
        if existing is None:
            raise
        return existing, False
    return conversation, True


# Sending, seeing and unsending

def clean_body(body):
    if body is None:
        return ''
    if not isinstance(body, str):
        raise MessagingError(400, _l('The message must be text.'))
    return body.strip()


def clean_gif_url(gif_url):
    if gif_url is None:
        return None
    if isinstance(gif_url, str):
        gif_url = gif_url.strip()
        if not gif_url:
            return None
    if not is_giphy_url(gif_url):
        raise MessagingError(400, _l('Choose a GIF from GIPHY.'))
    return gif_url


def send_message(sender, conversation, body, gif_url=None, image=None):
    """Add a message from `sender` and tell the other participant.

    `image` is any object with data, mime, width and height. A message needs
    a body, a GIF or an image, and never both a GIF and an image.
    """
    require_participant(sender, conversation)
    recipient = conversation.other_user(sender)
    check_can_message(sender, recipient)
    body = clean_body(body)
    gif_url = clean_gif_url(gif_url)
    if len(body) > BODY_MAX:
        raise MessagingError(400, _l(
            'The message can be at most %(max)d characters.', max=BODY_MAX))
    if gif_url is not None and image is not None:
        raise MessagingError(
            400, _l('Send either a GIF or an image, not both.'))
    if not body and gif_url is None and image is None:
        raise MessagingError(
            400, _l('Write a message, or choose a GIF or an image.'))
    now = utcnow()
    check_rate(DirectMessage.created_at, DirectMessage.sender_id == sender.id,
               RATE_MESSAGES, timedelta(seconds=RATE_MESSAGES_WINDOW_SECONDS),
               now)
    message = DirectMessage(
        conversation_id=conversation.id, sender_id=sender.id, body=body,
        gif_url=gif_url, created_at=now)
    if image is not None:
        message.image = DirectMessageImage(
            mime=image.mime, width=image.width, height=image.height,
            data=image.data)
    db.session.add(message)
    conversation.last_message_at = now
    db.session.flush()
    refresh_unread(recipient)
    db.session.commit()
    return message


def mark_seen(viewer, conversation):
    """Stamp seen_at on the other participant's visible messages that have
    none, and return how many it stamped. The viewer's own messages are
    never touched."""
    row = require_participant(viewer, conversation)
    now = utcnow()
    query = (sa.update(DirectMessage)
             .where(DirectMessage.conversation_id == conversation.id,
                    DirectMessage.sender_id != viewer.id,
                    DirectMessage.seen_at.is_(None),
                    DirectMessage.deleted_at.is_(None))
             .values(seen_at=now)
             .execution_options(synchronize_session=False))
    if row.cleared_at is not None:
        query = query.where(DirectMessage.created_at > row.cleared_at)
    count = db.session.execute(query).rowcount
    refresh_unread(viewer)
    db.session.commit()
    return count


def unsend_message(user, message):
    """Turn the sender's own message into a tombstone, within the window."""
    if message.sender_id != user.id:
        raise MessagingError(
            403, _l('Only the sender can unsend a message.'))
    if message.deleted_at is not None:
        raise already_unsent()
    now = utcnow()
    earliest = now - timedelta(minutes=UNSEND_WINDOW_MINUTES)
    if message.created_at < earliest:
        raise MessagingError(409, _l(
            'A message can only be unsent within %(minutes)d minutes.',
            minutes=UNSEND_WINDOW_MINUTES))
    taken = db.session.execute(
        sa.update(DirectMessage)
        .where(DirectMessage.id == message.id,
               DirectMessage.deleted_at.is_(None),
               DirectMessage.created_at >= earliest)
        .values(deleted_at=now, deleted_by_id=user.id)
        .execution_options(synchronize_session=False))
    if taken.rowcount != 1:
        db.session.rollback()
        raise already_unsent()
    db.session.refresh(message)
    refresh_unread(message.conversation.other_user(user))
    db.session.commit()
    return message


def clear_conversation(user, conversation):
    """Hide everything sent so far from this participant only."""
    row = require_participant(user, conversation)
    row.cleared_at = utcnow()
    db.session.flush()
    refresh_unread(user)
    db.session.commit()


# Reads

def visible_after_clear():
    """The clause for a message the participant has not cleared. The query
    must join ConversationParticipant."""
    return sa.or_(ConversationParticipant.cleared_at.is_(None),
                  DirectMessage.created_at
                  > ConversationParticipant.cleared_at)


def listed_conversations(user, *columns):
    """A select of `columns` over the conversations in the user's list: not
    hidden by a block, and with something left after the last clear."""
    other_id = sa.case(
        (Conversation.user_low_id == user.id, Conversation.user_high_id),
        else_=Conversation.user_low_id)
    blocked_by_me = sa.exists().where(
        UserBlock.blocker_id == user.id,
        UserBlock.blocked_id == other_id).correlate(Conversation)
    something_visible = sa.exists().where(
        DirectMessage.conversation_id == Conversation.id,
        visible_after_clear()
    ).correlate(Conversation, ConversationParticipant)
    return (sa.select(*columns)
            .select_from(Conversation)
            .join(ConversationParticipant, sa.and_(
                ConversationParticipant.conversation_id == Conversation.id,
                ConversationParticipant.user_id == user.id))
            .where(something_visible, ~blocked_by_me))


def unread_counts(user, conversation_ids):
    """The unread count per conversation id, by the rule of
    User.unread_message_count."""
    query = (sa.select(DirectMessage.conversation_id, sa.func.count())
             .select_from(DirectMessage)
             .join(ConversationParticipant, sa.and_(
                 ConversationParticipant.conversation_id
                 == DirectMessage.conversation_id,
                 ConversationParticipant.user_id == user.id))
             .where(DirectMessage.conversation_id.in_(conversation_ids),
                    DirectMessage.sender_id != user.id,
                    DirectMessage.seen_at.is_(None),
                    DirectMessage.deleted_at.is_(None),
                    visible_after_clear())
             .group_by(DirectMessage.conversation_id))
    return {conversation_id: count
            for conversation_id, count in db.session.execute(query)}


def newest_visible_message(conversation, cleared_at):
    query = sa.select(DirectMessage).where(
        DirectMessage.conversation_id == conversation.id)
    if cleared_at is not None:
        query = query.where(DirectMessage.created_at > cleared_at)
    return db.session.scalar(query.order_by(
        DirectMessage.created_at.desc(), DirectMessage.id.desc()).limit(1))


def list_conversations(user, page, per_page=25):
    """The user's conversations, newest last message first, as
    ConversationRow items."""
    page, per_page = clamp_paging(page, per_page)
    total = db.session.scalar(listed_conversations(user, sa.func.count()))
    rows = db.session.execute(
        listed_conversations(user, Conversation,
                             ConversationParticipant.cleared_at)
        .order_by(Conversation.last_message_at.desc().nulls_last(),
                  Conversation.id.desc())
        .limit(per_page).offset((page - 1) * per_page)).all()
    if not rows:
        return make_page([], page, per_page, total)
    other_ids = {conversation.id: other_user_id(user, conversation)
                 for conversation, _cleared_at in rows}
    others = {other.id: other for other in db.session.scalars(
        sa.select(User).where(User.id.in_(list(set(other_ids.values())))))}
    unread = unread_counts(user, list(other_ids))
    items = [ConversationRow(
        conversation=conversation, other=others[other_ids[conversation.id]],
        last_message=newest_visible_message(conversation, cleared_at),
        unread_count=unread.get(conversation.id, 0))
        for conversation, cleared_at in rows]
    return make_page(items, page, per_page, total)


def thread_messages(viewer, conversation, page, per_page=50):
    """The messages the viewer can see, newest first. A message that was
    unsent stays in the list as a tombstone."""
    row = require_participant(viewer, conversation)
    page, per_page = clamp_paging(page, per_page)
    conditions = [DirectMessage.conversation_id == conversation.id]
    if row.cleared_at is not None:
        conditions.append(DirectMessage.created_at > row.cleared_at)
    total = db.session.scalar(
        sa.select(sa.func.count()).select_from(DirectMessage)
        .where(*conditions))
    items = list(db.session.scalars(
        sa.select(DirectMessage).where(*conditions)
        .order_by(DirectMessage.created_at.desc(), DirectMessage.id.desc())
        .limit(per_page).offset((page - 1) * per_page)))
    return make_page(items, page, per_page, total)


def access_conversation(viewer, conversation):
    """The conversation, when the viewer may open it: 403 for someone who is
    not in it (an admin too), 404 when the viewer has blocked the other
    participant, so the blocker's thread is gone while the blocked user still
    has theirs."""
    require_participant(viewer, conversation)
    blocked_by_viewer = db.session.get(
        UserBlock, (viewer.id, other_user_id(viewer, conversation)))
    if blocked_by_viewer is not None:
        raise not_found()
    return conversation


def get_conversation_for(viewer, conversation_id):
    conversation = db.session.get(Conversation, conversation_id)
    if conversation is None:
        raise not_found()
    return access_conversation(viewer, conversation)


def get_message_for(viewer, message_id):
    message = db.session.get(DirectMessage, message_id)
    if message is None:
        raise message_not_found()
    access_conversation(viewer, message.conversation)
    return message
