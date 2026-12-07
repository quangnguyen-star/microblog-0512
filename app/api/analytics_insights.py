"""API endpoints for the weekly insights card and its email switch."""
from flask_babel import lazy_gettext as _l
from app.analytics import AnalyticsError, insights
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import json_object
from app.roles import creator_required


@bp.route('/me/insights', methods=['GET'])
@creator_required
def my_insights():
    """The newest weekly insights of the creator: {week, status, insights,
    email_enabled}. `status` is `ready`, `unavailable` (no Gemini key, or the
    week could not be written) or `none` (the first Monday has not come)."""
    return insights.insights_of(token_auth.current_user())


@bp.route('/me/insights/email', methods=['PUT'])
@creator_required
def put_insights_email():
    """Turn the weekly insights email on or off from {enabled: true|false}.
    Answers the insights card, as GET does."""
    data = json_object()
    if set(data) != {'enabled'}:
        raise AnalyticsError(400, _l('Send a JSON object with enabled.'))
    creator = token_auth.current_user()
    insights.set_email(creator, data['enabled'])
    return insights.insights_of(creator)
