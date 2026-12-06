"""Clearing a conversation and the nightly purge of deleted messages."""
from datetime import timedelta
from threading import Event as StopSignal, Lock, Thread
import sqlalchemy as sa
import sqlalchemy.orm as so
from app import db
from app.messaging.rules import PURGE_AGE_DAYS
from app.models import (
    Conversation, ConversationParticipant, DirectMessage, DirectMessageImage,
    MessageDecision, MessageReport)
from app.moderation import utcnow

BATCH = 500

_scheduler_lock = Lock()
_scheduler_started = False


def batches(ids):
    """`ids` as lists of at most BATCH, in the order given."""
    ids = list(ids)
    for start in range(0, len(ids), BATCH):
        yield ids[start:start + BATCH]


def has_open_report():
    return sa.exists().where(MessageReport.message_id == DirectMessage.id,
                             MessageReport.status == 'open')


def deleted_before(cutoff):
    """Unsent by the sender or removed by an admin, before the cutoff."""
    return sa.and_(DirectMessage.deleted_at.is_not(None),
                   DirectMessage.deleted_at < cutoff)


def cleared_by_both_before(cutoff):
    """Both sides cleared the conversation at or after the message was
    created, and the later of the two clears is before the cutoff."""
    low = so.aliased(ConversationParticipant)
    high = so.aliased(ConversationParticipant)
    return sa.exists().where(
        Conversation.id == DirectMessage.conversation_id,
        low.conversation_id == Conversation.id,
        low.user_id == Conversation.user_low_id,
        high.conversation_id == Conversation.id,
        high.user_id == Conversation.user_high_id,
        low.cleared_at >= DirectMessage.created_at,
        high.cleared_at >= DirectMessage.created_at,
        low.cleared_at < cutoff,
        high.cleared_at < cutoff)


def purgeable(now):
    """The test a message row has to pass to be purged at `now`: no open
    report, and the wait of more than PURGE_AGE_DAYS is over either since it
    was deleted or since both sides cleared it."""
    cutoff = now - timedelta(days=PURGE_AGE_DAYS)
    return sa.and_(sa.not_(has_open_report()),
                   sa.or_(deleted_before(cutoff),
                          cleared_by_both_before(cutoff)))


def abandoned():
    """The test a conversation row has to pass to be deleted: no message left
    and both sides have cleared it."""
    low = so.aliased(ConversationParticipant)
    high = so.aliased(ConversationParticipant)
    return sa.and_(
        sa.not_(sa.exists().where(
            DirectMessage.conversation_id == Conversation.id)),
        sa.exists().where(low.conversation_id == Conversation.id,
                          low.user_id == Conversation.user_low_id,
                          low.cleared_at.is_not(None)),
        sa.exists().where(high.conversation_id == Conversation.id,
                          high.user_id == Conversation.user_high_id,
                          high.cleared_at.is_not(None)))


def purgeable_messages(now):
    """The (message id, conversation id) of every message that may be purged
    at `now`, lowest id first. Only a lead: purge_batch judges each message
    again once it holds the lock."""
    return db.session.execute(
        sa.select(DirectMessage.id, DirectMessage.conversation_id)
        .where(purgeable(now)).order_by(DirectMessage.id)).all()


def abandoned_conversation_ids():
    """The ids of the conversations that have no message and were cleared by
    both sides. Only a lead, like purgeable_messages."""
    return db.session.scalars(
        sa.select(Conversation.id).where(abandoned())
        .order_by(Conversation.id)).all()


def participant_lock(conversation_ids):
    """The statement that takes the participant rows of these conversations,
    in key order."""
    return (
        sa.select(ConversationParticipant.conversation_id,
                  ConversationParticipant.user_id)
        .where(ConversationParticipant.conversation_id.in_(conversation_ids))
        .order_by(ConversationParticipant.conversation_id,
                  ConversationParticipant.user_id)
        .with_for_update())


def lock_conversations(ids):
    """Take the conversation rows, then their participant rows, for the rest
    of the transaction, lowest id first, and return the conversation ids that
    still exist in that order.

    The purge locks every conversation it may change before it changes
    anything, then the messages, so two runs, or a run and a sender, take
    turns instead of deadlocking. The participant rows are part of the lock
    because case (b) reads their cleared_at: a user who clears the
    conversation again waits for the purge instead of committing between its
    statements. SQLite ignores FOR UPDATE and has one writer anyway; the
    condition on every delete is the second line."""
    locked = []
    for chunk in batches(sorted(ids)):
        locked += db.session.scalars(
            sa.select(Conversation.id).where(Conversation.id.in_(chunk))
            .order_by(Conversation.id).with_for_update()).all()
    for chunk in batches(locked):
        db.session.execute(participant_lock(chunk)).all()
    return locked


def lock_messages(ids):
    """Take the message rows for the rest of the transaction, lowest id
    first, and return the ids that still exist in that order."""
    locked = []
    for chunk in batches(sorted(ids)):
        locked += db.session.scalars(
            sa.select(DirectMessage.id).where(DirectMessage.id.in_(chunk))
            .order_by(DirectMessage.id).with_for_update()).all()
    return locked


