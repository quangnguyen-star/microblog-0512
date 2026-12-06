"""Web page where an admin checks the AI suggestions against decisions."""
from flask import abort, render_template, request
from flask_babel import _, lazy_gettext as _l
from app.main import bp
from app.main.routes import admin_required
from app.moderation import ModerationError
from app.moderation.calibration import DISAGREEMENT_LIMIT, calibration_report
from app.moderation.rubric import current_rubric, rubric_history
from app.moderation.rules import CRITERIA, CRITERION_LABELS

ACTION_LABELS = {
    'remove': _l('Remove'),
    'warn': _l('Warn'),
    'dismiss': _l('Dismiss'),
}


@bp.route('/admin/calibration')
@admin_required
def ai_calibration():
    current = current_rubric()
    versions = rubric_history()
    report = comparison = error = None
    compare = request.args.get('compare', '')
    try:
        report = calibration_report(
            request.args.get('version'), request.args.get('from'),
            request.args.get('to'))
        if compare:
            comparison = calibration_report(
                compare, report['from'], report['to'])
    except ModerationError as failure:
        if failure.status != 400:
            abort(failure.status)
        error = failure.message
    if report is not None:
        values = {'from': report['from'], 'to': report['to'],
                  'version': str(report['version'])}
    else:
        values = {'from': request.args.get('from', ''),
                  'to': request.args.get('to', ''),
                  'version': request.args.get('version', str(current.id))}
    return render_template(
        'admin/calibration.html', title=_('AI calibration'), report=report,
        comparison=comparison, error=error, versions=versions, values=values,
        compare=compare, criteria=CRITERIA, criterion_labels=CRITERION_LABELS,
        actions=('remove', 'warn', 'dismiss'), action_labels=ACTION_LABELS,
        disagreement_limit=DISAGREEMENT_LIMIT), 400 if error else 200
