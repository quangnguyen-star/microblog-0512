"""The drafts waiting for an owner's decision: listing them, approving them
(with an edit if the owner wants one), rejecting them and letting them
expire."""
from datetime import timedelta
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.agents import AgentError, audit, checks
from app.agents.publishing import (
    CONTROL_ERROR, check_owner, naive_utc, post_draft)
from app.models import Agent, AgentDraft
from app.moderation import utcnow

PENDING_TTL = timedelta(hours=6)

PROBLEMS = {
    'empty': _l('A post is not empty.'),
    'too_long': _l('A post is at most %(max)d characters.',
                   max=checks.TEXT_MAX),
    'control_chars': CONTROL_ERROR,
    'off_list_tag': _l('Use only the hashtags of this agent.'),
    'blocked_mention': _l('You cannot mention a person who blocked you.'),
    'avoid_word': _l('The text uses a word this agent avoids.'),
}


def agent_of(owner, draft):
    """The agent a draft belongs to, when `owner` owns it."""
    agent = db.session.get(Agent, draft.agent_id)
    check_owner(owner, agent)
    return agent


def list_inbox(owner, agent=None, now=None):
    """The owner's pending drafts, newest first: those of one agent, or of
    every agent they have. A draft past its time is not listed even when the
    job has not marked it expired yet."""
    now = naive_utc(now) if now is not None else utcnow()
    query = (
        sa.select(AgentDraft)
        .join(Agent, Agent.id == AgentDraft.agent_id)
        .where(Agent.owner_id == owner.id, AgentDraft.status == 'pending',
               sa.or_(AgentDraft.expires_at.is_(None),
                      AgentDraft.expires_at > now))
        .order_by(AgentDraft.created_at.desc(), AgentDraft.id.desc()))
    if agent is not None:
        query = query.where(Agent.id == agent.id)
    return db.session.scalars(query).all()


def expire_drafts(now, draft_id=None):
    """Mark the pending drafts whose time has come as expired, and audit
    each one; every draft, or only `draft_id`. Returns how many it expired.
    A draft whose agent is gone is expired too, with no entry to write."""
    query = sa.select(AgentDraft.id, AgentDraft.agent_id).where(
        AgentDraft.status == 'pending', AgentDraft.expires_at.is_not(None),
        AgentDraft.expires_at <= now)
    if draft_id is not None:
        query = query.where(AgentDraft.id == draft_id)
    expired = 0
    for found_id, agent_id in db.session.execute(query).all():
        taken = db.session.execute(
            sa.update(AgentDraft)
            .where(AgentDraft.id == found_id, AgentDraft.status == 'pending')
            .values(status='expired', decided_at=now)
            .execution_options(synchronize_session=False)).rowcount == 1
        if taken:
            agent = db.session.get(Agent, agent_id)
            if agent is not None:
                audit.record(None, 'agent_draft_expired', agent,
                             draft_id=found_id)
            expired += 1
        db.session.commit()
    return expired


def approve_draft(owner, draft, text=None, now=None):
    """Post the pending draft, as it is or as the owner's `text`, and return
    the post. A paused agent, a draft that is not pending or past its time
    is 409, and an edit that breaks a check is 400."""
    now = naive_utc(now) if now is not None else utcnow()
    agent = agent_of(owner, draft)
    if draft.status != 'pending':
        raise AgentError(409, _l('This draft is not waiting for approval.'))
    if draft.expires_at is not None and draft.expires_at <= now:
        expire_drafts(now, draft.id)
        raise AgentError(409, _l('This draft has expired.'))
    if agent.status != 'active':
        raise AgentError(409, _l('This agent is paused.'))
    if text is None:
        text = draft.text
    elif not isinstance(text, str):
        raise AgentError(400, PROBLEMS['empty'])
    text = checks.normalize_newlines(text).strip()
    codes = checks.problems(
        owner, text, allowed=checks.allowed_tags(agent),
        avoid=checks.avoid_list(agent))
    if codes:
        raise AgentError(400, PROBLEMS[codes[0]])
    post = post_draft(draft, agent, owner, 'approved', now, text=text,
                      actor=owner)
    if post is None:
        raise AgentError(409, _l('This draft is not waiting for approval.'))
    return post


def reject_draft(owner, draft, now=None):
    """Throw the pending draft away."""
    now = naive_utc(now) if now is not None else utcnow()
    agent = agent_of(owner, draft)
    taken = db.session.execute(
        sa.update(AgentDraft)
        .where(AgentDraft.id == draft.id, AgentDraft.status == 'pending')
        .values(status='rejected', decided_at=now)
        .execution_options(synchronize_session=False)).rowcount == 1
    if not taken:
        db.session.rollback()
        raise AgentError(409, _l('This draft is not waiting for approval.'))
    audit.record(owner, 'agent_draft_rejected', agent, draft_id=draft.id)
    db.session.commit()
    return draft
