"""Web pages for the Messages list, a conversation and what happens in it."""
from datetime import timedelta
from flask import current_app, flash, make_response, redirect, \
    render_template, url_for
from flask_babel import _
from flask_login import current_user, login_required
import sqlalchemy as sa
from werkzeug.exceptions import RequestEntityTooLarge
from app import db
from app.api.bookmarks import MAX_POST_ID
from app.errors.handlers import handles_oversize
from app.main import bp
from app.main.forms import DirectMessageForm, EmptyForm
from app.messaging import MessagingError, service
from app.messaging.images import TOO_LARGE, process_upload
from app.messaging.rules import BODY_MAX, UNSEND_WINDOW_MINUTES
from app.models import DirectMessage, DirectMessageImage, User
from app.moderation import utcnow
from app.pagination import last_page_redirect, requested_page

THREAD_PAGE_SIZE = 50


def respond(body, error):
    """`body` with the status of `error`, and Retry-After when waiting
    helps."""
    response = make_response(body, error.status)
    if error.retry_after is not None:
        response.headers['Retry-After'] = str(error.retry_after)
    return response


def error_heading(status):
    if status == 403:
        return _('Not allowed')
    if status == 404:
        return _('Not found')
    return _('Messages')


def error_page(error):
    heading = error_heading(error.status)
    return respond(render_template(
        'message_error.html', title=heading, heading=heading,
        error=str(error.message)), error)


def refused_form(back_url):
    flash(_('Your request could not be completed. Please try again.'))
    return redirect(back_url)


def open_conversation(conversation_id):
    """The viewer's conversation. An id no row can have is a 404, not a
    database error."""
    if not 0 < conversation_id <= MAX_POST_ID:
        raise service.not_found()
    return service.get_conversation_for(current_user, conversation_id)


def open_message(conversation, message_id):
    """A message of this conversation, or the one 404 for any other: an
    unknown id and a message of someone else's conversation must look the
    same. The viewer's access to `conversation` was settled by
    open_conversation, so nothing else needs checking."""
    if not 0 < message_id <= MAX_POST_ID:
        raise service.message_not_found()
    message = db.session.get(DirectMessage, message_id)
    if message is None or message.conversation_id != conversation.id:
        raise service.message_not_found()
    return message


def ids_with_images(messages):
    """The ids among `messages` that carry an image, found without loading
    the image bytes."""
    ids = [message.id for message in messages]
    if not ids:
        return set()
    return set(db.session.scalars(
        sa.select(DirectMessageImage.message_id)
        .where(DirectMessageImage.message_id.in_(ids))))


def first_form_error(form):
    for errors in form.errors.values():
        if errors:
            return str(errors[0])
    return _('Your message could not be sent. Please try again.')


def render_conversation(conversation, thread, form, error=None):
    other = conversation.other_user(current_user)
    # thread_messages gives the newest first; a page reads oldest to newest.
    messages = list(reversed(thread.items))
    newer_url = url_for('main.conversation', cid=conversation.id,
                        page=thread.page - 1) if thread.has_prev else None
    older_url = url_for('main.conversation', cid=conversation.id,
                        page=thread.page + 1) if thread.has_next else None
    return render_template(
        'conversation.html',
        title=_('Conversation with %(username)s', username=other.username),
        conversation=conversation, other=other, thread=messages,
        image_ids=ids_with_images(messages), prev_url=newer_url,
        next_url=older_url, form=form, action_form=EmptyForm(formdata=None),
        body_max=BODY_MAX, error=error,
        unsend_after=utcnow() - timedelta(minutes=UNSEND_WINDOW_MINUTES))


def conversation_failure(error, conversation, form):
    """A 403 or 404 is the error page; any other status shows the
    conversation again, with what was typed, and says why."""
    if error.status in (403, 404):
        return error_page(error)
    thread = service.thread_messages(current_user, conversation, 1,
                                     THREAD_PAGE_SIZE)
    return respond(render_conversation(
        conversation, thread, form, error=str(error.message)), error)


