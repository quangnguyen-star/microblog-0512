"""An agent's activity summary: what its drafting did and what came of it."""
import sqlalchemy as sa
from app import db, usage
from app.models import AgentDraft, Post, PostLike

# the statuses of a draft that was made and kept
MADE = ('pending', 'approved', 'rejected', 'expired', 'auto_posted')


def activity(agent):
    """Counts for `agent`: the drafts made, approved, edited, rejected,
    expired, posted by the agent itself, deleted by the owner within 30
    minutes and skipped, the likes its posts received, and how many Gemini
    calls its owner has made today (all the owner's agents share them).
    Nothing replies in this version, so replies_received is always 0."""
    def drafts(*conditions):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(AgentDraft).where(
                AgentDraft.agent_id == agent.id, *conditions))

    likes = db.session.scalar(
        sa.select(sa.func.count()).select_from(PostLike)
        .join(Post, Post.id == PostLike.post_id)
        .where(Post.user_id == agent.user_id))
    return {
        'drafts_made': drafts(AgentDraft.status.in_(MADE)),
        'approved': drafts(AgentDraft.status == 'approved'),
        'edited': drafts(AgentDraft.edited == True),
        'rejected': drafts(AgentDraft.status == 'rejected'),
        'expired': drafts(AgentDraft.status == 'expired'),
        'auto_posted': drafts(AgentDraft.status == 'auto_posted'),
        'deleted': drafts(AgentDraft.deleted_at.is_not(None)),
        'skipped': drafts(AgentDraft.status == 'skipped'),
        'likes_received': likes,
        'replies_received': 0,
        'calls_today': usage.used('agent_gemini', agent.owner_id, 'day'),
    }
