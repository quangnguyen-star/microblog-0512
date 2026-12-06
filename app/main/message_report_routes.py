"""Web pages to report a direct message and for moderators to decide."""
from functools import wraps
from flask import abort, current_app, flash, redirect, render_template, \
    request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
import sqlalchemy as sa
from werkzeug.routing import BuildError
from wtforms import SubmitField, TextAreaField
from wtforms.fields import SelectField
from app import db
from app.api.bookmarks import MAX_POST_ID
from app.main import bp
from app.main.forms import EmptyForm, normalize_newlines
from app.main.moderation_routes import moderation_failure
from app.messaging import MessagingError
from app.messaging.reports import (
    admin_message_view, can_handle_message_reports, decide_message_reports,
    message_queue_rows, open_reports_of, report_message as file_report,
    require_reportable)
from app.messaging.rules import MESSAGE_REPORT_REASONS
from app.models import DirectMessage, DirectMessageImage
from app.moderation.rules import DECISION_ACTIONS, REASON_LABELS, \
    REPORT_NOTE_MAX

DECISION_LABELS = {
    'dismiss': _l('Dismiss reports'),
    'remove': _l('Remove message'),
    'warn': _l('Warn sender'),
}


class MessageReportForm(FlaskForm):
    # The reason and the note are checked by report_message, which answers
    # with the message the page flashes, so the form only guards the CSRF
    # token.
    reason = SelectField(
        _l('Reason'), validate_choice=False,
        choices=[(reason, REASON_LABELS[reason])
                 for reason in MESSAGE_REPORT_REASONS])
    note = TextAreaField(_l('Note (optional)'),
                         filters=[normalize_newlines])
    submit = SubmitField(_l('Send report'))


@bp.app_context_processor
def message_report_helpers():
    return {'can_handle_message_reports': can_handle_message_reports}


def message_handler_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not can_handle_message_reports(current_user):
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def image_link(message):
    """The link to the message's image, None when it has none or the images
    page is not part of this build."""
    if 'main.message_image' not in current_app.view_functions:
        return None
    has_image = db.session.scalar(
        sa.select(DirectMessageImage.message_id)
        .where(DirectMessageImage.message_id == message.id)) is not None
    if not has_image:
        return None
    try:
        return url_for('main.message_image', message_id=message.id)
    except BuildError:
        return None


def message_or_404(message_id):
    """The message, or the 404 for an unknown one and for an id no row can
    have."""
    if not 0 < message_id <= MAX_POST_ID:
        abort(404)
    return db.get_or_404(DirectMessage, message_id)


def decision_back_url(message):
    """The page a refused decision goes back to: the message page while it
    has open reports, the queue once another admin has closed them and the
    message page would answer 403."""
    if open_reports_of(message):
        return url_for('main.moderation_message', message_id=message.id)
    return url_for('main.message_reports')


@bp.route('/messages/message/<int:message_id>/report',
          methods=['GET', 'POST'])
@login_required
def report_message(message_id):
    message = message_or_404(message_id)
    try:
        require_reportable(current_user, message)
    except MessagingError as error:
        abort(error.status)
    form = MessageReportForm()
    if form.validate_on_submit():
        try:
            file_report(current_user, message, form.reason.data,
                        form.note.data)
        except MessagingError as error:
            return moderation_failure(
                error, url_for('main.report_message', message_id=message.id))
        flash(_('Your report was sent. Thank you.'))
        return redirect('/messages/%d' % message.conversation_id)
    return render_template('message_report.html',
                           title=_('Report a message'), message=message,
                           form=form, note_max=REPORT_NOTE_MAX)


@bp.route('/moderation/messages')
@message_handler_required
def message_reports():
    return render_template('moderation/message_reports.html',
                           title=_('Message reports'),
                           message_rows=message_queue_rows(current_user),
                           reason_labels=REASON_LABELS)


@bp.route('/moderation/message/<int:message_id>', methods=['GET', 'POST'])
@message_handler_required
def moderation_message(message_id):
    form = EmptyForm()
    if request.method == 'POST':
        message = message_or_404(message_id)
        if not form.validate_on_submit():
            flash(_('The decision could not be recorded. '
                    'Please try again.'), 'danger')
            return redirect(decision_back_url(message))
        try:
            decide_message_reports(
                current_user, message, request.form.get('action'),
                reason=request.form.get('reason'),
                note=normalize_newlines(request.form.get('note')))
        except MessagingError as error:
            return moderation_failure(error, decision_back_url(message))
        flash(_('Decision recorded.'))
        return redirect(url_for('main.message_reports'))
    try:
        message = admin_message_view(current_user, message_id)
    except MessagingError as error:
        abort(error.status)
    if message.sender_id == current_user.id:
        abort(403)
    return render_template(
        'moderation/message.html', title=_('Reported message'),
        message=message, reports=open_reports_of(message),
        image_url=image_link(message), form=form,
        decisions=[(action, DECISION_LABELS[action])
                   for action in DECISION_ACTIONS],
        reasons=MESSAGE_REPORT_REASONS, reason_labels=REASON_LABELS,
        note_max=REPORT_NOTE_MAX)
