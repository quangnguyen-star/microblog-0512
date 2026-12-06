"""What an author sees about their own hidden and removed posts."""
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional
import sqlalchemy as sa
from app import db
from app.models import Appeal, Decision
from app.moderation import utcnow
from app.moderation.rules import APPEAL_WINDOW_DAYS, REASON_LABELS

# The posts a moderation step has hidden. Their author still sees them on their
# own profile, labelled, and an admin cannot unhide them by hand. A post an
# admin hid by hand is not one of them.
MODERATED_STATUSES = ('hidden_pending', 'removed')


@dataclass
class ModerationView:
    status: str
    reason_label: Optional[str]
    note: Optional[str]
    appeal: Optional[Appeal]
    can_appeal: bool


def appeal_window_open(decision):
    """Mirrors file_appeal: a removal with no decision on record stays open."""
    if decision is None:
        return True
    return utcnow() - decision.created_at <= timedelta(
        days=APPEAL_WINDOW_DAYS)


def moderation_views(posts):
    """Map post id to a ModerationView for each hidden or removed post, and
    for a restored post that was appealed: restoring on appeal takes the post
    out of the removed status, and the author still sees the outcome."""
    moderated = [post for post in posts
                 if post.moderation_status in MODERATED_STATUSES]
    removed = [post for post in moderated
               if post.moderation_status == 'removed']
    restored = [post for post in posts if post.moderation_status == 'restored']
    decisions = {}
    appeals = {}
    if removed:
        decision_ids = {post.removal_decision_id for post in removed
                        if post.removal_decision_id is not None}
        decisions = {
            decision.id: decision for decision in db.session.scalars(
                sa.select(Decision).where(Decision.id.in_(decision_ids)))}
    if removed or restored:
        appeals = {
            appeal.post_id: appeal for appeal in db.session.scalars(
                sa.select(Appeal).where(Appeal.post_id.in_(
                    [post.id for post in removed + restored])))}

    views = {}
    for post in moderated:
        decision = decisions.get(post.removal_decision_id)
        appeal = appeals.get(post.id)
        reason = decision.reason if decision is not None else None
        views[post.id] = ModerationView(
            status=post.moderation_status,
            reason_label=(str(REASON_LABELS.get(reason, reason))
                          if reason else None),
            note=decision.note if decision is not None else None,
            appeal=appeal,
            can_appeal=(post.moderation_status == 'removed'
                        and appeal is None
                        and appeal_window_open(decision)))
    for post in restored:
        if post.id in appeals:
            views[post.id] = ModerationView(
                status='restored', reason_label=None, note=None,
                appeal=appeals[post.id], can_appeal=False)
    return views
