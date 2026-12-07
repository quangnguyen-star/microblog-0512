"""The content plan pages: ask for article ideas, keep, edit or discard each
one, set the posting cadence and schedule the drafts that were kept.

The services in app/articles (planner.py, cadence.py) own the rules and raise
ArticleError; these routes show what the service says. A 404 is a 404; any
other refusal is a message on the page it came from.
"""
from flask import abort, flash, redirect, render_template, request, session, \
    url_for
from flask_babel import _, lazy_gettext as _l, ngettext
from flask_login import current_user, login_required
import pytz
from werkzeug.routing import BuildError
from app import gemini
from app.api.content_plans import retry_after_headers
from app.articles import ArticleError, cadence, planner
from app.main import bp
from app.main.forms import EmptyForm, normalize_newlines
from app.main.routes import safe_next_url

# Plan ids beyond the database integer range cannot match a row, and sqlite
# raises on them instead of answering with no rows.
MAX_PLAN_ID = 2 ** 63 - 1

FORM_EXPIRED = _l('The form has expired. Reload the page and try again.')

# Gemini answers in 30 to 50 seconds, and a bad answer is asked for once
# more, each call within the 60 seconds the Gemini client allows. The page
# waits for both before it gives up.
PLAN_TIMEOUT_MS = 130000

# Where "Schedule my kept drafts" leaves the drafts the article service
# refused, for the plan page to show once: {'plan': id, 'items': [[n,
# status], ...]} with n the number of the idea that became the draft.
REFUSED_KEY = 'plan_refused'


def say(message):
    """Flash `message`, which may be lazy: the session cannot hold one."""
    flash(str(message))


def weekday_choices():
    """(number, name) for each weekday, 1 (Monday) to 7 (Sunday)."""
    return ((1, _('Monday')), (2, _('Tuesday')), (3, _('Wednesday')),
            (4, _('Thursday')), (5, _('Friday')), (6, _('Saturday')),
            (7, _('Sunday')))


def slot_label(slot, zone):
    """A naive UTC slot as the author's own time, with its offset from UTC:
    Mon 2026-12-07 09:00 UTC+01:00."""
    local = pytz.utc.localize(slot).astimezone(zone)
    offset = local.strftime('%z')
    return '%s UTC%s:%s' % (
        local.strftime('%a %Y-%m-%d %H:%M'), offset[:3], offset[3:])


def draft_url(article_id):
    """Where the author edits the draft a kept idea became: the article
    editor, or the list of their articles where the editor is not there."""
    try:
        return url_for('main.article_edit', article_id=article_id)
    except BuildError:
        return url_for('main.articles')


def plan_or_404(plan_id):
    """The plan of the signed-in author. Anyone else's is a 404, as one that
    does not exist is."""
    if not 0 < plan_id <= MAX_PLAN_ID:
        abort(404)
    try:
        return planner.get_plan(current_user, plan_id)
    except ArticleError as error:
        abort(error.status)


def refusal_reason(status):
    """Why the article service refused to schedule a draft, from the status
    of its refusal."""
    if status == 400:
        return _('Its time is in the past, its text is blank or its '
                 'call-to-action link is not on the allowed list.')
    if status == 409:
        return _('It was changed while it was being scheduled.')
    return _('It could not be scheduled.')


def take_refused(plan_id, ideas):
    """The drafts of this plan that the last "Schedule my kept drafts" could
    not schedule, as [{n, title, reason}] in the order of the ideas. They are
    read once, like a flashed message."""
    held = session.get(REFUSED_KEY)
    if not isinstance(held, dict) or held.get('plan') != plan_id:
        return []
    session.pop(REFUSED_KEY)
    statuses = {n: status for n, status in held.get('items', [])}
    return [{'n': idea['n'], 'title': idea.get('title', ''),
             'reason': refusal_reason(statuses[idea['n']])}
            for idea in ideas if idea.get('n') in statuses]


