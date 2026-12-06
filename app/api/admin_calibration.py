"""API endpoints for the calibration of the AI scoring assistant."""
from flask import request
from app.api import bp
from app.api.auth import token_auth
from app.moderation import ModerationError
from app.moderation.calibration import calibration_report


@bp.route('/admin/calibration', methods=['GET'])
@token_auth.login_required
def get_admin_calibration():
    if not token_auth.current_user().is_admin:
        raise ModerationError(403, 'only admins can use this endpoint')
    return calibration_report(
        request.args.get('version'), request.args.get('from'),
        request.args.get('to'))
