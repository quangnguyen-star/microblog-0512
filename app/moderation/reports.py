"""Report filing and the auto-hide threshold."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
import sqlalchemy.orm as so
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import AuditLog, Post, Report, User
from app.moderation import ModerationError, utcnow
from app.moderation.rules import (
    AUTO_HIDE_REPORTS, REPORT_NOTE_MAX, REPORT_REASONS, TARGET_HOURS)

REPORTABLE_STATUSES = ('visible', 'restored')


@dataclass
class QueueRow:
    post: Post
    author: User
    reasons: Counter
    count: int
    oldest_report_at: datetime
    overdue: bool
    escalated: bool

    @property
    def age_hours(self):
        age = utcnow() - self.oldest_report_at
        return round(age.total_seconds() / 3600, 1)


def clean_note(note):
    """Strip a free-text note: blank is None, over REPORT_NOTE_MAX is a 400."""
    if note is None:
        return None
    if not isinstance(note, str):
        raise ModerationError(400, _l('The note must be text.'))
    note = note.strip()
    if len(note) > REPORT_NOTE_MAX:
        raise ModerationError(400, _l(
            'The note can be at most %(max)s characters.',
            max=REPORT_NOTE_MAX))
    return note or None


def already_reported(reporter, post):
    return db.session.scalar(sa.select(Report.id).where(
        Report.reporter_id == reporter.id, Report.post_id == post.id)
        .limit(1)) is not None


def report_post(reporter, post, reason, note=None):
    if post.hidden or post.moderation_status not in REPORTABLE_STATUSES:
        raise ModerationError(404, _l('Post not found.'))
    if post.user_id == reporter.id:
        raise ModerationError(403, _l('You cannot report your own post.'))
    if reason not in REPORT_REASONS:
        raise ModerationError(400, _l('Pick a reason for the report.'))
    note = clean_note(note)
    if already_reported(reporter, post):
        raise ModerationError(409, _l('You have already reported this post.'))

    report = Report(post=post, reporter=reporter, reason=reason, note=note)
    db.session.add(report)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        raise ModerationError(
            409, _l('You have already reported this post.')) from None
    AuditLog.record(reporter, 'report_filed', post=post, target=report,
                    reason=reason)

    open_reports = db.session.scalar(
        sa.select(sa.func.count()).select_from(Report).where(
            Report.post_id == post.id, Report.status == 'open'))
    if open_reports >= AUTO_HIDE_REPORTS:
        # Set last: a flush between this and the commit would take the post
        # out of session.dirty and the search hook would not re-index it.
        post.moderation_status = 'hidden_pending'
        post.hidden = True
        AuditLog.record(None, 'post_auto_hidden', post=post)
    db.session.commit()
    return report


def queue_rows(viewer):
    if not viewer.can_moderate():
        raise ModerationError(403, _l('Only moderators can see the queue.'))
    query = (
        sa.select(Report).join(Report.post)
        .where(Report.status == 'open', Post.user_id != viewer.id)
        .options(so.contains_eager(Report.post).joinedload(Post.author)))
    by_post = {}
    for report in db.session.scalars(query):
        by_post.setdefault(report.post_id, []).append(report)

    overdue_after = timedelta(hours=TARGET_HOURS)
    now = utcnow()
    rows = []
    for reports in by_post.values():
        escalated = any(r.escalated_at is not None for r in reports)
        if escalated and not viewer.is_admin:
            continue
        oldest = min(r.created_at for r in reports)
        post = reports[0].post
        rows.append(QueueRow(
            post=post, author=post.author,
            reasons=Counter(r.reason for r in reports), count=len(reports),
            oldest_report_at=oldest, overdue=now - oldest > overdue_after,
            escalated=escalated))
    rows.sort(key=lambda row: (row.oldest_report_at, row.post.id))
    return rows
