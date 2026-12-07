"""The analytics page of a creator, at /creator/analytics."""
from flask import render_template, request
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user
from app.analytics import AnalyticsError, audience, dashboard, ranges
from app.digest.preferences import WEEKDAYS
from app.main import bp
from app.roles import creator_required

# The names the page gives the groups the service names in English.
GROUP_NAMES = {
    'other': _l('Other'), 'unknown': _l('No country'),
    'under_30_days': _l('Under 30 days'),
    '30_to_89_days': _l('30 to 89 days'),
    '90_to_364_days': _l('90 to 364 days'),
    '1_to_2_years': _l('1 to 2 years'), 'over_2_years': _l('Over 2 years')}


@bp.route('/creator/analytics')
@creator_required
def creator_analytics():
    """The dashboard for the range of the query (28 days when it names none).
    A range that is not one answers 400 with the default range under the
    message, and the From and To the user typed stay in their fields. The page
    loads without a Gemini key: nothing on it calls Gemini."""
    key = request.args.get('range')
    start = request.args.get('from')
    end = request.args.get('to')
    status = 200
    error = None
    try:
        data = dashboard.dashboard(current_user, key, start, end)
    except AnalyticsError as refusal:
        status, error = 400, str(refusal.message)
        data = dashboard.dashboard(current_user)
        typed = (start or '', end or '')
    else:
        shown = data['range']
        typed = ((shown['start'], shown['end'])
                 if shown['key'] == ranges.CUSTOM else ('', ''))
    return render_template(
        'creator_analytics/dashboard.html', title=_('Analytics'), data=data,
        audience=audience.audience(current_user), error=error,
        custom_from=typed[0], custom_to=typed[1],
        preset_days=ranges.PRESET_DAYS, max_days=ranges.MAX_DAYS,
        today=ranges.today_of(current_user).isoformat(),
        weekdays=WEEKDAYS, group_names=GROUP_NAMES,
        raw_days=dashboard.RAW_DAYS), status
