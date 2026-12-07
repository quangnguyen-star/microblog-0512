"""API endpoints for the creator analytics dashboard and the platform totals of
the admins."""
from flask import request
from app.analytics import audience, dashboard
from app.api import bp
from app.api.admin_ai import require_admin
from app.api.auth import token_auth
from app.roles import creator_required


def range_args():
    """The range a request asks for: (range, from, to) as written."""
    return (request.args.get('range'), request.args.get('from'),
            request.args.get('to'))


@bp.route('/analytics', methods=['GET'])
@bp.route('/me/analytics', methods=['GET'])
@creator_required
def my_analytics():
    creator = token_auth.current_user()
    data = dashboard.dashboard(creator, *range_args())
    data['audience'] = audience.audience(creator)
    return data


@bp.route('/admin/analytics', methods=['GET'])
@token_auth.login_required
def admin_analytics():
    require_admin()
    return dashboard.platform_totals(*range_args())
