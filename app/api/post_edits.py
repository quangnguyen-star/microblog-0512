"""API endpoints for editing a post and reading its history."""
from flask import request
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import get_post_or_404
from app.api.errors import bad_request
from app.feed.serialize import post_dict
from app.posts_ext.edits import KEEP_WARNING, edit_post, post_history


@bp.route('/posts/<int:id>', methods=['PUT'])
@token_auth.login_required
def update_post(id):
    user = token_auth.current_user()
    post = get_post_or_404(id)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return bad_request('must include a JSON object')
    warning = data.get('content_warning')
    edit_post(user, post, data.get('body'),
              KEEP_WARNING if warning is None else warning)
    return post_dict(post, user)


@bp.route('/posts/<int:id>/history')
@token_auth.login_required
def get_post_history(id):
    post = get_post_or_404(id)
    versions = post_history(post, token_auth.current_user())
    return {'items': [version.to_dict() for version in versions]}
