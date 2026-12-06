"""Agents: creating them, changing their settings and pausing them.

An agent is two rows: the Agent, and the bot User its posts are written as
(is_bot, owner_id, no password hash, so nobody can sign in as it).

schedule_json is {"times": ["09:00", "14:30"]}: one to four distinct "HH:MM"
24-hour times, sorted, in the owner's time zone (User.timezone). Read them
with schedule_times(). avoid_json and hashtags_json are JSON lists of
strings; hashtags are stored without "#" and in lowercase.

status is active, paused_owner (the owner stopped it) or paused_auto (reports
or a moderator removal paused it). An auto pause is lifted in two steps: a
moderator clears it (cleared_at), then the owner resumes it. cleared_at stays
after the resume and is the start of the evidence the next auto pause counts.
New evidence upgrades an owner stop, and a pause already cleared, to a fresh
paused_auto that a moderator has to clear again, so the owner can never resume
past a removal; that owner's agent_paused notice says it was automatic and
what the agent was before, and so does the audit entry.
"""
from datetime import timedelta, timezone
import json
import re
import unicodedata
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
import sqlalchemy.orm as so
from sqlalchemy.exc import IntegrityError
from app import db
from app.agents import AgentError
from app.agents.audit import record
from app.agents.rules import RESERVED_HANDLES
from app.gifs import is_giphy_url
from app.models import (
    Agent, AgentDraft, Decision, Notice, Post, Report, User)
from app.moderation import utcnow

MAX_AGENTS = 2
NAME_MAX = 64
PERSONA_MAX = 500
AVOID_WORDS_MAX = 10
AVOID_WORD_MAX = 50
HASHTAGS_MAX = 5
HASHTAG_MAX = 30
TIMES_MIN = 1
TIMES_MAX = 4
MODES = ('human', 'auto')
PAUSE_REPORTERS = 3
PAUSE_WINDOW = timedelta(hours=24)
PAUSABLE_STATUSES = ('active', 'paused_owner')
BOT_EMAIL_DOMAIN = 'bots.invalid'
HANDLE_BASE_MAX = 40
HANDLE_TRIES = 20

NEEDS_CLEARANCE = _l('A moderator has to clear this agent before it can '
                     'run again.')

PAUSE_LABELS = {
    'owner': _l('Stopped by the owner'),
    'reports': _l('Reported by %(n)d different people within 24 hours',
                  n=PAUSE_REPORTERS),
    'removal': _l('A moderator removed one of its posts'),
}

# M0N-102 owns the tag format (app/feed/tags.py). This pattern only has to
# accept what that format will, so reconcile the two when it lands.
HASHTAG = re.compile(r'\w{1,%d}' % HASHTAG_MAX)
TIME_OF_DAY = re.compile(r'([01]\d|2[0-3]):[0-5]\d')


