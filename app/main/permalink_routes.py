"""The page of one post, at /post/<id>."""
from flask import abort, render_template
from flask_login import login_required
from flask_babel import _
from app.api.bookmarks import MAX_POST_ID
from app.main import bp
from app.main.routes import bookmarked_ids_of, get_visible_post_or_404


@bp.route('/post/<int:post_id>')
@login_required
def post_permalink(post_id):
    if not 0 < post_id <= MAX_POST_ID:
        abort(404)
    post = get_visible_post_or_404(post_id)
    return render_template('post_page.html', title=_('Post'), posts=[post],
                           bookmarked_ids=bookmarked_ids_of([post]))
