"""Moderator decisions on reported posts."""
from datetime import timedelta
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.models import AuditLog, Decision, Notice, Report, User, Warning
from app.moderation import ModerationError, utcnow
from app.moderation.reports import clean_note
from app.moderation.rules import (
    BLOCK_DAYS, DECISION_ACTIONS, REPORT_REASONS, WARN_LIMIT,
    WARN_WINDOW_DAYS)
from app.moderation.scores import score_for_post, scoring_enabled

REPORT_STATUS_AFTER = {
    'dismiss': 'dismissed', 'remove': 'actioned', 'warn': 'actioned'}
REPORTER_NOTICE = {
    'dismiss': 'report_dismissed', 'remove': 'report_actioned',
    'warn': 'report_actioned'}


def open_report_counts(post):
    """How many reports on the post are open, and how many of those are
    escalated."""
    return db.session.execute(
        sa.select(sa.func.count(Report.id), sa.func.count(Report.escalated_at))
        .where(Report.post_id == post.id, Report.status == 'open')).one()


def close_open_reports(post, decision, now):
    """Close the post's open reports under `decision` and say how many.

    The WHERE clause is the guard: of two moderators deciding at once only one
    UPDATE finds open rows, the other closes none.
    """
    result = db.session.execute(
        sa.update(Report)
        .where(Report.post_id == post.id, Report.status == 'open')
        .values(status=REPORT_STATUS_AFTER[decision.action], decided_at=now,
                decision_id=decision.id)
        .execution_options(synchronize_session=False))
    return result.rowcount


def reporters_of(decision):
    return db.session.scalars(
        sa.select(User).join(Report, Report.reporter_id == User.id)
        .where(Report.decision_id == decision.id).order_by(User.id)).all()


def block_after_warnings(author, post, now):
    since = now - timedelta(days=WARN_WINDOW_DAYS)
    recent = db.session.scalar(
        sa.select(sa.func.count()).select_from(Warning).where(
            Warning.user_id == author.id, Warning.created_at >= since))
    if recent < WARN_LIMIT or author.is_posting_blocked():
        return
    until = now + timedelta(days=BLOCK_DAYS)
    author.posting_blocked_until = until
    Notice.send(author, 'posting_blocked', until=until.isoformat())
    AuditLog.record(None, 'posting_blocked', post=post, target=author,
                    until=until.isoformat())


def ai_snapshot(post, action):
    """What the scoring assistant suggested, as Decision fields.

    Only a scored row counts, and only while scoring is on. The row is read
    and copied: it is never written, and nothing here changes what the
    decision does.
    """
    empty = {'ai_score_id': None, 'ai_suggestion': None, 'ai_agreed': None}
    if not scoring_enabled():
        return empty
    row = score_for_post(post.id)
    if row is None or row.status != 'scored':
        return empty
    agreed = None if row.suggestion is None else row.suggestion == action
    return {'ai_score_id': row.id, 'ai_suggestion': row.suggestion,
            'ai_agreed': agreed}


def check_can_decide(moderator, post):
    """The 403 for a post the moderator may not decide on: their own, or an
    escalated one when they are not an admin. Returns how many reports on the
    post are open."""
    if post.user_id == moderator.id:
        raise ModerationError(
            403, _l('You cannot decide on reports about your own post.'))
    open_count, escalated_count = open_report_counts(post)
    if escalated_count and not moderator.is_admin:
        raise ModerationError(
            403, _l('This post was escalated and needs an admin.'))
    return open_count


def decide_reports(moderator, post, action, reason=None, note=None):
    if not moderator.can_moderate():
        raise ModerationError(
            403, _l('Only moderators can decide on reports.'))
    open_count = check_can_decide(moderator, post)
    if action not in DECISION_ACTIONS:
        raise ModerationError(400, _l('Pick a decision.'))
    if action == 'remove' and reason not in REPORT_REASONS:
        raise ModerationError(400, _l('Pick a reason for the removal.'))
    note = clean_note(note)
    if action != 'remove':
        reason = note = None
    if not open_count:
        raise ModerationError(
            409, _l('This post has no open reports to decide on.'))

    now = utcnow()
    decision = Decision(post=post, moderator=moderator, action=action,
                        reason=reason, note=note,
                        **ai_snapshot(post, action))
    db.session.add(decision)
    db.session.flush()
    closed = close_open_reports(post, decision, now)
    if not closed:
        db.session.rollback()
        raise ModerationError(
            409, _l('This post has no open reports to decide on.'))

    author = post.author
    warning = None
    if action == 'remove':
        Notice.send(author, 'post_removed', post=post, reason=reason,
                    note=note)
    elif action == 'warn':
        warning = Warning(user=author, decision=decision, created_at=now)
        db.session.add(warning)
        Notice.send(author, 'user_warned', post=post)
    for reporter in reporters_of(decision):
        Notice.send(reporter, REPORTER_NOTICE[action], post=post)
    AuditLog.record(moderator, 'decision_' + action, post=post,
                    target=decision, reason=reason, note=note,
                    reports_closed=closed)
    if warning is not None:
        AuditLog.record(moderator, 'warning_issued', post=post,
                        target=warning)
        block_after_warnings(author, post, now)

    # Set last: a flush between this and the commit would take the post out of
    # session.dirty and the search hook would not re-index the hidden flag.
    if action == 'remove':
        post.moderation_status = 'removed'
        post.hidden = True
        post.removal_decision = decision
    elif post.moderation_status == 'hidden_pending':
        post.moderation_status = 'visible'
        post.hidden = False
    db.session.commit()
    return decision
