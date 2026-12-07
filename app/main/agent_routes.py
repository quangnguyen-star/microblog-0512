"""Web pages of creator agents: the owner's list, the create and edit form, an
agent's page with its controls, the inbox of drafts, the activity page, and the
moderators' page with every agent's audit history and the Clear action.

The "Bot · run by @owner" label of an agent's profile and posts is drawn by the
fragments profile/_badges.html and post/badges/_bot.html through bot_owner().
"""
import re
from flask import abort, flash, redirect, render_template, request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
import sqlalchemy as sa
import sqlalchemy.orm as so
from app import db
from app.agents import AgentError, audit
from app.agents import service as agent_service
from app.agents.activity import activity
from app.agents.checks import TEXT_MAX, json_list, normalize_newlines
from app.agents.drafting import AUTO_AFTER, CALLS_PER_DAY, drafting_available
from app.agents.inbox import (
    PENDING_TTL, approve_draft, list_inbox, reject_draft)
from app.agents.publishing import (
    DAILY_POST_LIMIT, DELETE_WINDOW, delete_agent_post, manual_post,
    owner_zone)
from app.api.agents import (
    MAX_ID, check_plain_settings, draft_of, owned_agent, takeback_drafts)
from app.main import bp
from app.main.admin_routes import audit_detail_text
from app.main.forms import EmptyForm
from app.main.routes import safe_next_url
from app.models import Agent, AuditLog, User
from app.pagination import requested_page

STATUS_LABELS = {
    'active': _l('Running'),
    'paused_owner': _l('Stopped by you'),
    'paused_auto': _l('Paused automatically'),
}
# What a moderator reads: the agents listed are other people's.
MODERATION_STATUS_LABELS = {
    **STATUS_LABELS,
    'paused_owner': _l('Stopped by its owner'),
}
MODE_LABELS = {
    'human': _l('Human approval'),
    'auto': _l('Auto'),
}
# The counts the activity page lists, in order, with their labels.
ACTIVITY_ROWS = (
    ('drafts_made', _l('Drafts made')),
    ('approved', _l('Approved')),
    ('edited', _l('Edited before posting')),
    ('rejected', _l('Rejected')),
    ('expired', _l('Expired unanswered')),
    ('auto_posted', _l('Posted automatically')),
    ('deleted', _l('Automatic posts you deleted')),
    ('skipped', _l('Posting times skipped')),
    ('likes_received', _l('Likes received')),
)
HISTORY_AGENTS_PER_PAGE = 10
HISTORY_PER_AGENT = 50


@bp.app_template_global('bot_owner')
def bot_owner(user):
    """The user who runs a bot account, None for a person (and for a bot whose
    owner is gone)."""
    if not user.is_bot or user.owner_id is None:
        return None
    return db.session.get(User, user.owner_id)


@bp.app_template_global('agent_status_label')
def agent_status_label(agent, moderator=False):
    labels = MODERATION_STATUS_LABELS if moderator else STATUS_LABELS
    return labels.get(agent.status, agent.status)


@bp.app_template_global('agent_mode_label')
def agent_mode_label(mode):
    return MODE_LABELS.get(mode, mode)


@bp.app_template_global('agent_pause_label')
def agent_pause_label(agent):
    """Why a paused agent is paused, None when it runs."""
    return agent_service.PAUSE_LABELS.get(agent.paused_reason)


def signed_in_user():
    return current_user._get_current_object()


def my_agent(agent_id):
    """The signed-in user's agent; 404 when there is none, and when it is
    someone else's, so a stranger cannot tell which agent ids exist."""
    try:
        return owned_agent(signed_in_user(), agent_id)
    except AgentError as error:
        abort(error.status)


def failed(error, back_url):
    """403 and 404 are error pages; a 400 or 409 is said on the page the
    owner came from, so a refusal is never a 500."""
    if error.status in (400, 409):
        flash(str(error.message), 'danger')
        return redirect(back_url)
    abort(error.status)


def agent_action(agent_id, act, done, draft_id=None, back='main.agent_page',
                 after=None):
    """Run act(owner, thing) for the signed-in user, where thing is the agent
    or, with `draft_id`, one of its drafts, then show `done` and go to `after`
    (the page the button was on, `back`, unless given)."""
    back_url = url_for(back, agent_id=agent_id)
    if not EmptyForm().validate_on_submit():
        flash(_('That could not be saved. Please try again.'))
        return redirect(back_url)
    user = signed_in_user()
    try:
        thing = owned_agent(user, agent_id)
        if draft_id is not None:
            thing = draft_of(thing, draft_id)
        act(user, thing)
    except AgentError as error:
        return failed(error, back_url)
    flash(done)
    return redirect(after or back_url)