def items_of(value, what):
    """`value` as a list; None is empty. A string or a mapping is a 400, so a
    JSON body that sends the wrong shape never splits into characters."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise AgentError(400, _l('%(what)s must be a list.', what=what))
    return list(value)


def text_of(value, what):
    """`value` as text; None is empty. Anything that is not a string is a 400,
    so a JSON list or number is never turned into text with str()."""
    if value is None:
        return ''
    if not isinstance(value, str):
        raise AgentError(400, _l('%(what)s must be text.', what=what))
    return value


def squash(value, what):
    return ' '.join(text_of(value, what).split())


def clean_name(value):
    name = squash(value, _l('The name'))
    if not name:
        raise AgentError(400, _l('Give the agent a name.'))
    if len(name) > NAME_MAX:
        raise AgentError(400, _l('The name can be at most %(n)d characters.',
                                 n=NAME_MAX))
    return name


def clean_persona(value):
    persona = text_of(value, _l('The persona')).strip()
    if len(persona) > PERSONA_MAX:
        raise AgentError(
            400, _l('The persona can be at most %(n)d characters.',
                    n=PERSONA_MAX))
    return persona


def clean_avoid_words(value):
    what = _l('Each avoid word')
    words = []
    for word in (squash(raw, what)
                 for raw in items_of(value, _l('The avoid words'))):
        if not word:
            continue
        if len(word) > AVOID_WORD_MAX:
            raise AgentError(
                400, _l('An avoid word can be at most %(n)d characters.',
                        n=AVOID_WORD_MAX))
        if word.casefold() not in {w.casefold() for w in words}:
            words.append(word)
    if len(words) > AVOID_WORDS_MAX:
        raise AgentError(
            400, _l('Give at most %(n)d avoid words.', n=AVOID_WORDS_MAX))
    return words


def clean_hashtags(value):
    tags = []
    for raw in items_of(value, _l('The hashtags')):
        tag = squash(raw, _l('Each hashtag')).lstrip('#').lower()
        if HASHTAG.fullmatch(tag) is None:
            raise AgentError(
                400, _l('A hashtag is one word of at most %(n)d characters.',
                        n=HASHTAG_MAX))
        if tag not in tags:
            tags.append(tag)
    if len(tags) > HASHTAGS_MAX:
        raise AgentError(
            400, _l('Give at most %(n)d source hashtags.', n=HASHTAGS_MAX))
    return tags


def clean_times(value):
    times = [squash(raw, _l('Each posting time'))
             for raw in items_of(value, _l('The times'))]
    if any(TIME_OF_DAY.fullmatch(t) is None for t in times):
        raise AgentError(400, _l('Write each posting time as HH:MM.'))
    if len(set(times)) != len(times):
        raise AgentError(400, _l('Each posting time must be different.'))
    if not TIMES_MIN <= len(times) <= TIMES_MAX:
        raise AgentError(
            400, _l('Pick %(low)d to %(high)d posting times a day.',
                    low=TIMES_MIN, high=TIMES_MAX))
    return sorted(times)


def clean_avatar(value):
    url = text_of(value, _l('The avatar')).strip()
    if not url:
        return None
    if not is_giphy_url(url):
        raise AgentError(400, _l('Pick the avatar from the GIF search.'))
    return url


def clean_mode(value):
    if value not in MODES:
        raise AgentError(400, _l('Pick human approval or auto.'))
    return value


CLEANERS = {
    'name': clean_name,
    'persona': clean_persona,
    'avoid_words': clean_avoid_words,
    'hashtags': clean_hashtags,
    'times': clean_times,
    'avatar_gif_url': clean_avatar,
    'mode': clean_mode,
}


def schedule_times(agent):
    """The agent's posting times, "HH:MM" in the owner's time zone."""
    return json.loads(agent.schedule_json or '{}').get('times', [])


def check_owner(owner, agent):
    if agent.owner_id != owner.id:
        raise AgentError(403, _l('This is not your agent.'))


def naive_utc(moment):
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def handle_base(name):
    ascii_name = unicodedata.normalize('NFKD', name).encode(
        'ascii', 'ignore').decode()
    base = re.sub(r'[^a-z0-9]+', '_', ascii_name.lower()).strip('_')
    return base[:HANDLE_BASE_MAX] or 'agent'


def handle_taken(username):
    return db.session.scalar(
        sa.select(User.id).where(User.username == username)) is not None


def create_bot_user(owner, name, avatar_gif_url):
    """Add the bot account under the first free username: the handle of the
    name, then handle_2, handle_3 and so on. A reserved handle is skipped like
    a taken one. Each insert runs under a savepoint, so when another request
    takes the username between the check and the insert (the unique index
    refuses it) only that attempt is undone and the next suffix is tried,
    with the caller's staged work left alone."""
    base = handle_base(name)
    for number in range(1, HANDLE_TRIES + 1):
        username = base if number == 1 else f'{base}_{number}'
        if username in RESERVED_HANDLES or handle_taken(username):
            continue
        bot = User(username=username, email=f'{username}@{BOT_EMAIL_DOMAIN}',
                   is_bot=True, owner_id=owner.id,
                   avatar_gif_url=avatar_gif_url)
        try:
            with db.session.begin_nested():
                db.session.add(bot)
        except IntegrityError:
            continue
        return bot
    raise AgentError(
        409, _l('No username is free for that name. Try another one.'))


