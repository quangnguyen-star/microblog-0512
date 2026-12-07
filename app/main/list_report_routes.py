"""Web pages to report a list or a collection and for moderators to decide."""
from flask import abort, current_app, flash, redirect, render_template, \
    request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
from app import db
from app.main import bp
from app.main.forms import EmptyForm, ReportForm, normalize_newlines
from app.main.moderation_routes import moderator_required
from app.lists import ListError
from app.lists import reports
from app.models import User
from app.moderation.rules import REASON_LABELS, REPORT_NOTE_MAX, \
    REPORT_REASONS
from app.pagination import last_page_redirect, requested_page

DECISION_LABELS = {
    'dismiss': _l('Dismiss reports'),
    'remove': _l('Remove'),
}
KIND_TITLES = {
    'list': _l('Report a list'),
    'collection': _l('Report a collection'),
}


def refuse(error, back_url):
    """403 and 404 are error pages; the rest is said on the page the user came
    from, so a refused report or decision is never a 500."""
    if error.status in (400, 409, 429):
        flash(str(error.message), 'danger')
        return redirect(back_url)
    abort(error.status)


def report_page(kind, target_id):
    page_url = request.path
    try:
        target = reports.get_target(kind, target_id, current_user)
    except ListError as error:
        abort(error.status)
    if target.owner_id == current_user.id:
        abort(403)
    form = ReportForm()
    if form.validate_on_submit():
        try:
            reports.file_report(current_user, kind, target.id,
                                form.reason.data, form.note.data)
        except ListError as error:
            return refuse(error, page_url)
        flash(_('Your report was sent. Thank you.'))
        return redirect(url_for('main.index'))
    return render_template(
        'list_moderation/report.html', title=KIND_TITLES[kind], kind=kind,
        target=target, form=form, note_max=REPORT_NOTE_MAX)


@bp.route('/lists/<int:list_id>/report', methods=['GET', 'POST'])
@login_required
def report_list_page(list_id):
    return report_page('list', list_id)


@bp.route('/collections/<int:collection_id>/report',
          methods=['GET', 'POST'])
@login_required
def report_collection_page(collection_id):
    return report_page('collection', collection_id)


@bp.route('/moderation/lists')
@moderator_required
def moderation_lists():
    page = requested_page()
    per_page = current_app.config['POSTS_PER_PAGE']
    queue = reports.queue_page(current_user, page, per_page)
    out_of_range = last_page_redirect('main.moderation_lists', page,
                                      queue.total)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.moderation_lists', page=queue.next_num) \
        if queue.has_next else None
    prev_url = url_for('main.moderation_lists', page=queue.prev_num) \
        if queue.has_prev else None
    return render_template(
        'list_moderation/queue.html', title=_('List and collection reports'),
        rows=queue.rows, reason_labels=REASON_LABELS, next_url=next_url,
        prev_url=prev_url, newer_label=_('Previous reports'),
        older_label=_('Next reports'))


@bp.route('/moderation/lists/<kind>/<int:target_id>',
          methods=['GET', 'POST'])
@moderator_required
def moderation_list_report(kind, target_id):
    form = EmptyForm()
    page_url = url_for('main.moderation_list_report', kind=kind,
                       target_id=target_id)
    if request.method == 'POST':
        if not form.validate_on_submit():
            flash(_('The decision could not be recorded. '
                    'Please try again.'), 'danger')
            return redirect(page_url)
        try:
            reports.decide(
                current_user, kind, target_id, request.form.get('action'),
                reason=request.form.get('reason'),
                note=normalize_newlines(request.form.get('note')))
        except ListError as error:
            # a 409 means another moderator closed the reports first, and the
            # page would answer 404 now
            return refuse(error, url_for('main.moderation_lists')
                          if error.status == 409 else page_url)
        flash(_('Decision recorded.'))
        return redirect(url_for('main.moderation_lists'))
    try:
        target, open_reports = reports.review_target(
            current_user, kind, target_id)
    except ListError as error:
        abort(error.status)
    return render_template(
        'list_moderation/review.html', title=_('Reported item'), kind=kind,
        target=target, owner=db.session.get(User, target.owner_id),
        reports=open_reports,
        preview=reports.preview(current_user, kind, target), form=form,
        decisions=[(action, DECISION_LABELS[action])
                   for action in reports.ACTIONS],
        reasons=REPORT_REASONS, reason_labels=REASON_LABELS,
        note_max=REPORT_NOTE_MAX)
