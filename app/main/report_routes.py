"""Routes for reporting a post and for appealing a removal."""
from flask import render_template, flash, redirect, url_for, abort
from flask_login import current_user, login_required
from flask_babel import _
from app import db
from app.main import bp
from app.main.forms import AppealForm, ReportForm
from app.models import Post
from app.moderation import ModerationError
from app.moderation.appeals import file_appeal
from app.moderation.reports import REPORTABLE_STATUSES, \
    report_post as file_report
from app.post_view import post_view


def refuse(error):
    """Answer a ModerationError: 403 and 404 are errors, the rest a message."""
    if error.status in (403, 404):
        abort(error.status)
    flash(str(error.message), 'danger')
    return redirect(url_for('main.index'))


@bp.route('/post/<int:post_id>/report', methods=['GET', 'POST'])
@login_required
def report_post(post_id):
    post = db.get_or_404(Post, post_id)
    # The same order report_post checks in, so a GET and a POST agree.
    if post.hidden or post.moderation_status not in REPORTABLE_STATUSES:
        abort(404)
    if post.user_id == current_user.id:
        abort(403)
    form = ReportForm()
    if form.validate_on_submit():
        try:
            file_report(current_user, post, form.reason.data, form.note.data)
        except ModerationError as error:
            return refuse(error)
        flash(_('Your report was sent. Thank you.'))
        return redirect(url_for('main.index'))
    return render_template('report.html', title=_('Report a post'),
                           post=post, view=post_view(post, current_user),
                           form=form)


@bp.route('/post/<int:post_id>/appeal', methods=['POST'])
@login_required
def appeal_post(post_id):
    post = db.get_or_404(Post, post_id)
    form = AppealForm()
    if not form.validate_on_submit():
        flash(_('Your appeal could not be sent. Please try again.'), 'danger')
        return redirect(url_for('main.index'))
    try:
        file_appeal(current_user, post, form.note.data)
    except ModerationError as error:
        return refuse(error)
    flash(_('Your appeal was sent.'))
    return redirect(url_for('main.user', username=current_user.username))