def agents_of(owner):
    return db.session.scalars(
        sa.select(Agent).where(Agent.owner_id == owner.id)
        .order_by(Agent.id)).all()


def create_agent(owner, *, name, persona='', avoid_words=(), hashtags=(),
                 times=(), avatar_gif_url=None):
    if owner.is_bot:
        raise AgentError(403, _l('An agent cannot create agents.'))
    name = clean_name(name)
    persona = clean_persona(persona)
    avoid_words = clean_avoid_words(avoid_words)
    hashtags = clean_hashtags(hashtags)
    times = clean_times(times)
    avatar_gif_url = clean_avatar(avatar_gif_url)

    # The savepoint keeps a refusal from touching whatever the caller has
    # staged, and the lock on the owner's row, taken inside it, is released
    # with it. The lock makes two requests take turns at the cap check, so
    # they cannot both see one agent and create a third.
    with db.session.begin_nested():
        db.session.execute(
            sa.select(User.id).where(User.id == owner.id).with_for_update())
        if len(agents_of(owner)) >= MAX_AGENTS:
            raise AgentError(
                409, _l('You can have at most %(n)d agents.', n=MAX_AGENTS))
        bot = create_bot_user(owner, name, avatar_gif_url)
        agent = Agent(
            owner_id=owner.id, user_id=bot.id, name=name, persona=persona,
            avoid_json=json.dumps(avoid_words),
            hashtags_json=json.dumps(hashtags),
            schedule_json=json.dumps({'times': times}))
        db.session.add(agent)
    record(owner, 'agent_created', agent, username=bot.username)
    db.session.commit()
    return agent


def update_agent(owner, agent, **changes):
    """Change the settings named in `changes` (the keys of CLEANERS) and
    leave the rest. An edit is not a pause: the agent keeps its status."""
    unknown = set(changes) - set(CLEANERS)
    if unknown:
        raise TypeError(f'cannot update {sorted(unknown)}')
    check_owner(owner, agent)
    # Every value is checked before any is applied, so a bad one leaves the
    # agent as it was.
    cleaned = {key: CLEANERS[key](value) for key, value in changes.items()}
    if 'name' in cleaned:
        agent.name = cleaned['name']
    if 'persona' in cleaned:
        agent.persona = cleaned['persona']
    if 'avoid_words' in cleaned:
        agent.avoid_json = json.dumps(cleaned['avoid_words'])
    if 'hashtags' in cleaned:
        agent.hashtags_json = json.dumps(cleaned['hashtags'])
    if 'times' in cleaned:
        agent.schedule_json = json.dumps({'times': cleaned['times']})
    if 'avatar_gif_url' in cleaned:
        db.session.get(User, agent.user_id).avatar_gif_url = (
            cleaned['avatar_gif_url'])
    if 'mode' in cleaned:
        agent.mode = cleaned['mode']
    db.session.commit()
    return agent


def delete_agent(owner, agent):
    """Delete the agent and its drafts. The bot account and its posts stay:
    reports, decisions and the audit trail point at them. The account has no
    password, so nothing can act as it any more."""
    check_owner(owner, agent)
    record(owner, 'agent_deleted', agent, username=db.session.get(
        User, agent.user_id).username)
    db.session.execute(sa.delete(AgentDraft).where(
        AgentDraft.agent_id == agent.id))
    db.session.delete(agent)
    db.session.commit()


def discard_drafting(agent, now):
    """Throw away the draft Gemini is still making for the agent. Drafting
    keeps its draft only while the agent is active, so this and that
    conditional update never both win."""
    db.session.execute(
        sa.update(AgentDraft)
        .where(AgentDraft.agent_id == agent.id,
               AgentDraft.status == 'drafting')
        .values(status='discarded', decided_at=now)
        .execution_options(synchronize_session=False))


