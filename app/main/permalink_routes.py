"""The page of one post, at /post/<id>."""
from flask import abort, render_template
from flask_login import current_user, login_required
from flask_babel import _
import sqlalchemy as sa
from app import db
from app.api.bookmarks import MAX_POST_ID
from app.feed.visibility import feed_filter
from app.main import bp
from app.main.routes import bookmarked_ids_of
from app.models import Post


@bp.route('/post/<int:post_id>')
@login_required
def post_permalink(post_id):
    """A post is its own page. A hidden post is a 404 for everyone but an
    admin, and the announcement of an article that is not published is a 404
    for everyone. The viewer's mutes do not apply to a page they open on
    purpose."""
    if not 0 < post_id <= MAX_POST_ID:
        abort(404)
    post = db.first_or_404(sa.select(Post).where(
        Post.id == post_id, *feed_filter(current_user, strict=False,
                                         mutes=False)))
    return render_template('post_page.html', title=_('Post'), posts=[post],
                           bookmarked_ids=bookmarked_ids_of([post]))
