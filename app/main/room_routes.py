"""The Live pages of audio rooms: the list of rooms, the schedule form, the
room page (live, scheduled, ended or cancelled) and the helpers the room
page's script polls and posts to.

The pages are thin callers of the services in app/rooms (decision 14 of the
creator economy epic): every refusal is a RoomError. A session has no bearer
token, so the script uses the session-authed twins in this module of the
signalling relay and of the room's state, which hand back what the API of the
same name does. A POST needs the CSRF token of the page, as a form field or,
for the signalling relay, the X-CSRFToken header.
"""
from datetime import timedelta
import json
import re
from flask import abort, current_app, flash, jsonify, redirect, \
    render_template, request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
from flask_wtf.csrf import generate_csrf, validate_csrf
import sqlalchemy as sa
from werkzeug.http import HTTP_STATUS_CODES
from wtforms.validators import ValidationError
from app import db
from app.api.room_signal import read_messages, send_message
from app.main import bp, room_trees
from app.main.forms import EmptyForm
from app.main.room_forms import RoomForm
from app.models import User
from app.moderation import utcnow
from app.pagination import last_page_redirect, requested_page
from app.rooms import RoomError, chat, recap, service, summary
from app.rooms.rules import STAGE_ROLES, STATUSES

# A whole number of at most 19 digits: what a user or line id field can hold
# before the services decide that no row has it.
NUMBER_FIELD = re.compile(r'[0-9]{1,19}')
USERNAME_MAX = 64
# The listeners the page names one by one; the rest are counted.
LISTENERS_SHOWN = 100
POLL_MS = 2000
LIST_POLL_MS = 5000
# How long after a room ended its recap is still expected: the recap job tries
# up to 3 times, 5 and 10 minutes apart, and gives up an attempt that never
# ended after 15 minutes. A recap still pending after that is not coming.
RECAP_WAIT = timedelta(minutes=30)


def viewer():
    return current_user._get_current_object()


def status_labels():
    return {
        'scheduled': _('Scheduled'),
        'live': _('Live'),
        'ended': _('Ended'),
        'cancelled': _('Cancelled'),
    }


def when_text(moment):
    return _('%(when)s UTC', when=moment.strftime('%Y-%m-%d %H:%M'))