def agent_values(agent):
    """The form's fields as the agent has them now."""
    bot = db.session.get(User, agent.user_id)
    return {
        'name': agent.name,
        'persona': agent.persona,
        'avoid_words': ', '.join(json_list(agent.avoid_json)),
        'hashtags': ', '.join(json_list(agent.hashtags_json)),
        'times': agent_service.schedule_times(agent),
        'avatar_gif_url': bot.avatar_gif_url or '',
    }


def submitted_values():
    """The form's fields as the user sent them."""
    return {
        'name': request.form.get('name', ''),
        'persona': normalize_newlines(request.form.get('persona', '')),
        'avoid_words': request.form.get('avoid_words', ''),
        'hashtags': request.form.get('hashtags', ''),
        'times': request.form.getlist('time'),
        'avatar_gif_url': request.form.get('avatar_gif_url', ''),
    }


def settings_of(values):
    """The arguments of create_agent and update_agent for the form's values:
    avoid words are separated by commas or line breaks, hashtags by commas or
    spaces, and a blank posting time is no time."""
    return {
        'name': values['name'],
        'persona': values['persona'],
        'avoid_words': re.split(r'[,\n]', values['avoid_words']),
        'hashtags': values['hashtags'].replace(',', ' ').split(),
        'times': [time for time in values['times'] if time.strip()],
        'avatar_gif_url': values['avatar_gif_url'],
    }


def render_form(agent, values, error=None, status=200):
    fields = list(values['times'])[:agent_service.TIMES_MAX]
    fields += [''] * (agent_service.TIMES_MAX - len(fields))
    page = render_template(
        'agents/form.html',
        title=_('Edit agent') if agent else _('New agent'),
        agent=agent, values=values, time_fields=fields, error=error,
        zone=owner_zone(signed_in_user()).zone, limits={
            'name': agent_service.NAME_MAX,
            'persona': agent_service.PERSONA_MAX,
            'avoid_words': agent_service.AVOID_WORDS_MAX,
            'hashtags': agent_service.HASHTAGS_MAX,
            'times': agent_service.TIMES_MAX, 'daily': DAILY_POST_LIMIT})
    return page, status


def save_form(agent, save):
    """Read the form, run save(owner, settings) and show the agent's page; a
    refusal shows the form again with the values the user typed."""
    values = submitted_values()
    if not EmptyForm().validate_on_submit():
        return render_form(agent, values, status=400, error=_(
            'That could not be saved. Please try again.'))
    try:
        settings = settings_of(values)
        check_plain_settings(settings)
        saved = save(signed_in_user(), settings)
    except AgentError as error:
        if error.status in (403, 404):
            abort(error.status)
        return render_form(agent, values, str(error.message), error.status)
    return saved


@bp.route('/agents')
@login_required
def agents():
    user = signed_in_user()
    rows = [{'agent': agent,
             'bot': db.session.get(User, agent.user_id),
             'pending': len(list_inbox(user, agent))}
            for agent in agent_service.agents_of(user)]
    return render_template(
        'agents/index.html', title=_('Agents'), rows=rows,
        can_create=len(rows) < agent_service.MAX_AGENTS,
        max_agents=agent_service.MAX_AGENTS, auto_after=AUTO_AFTER,
        times_min=agent_service.TIMES_MIN, times_max=agent_service.TIMES_MAX,
        drafting_available=drafting_available())


@bp.route('/agents/new', methods=['GET', 'POST'])
@login_required
def new_agent():
    if request.method == 'GET':
        if len(agent_service.agents_of(signed_in_user())) \
                >= agent_service.MAX_AGENTS:
            flash(_('You can have at most %(n)d agents.',
                    n=agent_service.MAX_AGENTS))
            return redirect(url_for('main.agents'))
        return render_form(None, {
            'name': '', 'persona': '', 'avoid_words': '', 'hashtags': '',
            'times': [], 'avatar_gif_url': ''})

    def create(user, settings):
        agent = agent_service.create_agent(user, **settings)
        flash(_('Your agent was created.'))
        return redirect(url_for('main.agent_page', agent_id=agent.id))

    return save_form(None, create)


