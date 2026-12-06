"""API endpoints for conversations and direct messages."""
import math
import sqlalchemy as sa
from flask import Response, abort, request, url_for
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import MAX_POST_ID
from app.api.errors import error_response
from app.api.events import user_ref
from app.api.moderation import iso, json_object
from app.messaging import MessagingError, blocks, service
from app.messaging.images import load_image_for, process_upload
from app.models import DirectMessage, DirectMessageImage, User
from app.pagination import requested_page


@bp.errorhandler(MessagingError)
def handle_messaging_error(e):
    payload, status = error_response(e.status, str(e.message))
    headers = {}
    if e.retry_after is not None:
        headers['Retry-After'] = str(e.retry_after)
    return payload, status, headers


def conversation_for(viewer, conversation_id):
    """The conversation the viewer may open. An id past the database integer
    range cannot match a row, and sqlite raises on it instead of answering."""
    if not 0 < conversation_id <= MAX_POST_ID:
        raise service.not_found()
    return service.get_conversation_for(viewer, conversation_id)


def ids_with_image(messages):
    """The ids among `messages` that carry an image, in one query that does
    not read the image data. A deleted message shows no image."""
    ids = [message.id for message in messages
           if message is not None and message.deleted_at is None]
    if not ids:
        return set()
    return set(db.session.scalars(
        sa.select(DirectMessageImage.message_id)
        .where(DirectMessageImage.message_id.in_(ids))))


def preview_text(message, has_image):
    if message.deleted_at is not None:
        return None
    if message.body:
        return message.body
    if message.gif_url:
        return 'GIF'
    return 'Image' if has_image else ''


def conversation_item(row, viewer, with_image):
    last = row.last_message
    last_message_at = row.conversation.last_message_at
    return {
        'id': row.conversation.id,
        'with': user_ref(row.other),
        'last_message': None if last is None else {
            'preview': preview_text(last, last.id in with_image),
            'sent_at': iso(last.created_at),
            'mine': last.sender_id == viewer.id,
            'deleted': last.deleted_at is not None
        },
        'unread_count': row.unread_count,
        'last_message_at': None if last_message_at is None
        else iso(last_message_at)
    }


def single_row(viewer, conversation):
    """The ConversationRow list_conversations would build for one
    conversation the viewer is in."""
    other = conversation.other_user(viewer)
    participant = service.participation(viewer, conversation)
    unread = service.unread_counts(viewer, [conversation.id])
    return service.ConversationRow(
        conversation=conversation, other=other,
        last_message=service.newest_visible_message(
            conversation, participant.cleared_at),
        unread_count=unread.get(conversation.id, 0))


def message_item(message, viewer, people, with_image):
    """`people` maps the two participants' ids to their users."""
    deleted = message.deleted_at is not None
    mine = message.sender_id == viewer.id
    return {
        'id': message.id,
        'conversation_id': message.conversation_id,
        'sender': user_ref(people[message.sender_id]),
        'body': None if deleted else message.body,
        'gif_url': None if deleted else message.gif_url,
        'image_url': url_for('api.get_message_image', message_id=message.id)
        if message.id in with_image else None,
        'sent_at': iso(message.created_at),
        'seen_at': iso(message.seen_at)
        if mine and message.seen_at is not None else None,
        'deleted': deleted,
        'mine': mine
    }


def message_items(messages, viewer, conversation):
    other = conversation.other_user(viewer)
    people = {viewer.id: viewer, other.id: other}
    with_image = ids_with_image(messages)
    return [message_item(message, viewer, people, with_image)
            for message in messages]


def collection_dict(page, items, endpoint, **values):
    """The items/_meta/_links shape of to_collection_dict for a service Page
    whose items were already turned into `items`."""
    def link(number):
        return url_for(endpoint, page=number, **values)

    return {
        'items': items,
        '_meta': {
            'page': page.page,
            'per_page': page.per_page,
            'total_pages': math.ceil(page.total / page.per_page),
            'total_items': page.total
        },
        '_links': {
            'self': link(page.page),
            'next': link(page.page + 1) if page.has_next else None,
            'prev': link(page.page - 1) if page.has_prev else None
        }
    }


