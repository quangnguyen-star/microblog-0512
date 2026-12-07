"""API endpoints for the For you feed and for showing less of a post."""
from flask import request
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import get_post_or_404
from app.feed.for_you import read_page, show_less


@bp.route('/feed/for-you')
@token_auth.login_required
def for_you_feed():
    """One page of the user's For you feed, each post with a `why` line.
    `cursor` is the `next_cursor` of the previous page and is opaque: none,
    or one that is not ours, is the first page. `next_cursor` is null on the
    last page."""
    items, next_cursor = read_page(
        token_auth.current_user(), request.args.get('cursor'),
        request.args.get('per_page', type=int))
    return {'items': items, 'next_cursor': next_cursor}


@bp.route('/posts/<int:id>/show-less', methods=['POST'])
@token_auth.login_required
def show_less_post(id):
    """Lower the pull of the post's author and tags on the user's feed and
    take the post out of it now. A post the feed could not show is a 404, and
    one of the user's own a 400."""
    show_less(token_auth.current_user(), get_post_or_404(id))
    return {'shown_less': True}