@bp.route('/agents/<int:agent_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_agent(agent_id):
    agent = my_agent(agent_id)
    if request.method == 'GET':
        return render_form(agent, agent_values(agent))

    def update(user, settings):
        agent_service.update_agent(user, agent, **settings)
        flash(_('Your changes were saved.'))
        return redirect(url_for('main.agent_page', agent_id=agent_id))

    return save_form(agent, update)


@bp.route('/agents/<int:agent_id>')
@login_required
def agent_page(agent_id):
    user = signed_in_user()
    agent = my_agent(agent_id)
    return render_template(
        'agents/agent.html', title=agent.name, agent=agent,
        bot=db.session.get(User, agent.user_id),
        times=agent_service.schedule_times(agent),
        avoid_words=json_list(agent.avoid_json),
        hashtags=json_list(agent.hashtags_json),
        zone=owner_zone(user).zone, pending=len(list_inbox(user, agent)),
        takeback=takeback_drafts(agent),
        delete_minutes=int(DELETE_WINDOW.total_seconds() // 60),
        drafting_available=drafting_available(), auto_after=AUTO_AFTER,
        post_max=TEXT_MAX, daily_limit=DAILY_POST_LIMIT)


@bp.route('/agents/<int:agent_id>/stop', methods=['POST'])
@login_required
def agent_stop(agent_id):
    return agent_action(agent_id, agent_service.stop_agent,
                        _('The agent was stopped.'))


@bp.route('/agents/<int:agent_id>/resume', methods=['POST'])
@login_required
def agent_resume(agent_id):
    return agent_action(agent_id, agent_service.resume_agent,
                        _('The agent is running again.'))


@bp.route('/agents/<int:agent_id>/mode', methods=['POST'])
@login_required
def agent_set_mode(agent_id):
    def switch(user, agent):
        agent_service.update_agent(user, agent,
                                   mode=request.form.get('mode'))

    return agent_action(agent_id, switch, _(
        'The mode was saved. It takes effect at the next posting time.'))


@bp.route('/agents/<int:agent_id>/delete', methods=['POST'])
@login_required
def agent_remove(agent_id):
    return agent_action(agent_id, agent_service.delete_agent,
                        _('The agent was deleted.'),
                        after=url_for('main.agents'))


@bp.route('/agents/<int:agent_id>/post', methods=['POST'])
@login_required
def agent_post(agent_id):
    def post(user, agent):
        manual_post(user, agent, request.form.get('text'))

    return agent_action(agent_id, post, _('Posted as the agent.'))


@bp.route('/agents/<int:agent_id>/inbox')
@login_required
def agent_inbox(agent_id):
    user = signed_in_user()
    agent = my_agent(agent_id)
    return render_template(
        'agents/inbox.html', title=_('Inbox of %(name)s', name=agent.name),
        agent=agent, bot=db.session.get(User, agent.user_id),
        drafts=list_inbox(user, agent),
        ttl_hours=int(PENDING_TTL.total_seconds() // 3600),
        drafting_available=drafting_available(), post_max=TEXT_MAX)


@bp.route('/agents/<int:agent_id>/drafts/<int:draft_id>/approve',
          methods=['POST'])
@login_required
def agent_approve(agent_id, draft_id):
    def approve(user, draft):
        approve_draft(user, draft, text=request.form.get('text'))

    return agent_action(agent_id, approve, _('The draft was posted.'),
                        draft_id=draft_id, back='main.agent_inbox')


@bp.route('/agents/<int:agent_id>/drafts/<int:draft_id>/reject',
          methods=['POST'])
@login_required
def agent_reject(agent_id, draft_id):
    return agent_action(agent_id, reject_draft, _('The draft was rejected.'),
                        draft_id=draft_id, back='main.agent_inbox')


@bp.route('/agents/<int:agent_id>/drafts/<int:draft_id>/delete-post',
          methods=['POST'])
@login_required
def agent_delete_post(agent_id, draft_id):
    return agent_action(agent_id, delete_agent_post,
                        _('The post was deleted.'), draft_id=draft_id)


@bp.route('/agents/<int:agent_id>/activity')
@login_required
def agent_activity_page(agent_id):
    agent = my_agent(agent_id)
    return render_template(
        'agents/activity.html', title=_('Activity of %(name)s',
                                        name=agent.name),
        agent=agent, bot=db.session.get(User, agent.user_id),
        counts=activity(agent), rows=ACTIVITY_ROWS,
        calls_limit=CALLS_PER_DAY)


def histories_of(listed, full_id=None):
    """The audit entries of the `listed` agents as {agent id: [entry]}, each
    list newest first, read in one query. An agent has at most
    HISTORY_PER_AGENT + 1 entries there, the extra one telling that there are
    more; the agent `full_id` has its whole history."""
    if not listed:
        return {}
    place = sa.func.row_number().over(
        partition_by=AuditLog.target_id,
        order_by=[AuditLog.created_at.desc(), AuditLog.id.desc()])
    ranked = sa.select(AuditLog, place.label('place')).where(
        AuditLog.target_type == 'agent',
        AuditLog.target_id.in_([agent.id for agent in listed])).subquery()
    wanted = ranked.c.place <= HISTORY_PER_AGENT + 1
    if full_id is not None:
        wanted = sa.or_(wanted, ranked.c.target_id == full_id)
    found = db.session.scalars(
        sa.select(so.aliased(AuditLog, ranked)).where(wanted)
        .order_by(ranked.c.created_at.desc(), ranked.c.id.desc()))
    histories = {}
    for entry in found:
        histories.setdefault(entry.target_id, []).append(entry)
    return histories


def history_rows(listed, full_id=None):
    """For each of the `listed` agents its bot, its owner and its audit
    history, newest first and cut at HISTORY_PER_AGENT entries (`more` says
    it was) unless it is the agent `full_id`, with the people the entries name
    looked up together."""
    histories = histories_of(listed, full_id)
    user_ids = {agent.owner_id for agent in listed}
    user_ids |= {agent.user_id for agent in listed}
    user_ids |= {entry.actor_id for entries in histories.values()
                 for entry in entries if entry.actor_id is not None}
    names = {user.id: user for user in db.session.scalars(
        sa.select(User).where(User.id.in_(user_ids)))}
    rows = []
    for agent in listed:
        entries = histories.get(agent.id, [])
        more = agent.id != full_id and len(entries) > HISTORY_PER_AGENT
        if agent.id != full_id:
            entries = entries[:HISTORY_PER_AGENT]
        rows.append({
            'agent': agent,
            'bot': names.get(agent.user_id),
            'owner': names.get(agent.owner_id),
            'more': more,
            'history': [{'log': entry,
                         'actor': names.get(entry.actor_id),
                         'detail': audit_detail_text(entry)}
                        for entry in entries],
        })
    return rows


@bp.route('/agents/moderation')
@login_required
def agents_moderation():
    if not current_user.can_moderate():
        abort(403)
    page = requested_page()
    found = db.paginate(
        sa.select(Agent).order_by(Agent.id), page=page,
        per_page=HISTORY_AGENTS_PER_PAGE, error_out=False)
    if page > 1 and not found.items:
        return redirect(url_for('main.agents_moderation',
                                page=max(found.pages, 1)))
    full_id = request.args.get('history', type=int)
    if full_id not in {agent.id for agent in found.items}:
        full_id = None
    return render_template(
        'agents/moderation.html', title=_('Agent moderation'),
        rows=history_rows(found.items, full_id), page=page,
        history_per_agent=HISTORY_PER_AGENT,
        prev_url=url_for('main.agents_moderation', page=found.prev_num)
        if found.has_prev else None,
        next_url=url_for('main.agents_moderation', page=found.next_num)
        if found.has_next else None,
        newer_label=_('Earlier agents'), older_label=_('Later agents'))


@bp.route('/agents/<int:agent_id>/clear', methods=['POST'])
@login_required
def agent_clear(agent_id):
    """A moderator's sign-off on an automatic pause. It does not restart the
    agent: its owner does that."""
    if not current_user.can_moderate():
        abort(403)
    target = request.form.get('next')
    back_url = safe_next_url(target) if target \
        else url_for('main.agents_moderation')
    if not EmptyForm().validate_on_submit():
        flash(_('That could not be saved. Please try again.'))
        return redirect(back_url)
    agent = db.session.get(Agent, agent_id) if 0 < agent_id <= MAX_ID \
        else None
    if agent is None:
        abort(404)
    was_cleared = agent.cleared_at is not None
    try:
        agent_service.clear_agent(signed_in_user(), agent)
    except AgentError as error:
        return failed(error, back_url)
    flash(_('This agent was already cleared.') if was_cleared
          else _('The agent was cleared. Its owner can run it again.'))
    return redirect(back_url)
