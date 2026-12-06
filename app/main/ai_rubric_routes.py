"""Web page where an admin reads and edits the moderation rubric."""
from flask import abort
from app.main import bp
from app.main.routes import admin_required


@bp.route('/admin/rubric', methods=['GET', 'POST'])
@admin_required
def ai_rubric():
    abort(501)
