"""API endpoints for creator agents: creating, changing and deleting them,
their inbox of drafts, approving and rejecting a draft, the mode, stopping and
resuming, the activity summary and taking back an automatic post.

Every endpoint is the owner's: an agent that does not exist, an id past the
database integer range and someone else's agent are all the same 404, so
nobody can tell from the answer which agent ids exist. Errors of the agent
services come back as {"error": message} through the ServiceError handler."""
from flask import request, url_for
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.agents import AgentError
from app.agents.activity import activity
from app.agents.checks import json_list
from app.agents.drafting import drafting_available
from app.agents.inbox import approve_draft, list_inbox, reject_draft
from app.agents.publishing import DELETE_WINDOW, delete_agent_post
from app.agents.service import (
    agents_of, create_agent, delete_agent, resume_agent, schedule_times,
    stop_agent, update_agent)
from app.api import bp
from app.api.auth import token_auth
from app.feed.serialize import iso_z
from app.lists.text import is_plain
from app.models import Agent, AgentDraft, User
from app.moderation import utcnow

# Ids beyond the database integer range cannot match a row, and sqlite raises
# on them instead of answering with no rows.
MAX_ID = 2 ** 63 - 1

# The settings a create body may carry besides the name, and the ones an
# update body may carry.
CREATE_SETTINGS = ('persona', 'avoid_words', 'hashtags', 'times',
                   'avatar_gif_url')
SETTINGS = ('name',) + CREATE_SETTINGS + ('mode',)
# A persona may have line breaks and tabs; no other text of an agent may.
PERSONA_WHITESPACE = '\r\n\t'


def agent_dict(agent):
    """The agent and its settings. `times` are "HH:MM" in the owner's time
    zone; `cleared` is true once a moderator signed off an automatic pause."""
    bot = db.session.get(User, agent.user_id)
    return {
        'id': agent.id,
        'name': agent.name,
        'user_id': agent.user_id,
        'username': bot.username,
        'avatar_gif_url': bot.avatar_gif_url,
        'persona': agent.persona,
        'avoid_words': json_list(agent.avoid_json),
        'hashtags': json_list(agent.hashtags_json),
        'times': schedule_times(agent),
        'mode': agent.mode,
        'status': agent.status,
        'paused_reason': agent.paused_reason,
        'cleared': agent.cleared_at is not None,
        'approved_count': agent.approved_count,
        'drafting_available': drafting_available(),
        'created_at': iso_z(agent.created_at),
    }


def draft_dict(draft):
    return {
        'id': draft.id,
        'agent_id': draft.agent_id,
        'slot_key': draft.slot_key,
        'text': draft.text,
        'tags': json_list(draft.tags_json),
        'based_on': json_list(draft.based_on_json),
        'mode_at_draft': draft.mode_at_draft,
        'status': draft.status,
        'edited': draft.edited,
        'post_id': draft.post_id,
        'created_at': iso_z(draft.created_at),
        'expires_at': iso_z(draft.expires_at),
        'decided_at': iso_z(draft.decided_at),
        'deleted_at': iso_z(draft.deleted_at),
    }


def takeback_drafts(agent, now=None):
    """The agent's automatic posts that can still be deleted: posted within
    the last 30 minutes and not taken back yet, newest first."""
    now = now if now is not None else utcnow()
    return db.session.scalars(
        sa.select(AgentDraft).where(
            AgentDraft.agent_id == agent.id,
            AgentDraft.status == 'auto_posted',
            AgentDraft.deleted_at.is_(None),
            AgentDraft.decided_at >= now - DELETE_WINDOW)
        .order_by(AgentDraft.decided_at.desc(), AgentDraft.id.desc())).all()


def owned_agent(owner, agent_id):
    """The agent with this id when `owner` owns it. An id nobody can have,
    a missing agent and another person's agent are the same 404."""
    agent = (db.session.get(Agent, agent_id)
             if 0 < agent_id <= MAX_ID else None)
    if agent is None or agent.owner_id != owner.id:
        raise AgentError(404, _l('This agent does not exist.'))
    return agent


def check_plain(value, what, allow=''):
    """Refuse a control character or a lone surrogate in `value`, a string or
    a list of them, apart from those in `allow`: PostgreSQL cannot store
    either, so one that reached the database would be a 500. Anything that is
    not a string is left to the services, which answer 400 for it."""
    for item in value if isinstance(value, (list, tuple)) else [value]:
        if isinstance(item, str) and not is_plain(item, allow):
            raise AgentError(400, _l(
                '%(what)s cannot contain control characters.', what=what))


def check_plain_settings(settings):
    """The one boundary check of the text an owner sends for an agent, shared
    by the API and the pages: the name, the persona and the avoid words in
    `settings`. The other settings are matched against patterns that no such
    character passes."""
    check_plain(settings.get('name'), _l('The name'))
    check_plain(settings.get('persona'), _l('The persona'),
                allow=PERSONA_WHITESPACE)
    check_plain(settings.get('avoid_words'), _l('Each avoid word'))


