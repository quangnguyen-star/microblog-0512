"""The page of one event. A stub until the card that builds it lands."""
from flask import abort
from flask_login import login_required
from app.main import bp


@bp.route('/events/<int:event_id>')
@login_required
def event_page(event_id):
    abort(501)
