"""The page's CSRF token as JSON, for a script or a check that has to send it
as X-CSRFToken without reading it out of a page."""
from flask import jsonify
from flask_login import login_required
from flask_wtf.csrf import generate_csrf
from app.main import bp


@bp.route('/csrf-token')
@login_required
def csrf_token_json():
    response = jsonify(csrf_token=generate_csrf())
    response.headers['Cache-Control'] = 'no-store'
    return response
