"""Web pages of the practice interview rooms: the Practice page (the rooms, the
scores of each skill over time and what is left of this month's quota), the
form that opens a room, the room itself (one question at a time), the report
with its share controls, the public page of a shared report and the
administrators' page with counts and the quota form.

The pages call the services of app/practice and show their refusals: a 400
is said on the page the user was on with what they typed kept, a 409 or a 429
on the page they came from, and a room or report that is not theirs is a 404
(an administrator's too: only the owner reads answers). The public page of a
shared report is anonymous, never shows an answer and is a 404 once the link
is revoked; it answers at /r/<token> and at /practice/shared/<token>, the
path the links of `share.share_url` use.

Opening a room and answering can wait on Gemini for over a minute, so those
forms carry data-working: static/practice.js shows a working state while the
browser waits. The server stops asking Gemini after 75 seconds, gunicorn
allows 120 (Procfile and fleet.conf) or 135 (boot.sh and the supervisor file),
and a browser waits for a form post longer than that. The room and the report
carry the answers of their owner, so they are sent `private, no-store`.
"""
from datetime import datetime
from flask import abort, flash, make_response, redirect, render_template, \
    request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
import sqlalchemy as sa
from app import db, gemini
from app.main import bp
from app.main.forms import EmptyForm
from app.main.routes import admin_required
from app.models import User
from app.practice import (
    COMPLETED, FAILED, IDLE_MINUTES, IN_PROGRESS, LENGTHS, LEVELS, MAX_SKILLS,
    MIN_SKILLS, OK, OPEN_STATUSES, PENDING, SKILL_LABELS, UNAVAILABLE,
    PracticeError, bank, interview, quota, rooms, scoring, share)
from app.practice.report import get_report
from app.practice.summary import admin_counts, practice_summary

LEVEL_LABELS = {
    'junior': _l('Junior'),
    'mid': _l('Mid-level'),
    'senior': _l('Senior'),
}
ROOM_STATUS_LABELS = {
    'created': _l('Open'),
    'in_progress': _l('Open'),
    'completed': _l('Finished'),
    'abandoned': _l('Abandoned'),
}
REPORT_STATUS_LABELS = {
    PENDING: _l('Report being prepared'),
    OK: _l('Scored'),
    UNAVAILABLE: _l('AI scoring unavailable'),
    FAILED: _l('Could not be scored'),
}
# The administrators' page counts a room that has no answer yet apart from
# one that has, so its two open states need two names.
ADMIN_ROOM_LABELS = {
    'created': _l('Opened, no answer yet'),
    'in_progress': _l('In progress'),
    'completed': _l('Finished'),
    'abandoned': _l('Abandoned'),
}
# The refusals a page says on the page the user came from; any other status
# of a service is an error page.
SAID_ON_PAGE = (400, 403, 409, 429)
# How often a page that waits for the interviewer or for a report looks
# again, in seconds.
RELOAD_SECONDS = 5
# How long, in seconds, a page keeps looking again before it says it is still
# working and leaves the next look to the user.
RELOAD_CAP_SECONDS = 600
DEFAULT_VALUES = {'role': '', 'level': 'mid', 'skills': [],
                  'language': bank.DEFAULT_LANGUAGE, 'length': '5'}


def practice_level_label(level):
    return LEVEL_LABELS.get(level, level)


def signed_in_user():
    return current_user._get_current_object()


def parse_iso(text):
    """The naive UTC datetime of an ISO string ending in Z, None for None."""
    return None if text is None else datetime.fromisoformat(text.rstrip('Z'))


def my_room(room_id):
    """The signed-in user's room as `rooms.get_room` reads it; 404 when there
    is none, and when it is someone else's."""
    try:
        return rooms.get_room(signed_in_user(), room_id)
    except PracticeError as error:
        abort(error.status)


def refused(error, back_url):
    """The answer to a service that refused: a 400, 403, 409 or 429 is said
    on `back_url`, and anything else (a room that is not the user's) is an
    error page."""
    if error.status in SAID_ON_PAGE:
        flash(str(error.message), 'danger')
        return redirect(back_url)
    abort(error.status)


def private_page(page, status=200):
    """`page` as a response that no browser or proxy keeps: it holds what the
    user answered."""
    response = make_response(page, status)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def csrf_failed(back_url):
    flash(_('That could not be saved. Please try again.'))
    return redirect(back_url)


