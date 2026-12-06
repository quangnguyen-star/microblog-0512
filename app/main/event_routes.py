"""Routes for the events list and the event form. Stubs until the cards that
build those pages land."""
from flask import abort
from flask_login import login_required
from app.main import bp


@bp.route('/events')
@login_required
def events():
    abort(501)


@bp.route('/events/<int:event_id>/edit', methods=['GET', 'POST'])
@login_required
def event_edit(event_id):
    abort(501)