def stop_agent(owner, agent):
    """Pause the agent now. An agent that is already paused stays as it is:
    an owner stop never replaces an automatic pause, which only a moderator's
    clearance lifts."""
    check_owner(owner, agent)
    now = utcnow()
    stopped = db.session.execute(
        sa.update(Agent)
        .where(Agent.id == agent.id, Agent.status == 'active')
        .values(status='paused_owner', paused_reason='owner')
        .execution_options(synchronize_session=False)).rowcount
    discard_drafting(agent, now)
    if stopped:
        record(owner, 'agent_paused', agent, by='owner')
    db.session.commit()
    return agent


def resume_agent(owner, agent):
    check_owner(owner, agent)
    if agent.status == 'active':
        raise AgentError(409, _l('This agent is already running.'))
    if agent.status == 'paused_auto' and agent.cleared_at is None:
        raise AgentError(409, NEEDS_CLEARANCE)
    # Evidence newer than the clearance that the periodic check has not
    # reached yet: pause the agent for good now and refuse.
    if pause_due_agents(agent_ids=[agent.id]):
        db.session.commit()
        raise AgentError(409, NEEDS_CLEARANCE)
    resumed = db.session.execute(
        sa.update(Agent)
        .where(Agent.id == agent.id, Agent.status == agent.status,
               sa.or_(Agent.status != 'paused_auto',
                      Agent.cleared_at.is_not(None)))
        .values(status='active', paused_reason=None)
        .execution_options(synchronize_session=False)).rowcount
    if not resumed:
        raise AgentError(409, _l('This agent just changed. Try again.'))
    record(owner, 'agent_resumed', agent)
    db.session.commit()
    return agent


def clear_agent(moderator, agent):
    """A moderator's sign-off on an automatic pause. It does not restart the
    agent: only its owner does that."""
    if not moderator.can_moderate():
        raise AgentError(403, _l('Only moderators can clear an agent.'))
    if moderator.id == agent.owner_id:
        raise AgentError(403, _l('You cannot clear your own agent.'))
    if agent.status != 'paused_auto':
        raise AgentError(409, _l('This agent was not paused automatically.'))
    if agent.cleared_at is not None:
        return agent
    cleared = db.session.execute(
        sa.update(Agent)
        .where(Agent.id == agent.id, Agent.status == 'paused_auto',
               Agent.cleared_at.is_(None))
        .values(cleared_at=utcnow())
        .execution_options(synchronize_session=False)).rowcount
    if cleared:
        record(moderator, 'agent_cleared', agent)
    db.session.commit()
    return agent


def pausable(agent):
    """The agents an automatic pause applies to: running, stopped by the
    owner, or paused automatically and already cleared. `agent` is Agent or an
    alias of it."""
    return sa.or_(
        agent.status.in_(PAUSABLE_STATUSES),
        sa.and_(agent.status == 'paused_auto', agent.cleared_at.is_not(None)))