def cadence_view():
    """What the cadence form shows: the weekdays and the number chosen, and
    the next slots they give, labelled in the author's time zone."""
    row = cadence.get_cadence(current_user)
    days = cadence.cadence_weekdays(row)
    slots = []
    if days:
        zone = cadence.user_zone(current_user)
        slots = [slot_label(slot, zone) for slot in
                 cadence.next_slots(current_user, len(days))]
    return {
        'per_week': len(days) or 1, 'weekdays': days, 'slots': slots,
        'zone': cadence.user_zone(current_user).zone,
        'choices': weekday_choices(),
        'per_week_choices': range(cadence.PER_WEEK_MIN,
                                  cadence.PER_WEEK_MAX + 1),
    }


def index_page(status=200, brief='', error=None, headers=None):
    return render_template(
        'plan/index.html', title=_('Content plan'), brief=brief, error=error,
        plans=planner.list_plans(current_user), cadence=cadence_view(),
        planner_off=not gemini.gemini_enabled(), off_message=planner.OFF,
        failed_message=planner.FAILED, timeout_ms=PLAN_TIMEOUT_MS,
        brief_max=planner.BRIEF_MAX, per_day=planner.PLANS_PER_DAY,
        ideas_min=planner.IDEAS_MIN, ideas_max=planner.IDEAS_MAX
    ), status, headers or {}


@bp.route('/plan', methods=['GET', 'POST'])
@login_required
def content_plan():
    if request.method == 'GET':
        return index_page()
    brief = normalize_newlines(request.form.get('brief', ''))
    if not EmptyForm().validate_on_submit():
        return index_page(400, brief, FORM_EXPIRED)
    try:
        plan = planner.make_plan(current_user, brief)
    except ArticleError as error:
        return index_page(error.status, brief, error.message,
                          retry_after_headers(error))
    return redirect(url_for('main.plan_page', plan_id=plan.id))


@bp.route('/plan/<int:plan_id>')
@login_required
def plan_page(plan_id):
    plan = plan_or_404(plan_id)
    ideas = planner.load_ideas(plan)
    return render_template(
        'plan/show.html', title=_('Content plan'), plan=plan, ideas=ideas,
        refused=take_refused(plan_id, ideas),
        kept=[idea for idea in ideas if idea.get('state') == 'kept'],
        waiting=len(cadence.plan_drafts(current_user, plan)),
        cadence=cadence_view(), draft_url=draft_url)


def act_on_idea(plan_id, action, success):
    """Run `action(plan)` for a form that carries a valid CSRF token and go
    back to the plan with the result in a flashed message."""
    plan = plan_or_404(plan_id)
    if not EmptyForm().validate_on_submit():
        say(FORM_EXPIRED)
    else:
        try:
            action(plan)
        except ArticleError as error:
            if error.status == 404:
                abort(404)
            say(error.message)
        else:
            say(success)
    return redirect(url_for('main.plan_page', plan_id=plan_id))


@bp.route('/plan/<int:plan_id>/ideas/<int:n>/keep', methods=['POST'])
@login_required
def plan_idea_keep(plan_id, n):
    return act_on_idea(
        plan_id, lambda plan: planner.keep_idea(current_user, plan, n),
        _('Kept as a draft. Open it from the plan to write it.'))


@bp.route('/plan/<int:plan_id>/ideas/<int:n>/discard', methods=['POST'])
@login_required
def plan_idea_discard(plan_id, n):
    return act_on_idea(
        plan_id, lambda plan: planner.discard_idea(current_user, plan, n),
        _('Idea discarded.'))


def edits_from(form):
    """The idea fields of the edit form: the outline is one heading a line
    and the tags are words split on commas and spaces. A browser submits a
    line break of the angle as two characters, which the planner would
    refuse as a control character."""
    return {
        'title': form.get('title', ''),
        'angle': normalize_newlines(form.get('angle', '')),
        'target_keyword': form.get('target_keyword', ''),
        'outline': form.get('outline', '').splitlines(),
        'suggested_tags': form.get('suggested_tags', '')
        .replace(',', ' ').split(),
    }


