"""API endpoints for liking and unliking a post."""
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import get_post_or_404
from app.feed.likes import like_post as like, unlike_post as unlike


@bp.route('/posts/<int:id>/like', methods=['POST'])
@token_auth.login_required
def like_post(id):
    post = get_post_or_404(id)
    return {'like_count': like(token_auth.current_user(), post),
            'liked': True}


@bp.route('/posts/<int:id>/like', methods=['DELETE'])
@token_auth.login_required
def unlike_post(id):
    post = get_post_or_404(id)
    return {'like_count': unlike(token_auth.current_user(), post),
            'liked': False}