def due_agents(now, agent_ids=None):
    """[(agent, reason)] for every agent its posts earned a pause, all in one
    statement however many agents there are. Only what happened after the
    agent's last clearance counts, so a cleared agent is not paused again for
    the same posts.

    reason is 'removal' when a moderator removed one of its posts (at any
    time), else 'reports': at least PAUSE_REPORTERS different people reported
    its posts between `now` minus PAUSE_WINDOW (inclusive) and `now`
    (inclusive). A report counts whatever its status: a dismissed report is
    still a person's report. The owner's own reports do not count, though
    report_post allows them, since the author of the post is the bot."""
    other = so.aliased(Agent)
    reported = (
        sa.select(other.id)
        .join(Post, Post.user_id == other.user_id)
        .join(Report, sa.and_(Report.post_id == Post.id,
                              Report.reporter_id != other.owner_id))
        .where(pausable(other),
               Report.created_at >= now - PAUSE_WINDOW,
               Report.created_at <= now,
               sa.or_(other.cleared_at.is_(None),
                      Report.created_at > other.cleared_at))
        .group_by(other.id)
        .having(sa.func.count(sa.distinct(Report.reporter_id))
                >= PAUSE_REPORTERS))
    if agent_ids is not None:
        reported = reported.where(other.id.in_(agent_ids))
    removal = (
        sa.select(Decision.id)
        .join(Post, Post.id == Decision.post_id)
        .where(Post.user_id == Agent.user_id, Decision.action == 'remove',
               sa.or_(Agent.cleared_at.is_(None),
                      Decision.created_at > Agent.cleared_at))
        .correlate(Agent)
        .exists())
    query = (
        sa.select(Agent, removal.label('removed'))
        .where(pausable(Agent), sa.or_(removal, Agent.id.in_(reported)))
        .order_by(Agent.id)
        .execution_options(populate_existing=True))
    if agent_ids is not None:
        query = query.where(Agent.id.in_(agent_ids))
    return [(agent, 'removal' if removed else 'reports')
            for agent, removed in db.session.execute(query)]


def pause_due_agents(now=None, agent_ids=None):
    """Pause every agent whose posts earned it (see due_agents), without
    committing, and return them. The pause is automatic whatever the agent
    was: an owner-stopped agent, and one whose pause a moderator cleared, are
    upgraded to a fresh paused_auto with cleared_at reset, because the owner
    could otherwise resume past the moderator's removal. The owner's notice
    and the audit entry carry the status the agent had (`previous`)."""
    now = naive_utc(now) if now is not None else utcnow()
    paused = []
    for agent, reason in due_agents(now, agent_ids):
        previous = agent.status
        done = db.session.execute(
            sa.update(Agent)
            .where(Agent.id == agent.id, pausable(Agent))
            .values(status='paused_auto', paused_reason=reason,
                    cleared_at=None)
            .execution_options(synchronize_session=False)).rowcount
        if not done:
            continue
        db.session.expire(agent)
        discard_drafting(agent, now)
        Notice.send(db.session.get(User, agent.owner_id), 'agent_paused',
                    agent_id=agent.id, name=agent.name, reason=reason,
                    automatic=True, previous=previous)
        record(None, 'agent_paused', agent, by='system', reason=reason,
               previous=previous)
        paused.append(agent)
    return paused


def auto_pause_check(now=None):
    """Pause the agents that three different people reported within 24
    hours, or whose post a moderator removed. Returns the agents it paused."""
    paused = pause_due_agents(now)
    db.session.commit()
    return paused


def watch_moderation(session, flush_context):
    """Remember the posts a flush gives a new report or a removal, so the
    commit that follows can pause their agent. The report and decision code
    is not this card's, so it is watched here rather than edited."""
    post_ids = {
        row.post_id for row in session.new
        if isinstance(row, Report)
        or (isinstance(row, Decision) and row.action == 'remove')}
    if post_ids:
        session.info.setdefault('agent_check_post_ids', set()).update(
            post_ids)


def pause_before_commit(session):
    """Pause the agents of the posts the commit's own changes reported or
    removed. before_commit runs before the commit's flush, so the pending
    Report and Decision rows are flushed here first: watch_moderation only
    sees a row once it has been flushed, and a caller that commits without an
    earlier flush or query would otherwise not be checked until the next
    commit."""
    session.flush()
    post_ids = session.info.pop('agent_check_post_ids', None)
    if not post_ids:
        return
    agent_ids = session.scalars(
        sa.select(Agent.id).select_from(Agent)
        .join(Post, Post.user_id == Agent.user_id)
        .where(Post.id.in_(post_ids))).all()
    if agent_ids:
        pause_due_agents(agent_ids=agent_ids)


db.event.listen(db.session, 'after_flush', watch_moderation)
db.event.listen(db.session, 'before_commit', pause_before_commit)
