"""The audit entries agents write.

An entry's target is the agent, so an agent's history is every entry whose
target is that agent, whichever part of the feature wrote it. Moderators read
it through history().
"""
import sqlalchemy as sa
from app import db
from app.models import AuditLog


def record(actor, action, agent, post=None, **detail):
    """Add one audit entry about `agent`; the caller commits. `actor` is the
    user who acted, or None when the system did. The agent's name is kept in
    the detail, so the entry still reads once the agent is deleted."""
    detail.setdefault('name', agent.name)
    return AuditLog.record(actor, action, post=post, target=agent, **detail)


def history(agent, limit=None):
    """The agent's audit entries, newest first."""
    query = sa.select(AuditLog).where(
        AuditLog.target_type == 'agent', AuditLog.target_id == agent.id
    ).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    if limit is not None:
        query = query.limit(limit)
    return db.session.scalars(query).all()
