"""The For you page and the control that shows less of a post's kind."""
from flask import abort, flash, redirect, render_template, request, url_for
from flask_babel import _
from flask_login import current_user, login_required
import sqlalchemy as sa
from app import db
from app.api.bookmarks import get_post_or_404
from app.feed import FeedError
from app.feed.for_you import read_page, show_less
from app.main import bp
from app.main.forms import EmptyForm
from app.main.routes import bookmarked_ids_of, safe_next_url
from app.models import Post


@bp.route('/for-you')
@login_required
def for_you():
    """The signed-in user's For you feed, a page at a time. `cursor` is the
    opaque value the previous page's Older posts link carried; none, or one
    that is not ours, is the first page."""
    cursor = request.args.get('cursor')
    items, next_cursor = read_page(current_user, cursor)
    by_id = {post.id: post for post in db.session.scalars(
        sa.select(Post).where(Post.id.in_([item['id'] for item in items])))}
    posts = [by_id[item['id']] for item in items if item['id'] in by_id]
    why_lines = {item['id']: item['why'] for item in items}
    next_url = url_for('main.for_you', cursor=next_cursor) \
        if next_cursor else None
    prev_url = url_for('main.for_you') if cursor else None
    return render_template('for_you.html', title=_('For you'), posts=posts,
                           why_lines=why_lines, next_url=next_url,
                           prev_url=prev_url,
                           bookmarked_ids=bookmarked_ids_of(posts))


@bp.route('/post/<int:post_id>/show-less', methods=['POST'])
@login_required
def show_less_post(post_id):
    """Show less like this post: the service lowers the author's and the
    tags' pull on the feed and takes the post out of it now. The user goes
    back to the page the button was on. A post the feed could not show is a
    404; one of the user's own is a message."""
    form = EmptyForm()
    if form.validate_on_submit():
        post = get_post_or_404(post_id)
        try:
            show_less(current_user, post)
        except FeedError as error:
            if error.status == 404:
                abort(404)
            flash(str(error.message))
        else:
            flash(_('You will see less like this.'))
    else:
        flash(_('That could not be saved. Please try again.'))
    target = request.form.get('next')
    return redirect(safe_next_url(target) if target
                    else url_for('main.for_you'))
