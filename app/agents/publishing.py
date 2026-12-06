"""Posting as an agent: the post of an approved or automatic draft, a manual
post, and taking an automatic post back.

Every post goes through make_post, which holds the agent's row for the
transaction and counts the day's posts, so two posts racing for the last of
the day's four cannot both get it. A day is the owner's calendar day in their
own time zone, not the UTC day.
"""
from datetime import datetime, time, timedelta, timezone
import json
from flask import current_app
from flask_babel import lazy_gettext as _l
from langdetect import detect, LangDetectException
import pytz
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db, search
from app.agents import AgentError, audit
from app.agents.checks import (
    TEXT_MAX, has_control_characters, normalize_newlines)
from app.feed.tags import parse_tags
from app.models import (
    Agent, AgentDraft, Appeal, AuditLog, Bookmark, Decision, ModerationScore,
    Notice, Post, Report, User)
from app.moderation import utcnow

# the agent's account posts at most this many times in its owner's local day
DAILY_POST_LIMIT = 4
DELETE_WINDOW = timedelta(minutes=30)
CONTROL_ERROR = _l('A post cannot contain control characters.')


def naive_utc(moment):
    """`moment` as a naive UTC datetime, which is what the columns hold."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def check_owner(owner, agent):
    if agent is None:
        raise AgentError(404, _l('This agent does not exist.'))
    if agent.owner_id != owner.id:
        raise AgentError(403, _l('This is not your agent.'))


def owner_zone(owner):
    """The owner's time zone, UTC when the stored name is not one."""
    try:
        return pytz.timezone(owner.timezone or 'UTC')
    except pytz.UnknownTimeZoneError:
        return pytz.utc


def owner_day(owner, now):
    """The UTC start and end of the owner's calendar day that `now` falls
    in, as naive datetimes."""
    zone = owner_zone(owner)
    today = pytz.utc.localize(now).astimezone(zone).date()
    start, end = (
        zone.localize(datetime.combine(day, time.min)).astimezone(
            pytz.utc).replace(tzinfo=None)
        for day in (today, today + timedelta(days=1)))
    return start, end


def posts_today(agent, owner, now):
    """How many posts the agent's account made in the owner's calendar day,
    the one `now` falls in, cut in the owner's time zone."""
    start, end = owner_day(owner, now)
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(Post).where(
            Post.user_id == agent.user_id, Post.timestamp >= start,
            Post.timestamp < end))


def daily_limit_reached(agent, owner, now):
    return posts_today(agent, owner, now) >= DAILY_POST_LIMIT


def language_of(text):
    try:
        return detect(text)
    except LangDetectException:
        return ''


def block_end(user):
    return user.posting_blocked_until.strftime('%Y-%m-%d %H:%M')


def posting_blocked_message(agent, owner):
    """The reason the agent's account or its owner may not post, None when
    both may. A posting block is a moderators' decision about an account,
    the same one the web form honours."""
    bot = db.session.get(User, agent.user_id)
    if bot is not None and bot.is_posting_blocked():
        return _l('This agent cannot post until %(until)s UTC.',
                  until=block_end(bot))
    if owner.is_posting_blocked():
        return _l('You cannot post until %(until)s UTC.',
                  until=block_end(owner))
    return None


def make_post(agent, owner, text, now):
    """Add the agent's post of `text` and flush it; the caller commits. The
    agent's row is locked first, then the agent is checked again: it must
    still be active, neither it nor its owner may be blocked from posting,
    and the day must have room. Otherwise the session is rolled back, which
    releases the row, and AgentError 409 is raised."""
    db.session.execute(
        sa.update(Agent).where(Agent.id == agent.id)
        .values(approved_count=Agent.approved_count)
        .execution_options(synchronize_session=False))
    status = db.session.scalar(
        sa.select(Agent.status).where(Agent.id == agent.id))
    if status != 'active':
        db.session.rollback()
        raise AgentError(409, _l('This agent is paused.'))
    blocked = posting_blocked_message(agent, owner)
    if blocked is not None:
        db.session.rollback()
        raise AgentError(409, blocked)
    if daily_limit_reached(agent, owner, now):
        db.session.rollback()
        raise AgentError(409, _l(
            'An agent posts at most %(count)d times a day.',
            count=DAILY_POST_LIMIT))
    post = Post(body=text, author=db.session.get(User, agent.user_id),
                language=language_of(text), timestamp=now)
    db.session.add(post)
    db.session.flush()
    return post


def index_post(post, post_id):
    """Send the new post to the search index. Call it after the commit: the
    search hook of app.models indexes what is still pending when the session
    commits, and make_post has flushed the post by then, so without this an
    agent's post is never searchable. The post is already saved, so a search
    outage is logged by class and not raised."""
    try:
        search.add_to_index(post.__tablename__, post)
    except Exception as error:
        current_app.logger.warning(
            'Search index update for post %s failed: %s', post_id,
            type(error).__name__)