@bp.route('/practice')
@login_required
def practice():
    summary = practice_summary(signed_in_user())
    room_rows = [{
        **room, 'created': parse_iso(room['created_at']),
        'level_label': practice_level_label(room['level']),
        'language_name': bank.language_name(room['language']),
        'status_label': ROOM_STATUS_LABELS.get(
            room['status'], room['status']),
        'report_label': REPORT_STATUS_LABELS.get(room['report_status'])}
        for room in summary['rooms']]
    scores = [{**entry, 'latest': entry['points'][-1]['score'],
               'points': [{**point, 'at': parse_iso(point['at'])}
                          for point in entry['points']]}
              for entry in summary['scores']]
    status = summary['quota']
    return render_template(
        'practice/index.html', title=_('Practice'), quota=status,
        resets_on=parse_iso(status['resets_at']).strftime('%Y-%m-%d'),
        rooms=room_rows, scores=scores, idle_minutes=IDLE_MINUTES)


def render_form(values, error=None, status=200, retry_after=None):
    """The form that opens a room, with `values` in it."""
    user = signed_in_user()
    languages = [(code, bank.language_name(code))
                 for code in rooms.country_languages(user)]
    page = render_template(
        'practice/form.html', title=_('New practice room'), values=values,
        error=error, levels=[(level, LEVEL_LABELS[level]) for level in LEVELS],
        skills=list(SKILL_LABELS.items()), languages=languages,
        lengths=LENGTHS, min_skills=MIN_SKILLS, max_skills=MAX_SKILLS,
        role_max=rooms.ROLE_MAX)
    headers = {} if retry_after is None else {'Retry-After': str(retry_after)}
    return page, status, headers


@bp.route('/practice/new', methods=['GET', 'POST'])
@login_required
def new_practice_room():
    if request.method == 'GET':
        return render_form(DEFAULT_VALUES)
    values = {
        'role': request.form.get('role', ''),
        'level': request.form.get('level', ''),
        'skills': request.form.getlist('skills'),
        'language': request.form.get('language', ''),
        'length': request.form.get('length', '')}
    if not EmptyForm().validate_on_submit():
        return render_form(values, status=400, error=_(
            'That could not be saved. Please try again.'))
    try:
        room = rooms.create_room(
            signed_in_user(), values['role'], values['level'],
            values['skills'], values['language'], values['length'])
    except PracticeError as error:
        return render_form(values, str(error.message), error.status,
                           error.retry_after)
    return redirect(url_for('main.practice_room', room_id=room.id))


def render_room(room, error=None, text='', status=200):
    """The page of `room`: the open question and the form to answer it, the
    working state while the interviewer prepares the next question, or why the
    room is closed."""
    is_open = room.status in OPEN_STATUSES
    question = interview.pending_question(room)
    page = render_template(
        'practice/room.html', title=room.role, room=room, error=error,
        text=text, is_open=is_open, question=question,
        seconds_left=(None if question is None
                      else interview.quick_seconds_left(question)),
        skill_label=(None if question is None
                     else SKILL_LABELS.get(question.skill, question.skill)),
        total=rooms.question_count(room),
        can_finish=room.status == IN_PROGRESS,
        level_label=practice_level_label(room.level),
        language_name=bank.language_name(room.language),
        closed_message=None if is_open else rooms.closed_message(room),
        idle_minutes=IDLE_MINUTES, answer_max=interview.ANSWER_MAX,
        reload_seconds=RELOAD_SECONDS, reload_cap=RELOAD_CAP_SECONDS)
    return private_page(page, status)


@bp.route('/practice/<int:room_id>')
@login_required
def practice_room(room_id):
    room = my_room(room_id)
    if room.status == COMPLETED:
        return redirect(url_for('main.practice_report', room_id=room_id))
    return render_room(room)


@bp.route('/practice/<int:room_id>/answer', methods=['POST'])
@login_required
def practice_answer(room_id):
    back_url = url_for('main.practice_room', room_id=room_id)
    if not EmptyForm().validate_on_submit():
        return csrf_failed(back_url)
    text = request.form.get('text', '')
    try:
        room = rooms.submit_answer(
            signed_in_user(), room_id, text,
            question_number=request.form.get('number'))
    except PracticeError as error:
        if error.status == 400:
            return render_room(my_room(room_id), str(error.message), text,
                               status=400)
        return refused(error, back_url)
    if room.status == COMPLETED:
        flash(_('That was the last question. Your report is being prepared.'))
        return redirect(url_for('main.practice_report', room_id=room_id))
    return redirect(back_url)


@bp.route('/practice/<int:room_id>/finish', methods=['POST'])
@login_required
def practice_finish(room_id):
    back_url = url_for('main.practice_room', room_id=room_id)
    if not EmptyForm().validate_on_submit():
        return csrf_failed(back_url)
    try:
        rooms.finish_room(signed_in_user(), room_id)
    except PracticeError as error:
        return refused(error, back_url)
    flash(_('Your interview is finished. Your report is being prepared.'))
    return redirect(url_for('main.practice_report', room_id=room_id))


