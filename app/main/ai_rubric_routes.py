"""Web page where an admin reads and edits the moderation rubric and starts,
pauses and resumes a re-score of past decisions."""
from flask import abort, flash, jsonify, redirect, render_template, request, \
    url_for
from flask_babel import _
from flask_login import current_user
from app.main import bp
from app.main.forms import EmptyForm, normalize_newlines
from app.main.moderation_routes import moderation_failure
from app.main.routes import admin_required
from app.moderation import ModerationError
from app.moderation.rescore import (
    control_rescore, get_batch, latest_batch, rescore_status, start_rescore)
from app.moderation.rubric import current_rubric, publish_rubric, \
    rubric_history
from app.moderation.rules import (
    CRITERIA, CRITERION_LABELS, DESCRIPTION_MAX, RESCORE_LIMIT_MAX)

RESCORE_POLL_SECONDS = 3


def rubric_url():
    return url_for('main.ai_rubric')


def submitted_descriptions():
    """The criteria the form sent, with browser line breaks as one character
    so the saved text is not seen as changed."""
    return {name: normalize_newlines(request.form[name])
            for name in CRITERIA if name in request.form}


@bp.route('/admin/rubric', methods=['GET', 'POST'])
@admin_required
def ai_rubric():
    form = EmptyForm()
    if request.method == 'POST':
        if not form.validate_on_submit():
            flash(_('The rubric could not be published. Please try again.'),
                  'danger')
            return redirect(rubric_url())
        try:
            rubric, created = publish_rubric(current_user,
                                             submitted_descriptions())
        except ModerationError as error:
            return moderation_failure(error, rubric_url())
        if created:
            flash(_('Rubric published as version %(version)d.',
                    version=rubric.id))
        else:
            flash(_('No changes to publish.'))
        return redirect(rubric_url())
    rubric = current_rubric()
    batch = latest_batch()
    return render_template(
        'admin/rubric.html', title=_('AI rubric'), form=form, rubric=rubric,
        criteria=[(name, CRITERION_LABELS[name], rubric.criteria[name])
                  for name in CRITERIA],
        description_max=DESCRIPTION_MAX, history=rubric_history(),
        batch=rescore_status(batch) if batch is not None else None,
        limit_max=RESCORE_LIMIT_MAX, poll_seconds=RESCORE_POLL_SECONDS)


@bp.route('/admin/rescore', methods=['POST'])
@admin_required
def ai_rescore_start():
    if not EmptyForm().validate_on_submit():
        flash(_('The re-score could not be started. Please try again.'),
              'danger')
        return redirect(rubric_url())
    try:
        batch = start_rescore(current_user,
                              request.form.get('limit', type=int))
    except ModerationError as error:
        return moderation_failure(error, rubric_url())
    if batch.status == 'done':
        flash(_('Nothing to re-score for this rubric version.'))
    else:
        flash(_('Re-score started.'))
    return redirect(rubric_url())


@bp.route('/admin/rescore/<int:batch_id>')
@admin_required
def ai_rescore_status(batch_id):
    try:
        return jsonify(rescore_status(get_batch(batch_id)))
    except ModerationError as error:
        abort(error.status)


@bp.route('/admin/rescore/<int:batch_id>', methods=['POST'])
@admin_required
def ai_rescore_control(batch_id):
    try:
        batch = get_batch(batch_id)
    except ModerationError as error:
        abort(error.status)
    if not EmptyForm().validate_on_submit():
        flash(_('The re-score could not be changed. Please try again.'),
              'danger')
        return redirect(rubric_url())
    try:
        batch = control_rescore(current_user, batch,
                                request.form.get('action'))
    except ModerationError as error:
        return moderation_failure(error, rubric_url())
    flash(_('Re-score paused.') if batch.status == 'paused'
          else _('Re-score resumed.'))
    return redirect(rubric_url())
