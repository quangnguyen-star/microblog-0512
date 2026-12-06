"""Moderator pages: the report queue, a reported post and an appeal."""
from functools import wraps
from flask import abort, flash, redirect, render_template, request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
import sqlalchemy as sa
from app import db
from app.api.bookmarks import MAX_POST_ID
from app.main import bp
from app.main.forms import EmptyForm
from app.messaging.reports import can_handle_message_reports, \
    message_queue_rows
from app.models import Appeal, Post, Report
from app.moderation import ModerationError
from app.moderation.appeals import can_review, decide_appeal, \
    reviewable_appeals
from app.moderation.decisions import decide_reports
from app.moderation.highlight import highlight_segments
from app.moderation.reports import queue_rows
from app.moderation.rules import CRITERIA, CRITERION_LABELS, \
    DECISION_ACTIONS, REASON_LABELS, REPORT_NOTE_MAX, REPORT_REASONS
from app.moderation.scores import score_for_post, score_view

DECISION_LABELS = {
    'dismiss': _l('Dismiss reports'),
    'remove': _l('Remove post'),
    'warn': _l('Warn author'),
}


def moderator_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.can_moderate():
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def moderation_failure(error, back_url):
    """403 and 404 are error pages; a 400 or 409 is said on the page the
    moderator came from, so a refused decision is never a 500."""
    if error.status in (400, 409):
        flash(str(error.message), 'danger')
        return redirect(back_url)
    abort(error.status)


def open_reports_of(post):
    return db.session.scalars(
        sa.select(Report)
        .where(Report.post_id == post.id, Report.status == 'open')
        .order_by(Report.created_at, Report.id)).all()


def require_decider(post, reports):
    """A moderator never decides on their own post, and only an admin on an
    escalated one."""
    escalated = any(report.escalated_at is not None for report in reports)
    if post.user_id == current_user.id \
            or (escalated and not current_user.is_admin):
        abort(403)


@bp.app_template_global()
def ai_score_parts(post, ai):
    """What moderation/_ai_score.html shows for a scored post: a
    (name, label, criterion) per criterion, and the text cut at the
    evidence as [(text, [criterion names])]."""
    evidence = {name: ai['criteria'][name]['evidence'] for name in CRITERIA}
    criteria = [(name, CRITERION_LABELS[name], ai['criteria'][name])
                for name in CRITERIA]
    return criteria, highlight_segments(post.body, evidence)


@bp.route('/moderation')
@moderator_required
def moderation_queue():
    message_rows = message_queue_rows(current_user) \
        if can_handle_message_reports(current_user) else None
    sort = 'score' if request.args.get('sort') == 'score' else 'age'
    return render_template('moderation/queue.html', title=_('Moderation'),
                           rows=queue_rows(current_user, sort), sort=sort,
                           appeals=reviewable_appeals(current_user),
                           message_rows=message_rows,
                           reason_labels=REASON_LABELS)


@bp.route('/moderation/post/<int:post_id>', methods=['GET', 'POST'])
@moderator_required
def moderation_post(post_id):
    if not 0 < post_id <= MAX_POST_ID:
        abort(404)
    post = db.first_or_404(sa.select(Post).where(Post.id == post_id))
    reports = open_reports_of(post)
    require_decider(post, reports)
    form = EmptyForm()
    page_url = url_for('main.moderation_post', post_id=post.id)
    if request.method == 'POST':
        if not form.validate_on_submit():
            flash(_('The decision could not be recorded. '
                    'Please try again.'), 'danger')
            return redirect(page_url)
        try:
            decide_reports(current_user, post, request.form.get('action'),
                           reason=request.form.get('reason'),
                           note=request.form.get('note'))
        except ModerationError as error:
            return moderation_failure(error, page_url)
        flash(_('Decision recorded.'))
        return redirect(url_for('main.moderation_queue'))
    return render_template(
        'moderation/post.html', title=_('Reported post'), post=post,
        reports=reports, form=form,
        ai=score_view(score_for_post(post.id)),
        decisions=[(action, DECISION_LABELS[action])
                   for action in DECISION_ACTIONS],
        reasons=REPORT_REASONS, reason_labels=REASON_LABELS,
        note_max=REPORT_NOTE_MAX)


@bp.route('/moderation/appeal/<int:appeal_id>', methods=['GET', 'POST'])
@moderator_required
def moderation_appeal(appeal_id):
    if not 0 < appeal_id <= MAX_POST_ID:
        abort(404)
    appeal = db.first_or_404(sa.select(Appeal).where(Appeal.id == appeal_id))
    if not can_review(current_user, appeal):
        abort(403)
    form = EmptyForm()
    page_url = url_for('main.moderation_appeal', appeal_id=appeal.id)
    if request.method == 'POST':
        if not form.validate_on_submit():
            flash(_('The appeal could not be decided. Please try again.'),
                  'danger')
            return redirect(page_url)
        try:
            decide_appeal(current_user, appeal, request.form.get('outcome'))
        except ModerationError as error:
            return moderation_failure(error, page_url)
        flash(_('Appeal decided.'))
        return redirect(url_for('main.moderation_queue'))
    return render_template(
        'moderation/appeal.html', title=_('Appeal review'), appeal=appeal,
        post=appeal.post, form=form, reason_labels=REASON_LABELS)
