"""API endpoints for lists of accounts: create and change a list, its members,
its timeline, following, copying and CSV import and export. A list that the
caller may not see is a 404, whatever the reason, and so is a change to a list
that is somebody else's. The exception is dropping what the caller already has
on it: a follow or a place among its members can be given up whether or not the
list is still shown to them."""
from flask import Response, request
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import json_object
from app.feed.serialize import post_page
from app.lists import csvio, members, share
from app.lists import lists as list_service
from app.lists.timeline import list_posts_query
from app.models import PaginatedAPIMixin, User
from app.pagination import MAX_PAGE

LIST_FIELDS = ('name', 'description', 'is_public')
CSV_TYPES = ('text/csv', 'text/plain')


def paging():
    page = min(max(request.args.get('page', 1, type=int), 1), MAX_PAGE)
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    return page, per_page


def lists_page(query, endpoint, viewer, **kwargs):
    """One page of the lists `query` selects: {items, _meta, _links}."""
    page, per_page = paging()
    resources = db.paginate(query, page=page, per_page=per_page,
                            error_out=False)
    return PaginatedAPIMixin.collection_dict(
        resources, list_service.list_dicts(resources.items, viewer), page,
        per_page, endpoint, **kwargs)


def member_dict(account):
    return {'id': account.id, 'username': account.username}


@bp.route('/lists', methods=['GET'])
@token_auth.login_required
def get_lists():
    user = token_auth.current_user()
    return lists_page(list_service.lists_query(user), 'api.get_lists', user)


@bp.route('/lists', methods=['POST'])
@token_auth.login_required
def create_list():
    user = token_auth.current_user()
    data = json_object()
    user_list = list_service.create_list(
        user, data.get('name'), data.get('description'),
        data.get('is_public', False))
    return list_service.list_dict(user_list, user), 201


@bp.route('/lists/following', methods=['GET'])
@token_auth.login_required
def get_followed_lists():
    user = token_auth.current_user()
    return lists_page(share.followed_lists_query(user),
                      'api.get_followed_lists', user)


@bp.route('/lists/<int:id>', methods=['GET'])
@token_auth.login_required
def get_list(id):
    user = token_auth.current_user()
    return list_service.list_dict(list_service.get_list(id, user), user)


@bp.route('/lists/<int:id>', methods=['PUT', 'PATCH'])
@token_auth.login_required
def update_list(id):
    user = token_auth.current_user()
    data = json_object()
    user_list = list_service.get_owned_list(id, user)
    changes = {name: data[name] for name in LIST_FIELDS if name in data}
    list_service.update_list(user_list, user, **changes)
    return list_service.list_dict(user_list, user)


@bp.route('/lists/<int:id>', methods=['DELETE'])
@token_auth.login_required
def delete_list(id):
    user = token_auth.current_user()
    list_service.delete_list(list_service.get_owned_list(id, user), user)
    return '', 204


@bp.route('/lists/<int:id>/members', methods=['GET'])
@token_auth.login_required
def get_list_members(id):
    user = token_auth.current_user()
    user_list = list_service.get_list(id, user)
    page, per_page = paging()
    resources = db.paginate(members.members_query(user_list), page=page,
                            per_page=per_page, error_out=False)
    return PaginatedAPIMixin.collection_dict(
        resources, [member_dict(account) for account in resources.items],
        page, per_page, 'api.get_list_members', id=id)


@bp.route('/lists/<int:id>/members', methods=['POST'])
@token_auth.login_required
def add_list_member(id):
    user = token_auth.current_user()
    data = json_object()
    user_list = list_service.get_owned_list(id, user)
    target = data.get('username') if 'username' in data \
        else data.get('user_id')
    row, created = members.add_member(user_list, user, target)
    account = db.session.get(User, row.user_id)
    return member_dict(account), 201 if created else 200


@bp.route('/lists/<int:id>/members/<int:user_id>', methods=['DELETE'])
@token_auth.login_required
def remove_list_member(id, user_id):
    user = token_auth.current_user()
    if user_id == user.id:
        user_list = members.get_list_to_leave(id, user)
    else:
        user_list = list_service.get_list(id, user)
    if user_list.owner_id == user.id:
        members.remove_member(user_list, user, user_id)
    elif user_id == user.id:
        members.leave_list(user_list, user)
    else:
        raise list_service.not_found()
    return '', 204


@bp.route('/lists/<int:id>/timeline', methods=['GET'])
@token_auth.login_required
def get_list_timeline(id):
    user = token_auth.current_user()
    user_list = list_service.get_list(id, user)
    page, per_page = paging()
    return post_page(list_posts_query(user_list, user), page, per_page,
                     'api.get_list_timeline', user, id=id)


@bp.route('/lists/<int:id>/follow', methods=['POST'])
@token_auth.login_required
def follow_list(id):
    user = token_auth.current_user()
    user_list = list_service.get_list(id, user)
    share.follow_list(user, user_list)
    return {'following': True,
            'follower_count': list_service.follower_count(user_list)}


@bp.route('/lists/<int:id>/follow', methods=['DELETE'])
@token_auth.login_required
def unfollow_list(id):
    user = token_auth.current_user()
    user_list = share.get_list_to_unfollow(id, user)
    share.unfollow_list(user, user_list)
    answer = {'following': False}
    if list_service.is_shown(user_list, user):
        answer['follower_count'] = list_service.follower_count(user_list)
    return answer


@bp.route('/lists/<int:id>/copy', methods=['POST'])
@token_auth.login_required
def copy_list(id):
    user = token_auth.current_user()
    source = list_service.get_list(id, user)
    return list_service.list_dict(share.copy_list(user, source), user), 201


@bp.route('/lists/<int:id>/export', methods=['GET'])
@token_auth.login_required
def export_list(id):
    user = token_auth.current_user()
    user_list = list_service.get_owned_list(id, user)
    text = csvio.export_csv(user_list, user)
    return Response(text, mimetype='text/csv', headers={
        'Content-Disposition':
            'attachment; filename="%s.csv"' % user_list.slug})


@bp.route('/lists/<int:id>/import', methods=['POST'])
@token_auth.login_required
def import_list(id):
    user = token_auth.current_user()
    user_list = list_service.get_owned_list(id, user)
    if request.mimetype in CSV_TYPES:
        text = request.get_data(cache=False)
    else:
        text = json_object().get('csv')
    result = csvio.import_csv(user_list, user, text)
    return {'added': result.added, 'already_members': result.already,
            'rejected': result.rejected}