def idea_values(idea):
    """What the edit form starts with: the idea as it is stored."""
    return {
        'title': idea.get('title', ''), 'angle': idea.get('angle', ''),
        'target_keyword': idea.get('target_keyword', ''),
        'outline': '\n'.join(idea.get('outline') or []),
        'suggested_tags': ', '.join(idea.get('suggested_tags') or []),
    }


@bp.route('/plan/<int:plan_id>/ideas/<int:n>/edit', methods=['GET', 'POST'])
@login_required
def plan_idea_edit(plan_id, n):
    plan = plan_or_404(plan_id)
    try:
        idea = planner.find_idea(planner.load_ideas(plan), n)
    except ArticleError:
        abort(404)
    if idea.get('state') != 'open':
        say(_('This idea is not open any more, so it cannot be edited.'))
        return redirect(url_for('main.plan_page', plan_id=plan_id))
    values = idea_values(idea)
    error = None
    if request.method == 'POST':
        values = {**values, **request.form.to_dict()}
        if not EmptyForm().validate_on_submit():
            error = FORM_EXPIRED
        else:
            try:
                planner.edit_idea(current_user, plan, n,
                                  edits_from(request.form))
            except ArticleError as refusal:
                if refusal.status == 404:
                    abort(404)
                if refusal.status == 409:
                    say(refusal.message)
                    return redirect(url_for('main.plan_page',
                                            plan_id=plan_id))
                error = refusal.message
            else:
                say(_('Idea saved.'))
                return redirect(url_for('main.plan_page', plan_id=plan_id))
    return render_template(
        'plan/edit_idea.html', title=_('Edit idea'), plan=plan, n=n,
        values=values, error=error,
        limits={'title': planner.TITLE_MAX, 'angle': planner.ANGLE_MAX,
                'keyword': planner.KEYWORD_MAX}), 400 if error else 200


@bp.route('/plan/<int:plan_id>/schedule', methods=['POST'])
@login_required
def plan_schedule(plan_id):
    plan = plan_or_404(plan_id)
    if not EmptyForm().validate_on_submit():
        say(FORM_EXPIRED)
        return redirect(url_for('main.plan_page', plan_id=plan_id))
    by_article = {idea['article_id']: idea['n']
                  for idea in planner.load_ideas(plan)
                  if idea.get('article_id')}
    try:
        scheduled, refused = cadence.schedule_plan_drafts(
            current_user, plan)
    except ArticleError as error:
        if error.status == 404:
            abort(404)
        say(error.message)
        return redirect(url_for('main.plan_page', plan_id=plan_id))
    if scheduled:
        say(ngettext('Scheduled %(num)d draft.', 'Scheduled %(num)d drafts.',
                     len(scheduled)))
    elif not refused:
        say(_('No kept draft is waiting to be scheduled.'))
    if refused:
        say(ngettext(
            '%(num)d draft could not be scheduled. Open it, fix it and '
            'schedule again.',
            '%(num)d drafts could not be scheduled. Open them, fix them and '
            'schedule again.', len(refused)))
        session[REFUSED_KEY] = {
            'plan': plan_id,
            'items': [[by_article[article_id], status]
                      for article_id, status in refused
                      if article_id in by_article]}
    return redirect(url_for('main.plan_page', plan_id=plan_id))


@bp.route('/plan/cadence', methods=['POST'])
@login_required
def plan_cadence():
    target = safe_next_url(request.form.get('next') or url_for(
        'main.content_plan'))
    if not EmptyForm().validate_on_submit():
        say(FORM_EXPIRED)
        return redirect(target)
    try:
        cadence.set_cadence(
            current_user, request.form.get('per_week', type=int),
            request.form.getlist('weekdays', type=int))
    except ArticleError as error:
        say(error.message)
    else:
        say(_('Your posting cadence is saved.'))
    return redirect(target)
