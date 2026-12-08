from urllib.parse import urlsplit
from flask import current_app, g, render_template, request, url_for
from flask_babel import _
from flask_login import current_user
from flask_wtf.csrf import CSRFError
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from app import db, login
from app.errors import bp
from app.api.errors import error_response as api_error_response


def wants_json_response():
    return request.accept_mimetypes['application/json'] >= \
        request.accept_mimetypes['text/html']


@bp.app_errorhandler(404)
def not_found_error(error):
    if wants_json_response():
        return api_error_response(404)
    return render_template('errors/404.html'), 404


@bp.app_errorhandler(500)
def internal_error(error):
    db.session.rollback()
    if wants_json_response():
        return api_error_response(500)
    return render_template('errors/500.html'), 500


def handles_oversize(view):
    """Mark a view that answers a request over MAX_CONTENT_LENGTH itself,
    with a message on its own page (it catches RequestEntityTooLarge when it
    reads the form). The CSRF check reads the form before any view runs, so
    it raises that error first, and oversize_error hands the request to the
    view, which was always the one to answer it."""
    view.handles_oversize = True
    return view


@bp.app_errorhandler(RequestEntityTooLarge)
def oversize_error(error):
    """The handler for 413 of the app is found before the API blueprint's
    handler for HTTPException, so the API's answer is given here: it is
    decided by the blueprint, not by the Accept header. A marked view is run
    once: if it lets the error escape again, the second time is the plain
    413."""
    if request.blueprint == 'api':
        return api_error_response(error.code)
    view = current_app.view_functions.get(request.endpoint)
    if getattr(view, 'handles_oversize', False) \
            and not g.get('oversize_view_ran'):
        g.oversize_view_ran = True
        try:
            return current_app.ensure_sync(view)(**request.view_args)
        except HTTPException as refusal:
            return current_app.handle_user_exception(refusal)
    return error.get_response()


def previous_page():
    """The page the refused form was on, as a path on this site, or the home
    page when the browser sent no referrer or one from another site."""
    from app.main.routes import safe_next_url
    referrer = urlsplit(request.referrer or '')
    if referrer.netloc != request.host:
        return url_for('main.index')
    target = referrer.path
    if referrer.query:
        target += '?' + referrer.query
    return safe_next_url(target)


# POSTs that never needed a sign-in. A refusal there shows the message, as on
# the auth pages, because the visitor has no account to sign in to.
OPEN_ENDPOINTS = {'main.digest_unsubscribe', 'main.article_read'}


@bp.app_errorhandler(CSRFError)
def csrf_error(error):
    """A form or a script that posted without the page's CSRF token, or with
    one that is wrong or too old. Someone who is signed out has a session
    that ended, so they are sent to sign in the way login_required does,
    unless the page was open to them without; a script is told to reload; a
    browser gets a page that says the same, with a way back to the page the
    form was on."""
    if not current_user.is_authenticated and request.blueprint != 'auth' \
            and request.endpoint not in OPEN_ENDPOINTS:
        return login.unauthorized()
    message = _('The form has expired. Reload the page and try again.')
    if request.is_json or request.accept_mimetypes.best == 'application/json':
        return {'error': message, 'reload': True}, 400
    return render_template('errors/400.html', message=message,
                           back_url=previous_page()), 400
