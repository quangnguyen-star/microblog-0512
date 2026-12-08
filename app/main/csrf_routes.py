"""The page's CSRF token as JSON, for a script or a check that has to send it
as X-CSRFToken without reading it out of a page. The public route is for a
script on a page that anyone may read: such a page is cached for everyone, so
it cannot hold a token of its own."""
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


@bp.route('/csrf-token/public')
def public_csrf_token_json():
    response = jsonify(csrf_token=generate_csrf())
    response.headers['Cache-Control'] = 'no-store'
    return response
