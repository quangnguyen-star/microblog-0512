"""Appeals against a removal."""
from datetime import timedelta
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import Appeal, AuditLog, Decision, Notice
from app.moderation import ModerationError, utcnow
from app.moderation.rules import (
    APPEAL_NOTE_MAX, APPEAL_OUTCOMES, APPEAL_WINDOW_DAYS)

OUTCOME_STATUS = {'restore': 'restored', 'uphold': 'upheld'}


def file_appeal(author, post, note):
    if author.id != post.user_id:
        raise ModerationError(403, _l('Only the author can appeal a removal.'))
    if post.moderation_status != 'removed':
        raise ModerationError(409, _l('This post has not been removed.'))
    existing = db.session.scalar(
        sa.select(Appeal.id).where(Appeal.post_id == post.id))
    if existing is not None:
        raise ModerationError(409, _l('This removal has already been '
                                      'appealed.'))
    decision = post.removal_decision
    if decision is not None and utcnow() - decision.created_at > timedelta(
            days=APPEAL_WINDOW_DAYS):
        raise ModerationError(409, _l(
            'The appeal window of %(days)d days has closed.',
            days=APPEAL_WINDOW_DAYS))
    note = (note or '').strip()
    if not note:
        raise ModerationError(400, _l('Say why the removal was wrong.'))
    if len(note) > APPEAL_NOTE_MAX:
        raise ModerationError(400, _l(
            'The note can be at most %(max)d characters.',
            max=APPEAL_NOTE_MAX))
    appeal = Appeal(post=post, author=author,
                    removal_decision_id=post.removal_decision_id, note=note)
    try:
        db.session.add(appeal)
        AuditLog.record(author, 'appeal_filed', post=post, target=appeal)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise ModerationError(409, _l('This removal has already been '
                                      'appealed.'))
    return appeal


def can_review(viewer, appeal):
    if not viewer.can_moderate() or viewer.id == appeal.author_id:
        return False
    decision = appeal.removal_decision
    return decision is None or decision.moderator_id != viewer.id


def reviewable_appeals(viewer):
    if not viewer.can_moderate():
        return []
    query = (
        sa.select(Appeal)
        .outerjoin(Decision, Appeal.removal_decision_id == Decision.id)
        .where(Appeal.status == 'open',
               Appeal.author_id != viewer.id,
               sa.or_(Decision.id.is_(None),
                      Decision.moderator_id != viewer.id))
        .order_by(Appeal.created_at, Appeal.id))
    return list(db.session.scalars(query))


def decide_appeal(moderator, appeal, outcome):
    if not can_review(moderator, appeal):
        raise ModerationError(403, _l('You cannot decide this appeal.'))
    if outcome not in APPEAL_OUTCOMES:
        raise ModerationError(400, _l('Unknown outcome.'))
    if appeal.status != 'open':
        raise ModerationError(409, _l('This appeal has already been decided.'))
    taken = db.session.execute(
        sa.update(Appeal)
        .where(Appeal.id == appeal.id, Appeal.status == 'open')
        .values(status=OUTCOME_STATUS[outcome], decided_at=utcnow(),
                decided_by_id=moderator.id)
        .execution_options(synchronize_session=False))
    if taken.rowcount != 1:
        db.session.rollback()
        raise ModerationError(409, _l('This appeal has already been decided.'))
    db.session.refresh(appeal)
    post = appeal.post
    if outcome == 'restore':
        post.moderation_status = 'restored'
        post.hidden = False
        Notice.send(appeal.author, 'post_restored', post=post)
        AuditLog.record(moderator, 'appeal_restored', post=post,
                        target=appeal)
    else:
        Notice.send(appeal.author, 'appeal_upheld', post=post)
        AuditLog.record(moderator, 'appeal_upheld', post=post, target=appeal)
    db.session.commit()
    return appeal