def duration_text(delta):
    """The length of a room in words, or None when it never was live."""
    if delta is None:
        return None
    hours, minutes = divmod(int(delta.total_seconds()) // 60, 60)
    if hours:
        return _('%(hours)d h %(minutes)d min', hours=hours, minutes=minutes)
    if minutes:
        return _('%(minutes)d min', minutes=minutes)
    return _('Under a minute')


def room_page_url(room_id):
    return url_for('main.room_page', room_id=room_id)


def csrf_enabled():
    return current_app.config.get('WTF_CSRF_ENABLED', True)


def csrf_token():
    """The token the page's script puts in its requests, or '' when CSRF
    protection is off."""
    return generate_csrf() if csrf_enabled() else ''


def csrf_valid(token):
    if not csrf_enabled():
        return True
    try:
        validate_csrf(token or '')
    except ValidationError:
        return False
    return True


def script_request():
    """Whether the request comes from the page's script, which gets JSON. A
    beacon sent as the page closes cannot set a header, so it says `via` in
    its form instead, and no flash message is left for the next page."""
    return (request.headers.get('X-Requested-With') == 'fetch'
            or request.form.get('via') == 'beacon')


def failure_json(error):
    payload = {'error': HTTP_STATUS_CODES.get(error.status, 'Unknown error'),
               'message': str(error.message)}
    response = jsonify(payload)
    response.status_code = error.status
    if error.retry_after is not None:
        response.headers['Retry-After'] = str(error.retry_after)
    return response


def refuse(error, room_id):
    """Answer a refused action. The page's script gets JSON. Otherwise a 404
    for a room the viewer cannot see is the error page, a 403 is a page that
    says why, and anything else is said on the room's page."""
    if script_request():
        return failure_json(error)
    if error.status == 404 and service.visible_room(viewer(), room_id) is None:
        abort(404)
    if error.status == 403:
        return render_template(
            'rooms/forbidden.html', title=_('Not allowed'),
            message=error.message), 403
    flash(str(error.message), 'danger')
    return redirect(room_page_url(room_id))


def visit(room_id):
    """The room, or the 404 for an unknown id, an id no row can have and a
    room the viewer cannot see. Staff polling a live room keep it attended."""
    try:
        return service.visit_room(viewer(), room_id)
    except RoomError as error:
        abort(error.status)


# The list

def tags_of(room):
    return json.loads(room.tags_json)


def room_rows(rooms):
    """The rooms with what a list shows of each."""
    host_ids = sorted({room.host_id for room in rooms})
    hosts = {user.id: user for user in db.session.scalars(
        sa.select(User).where(User.id.in_(host_ids)))}
    counts = service.counts_for([room.id for room in rooms])
    return [{'room': room, 'host': hosts[room.host_id],
             'counts': counts[room.id], 'tags': tags_of(room),
             'when': when_text(room.starts_at)} for room in rooms]


def requested_status():
    status = request.args.get('status', '')
    return status if status in STATUSES else ''


def list_context():
    """What the list of rooms shows for the `status` filter and page asked
    for, or the redirect for a page past the end."""
    status = requested_status()
    page = requested_page()
    filters = {'status': status} if status else {}
    rows = db.paginate(
        service.visible_rooms_query(viewer(), status or None), page=page,
        per_page=current_app.config['POSTS_PER_PAGE'], error_out=False)
    out_of_range = last_page_redirect('main.live', page, rows.total,
                                      **filters)
    if out_of_range:
        return None, out_of_range
    next_url = url_for('main.live', page=rows.next_num, **filters) \
        if rows.has_next else None
    prev_url = url_for('main.live', page=rows.prev_num, **filters) \
        if rows.has_prev else None
    newest_first = status in ('ended', 'cancelled')
    nodes = room_trees.list_nodes(
        room_rows(rows.items), status_labels(), prev_url, next_url,
        _('Newer rooms') if newest_first else _('Earlier rooms'),
        _('Older rooms') if newest_first else _('Later rooms'))
    return {'status': status, 'list_nodes': nodes,
            'list_version': room_trees.digest(nodes)}, None


@bp.route('/live')
@login_required
def live():
    context, out_of_range = list_context()
    if out_of_range:
        return out_of_range
    filters = (('', _('Open')), ('live', _('Live')),
               ('scheduled', _('Scheduled')), ('ended', _('Ended')))
    return render_template(
        'rooms/index.html', title=_('Live'), filters=filters,
        list_url=url_for('main.live_list', status=context['status'] or None,
                         page=requested_page()),
        poll_ms=LIST_POLL_MS, **context)


@bp.route('/live/list')
@login_required
def live_list():
    """The list as the node tree the Live page's script draws (see
    room_trees.py), with its digest."""
    context, out_of_range = list_context()
    if out_of_range:
        return jsonify(reload=True)
    response = jsonify(nodes=context['list_nodes'],
                       version=context['list_version'])
    response.headers['Cache-Control'] = 'no-store'
    return response


# The schedule form

def tags_typed(text):
    return [tag for tag in re.split(r'[\s,]+', text or '') if tag]


@bp.route('/live/new', methods=['GET', 'POST'])
@login_required
def room_new():
    form = RoomForm()
    error = None
    if request.method == 'POST':
        if not form.validate_on_submit():
            error = _('The form could not be saved. Please try again.')
        else:
            tags = tags_typed(form.tags.data)
            audience = form.audience.data or 'public'
            starting = request.form.get('action') == 'now'
            try:
                if starting:
                    room = service.start_room_now(
                        viewer(), form.title.data, tags, audience)
                else:
                    room = service.schedule_room(
                        viewer(), form.title.data, tags, form.starts_at.data,
                        audience)
            except RoomError as failure:
                error = str(failure.message)
            else:
                flash(_('Your room is live.') if starting
                      else _('Your room is scheduled.'))
                return redirect(room_page_url(room.id))
    return render_template(
        'rooms/form.html', title=_('New room'), form=form, error=error,
        cancel_url=url_for('main.live')), 400 if error else 200


# The room page

def room_context(room):
    """What the live panel and the room page show of a scheduled or live room
    to the viewer."""
    user = viewer()
    pairs = service.members_of(room)
    mine = next((member for member, who in pairs if who.id == user.id), None)
    my_role = mine.role if mine is not None else None
    is_host = user.id == room.host_id
    staff = 'host' if is_host else 'cohost' if my_role == 'cohost' else None
    record = service.get_member(room, user.id)
    stage = [(member, who) for member, who in pairs
             if member.role in STAGE_ROLES]
    listeners = [(member, who) for member, who in pairs
                 if member.role == 'listener']
    hands = sorted(
        ((member, who) for member, who in pairs
         if member.hand_raised_at is not None),
        key=lambda pair: (pair[0].hand_raised_at, pair[0].id))
    return {
        'room': room, 'pairs': pairs, 'my_role': my_role, 'staff': staff,
        'is_host': is_host, 'mine': mine,
        'removed': record is not None and record.removed_at is not None,
        'stage': stage, 'hands': hands,
        'listeners': listeners[:LISTENERS_SHOWN],
        'listeners_more': max(len(listeners) - LISTENERS_SHOWN, 0),
        'listener_count': len(listeners),
        'interested': (room.status == 'scheduled'
                       and service.is_interested(user, room))}


def chat_context(room, staff):
    """The room's chat as the viewer reads it, as node trees. A line can be
    deleted by the host, and by a co-host who is in the room."""
    nodes = room_trees.chat_nodes(
        room.id, chat.lines_of(viewer(), room.id), staff is not None)
    return {'chat_nodes': nodes, 'chat_version': room_trees.digest(nodes)}


def recap_context(room):
    """The recap of an ended room as the page shows it. A summary or a topic
    that names a user of the room is never shown, even if the recap was kept
    before the user changed their name."""
    data = recap.recap_for(room)
    names = recap.usernames_in(room)
    text = data['summary']
    if text is not None and recap.names_a_user(text, names):
        text = None
    topics = [topic for topic in data['topics']
              if not recap.names_a_user(topic, names)]
    waiting = (data['status'] == 'pending' and room.ended_at is not None
               and utcnow() - room.ended_at <= RECAP_WAIT)
    return {'status': data['status'], 'summary': text, 'topics': topics,
            'post_id': data['post_id'], 'has_text': bool(text or topics),
            'waiting': waiting}


def ended_context(room):
    ended = summary.ended_summary(room)
    return {
        'room': room, 'recap': recap_context(room),
        'duration': duration_text(ended['duration']),
        'peak_listeners': ended['peak_listeners'],
        'speakers': ended['speakers'],
        'is_host': viewer().id == room.host_id}


@bp.route('/live/<int:room_id>')
@login_required
def room_page(room_id):
    room = visit(room_id)
    host = db.session.get(User, room.host_id)
    context = {
        'room': room, 'host': host, 'tags': tags_of(room),
        'status_label': status_labels()[room.status],
        'starts': when_text(room.starts_at),
        'started': when_text(room.started_at) if room.started_at else None,
        'form': EmptyForm(), 'csrf': csrf_token(), 'poll_ms': POLL_MS,
        'line_max': chat.LINE_MAX,
        'line_gap': int(chat.LINE_GAP.total_seconds()),
        'ice_servers': current_app.config.get('ROOM_ICE_SERVERS', [])}
    if room.status in ('scheduled', 'live'):
        state = room_context(room)
        context.update(state)
        context['panel_nodes'] = room_trees.panel_nodes(state)
        context['panel_version'] = room_trees.digest(context['panel_nodes'])
        context['scheduled_controls'] = room_trees.scheduled_controls(
            room.id, state['is_host'], state['interested'])
        staff = state['staff']
    else:
        state = ended_context(room)
        context.update(state)
        context['my_role'] = None
        staff = 'host' if state['is_host'] else None
    if room.status in ('live', 'ended'):
        context.update(chat_context(room, staff))
    if room.ended_at is not None:
        context['ended_when'] = when_text(room.ended_at)
    return render_template('rooms/show.html', title=room.title, **context)


@bp.route('/live/<int:room_id>/state')
@login_required
def room_state(room_id):
    """The room as the page's script reads it every couple of seconds: the
    status, the viewer's role, who is in the room (for the audio mesh) and
    the live panel and the chat as node trees (app/main/room_trees.py) with a
    digest of each. A poll by the host or a co-host keeps a live room
    attended, as the API's does."""
    room = visit(room_id)
    state = room_context(room)
    panel = room_trees.panel_nodes(state)
    chat_state = chat_context(room, state['staff'])
    response = jsonify(
        status=room.status, my_role=state['my_role'] or '',
        csrf=csrf_token(),
        members=[{'id': who.id, 'role': member.role, 'muted': member.muted}
                 for member, who in state['pairs']],
        panel=panel, panel_version=room_trees.digest(panel),
        chat=chat_state['chat_nodes'],
        chat_version=chat_state['chat_version'])
    response.headers['Cache-Control'] = 'no-store'
    return response


# The signalling relay, for the session

@bp.route('/live/<int:room_id>/signal', methods=['GET', 'POST'])
@login_required
def room_signal(room_id):
    """The signalling relay of the API for a page that has no bearer token:
    GET reads the viewer's messages after `since`, POST sends one. The join
    token goes in X-Room-Token as it does there, and a POST also needs the
    CSRF token in X-CSRFToken."""
    try:
        if request.method == 'POST':
            if not csrf_valid(request.headers.get('X-CSRFToken')):
                raise RoomError(400, _l(
                    'Your request could not be verified. Reload the page.'))
            return send_message(viewer(), room_id)
        response = jsonify(read_messages(viewer(), room_id))
    except RoomError as error:
        return failure_json(error)
    response.headers['Cache-Control'] = 'no-store'
    return response


# The actions

def number_field(name, message):
    text = request.form.get(name, '').strip()
    if NUMBER_FIELD.fullmatch(text) is None:
        raise RoomError(400, message)
    return int(text)


def person():
    return number_field('user_id', _l('Choose a person.'))


def invite_target():
    """The user an invite names: by `user_id` (the button of a raised hand) or
    by the `username` the staff typed."""
    if request.form.get('user_id'):
        return person()
    name = request.form.get('username', '').strip().lstrip('@')
    user_id = None
    if name and name.isprintable() and len(name) <= USERNAME_MAX:
        user_id = db.session.scalar(
            sa.select(User.id).where(User.username == name))
    if user_id is None:
        raise RoomError(404, _l('No user has that username.'))
    return user_id


def lower_hand(user, room_id):
    target = person() if request.form.get('user_id') else None
    service.lower_hand(user, room_id, target)


def invite(user, room_id):
    service.invite(user, room_id, invite_target(),
                   request.form.get('role', 'speaker'))


def post_recap(user, room_id):
    base_url = current_app.config.get('PUBLIC_BASE_URL') or request.host_url
    text = request.form.get('text', '').strip() or None
    recap.post_recap(user, room_id, base_url, text)


# name: (what to run for the user and the room id, what to tell on success)
ACTIONS = {
    'start': (service.start_room, _l('The room is live.')),
    'end': (service.end_room, _l('The room has ended.')),
    'cancel': (service.cancel_room, _l('The room was cancelled.')),
    'join': (service.join_room, _l('You joined the room.')),
    'leave': (service.leave_room, _l('You left the room.')),
    'hand': (service.raise_hand, _l('Your hand is raised.')),
    'lower-hand': (lower_hand, _l('The hand is lowered.')),
    'invite': (invite, _l('The invitation was sent.')),
    'mute': (lambda user, room_id: service.set_muted(
        user, room_id, person(), True), _l('The speaker is muted.')),
    'unmute': (lambda user, room_id: service.set_muted(
        user, room_id, person(), False), _l('The speaker is unmuted.')),
    'to-listener': (lambda user, room_id: service.move_to_listener(
        user, room_id, person()), _l('The speaker is now a listener.')),
    'remove': (lambda user, room_id: service.remove_member(
        user, room_id, person()), _l('The user was removed.')),
    'interest': (service.add_interest,
                 _l('You will be told when the room starts.')),
    'uninterest': (service.remove_interest,
                   _l('You will not be told when the room starts.')),
    'chat': (lambda user, room_id: chat.post_line(
        user, room_id, request.form.get('body')), _l('Message sent.')),
    'chat-delete': (lambda user, room_id: chat.delete_line(
        user, room_id, number_field('line_id', _l('Choose a message.'))),
                    _l('The message was deleted.')),
    'recap-post': (post_recap, _l('The recap was posted.')),
}


def after_url(room_id):
    """Where a page goes after an action: the room, or the list when the
    viewer can no longer see it (a follower who left a followers-only room)."""
    if service.visible_room(viewer(), room_id) is None:
        return url_for('main.live')
    return room_page_url(room_id)


@bp.route('/live/<int:room_id>/<action>', methods=['POST'])
@login_required
def room_action(room_id, action):
    """Run one action of the room page: a button or form of the page, which
    the page's script posts without leaving the page (it asks for JSON), and a
    browser without it posts and follows the redirect."""
    if action not in ACTIONS:
        abort(404)
    perform, done = ACTIONS[action]
    if not EmptyForm().validate_on_submit():
        return refuse(RoomError(400, _l(
            'Your request could not be completed. Please try again.')),
            room_id)
    try:
        perform(viewer(), room_id)
    except RoomError as error:
        return refuse(error, room_id)
    if script_request():
        return jsonify(ok=True, message=str(done))
    flash(str(done))
    return redirect(after_url(room_id))
