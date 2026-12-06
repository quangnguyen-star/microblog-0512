"""Web page where an admin checks the AI suggestions against decisions."""
from flask import abort
from app.main import bp
from app.main.routes import admin_required


@bp.route('/admin/calibration')
@admin_required
def ai_calibration():
    abort(501)
