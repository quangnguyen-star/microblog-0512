"""API endpoints for the posts of a tag, following a tag, and the trending
list."""
from flask import abort, request
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.feed.listing import unlocked_for
from app.feed.serialize import iso_z, post_dicts
from app.feed.tags import follow_tag as follow, tag_name_of, \
    unfollow_tag as unfollow
from app.feed.timelines import tag_posts_query
from app.feed.trending import trending_for
from app.models import PaginatedAPIMixin
from app.pagination import MAX_PAGE


def tag_name_or_404(name):
    """The stored form of the tag name in a URL. A name that cannot be a tag
    (too short, too long, not word characters) has no resource."""
    stored = tag_name_of(name)
    if stored is None:
        abort(404)
    return stored


@bp.route('/tags/<name>/posts')
@token_auth.login_required
def tag_posts(name):
    """The posts that carry a tag, newest first, without the ones the user
    muted and without hidden posts (an admin's too) or subscriber-only posts
    the user cannot read. A tag nobody has used has no posts. The paging
    follows the posts selected, so a page can come back with fewer items than
    `per_page`."""
    name = tag_name_or_404(name)
    viewer = token_auth.current_user()
    page = min(max(request.args.get('page', 1, type=int), 1), MAX_PAGE)
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    resources = db.paginate(tag_posts_query(viewer, name), page=page,
                            per_page=per_page, error_out=False)
    items = unlocked_for(viewer, resources.items)
    return PaginatedAPIMixin.collection_dict(
        resources, post_dicts(items, viewer), page, per_page,
        'api.tag_posts', name=name)


@bp.route('/tags/<name>/follow', methods=['POST'])
@token_auth.login_required
def follow_tag(name):
    tag = follow(token_auth.current_user(), tag_name_or_404(name))
    return {'name': tag.name, 'following': True}


@bp.route('/tags/<name>/follow', methods=['DELETE'])
@token_auth.login_required
def unfollow_tag(name):
    name = tag_name_or_404(name)
    unfollow(token_auth.current_user(), name)
    return {'name': name, 'following': False}


@bp.route('/trending')
@token_auth.login_required
def trending():
    """The last computed trending list as the user sees it, and when it was
    computed (null before the first run)."""
    entries, computed_at = trending_for(token_auth.current_user())
    return {
        'items': [{'rank': entry['rank'], 'name': entry['name'],
                   'score': entry['score'],
                   'post_count': entry['post_count']} for entry in entries],
        'computed_at': iso_z(computed_at),
    }