@bp.route('/practice/<int:room_id>/report')
@login_required
def practice_report(room_id):
    user = signed_in_user()
    try:
        report = get_report(user, room_id)
    except PracticeError as error:
        if error.status == 409:
            flash(str(error.message))
            return redirect(url_for('main.practice_room', room_id=room_id))
        abort(error.status)
    answers = {answer['number']: {**answer, 'skill': group['label']}
               for group in report['answers'] for answer in group['answers']}
    scored = report['status'] == OK
    return private_page(render_template(
        'practice/report.html', title=_('Practice report'), report=report,
        room_id=room_id, answers=answers,
        level_label=practice_level_label(report['level']),
        language_name=bank.language_name(report['language']),
        link=share.get_share(user, room_id) if scored else None,
        can_retry=report['status'] == FAILED or (
            report['status'] == UNAVAILABLE and gemini.gemini_enabled()),
        waiting=report['status'] == PENDING, reload_seconds=RELOAD_SECONDS,
        reload_cap=RELOAD_CAP_SECONDS))


def report_action(room_id, act, done):
    """Run act(user, room_id), a service of the report page, then show `done`
    on the report page."""
    back_url = url_for('main.practice_report', room_id=room_id)
    if not EmptyForm().validate_on_submit():
        return csrf_failed(back_url)
    try:
        act(signed_in_user(), room_id)
    except PracticeError as error:
        return refused(error, back_url)
    flash(done)
    return redirect(back_url)


@bp.route('/practice/<int:room_id>/share', methods=['POST'])
@login_required
def practice_share(room_id):
    return report_action(room_id, share.create_share, _(
        'Your report is shared. Anyone with the link sees your scores and '
        'strengths, never your answers.'))


@bp.route('/practice/<int:room_id>/share/post', methods=['POST'])
@login_required
def practice_share_post(room_id):
    return report_action(room_id, share.share_as_post, _(
        'Your report is shared and posted.'))


@bp.route('/practice/<int:room_id>/share/revoke', methods=['POST'])
@login_required
def practice_share_revoke(room_id):
    return report_action(room_id, share.revoke_share, _(
        'The link is revoked. It no longer opens.'))


@bp.route('/practice/<int:room_id>/retry', methods=['POST'])
@login_required
def practice_retry(room_id):
    return report_action(room_id, scoring.retry_scoring, _(
        'Your report is queued to be scored again.'))


def shared_page(token):
    """The public page of the report that `token` opens, 404 when it is not
    a live link. It is anonymous and holds no answer, question or owner, and
    it is not cached or indexed, so a revoked link stops showing at once."""
    report = share.get_public_report(token)
    if report is None:
        abort(404)
    response = make_response(render_template(
        'practice/shared.html', title=_('Practice interview report'),
        report=report, level_label=practice_level_label(report['level'])))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@bp.route('/practice/shared/<token>')
def practice_shared(token):
    return shared_page(token)


@bp.route('/r/<token>')
def practice_shared_short(token):
    return shared_page(token)


def render_admin(error=None, values=None, status=200):
    counts = admin_counts()
    return render_template(
        'admin/practice.html', title=_('Practice rooms'), counts=counts,
        room_labels=ADMIN_ROOM_LABELS, report_labels=REPORT_STATUS_LABELS,
        resets_on=parse_iso(counts['resets_at']).strftime('%Y-%m-%d'),
        default_quota=quota.DEFAULT_QUOTA, quota_max=quota.QUOTA_MAX,
        values=values or {'username': '', 'limit': ''}, error=error), status


@bp.route('/admin/practice')
@admin_required
def admin_practice():
    return render_admin()


@bp.route('/admin/practice/quota', methods=['POST'])
@admin_required
def admin_practice_quota():
    values = {'username': request.form.get('username', '').strip(),
              'limit': request.form.get('limit', '').strip()}
    if not EmptyForm().validate_on_submit():
        return render_admin(_('That could not be saved. Please try again.'),
                            values, 400)
    user = None
    if values['username']:
        user = db.session.scalar(
            sa.select(User).where(User.username == values['username']))
    if user is None:
        return render_admin(_('No user has that username.'), values, 404)
    try:
        status = quota.set_quota(
            signed_in_user(), user, values['limit'] or None)
    except PracticeError as error:
        return render_admin(str(error.message), values, error.status)
    flash(_('%(username)s can now open %(limit)d practice rooms a month.',
            username=user.username, limit=status['limit']))
    return redirect(url_for('main.admin_practice'))