@bp.route('/conversations', methods=['GET'])
@token_auth.login_required
def get_conversations():
    viewer = token_auth.current_user()
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    page = service.list_conversations(viewer, requested_page(), per_page)
    with_image = ids_with_image([row.last_message for row in page.items])
    items = [conversation_item(row, viewer, with_image) for row in page.items]
    return collection_dict(page, items, 'api.get_conversations',
                           per_page=page.per_page)


@bp.route('/conversations', methods=['POST'])
@token_auth.login_required
def create_conversation():
    viewer = token_auth.current_user()
    data = json_object()
    username = data.get('username')
    if not isinstance(username, str) or not username:
        raise MessagingError(400, 'must include a username field')
    recipient = db.session.scalar(
        sa.select(User).where(User.username == username))
    if recipient is None:
        abort(404)
    conversation, created = service.start_conversation(viewer, recipient)
    row = single_row(viewer, conversation)
    item = conversation_item(row, viewer, ids_with_image([row.last_message]))
    return item, 201 if created else 200


@bp.route('/conversations/<int:conversation_id>/messages', methods=['GET'])
@token_auth.login_required
def get_conversation_messages(conversation_id):
    viewer = token_auth.current_user()
    conversation = conversation_for(viewer, conversation_id)
    service.mark_seen(viewer, conversation)
    page = service.thread_messages(viewer, conversation, requested_page())
    return collection_dict(
        page, message_items(page.items, viewer, conversation),
        'api.get_conversation_messages', conversation_id=conversation.id)


def message_input():
    """The (body, gif_url, upload) of a send: a multipart form with an
    optional image file, or a JSON object."""
    if request.mimetype == 'multipart/form-data':
        return (request.form.get('body'), request.form.get('gif_url'),
                request.files.get('image'))
    data = json_object()
    return data.get('body'), data.get('gif_url'), None


@bp.route('/conversations/<int:conversation_id>/messages', methods=['POST'])
@token_auth.login_required
def send_conversation_message(conversation_id):
    viewer = token_auth.current_user()
    conversation = conversation_for(viewer, conversation_id)
    # A refused sender is told so before the body is parsed or an upload is
    # decoded, so a bad or oversized body cannot answer in place of the 403.
    service.check_can_message(viewer, conversation.other_user(viewer))
    body, gif_url, upload = message_input()
    image = process_upload(upload) if upload else None
    message = service.send_message(viewer, conversation, body, gif_url, image)
    return message_items([message], viewer, conversation)[0], 201


@bp.route('/conversations/<int:conversation_id>/messages/<int:message_id>',
          methods=['DELETE'])
@token_auth.login_required
def delete_conversation_message(conversation_id, message_id):
    viewer = token_auth.current_user()
    conversation = conversation_for(viewer, conversation_id)
    message = None
    if 0 < message_id <= MAX_POST_ID:
        message = db.session.get(DirectMessage, message_id)
    if message is None or message.conversation_id != conversation.id:
        raise service.message_not_found()
    message = service.unsend_message(viewer, message)
    return message_items([message], viewer, conversation)[0]


def get_user_or_404(username):
    return db.first_or_404(sa.select(User).where(User.username == username))


@bp.route('/users/<username>/block', methods=['POST'])
@token_auth.login_required
def block_user(username):
    viewer = token_auth.current_user()
    blocks.block_user(viewer, get_user_or_404(username))
    return {'blocked': True}


@bp.route('/users/<username>/block', methods=['DELETE'])
@token_auth.login_required
def unblock_user(username):
    viewer = token_auth.current_user()
    blocks.unblock_user(viewer, get_user_or_404(username))
    return {'blocked': False}


@bp.route('/messages/<int:message_id>/image', methods=['GET'])
@token_auth.login_required
def get_message_image(message_id):
    data, mime = load_image_for(token_auth.current_user(), message_id)
    response = Response(data, mimetype=mime)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response
