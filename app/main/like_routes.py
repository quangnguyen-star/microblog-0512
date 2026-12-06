"""Web routes for liking and unliking a post, and the like state of the posts
a page lists."""
from flask import abort, before_render_template, flash, has_request_context, \
    redirect, request
from flask_babel import _
from flask_login import current_user, login_required
from app.api.bookmarks import get_post_or_404
from app.feed import FeedError
from app.feed.likes import like_counts, liked_ids, like_post as like, \
    unlike_post as unlike
from app.main import bp
from app.main.forms import EmptyForm
from app.main.routes import safe_next_url
from app.models import Post


@before_render_template.connect
def load_likes_of_listed_posts(sender, template, context, **extra):
    """Give the post card the like counts and the viewer's likes of whichever
    page hands the template a list of posts, in one query each. The button
    takes its CSRF token from `bookmark_form`, which every page has."""
    posts = context.get('posts')
    if not has_request_context() or not isinstance(posts, (list, tuple)):
        return
    post_ids = [post.id for post in posts if isinstance(post, Post)]
    context['like_counts'] = like_counts(post_ids)
    context['liked_post_ids'] = liked_ids(current_user, post_ids)


def change_like(post_id, change, failure):
    """Run `change` (like or unlike) for the signed-in user and go back to
    the page the button was on. A 403 or 404 from the service is an error
    page, the way report_post answers them; anything else is a message."""
    form = EmptyForm()
    if form.validate_on_submit():
        post = get_post_or_404(post_id)
        try:
            change(current_user, post)
        except FeedError as error:
            if error.status in (403, 404):
                abort(error.status)
            flash(str(error.message), 'danger')
    else:
        flash(failure)
    return redirect(safe_next_url(request.form.get('next'))
                    + '#post{}'.format(post_id))


@bp.route('/post/<int:post_id>/like', methods=['POST'])
@login_required
def like_post(post_id):
    return change_like(post_id, like,
                       _('Your like could not be saved. Please try again.'))


@bp.route('/post/<int:post_id>/unlike', methods=['POST'])
@login_required
def unlike_post(post_id):
    return change_like(post_id, unlike,
                       _('Your like could not be removed. Please try again.'))
