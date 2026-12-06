"""API endpoints for collections of saved posts: make and change a collection,
fill and order it, follow it and export it. A collection that the caller may
not see is a 404, whatever the reason."""
from flask import Response, request
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import json_object
from app.lists import collections as collection_service
from app.lists import order
from app.models import PaginatedAPIMixin
from app.pagination import requested_page


def paging():
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    return requested_page(), per_page


def collections_page(query, endpoint, viewer, **kwargs):
    """One page of the collections `query` selects: {items, _meta, _links}."""
    page, per_page = paging()
    resources = db.paginate(query, page=page, per_page=per_page,
                            error_out=False)
    items = collection_service.collection_dicts(resources.items, viewer)
    return PaginatedAPIMixin.collection_dict(
        resources, items, page, per_page, endpoint, **kwargs)


def item_json(collection, items, viewer):
    """The JSON of `items`, with the lazy message of an unavailable post made
    into text, which this request can do."""
    data = collection_service.item_dicts(collection, items, viewer)
    for item in data:
        if item['message'] is not None:
            item['message'] = str(item['message'])
    return data


@bp.route('/collections', methods=['GET'])
@token_auth.login_required
def get_collections():
    user = token_auth.current_user()
    return collections_page(collection_service.collections_query(user),
                            'api.get_collections', user)


@bp.route('/collections', methods=['POST'])
@token_auth.login_required
def create_collection():
    user = token_auth.current_user()
    data = json_object()
    collection = collection_service.create_collection(
        user, data.get('name'), data.get('description'),
        data.get('cover_gif_url'), data.get('is_public', False))
    return collection_service.collection_dict(collection, user), 201


@bp.route('/collections/following', methods=['GET'])
@token_auth.login_required
def get_followed_collections():
    user = token_auth.current_user()
    return collections_page(
        collection_service.followed_collections_query(user),
        'api.get_followed_collections', user)


@bp.route('/collections/<int:id>', methods=['GET'])
@token_auth.login_required
def get_collection(id):
    user = token_auth.current_user()
    return collection_service.collection_dict(
        collection_service.get_collection(id, user), user)


@bp.route('/collections/<int:id>', methods=['PUT', 'PATCH'])
@token_auth.login_required
def update_collection(id):
    user = token_auth.current_user()
    data = json_object()
    collection = collection_service.get_owned_collection(id, user)
    collection_service.update_collection(collection, user, **data)
    return collection_service.collection_dict(collection, user)


@bp.route('/collections/<int:id>', methods=['DELETE'])
@token_auth.login_required
def delete_collection(id):
    user = token_auth.current_user()
    collection_service.delete_collection(
        collection_service.get_owned_collection(id, user), user)
    return '', 204


@bp.route('/collections/<int:id>/posts', methods=['GET'])
@token_auth.login_required
def get_collection_posts(id):
    user = token_auth.current_user()
    collection = collection_service.get_collection(id, user)
    page, per_page = paging()
    resources = db.paginate(collection_service.items_query(collection, user),
                            page=page, per_page=per_page, error_out=False)
    return PaginatedAPIMixin.collection_dict(
        resources, item_json(collection, resources.items, user), page,
        per_page, 'api.get_collection_posts', id=id)


@bp.route('/collections/<int:id>/posts', methods=['POST'])
@token_auth.login_required
def add_collection_post(id):
    user = token_auth.current_user()
    data = json_object()
    collection = collection_service.get_owned_collection(id, user)
    item, created = collection_service.add_post(
        collection, user, data.get('post_id'))
    return item_json(collection, [item], user)[0], 201 if created else 200


@bp.route('/collections/<int:id>/posts/<int:post_id>', methods=['DELETE'])
@token_auth.login_required
def remove_collection_post(id, post_id):
    user = token_auth.current_user()
    collection = collection_service.get_owned_collection(id, user)
    collection_service.remove_post(collection, user, post_id)
    return '', 204


@bp.route('/collections/<int:id>/order', methods=['PUT'])
@token_auth.login_required
def set_collection_order(id):
    user = token_auth.current_user()
    data = json_object()
    collection = collection_service.get_owned_collection(id, user)
    order.set_order(collection, user, data.get('post_ids'))
    return collection_service.collection_dict(collection, user)


@bp.route('/collections/<int:id>/follow', methods=['POST'])
@token_auth.login_required
def follow_collection(id):
    user = token_auth.current_user()
    collection = collection_service.get_collection(id, user)
    collection_service.follow_collection(user, collection)
    return {'following': True,
            'follower_count': collection_service.follower_count(collection)}


@bp.route('/collections/<int:id>/follow', methods=['DELETE'])
@token_auth.login_required
def unfollow_collection(id):
    user = token_auth.current_user()
    collection = collection_service.get_collection(id, user)
    collection_service.unfollow_collection(user, collection)
    return {'following': False,
            'follower_count': collection_service.follower_count(collection)}


@bp.route('/collections/<int:id>/export', methods=['GET'])
@token_auth.login_required
def export_collection(id):
    user = token_auth.current_user()
    collection = collection_service.get_owned_collection(id, user)
    text = collection_service.export_csv(collection, user)
    return Response(text, mimetype='text/csv', headers={
        'Content-Disposition':
            'attachment; filename="%s.csv"' % collection.slug})
