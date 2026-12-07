"""The web side of the analytics exports: the form of the dashboard, the page
the emailed link opens, and what the exports fragment shows.

The pages answer to the session, as the API answers to the bearer token; both
use the services of app/analytics/exports.py.
"""
from datetime import timedelta
from flask import abort, flash, redirect, request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
from app import usage
from app.analytics import AnalyticsError, exports, ranges
from app.main import bp
from app.main.forms import EmptyForm
from app.roles import creator_required

DEFAULT_DAYS = 30
STATUS_LABELS = {
    'queued': _l('Waiting to be built'),
    'running': _l('Being built'),
    'ready': _l('Ready'),
    'failed': _l('Could not be built'),
    'expired': _l('Expired'),
}


def exports_panel():
    """What the exports fragment shows the signed-in user: the exports with
    the download link of each ready one (a fresh one, good for 24 hours), how
    many requests are left today, the kinds and formats to choose from and
    the default range, the last DEFAULT_DAYS days up to today in the
    creator's zone (a later day is refused)."""
    today = ranges.today_of(current_user)
    rows = [{**exports.export_item(export),
             'status_label': STATUS_LABELS.get(export.status, export.status),
             'download_url': url_for(
                 'main.download_analytics_export', id=export.id, token=token)
             if token else None}
            for export, token in exports.list_exports(current_user)]
    return {
        'rows': rows,
        'limit': exports.DAILY_LIMIT,
        'left_today': max(0, exports.DAILY_LIMIT - usage.used(
            exports.LIMIT_SCOPE, current_user.id, 'day')),
        'kinds': (('daily', _('Daily totals')),
                  ('posts', _('Stats of each post'))),
        'formats': (('csv', 'CSV'), ('json', 'JSON')),
        'first': (today - timedelta(days=DEFAULT_DAYS - 1)).isoformat(),
        'last': today.isoformat(),
        'max_days': exports.MAX_RANGE_DAYS,
    }


@bp.app_context_processor
def inject_exports_helpers():
    return {'analytics_exports': exports_panel}


@bp.route('/creator/analytics/exports', methods=['POST'])
@creator_required
def request_analytics_export():
    form = EmptyForm()
    if not form.validate_on_submit():
        return redirect(url_for('main.creator_analytics'))
    try:
        exports.request_export(
            current_user, request.form.get('kind'),
            request.form.get('format'), request.form.get('from'),
            request.form.get('to'))
    except AnalyticsError as error:
        flash(str(error.message), 'danger')
    else:
        flash(_('Your export is queued. We will email you when it is '
                'ready.'))
    return redirect(url_for('main.creator_analytics') + '#exports')


@bp.route('/creator/analytics/exports/<int:id>/download')
@login_required
def download_analytics_export(id):
    stored = exports.open_download(current_user, id, request.args.get('token'))
    if stored is None:
        abort(404)
    return exports.download_response(stored)