def purge_batch(ids, now):
    """Purge those of the locked message `ids` that are still purgeable at
    `now`. Returns the ids judged purgeable, how many images were deleted and
    how many messages.

    Reports and decisions are never deleted: a closed report and any decision
    only lose their link to the message. A message with an open report is not
    in the judged list, so its reports are not touched."""
    judged = db.session.scalars(
        sa.select(DirectMessage.id)
        .where(DirectMessage.id.in_(ids), purgeable(now))
        .order_by(DirectMessage.id)).all()
    if not judged:
        return [], 0, 0
    images = db.session.execute(
        sa.delete(DirectMessageImage)
        .where(DirectMessageImage.message_id.in_(judged))
        .execution_options(synchronize_session=False)).rowcount
    db.session.execute(
        sa.update(MessageReport)
        .where(MessageReport.message_id.in_(judged),
               MessageReport.status != 'open')
        .values(message_id=None)
        .execution_options(synchronize_session=False))
    db.session.execute(
        sa.update(MessageDecision)
        .where(MessageDecision.message_id.in_(judged))
        .values(message_id=None)
        .execution_options(synchronize_session=False))
    messages = db.session.execute(
        sa.delete(DirectMessage)
        .where(DirectMessage.id.in_(judged), purgeable(now))
        .execution_options(synchronize_session=False)).rowcount
    return judged, images, messages


def delete_abandoned(conversation_ids):
    """Delete the locked conversations among `conversation_ids` that have no
    message left and that both sides cleared, with their participant rows.
    Returns how many conversations this run deleted.

    The judgement is made once, on the locked rows, before anything is
    deleted. The participant rows go first, as the foreign key needs, so the
    conversation delete cannot ask abandoned() again: it only re-checks that
    no message came in and that no participant row is left."""
    deleted = 0
    for chunk in batches(sorted(conversation_ids)):
        gone = db.session.scalars(
            sa.select(Conversation.id)
            .where(Conversation.id.in_(chunk), abandoned())
            .order_by(Conversation.id)).all()
        if not gone:
            continue
        db.session.execute(
            sa.delete(ConversationParticipant)
            .where(ConversationParticipant.conversation_id.in_(gone),
                   sa.not_(sa.exists().where(
                       DirectMessage.conversation_id
                       == ConversationParticipant.conversation_id)))
            .execution_options(synchronize_session=False))
        deleted += db.session.execute(
            sa.delete(Conversation)
            .where(Conversation.id.in_(gone),
                   sa.not_(sa.exists().where(
                       DirectMessage.conversation_id == Conversation.id)),
                   sa.not_(sa.exists().where(
                       ConversationParticipant.conversation_id
                       == Conversation.id)))
            .execution_options(synchronize_session=False)).rowcount
    return deleted


def refresh_last_message_at(conversation_ids):
    """Point last_message_at at the newest message that is left, or at
    nothing, in the conversations among `conversation_ids` where it still
    names a message that was purged."""
    newest = sa.select(sa.func.max(DirectMessage.created_at)).where(
        DirectMessage.conversation_id == Conversation.id).scalar_subquery()
    for chunk in batches(sorted(conversation_ids)):
        db.session.execute(
            sa.update(Conversation)
            .where(Conversation.id.in_(chunk),
                   Conversation.last_message_at.is_not(None),
                   sa.or_(newest.is_(None),
                          Conversation.last_message_at > newest))
            .values(last_message_at=newest)
            .execution_options(synchronize_session=False))


def purge_messages(now=None):
    """Purge once and commit. Returns how many messages, images and
    conversations this run deleted.

    Safe to repeat or to overlap: the candidate list is only a lead. The
    conversations are locked, then the messages, each in id order, every
    message is judged again on its locked row, and every delete carries its
    own condition, so a row another run got to first, or that gained an open
    report since the read, is left alone."""
    if now is None:
        now = utcnow()
    try:
        found = purgeable_messages(now)
        conversation_of = dict(found)
        locked = lock_conversations(
            set(conversation_of.values()) | set(abandoned_conversation_ids()))
        counts = {'messages': 0, 'images': 0, 'conversations': 0}
        touched = set()
        for ids in batches(lock_messages(list(conversation_of))):
            judged, images, messages = purge_batch(ids, now)
            touched.update(conversation_of[message_id]
                           for message_id in judged)
            counts['images'] += images
            counts['messages'] += messages
        counts['conversations'] = delete_abandoned(locked)
        refresh_last_message_at(touched)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return counts


def seconds_until_purge(now, hour):
    """Seconds from `now` (naive UTC) to the next time the clock reads `hour`
    o'clock. At the hour exactly the next one is a day away."""
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def purge_loop(app, hour, stop):
    """Wait for the next `hour` o'clock UTC, then purge, until `stop` is set.
    A failed run is logged by exception class name only and the loop goes
    on."""
    while not stop.wait(seconds_until_purge(utcnow(), hour)):
        try:
            with app.app_context():
                purge_messages()
        except Exception as exc:
            app.logger.error('message purge failed: %s', type(exc).__name__)


def start_purge_scheduler(app):
    """Start the nightly purge thread, once per process. Returns the thread,
    or None when nothing was started: under TESTING, when the configured hour
    is not 0 to 23, or when this scheduler already runs in this process."""
    global _scheduler_started
    hour = app.config['MESSAGE_PURGE_HOUR_UTC']
    if app.testing or not 0 <= hour <= 23:
        return None
    with _scheduler_lock:
        if _scheduler_started:
            return None
        thread = Thread(target=purge_loop, args=(app, hour, StopSignal()),
                        daemon=True)
        thread.start()
        _scheduler_started = True
    return thread