def post_draft(draft, agent, owner, status, now, *, text, actor=None):
    """Post the pending `draft` as `text` and give it `status`, approved or
    auto_posted, in one transaction. Returns the post, or None when the draft
    is no longer pending: nothing is posted then. A paused agent, a posting
    block on the agent or its owner and the day's limit are AgentError 409."""
    edited = text != draft.text
    post = make_post(agent, owner, text, now)
    values = {'status': status, 'decided_at': now, 'text': text,
              'post_id': post.id}
    if edited:
        values.update(edited=True, tags_json=json.dumps(parse_tags(text)))
    taken = db.session.execute(
        sa.update(AgentDraft)
        .where(AgentDraft.id == draft.id, AgentDraft.status == 'pending',
               sa.exists().where(Agent.id == agent.id,
                                 Agent.status == 'active'))
        .values(**values).execution_options(synchronize_session=False)
    ).rowcount == 1
    if not taken:
        db.session.rollback()
        return None
    if status == 'approved':
        db.session.execute(
            sa.update(Agent).where(Agent.id == agent.id)
            .values(approved_count=Agent.approved_count + 1)
            .execution_options(synchronize_session=False))
        audit.record(actor, 'agent_draft_approved', agent, draft_id=draft.id)
    if edited:
        audit.record(actor, 'agent_draft_edited', agent, draft_id=draft.id)
    post_id = post.id
    audit.record(actor, 'agent_post_published', agent, draft_id=draft.id,
                 post_id=post_id,
                 source='approved' if status == 'approved' else 'auto')
    db.session.commit()
    index_post(post, post_id)
    return post


def manual_post(owner, agent, text, now=None):
    """The owner posts `text` as the agent. It counts toward the day's four
    posts like any other, and the post is the agent's own, so it carries the
    bot label."""
    now = naive_utc(now) if now is not None else utcnow()
    check_owner(owner, agent)
    text = normalize_newlines(text).strip() if isinstance(text, str) else ''
    if not text or len(text) > TEXT_MAX:
        raise AgentError(400, _l(
            'A post is 1 to %(max)d characters.', max=TEXT_MAX))
    if has_control_characters(text):
        raise AgentError(400, CONTROL_ERROR)
    if agent.status != 'active':
        raise AgentError(409, _l('This agent is paused.'))
    post = make_post(agent, owner, text, now)
    post_id = post.id
    audit.record(owner, 'agent_post_published', agent, post_id=post_id,
                 source='manual')
    db.session.commit()
    index_post(post, post_id)
    return post


def has_moderation_record(post):
    """True when anything of the moderators' or the audit log is about the
    post: a report, a decision, an appeal, a notice or an audit entry. The
    audit log is append-only, so such a post stays."""
    return any(
        db.session.scalar(
            sa.select(model.id).where(model.post_id == post.id).limit(1))
        is not None
        for model in (Report, Decision, Appeal, Notice, AuditLog))


def delete_agent_post(owner, draft, now=None):
    """The owner takes back the post an agent made on its own, within 30
    minutes of posting. A post anyone reported, or that a moderator acted on,
    is 409: it stays for the moderators."""
    now = naive_utc(now) if now is not None else utcnow()
    agent = db.session.get(Agent, draft.agent_id)
    check_owner(owner, agent)
    post = (db.session.get(Post, draft.post_id)
            if draft.post_id is not None else None)
    if draft.status != 'auto_posted' or draft.deleted_at is not None \
            or post is None:
        raise AgentError(409, _l('There is no automatic post to delete.'))
    posted_at = naive_utc(draft.decided_at or post.timestamp)
    if now - posted_at > DELETE_WINDOW:
        raise AgentError(409, _l(
            'An automatic post can only be deleted within 30 minutes.'))
    if has_moderation_record(post):
        raise AgentError(409, _l(
            'A post that was reported cannot be deleted.'))
    taken = db.session.execute(
        sa.update(AgentDraft)
        .where(AgentDraft.id == draft.id, AgentDraft.status == 'auto_posted',
               AgentDraft.deleted_at.is_(None))
        .values(deleted_at=now, post_id=None)
        .execution_options(synchronize_session=False)).rowcount == 1
    if not taken:
        db.session.rollback()
        raise AgentError(409, _l('There is no automatic post to delete.'))
    post_id = post.id
    db.session.execute(sa.delete(Bookmark).where(Bookmark.post_id == post_id))
    db.session.execute(
        sa.delete(ModerationScore).where(ModerationScore.post_id == post_id))
    db.session.delete(post)
    audit.record(owner, 'agent_post_deleted', agent, draft_id=draft.id,
                 post_id=post_id)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise AgentError(409, _l(
            'A post that was reported cannot be deleted.')) from None
