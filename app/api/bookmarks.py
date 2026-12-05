import sqlalchemy as sa
import sqlalchemy.orm as so
from sqlalchemy.exc import IntegrityError
from flask import request, abort
from app import db
from app.models import Bookmark, Post
from app.api import bp
from app.api.auth import token_auth
from app.api.errors import bad_request

# Post ids beyond the database integer range cannot match a row, and sqlite
# raises on them instead of answering with no rows.
MAX_POST_ID = 2 ** 63 - 1


def get_post_or_404(post_id):
    if not 0 < post_id <= MAX_POST_ID:
        abort(404)
    return db.get_or_404(Post, post_id)


def get_visible_post_or_404(post_id, viewer):
    post = get_post_or_404(post_id)
    if post.hidden and not viewer.is_admin:
        abort(404)
    return post


@bp.route('/users/<int:id>/bookmarks', methods=['GET'])
@token_auth.login_required
def get_bookmarks(id):
    user = token_auth.current_user()
    if user.id != id:
        abort(403)
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 10, type=int), 100)
    query = sa.select(Bookmark).where(
        Bookmark.user_id == id,
        Bookmark.post.has(Post.visible_to(user))).options(
        so.joinedload(Bookmark.post).joinedload(Post.author)).order_by(
        Bookmark.timestamp.desc(), Bookmark.post_id.desc())
    return Bookmark.to_collection_dict(query, page, per_page,
                                       'api.get_bookmarks', id=id)


@bp.route('/users/<int:id>/bookmarks', methods=['POST'])
@token_auth.login_required
def create_bookmark(id):
    user = token_auth.current_user()
    if user.id != id:
        abort(403)
    data = request.get_json(silent=True)
    post_id = data.get('post_id') if isinstance(data, dict) else None
    if not isinstance(post_id, int) or isinstance(post_id, bool):
        return bad_request('must include an integer post_id field')
    post = get_visible_post_or_404(post_id, user)
    bookmark = user.add_bookmark(post)
    created = sa.inspect(bookmark).pending
    try:
        db.session.commit()
    except IntegrityError:
        # a concurrent request bookmarked the same post between our lookup and
        # our insert: answer as if the bookmark already existed
        db.session.rollback()
        created = False
        bookmark = user.get_bookmark(post_id)
        if bookmark is None:
            abort(404)
    return bookmark.to_dict(), 201 if created else 200


@bp.route('/users/<int:id>/bookmarks/<int:post_id>', methods=['DELETE'])
@token_auth.login_required
def delete_bookmark(id, post_id):
    user = token_auth.current_user()
    if user.id != id:
        abort(403)
    post = get_visible_post_or_404(post_id, user)
    if not user.remove_bookmark(post):
        abort(404)
    db.session.commit()
    return '', 204
