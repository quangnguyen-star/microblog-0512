"""Reporting a direct message and the moderator decisions on those reports."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
import sqlalchemy.orm as so
from sqlalchemy.exc import IntegrityError
from app import db
from app.api.bookmarks import MAX_POST_ID
from app.messaging import MessagingError
from app.messaging.rules import MESSAGE_REPORT_REASONS
from app.models import (
    AuditLog, ConversationParticipant, DirectMessage, MessageDecision,
    MessageReport, Notice, User, Warning)
from app.moderation import ModerationError, utcnow
from app.moderation.decisions import REPORT_STATUS_AFTER, block_after_warnings
from app.moderation.reports import clean_note as clean_report_note
from app.moderation.rules import DECISION_ACTIONS

REPORTER_NOTICE = {
    'dismiss': 'message_report_dismissed',
    'remove': 'message_report_actioned',
    'warn': 'message_report_actioned',
}


@dataclass
class MessageQueueRow:
    message: DirectMessage
    sender: User
    reasons: Counter
    count: int
    oldest_report_at: datetime

    @property
    def age_hours(self):
        age = utcnow() - self.oldest_report_at
        return round(age.total_seconds() / 3600, 1)


def can_handle_message_reports(user):
    """Who reads and decides on reported messages. The only place that says."""
    return bool(user.is_admin)


def clean_note(note):
    """Strip a free-text note: blank is None, too long is a 400."""
    try:
        return clean_report_note(note)
    except ModerationError as error:
        raise MessagingError(error.status, error.message) from None


def require_handler(user):
    if not can_handle_message_reports(user):
        raise MessagingError(
            403, _l('Only an admin can handle message reports.'))


def is_participant(user, message):
    return db.session.scalar(
        sa.select(ConversationParticipant.user_id).where(
            ConversationParticipant.conversation_id
            == message.conversation_id,
            ConversationParticipant.user_id == user.id)) is not None


def require_reportable(reporter, message):
    """Refuse with a 403 or 404 unless `reporter` may report `message`.

    A message is reported by the other person in its conversation, and one
    that was deleted is as good as gone.
    """
    if not is_participant(reporter, message):
        raise MessagingError(
            403, _l('You can only report a message from your own '
                    'conversations.'))
    if message.sender_id == reporter.id:
        raise MessagingError(
            403, _l('You cannot report your own message.'))
    if message.deleted_at is not None:
        raise MessagingError(404, _l('Message not found.'))


def already_reported(reporter, message):
    return db.session.scalar(sa.select(MessageReport.id).where(
        MessageReport.reporter_id == reporter.id,
        MessageReport.message_id == message.id).limit(1)) is not None


def report_message(reporter, message, reason, note=None):
    require_reportable(reporter, message)
    if reason not in MESSAGE_REPORT_REASONS:
        raise MessagingError(400, _l('Pick a reason for the report.'))
    note = clean_note(note)
    if already_reported(reporter, message):
        raise MessagingError(
            409, _l('You have already reported this message.'))

    report = MessageReport(message=message, reporter=reporter, reason=reason,
                           note=note)
    db.session.add(report)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        raise MessagingError(
            409, _l('You have already reported this message.')) from None
    AuditLog.record(reporter, 'message_report_filed', target=report,
                    reason=reason)
    db.session.commit()
    return report


def open_reports_of(message):
    return db.session.scalars(
        sa.select(MessageReport)
        .where(MessageReport.message_id == message.id,
               MessageReport.status == 'open')
        .order_by(MessageReport.created_at, MessageReport.id)).all()


def message_queue_rows(viewer):
    require_handler(viewer)
    query = (
        sa.select(MessageReport).join(MessageReport.message)
        .where(MessageReport.status == 'open',
               DirectMessage.sender_id != viewer.id)
        .options(so.contains_eager(MessageReport.message)
                 .joinedload(DirectMessage.sender)))
    by_message = {}
    for report in db.session.scalars(query):
        by_message.setdefault(report.message_id, []).append(report)

    rows = []
    for reports in by_message.values():
        message = reports[0].message
        rows.append(MessageQueueRow(
            message=message, sender=message.sender,
            reasons=Counter(r.reason for r in reports), count=len(reports),
            oldest_report_at=min(r.created_at for r in reports)))
    rows.sort(key=lambda row: (row.oldest_report_at, row.message.id))
    return rows


def close_open_reports(message, decision, now):
    """Close the message's open reports under `decision` and say how many.

    The WHERE clause is the guard: of two admins deciding at once only one
    UPDATE finds open rows, the other closes none.
    """
    result = db.session.execute(
        sa.update(MessageReport)
        .where(MessageReport.message_id == message.id,
               MessageReport.status == 'open')
        .values(status=REPORT_STATUS_AFTER[decision.action], decided_at=now,
                decision_id=decision.id)
        .execution_options(synchronize_session=False))
    return result.rowcount


def reporters_of(decision):
    return db.session.scalars(
        sa.select(User)
        .join(MessageReport, MessageReport.reporter_id == User.id)
        .where(MessageReport.decision_id == decision.id)
        .order_by(User.id)).all()


def decide_message_reports(moderator, message, action, reason=None,
                           note=None):
    if not can_handle_message_reports(moderator):
        raise MessagingError(
            403, _l('Only an admin can decide on message reports.'))
    if message.sender_id == moderator.id:
        raise MessagingError(
            403, _l('You cannot decide on reports about your own message.'))
    if action not in DECISION_ACTIONS:
        raise MessagingError(400, _l('Pick a decision.'))
    if action == 'remove' and reason not in MESSAGE_REPORT_REASONS:
        raise MessagingError(400, _l('Pick a reason for the removal.'))
    note = clean_note(note)
    if action != 'remove':
        reason = note = None
    if not open_reports_of(message):
        raise MessagingError(
            409, _l('This message has no open reports to decide on.'))

    now = utcnow()
    decision = MessageDecision(message=message, moderator=moderator,
                               action=action, reason=reason, note=note)
    db.session.add(decision)
    db.session.flush()
    closed = close_open_reports(message, decision, now)
    if not closed:
        db.session.rollback()
        raise MessagingError(
            409, _l('This message has no open reports to decide on.'))

    sender = message.sender
    warning = None
    if action == 'remove':
        # The content stays until the retention purge; only the flag is set.
        if message.deleted_at is None:
            message.deleted_at = now
            message.deleted_by_id = moderator.id
        Notice.send(sender, 'message_removed', reason=reason, note=note)
    elif action == 'warn':
        warning = Warning(user=sender, created_at=now)
        db.session.add(warning)
        Notice.send(sender, 'message_warned')
    for reporter in reporters_of(decision):
        Notice.send(reporter, REPORTER_NOTICE[action])
    AuditLog.record(moderator, 'message_decision_' + action, target=decision,
                    reason=reason, note=note, reports_closed=closed)
    if warning is not None:
        AuditLog.record(moderator, 'warning_issued', target=warning)
        block_after_warnings(sender, None, now)
    db.session.commit()
    return decision


def admin_message_view(viewer, message_id):
    """The reported message, for an admin and only while a report is open.

    It is the only way an admin reads a message, and it shows the message
    alone, never the conversation around it.
    """
    require_handler(viewer)
    if not 0 < message_id <= MAX_POST_ID:
        raise MessagingError(404, _l('Message not found.'))
    message = db.session.get(DirectMessage, message_id)
    if message is None:
        raise MessagingError(404, _l('Message not found.'))
    if not open_reports_of(message):
        raise MessagingError(
            403, _l('This message has no open reports.'))
    return message
