"""The link a reader follows out of a post: /out/<post id>/<n> redirects to the
n-th URL in that post's text, counted from 1, and records the click. The
address takes nothing else, so it cannot send a reader anywhere the post does
not already point. The click is recorded only once the redirect is built, so
a URL that cannot be redirected to is a 404 and no click."""
from flask import abort, current_app, redirect
from flask_login import current_user
from werkzeug.urls import iri_to_uri
from app.analytics import hooks
from app.analytics.links import nth_url
from app.api.bookmarks import MAX_POST_ID
from app.main import bp
from app.main.routes import get_visible_post_or_404
from app.post_view import post_view


@bp.route('/out/<int:post_id>/<int:n>')
def out(post_id, n):
    if not 0 < post_id <= MAX_POST_ID or n < 1:
        abort(404)
    if not current_user.is_authenticated:
        return current_app.login_manager.unauthorized()
    post = get_visible_post_or_404(post_id)
    shown = post_view(post, current_user)
    # a locked post's text is hidden, so its links are too
    url = None if shown.locked else nth_url(post.body, n)
    if url is None:
        abort(404)
    response = redirect(url)
    try:
        # werkzeug leaves a pure-ASCII Location as it is, so nothing checks
        # it on the way out and a port or host the wire cannot carry would
        # be redirected to and counted. iri_to_uri is what it applies to any
        # other Location: it reads the port and IDNA-encodes the host, and
        # raises ValueError where either cannot be used
        iri_to_uri(url)
    except ValueError:
        abort(404)
    hooks.link_followed(post, current_user, n)
    return response