@bp.route('/messages')
@login_required
def messages():
    page = requested_page()
    result = service.list_conversations(
        current_user, page, current_app.config['POSTS_PER_PAGE'])
    out_of_range = last_page_redirect('main.messages', page, result.total)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.messages', page=result.page + 1) \
        if result.has_next else None
    prev_url = url_for('main.messages', page=result.page - 1) \
        if result.has_prev else None
    return render_template('messages.html', title=_('Messages'),
                           rows=result.items, next_url=next_url,
                           prev_url=prev_url)


@bp.route('/messages/with/<username>', methods=['POST'])
@login_required
def start_conversation(username):
    target = db.first_or_404(sa.select(User).where(User.username == username))
    if not EmptyForm().validate_on_submit():
        return refused_form(url_for('main.user', username=target.username))
    try:
        conversation = service.start_conversation(current_user, target)[0]
    except MessagingError as error:
        return error_page(error)
    return redirect(url_for('main.conversation', cid=conversation.id))


@bp.route('/messages/<int:cid>')
@login_required
def conversation(cid):
    try:
        found = open_conversation(cid)
        service.mark_seen(current_user, found)
        thread = service.thread_messages(current_user, found,
                                         requested_page(), THREAD_PAGE_SIZE)
    except MessagingError as error:
        return error_page(error)
    if thread.page > thread.pages:
        return redirect(url_for('main.conversation', cid=cid,
                                page=thread.pages))
    return render_conversation(found, thread,
                               DirectMessageForm(formdata=None))


@bp.route('/messages/<int:cid>/send', methods=['POST'])
@handles_oversize
@login_required
def send_direct_message(cid):
    try:
        found = open_conversation(cid)
    except MessagingError as error:
        return error_page(error)
    try:
        form = DirectMessageForm()
    except RequestEntityTooLarge:
        # The request is over MAX_CONTENT_LENGTH, so nothing in it was read.
        return conversation_failure(MessagingError(413, TOO_LARGE), found,
                                    DirectMessageForm(formdata=None))
    if not form.validate_on_submit():
        if form.gif_url.errors:
            # The picker would show a rejected URL as the chosen GIF.
            form.gif_url.data = ''
        return conversation_failure(
            MessagingError(400, first_form_error(form)), found, form)
    try:
        # Refuse a sender who may not message before decoding an image.
        service.check_can_message(current_user, found.other_user(current_user))
        upload = form.image.data
        image = process_upload(upload) if upload else None
        service.send_message(current_user, found, form.body.data,
                             form.gif_url.data or None, image)
    except MessagingError as error:
        return conversation_failure(error, found, form)
    return redirect(url_for('main.conversation', cid=cid))


@bp.route('/messages/<int:cid>/message/<int:mid>/delete', methods=['POST'])
@login_required
def delete_direct_message(cid, mid):
    try:
        found = open_conversation(cid)
    except MessagingError as error:
        return error_page(error)
    if not EmptyForm().validate_on_submit():
        return refused_form(url_for('main.conversation', cid=cid))
    try:
        service.unsend_message(current_user, open_message(found, mid))
    except MessagingError as error:
        return conversation_failure(error, found,
                                    DirectMessageForm(formdata=None))
    flash(_('Your message was deleted.'))
    return redirect(url_for('main.conversation', cid=cid))


@bp.route('/messages/<int:cid>/delete', methods=['POST'])
@login_required
def delete_conversation(cid):
    try:
        found = open_conversation(cid)
        if not EmptyForm().validate_on_submit():
            return refused_form(url_for('main.conversation', cid=cid))
        service.clear_conversation(current_user, found)
    except MessagingError as error:
        return error_page(error)
    flash(_('Conversation deleted.'))
    return redirect(url_for('main.messages'))
