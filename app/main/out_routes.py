"""The link a reader follows out of a post: /out/<post id>/<n> redirects to the
n-th URL in that post's text, counted from 1, and records the click. The
address takes nothing else, so it cannot send a reader anywhere the post does
not already point."""
from flask import abort, current_app, redirect
from flask_login import current_user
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
    hooks.link_followed(post, current_user, n)
    return redirect(url)