def draft_of(agent, draft_id):
    """The draft of this agent with this id; 404 when there is none."""
    draft = (db.session.get(AgentDraft, draft_id)
             if 0 < draft_id <= MAX_ID else None)
    if draft is None or draft.agent_id != agent.id:
        raise AgentError(404, _l('This draft does not exist.'))
    return draft


def json_object(required=True):
    """The JSON object of the request body. An absent body is an empty object
    unless `required`; anything but an object is a 400."""
    if not required and not request.get_data():
        return {}
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise AgentError(400, _l('Send a JSON object.'))
    return data


@bp.route('/agents')
@token_auth.login_required
def list_agents():
    return {'items': [agent_dict(agent)
                      for agent in agents_of(token_auth.current_user())]}


@bp.route('/agents', methods=['POST'])
@token_auth.login_required
def new_agent():
    """Create an agent, which starts in human mode and active; switch the mode
    with PUT /agents/<id>/mode."""
    data = json_object()
    check_plain_settings(data)
    settings = {key: data[key] for key in CREATE_SETTINGS if key in data}
    agent = create_agent(token_auth.current_user(), name=data.get('name'),
                         **settings)
    return agent_dict(agent), 201, {
        'Location': url_for('api.get_agent', agent_id=agent.id)}


@bp.route('/agents/<int:agent_id>')
@token_auth.login_required
def get_agent(agent_id):
    return agent_dict(owned_agent(token_auth.current_user(), agent_id))


@bp.route('/agents/<int:agent_id>', methods=['PUT', 'PATCH'])
@token_auth.login_required
def change_agent(agent_id):
    owner = token_auth.current_user()
    agent = owned_agent(owner, agent_id)
    data = json_object()
    changes = {key: data[key] for key in SETTINGS if key in data}
    if not changes:
        raise AgentError(400, _l('Send at least one setting to change.'))
    check_plain_settings(changes)
    return agent_dict(update_agent(owner, agent, **changes))


@bp.route('/agents/<int:agent_id>', methods=['DELETE'])
@token_auth.login_required
def remove_agent(agent_id):
    owner = token_auth.current_user()
    delete_agent(owner, owned_agent(owner, agent_id))
    return '', 204


@bp.route('/agents/<int:agent_id>/inbox')
@token_auth.login_required
def agent_inbox(agent_id):
    owner = token_auth.current_user()
    agent = owned_agent(owner, agent_id)
    return {'items': [draft_dict(draft)
                      for draft in list_inbox(owner, agent)]}


@bp.route('/agents/<int:agent_id>/drafts/<int:draft_id>/approve',
          methods=['POST'])
@token_auth.login_required
def approve_agent_draft(agent_id, draft_id):
    """Post the draft as it is, or as the `text` of the body when the owner
    edited it. The edit has to pass the same checks as a draft."""
    owner = token_auth.current_user()
    draft = draft_of(owned_agent(owner, agent_id), draft_id)
    approve_draft(owner, draft, text=json_object(required=False).get('text'))
    return draft_dict(draft)


@bp.route('/agents/<int:agent_id>/drafts/<int:draft_id>/reject',
          methods=['POST'])
@token_auth.login_required
def reject_agent_draft(agent_id, draft_id):
    owner = token_auth.current_user()
    draft = draft_of(owned_agent(owner, agent_id), draft_id)
    return draft_dict(reject_draft(owner, draft))


@bp.route('/agents/<int:agent_id>/mode', methods=['PUT'])
@token_auth.login_required
def set_agent_mode(agent_id):
    """Switch between "human" (every draft waits for approval) and "auto".
    The agent reads its mode when a posting slot begins, so a change takes
    effect at the next slot."""
    owner = token_auth.current_user()
    agent = owned_agent(owner, agent_id)
    data = json_object()
    return agent_dict(update_agent(owner, agent, mode=data.get('mode')))


@bp.route('/agents/<int:agent_id>/stop', methods=['POST'])
@token_auth.login_required
def stop_agent_endpoint(agent_id):
    owner = token_auth.current_user()
    return agent_dict(stop_agent(owner, owned_agent(owner, agent_id)))


@bp.route('/agents/<int:agent_id>/resume', methods=['POST'])
@token_auth.login_required
def resume_agent_endpoint(agent_id):
    owner = token_auth.current_user()
    return agent_dict(resume_agent(owner, owned_agent(owner, agent_id)))


@bp.route('/agents/<int:agent_id>/activity')
@token_auth.login_required
def agent_activity(agent_id):
    """The counts of activity(), and the automatic posts that can still be
    deleted (`takeback`)."""
    agent = owned_agent(token_auth.current_user(), agent_id)
    return {**activity(agent),
            'takeback': [draft_dict(draft)
                         for draft in takeback_drafts(agent)]}


@bp.route('/agents/<int:agent_id>/drafts/<int:draft_id>/post',
          methods=['DELETE'])
@token_auth.login_required
def delete_agent_draft_post(agent_id, draft_id):
    """Take back an automatic post within 30 minutes of posting. A post that
    anyone reported stays, and the answer is 409."""
    owner = token_auth.current_user()
    draft = draft_of(owned_agent(owner, agent_id), draft_id)
    delete_agent_post(owner, draft)
    return draft_dict(draft)
