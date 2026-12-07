"""The parts of the room pages that change while a page is open (the live
panel, the chat and the list of rooms), as trees of plain dicts.

A node is a string, or {'tag', 'attrs', 'children'}. The same tree is turned
into HTML by the `nodes` macro of rooms/_node.html when the page is built and
is sent as JSON to the page's script, which builds the DOM from it with text
nodes (room.js `buildNode`), so what the viewer sees never comes from HTML
the server wrote around a user's words. An attribute that is True is written
bare, and one that is None or False is left out. Text is only ever a string
child, so a username, title or chat line is escaped by whoever draws it.
"""
import hashlib
import json
from flask import url_for
from flask_babel import _

BUTTON = 'btn-outline-secondary btn-sm'
ROW = ('list-group-item d-flex flex-wrap justify-content-between '
       'align-items-center gap-2')


def el(tag, attrs=None, *children):
    """A node. A child may be a string, a number, a node, a list of those or
    None (left out)."""
    flat = []
    for child in children:
        if isinstance(child, (list, tuple)):
            flat.extend(child)
        else:
            flat.append(child)
    return {'tag': tag,
            'attrs': {name: value for name, value in (attrs or {}).items()
                      if value is not None and value is not False},
            'children': [child if isinstance(child, dict) else str(child)
                         for child in flat if child is not None]}


def digest(nodes):
    """A short digest of a tree, so the script can tell that a poll brought
    nothing new."""
    text = json.dumps(nodes, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def button(room_id, action, label, testid, user=None, style=BUTTON,
           reload=False):
    """One button of the room page. It submits the page's hidden room-actions
    form to the action's own address, so it works as a plain post without the
    script. The user's name is in the accessible name, not in the label."""
    attrs = {'type': 'submit', 'form': 'room-actions',
             'formaction': url_for('main.room_action', room_id=room_id,
                                   action=action)}
    if user is not None:
        attrs.update(name='user_id', value=str(user.id))
    attrs.update({'class': 'btn ' + style, 'data-testid': testid,
                  'data-reload': True if reload else None})
    return el('button', attrs, label,
              el('span', {'class': 'visually-hidden'}, ' ' + user.username)
              if user is not None else None)


def user_link(user, css=None):
    return el('a', {'class': css, 'href': url_for('main.user',
                                                  username=user.username)},
              user.username)


def role_names():
    return {'host': _('Host'), 'cohost': _('Co-host'),
            'speaker': _('Speaker'), 'listener': _('Listener')}


# The live panel

def counts_node(state):
    live = state['room'].status == 'live'
    items = [el('span', {'class': 'me-3'}, _('On stage') + ': ',
                el('span', {'data-testid': 'count-stage'},
                   len(state['stage'])))]
    if live:
        items.append(el('span', {'class': 'me-3'}, _('Listeners') + ': ',
                        el('span', {'data-testid': 'count-listeners'},
                           state['listener_count'])))
        items.append(el('span', None, _('Raised hands') + ': ',
                        el('span', {'data-testid': 'count-hands'},
                           len(state['hands']))))
    return el('p', {'class': 'text-body-secondary',
                    'data-testid': 'room-counts'}, items)


def controls_node(state):
    """What the viewer can do for themselves: join, raise a hand, leave and,
    for the host, end the room."""
    room_id = state['room'].id
    role = state['my_role']
    mine = state['mine']
    items = []
    if state['removed']:
        items.append(el('p', {'class': 'alert alert-warning mb-0',
                              'data-testid': 'room-removed'},
                        _('You were removed from this room.')))
    elif role is None:
        items.append(button(room_id, 'join', _('Join room'), 'join-room',
                            style='btn-primary', reload=True))
    else:
        if role in ('speaker', 'cohost') and mine.muted:
            items.append(el('p', {'class': 'mb-2',
                                  'data-testid': 'my-muted'},
                            _('You are muted.')))
        if role == 'listener':
            if mine.hand_raised_at:
                items.append(el('p', {'class': 'mb-2',
                                      'data-testid': 'my-hand'},
                                _('Your hand is raised.')))
                items.append(button(room_id, 'lower-hand',
                                    _('Lower my hand'), 'lower-my-hand'))
            else:
                items.append(button(room_id, 'hand', _('Raise hand'),
                                    'raise-hand'))
        items.append(button(room_id, 'leave', _('Leave room'),
                            'leave-room', reload=True))
    if state['is_host']:
        items.append(button(room_id, 'end', _('End room'), 'end-room',
                            style='btn-outline-danger btn-sm', reload=True))
    return el('div', {'class': 'mb-3', 'data-testid': 'room-controls'},
              items)


def can_act_on(staff, member):
    """Whether the viewer, who is `staff` ('host', 'cohost' or None), may mute,
    move or remove a member of the stage: not the host, and a co-host only for
    the host."""
    return bool(staff) and member.role != 'host' and (
        member.role != 'cohost' or staff == 'host')


def stage_section(state):
    room = state['room']
    names = role_names()
    rows = []
    for member, who in state['stage']:
        badges = [el('span', {'class': 'badge text-bg-secondary ms-1',
                              'data-testid': 'role-%d' % who.id},
                     names[member.role])]
        if member.muted:
            badges.append(el('span', {'class': 'badge text-bg-warning ms-1',
                                      'data-testid': 'muted-%d' % who.id},
                             _('Muted')))
        cells = [el('span', {'class': 'text-break'},
                    user_link(who, 'fw-semibold'), badges)]
        if can_act_on(state['staff'], member):
            buttons = []
            if room.status == 'live':
                if member.muted:
                    buttons.append(button(room.id, 'unmute', _('Unmute'),
                                          'unmute-%d' % who.id, user=who))
                else:
                    buttons.append(button(room.id, 'mute', _('Mute'),
                                          'mute-%d' % who.id, user=who))
            buttons.append(button(room.id, 'to-listener',
                                  _('Move to listeners'),
                                  'to-listener-%d' % who.id, user=who))
            buttons.append(button(room.id, 'remove', _('Remove'),
                                  'remove-%d' % who.id, user=who,
                                  style='btn-outline-danger btn-sm'))
            cells.append(el('span', {'class': 'd-flex flex-wrap gap-1'},
                            buttons))
        rows.append(el('li', {'class': ROW,
                              'data-testid': 'stage-member-%d' % who.id},
                       cells))
    body = (el('ul', {'class': 'list-group mb-3',
                      'data-testid': 'stage-list'}, rows) if rows
            else el('p', {'data-testid': 'stage-empty'},
                    _('Nobody is on stage.')))
    return el('section', {'aria-labelledby': 'stage-heading'},
              el('h2', {'class': 'h5', 'id': 'stage-heading'}, _('On stage')),
              body)


def hands_section(state):
    room_id = state['room'].id
    rows = []
    for _member, who in state['hands']:
        cells = [user_link(who, 'fw-semibold text-break')]
        if state['staff']:
            cells.append(el('span', {'class': 'd-flex flex-wrap gap-1'}, [
                button(room_id, 'invite', _('Invite to speak'),
                       'invite-speaker-%d' % who.id, user=who,
                       style='btn-outline-primary btn-sm'),
                button(room_id, 'lower-hand', _('Lower hand'),
                       'lower-hand-%d' % who.id, user=who)]))
        rows.append(el('li', {'class': ROW,
                              'data-testid': 'hand-%d' % who.id}, cells))
    body = (el('ul', {'class': 'list-group mb-3',
                      'data-testid': 'hands-list'}, rows) if rows
            else el('p', {'data-testid': 'hands-empty'},
                    _('No raised hands.')))
    return el('section', {'aria-labelledby': 'hands-heading'},
              el('h2', {'class': 'h5', 'id': 'hands-heading'},
                 _('Raised hands')), body)


def listeners_section(state):
    room_id = state['room'].id
    rows = []
    for _member, who in state['listeners']:
        cells = [user_link(who, 'text-break')]
        if state['staff']:
            cells.append(button(room_id, 'remove', _('Remove'),
                                'remove-%d' % who.id, user=who,
                                style='btn-outline-danger btn-sm'))
        rows.append(el('li', {'class': ROW,
                              'data-testid': 'listener-%d' % who.id}, cells))
    if rows:
        body = [el('ul', {'class': 'list-group mb-3',
                          'data-testid': 'listener-list'}, rows)]
        if state['listeners_more']:
            body.append(el('p', {'class': 'text-body-secondary',
                                 'data-testid': 'listeners-more'},
                           _('and %(count)d more listeners',
                             count=state['listeners_more'])))
    else:
        body = [el('p', {'data-testid': 'listeners-empty'},
                   _('No listeners yet.'))]
    return el('section', {'aria-labelledby': 'listeners-heading'},
              el('h2', {'class': 'h5', 'id': 'listeners-heading'},
                 _('Listeners')), body)


def panel_nodes(state):
    """The live panel of a scheduled or live room for the viewer `state` (see
    room_context in room_routes.py) describes."""
    live = state['room'].status == 'live'
    parts = [counts_node(state)]
    if live:
        parts.append(controls_node(state))
    parts.append(stage_section(state))
    if live:
        parts.extend([hands_section(state), listeners_section(state)])
    return [el('div', {'data-testid': 'room-panel'}, parts)]


def scheduled_controls(room_id, is_host, interested):
    """The buttons under a scheduled room: the host starts or cancels it,
    anyone else asks to be told when it starts."""
    if is_host:
        return [button(room_id, 'start', _('Start room now'), 'start-room',
                       style='btn-primary', reload=True),
                button(room_id, 'cancel', _('Cancel room'), 'cancel-room',
                       style='btn-outline-danger btn-sm', reload=True)]
    if interested:
        return [el('p', {'data-testid': 'interest-state'},
                   _('You will be told when this room starts.')),
                button(room_id, 'uninterest', _('Stop telling me'),
                       'interest-remove', reload=True)]
    return [button(room_id, 'interest', _('Tell me when it starts'),
                   'interest-add', style='btn-primary btn-sm', reload=True)]


# The chat

def chat_nodes(room_id, lines, can_delete):
    """The chat log: (line, author) pairs, oldest first. A line is shown as
    the text it is, in an isolating element, so what it holds cannot change
    how the lines around it read."""
    if not lines:
        return [el('div', {'data-testid': 'chat-log'},
                   el('p', {'class': 'text-body-secondary mb-0',
                            'data-testid': 'chat-empty'},
                      _('No messages yet.')))]
    rows = []
    for line, author in lines:
        cells = [el('span', {'class': 'text-break'},
                    user_link(author, 'fw-semibold'), ': ',
                    el('bdi', {'data-testid': 'chat-body-%d' % line.id},
                       line.body))]
        if can_delete:
            cells.append(el('button', {
                'type': 'submit', 'form': 'room-actions',
                'formaction': url_for('main.room_action', room_id=room_id,
                                      action='chat-delete'),
                'name': 'line_id', 'value': str(line.id),
                'class': 'btn btn-outline-danger btn-sm flex-shrink-0',
                'data-testid': 'chat-delete-%d' % line.id},
                _('Delete'),
                el('span', {'class': 'visually-hidden'},
                   ' ' + _('message from %(name)s', name=author.username))))
        rows.append(el('li', {
            'class': 'd-flex justify-content-between align-items-start '
                     'gap-2 mb-2',
            'data-testid': 'chat-line-%d' % line.id}, cells))
    return [el('div', {'data-testid': 'chat-log'},
               el('ul', {'class': 'list-unstyled mb-0'}, rows))]


# The list of rooms

def pagination_node(prev_url, next_url, newer_label, older_label):
    def item(url, label):
        if url:
            return el('li', {'class': 'page-item'},
                      el('a', {'class': 'page-link', 'href': url}, label))
        return el('li', {'class': 'page-item disabled'},
                  el('span', {'class': 'page-link',
                              'aria-disabled': 'true'}, label))

    return el('nav', {'aria-label': _('Pages of rooms')},
              el('ul', {'class': 'pagination'}, [
                  item(prev_url, [el('span', {'aria-hidden': 'true'},
                                     '←'), ' ' + newer_label]),
                  item(next_url, [older_label + ' ',
                                  el('span', {'aria-hidden': 'true'},
                                     '→')])]))


def room_item(row, labels):
    room = row['room']
    live = room.status == 'live'
    badges = []
    if room.audience == 'followers':
        badges.append(el('span', {'class': 'badge text-bg-info',
                                  'data-testid': 'room-audience-%d' % room.id},
                         _('Followers only')))
    badges.append(el('span', {
        'class': 'badge ms-1 ' + ('text-bg-danger' if live
                                  else 'text-bg-secondary'),
        'data-testid': 'room-status-%d' % room.id}, labels[room.status]))
    meta = [el('span', {'class': 'me-3'}, _('Host') + ': ',
               el('a', {'href': url_for('main.user',
                                        username=row['host'].username),
                        'data-testid': 'room-host-%d' % room.id},
                  row['host'].username)),
            el('span', {'class': 'me-3',
                        'data-testid': 'room-when-%d' % room.id},
               row['when'])]
    if live:
        meta.append(el('span', {'data-testid': 'room-listeners-%d' % room.id},
                       _('Listeners') + ': %d' % row['counts']['listeners']))
    parts = [
        el('div', {'class': 'd-flex justify-content-between '
                            'align-items-start gap-2'}, [
            el('a', {'class': 'fw-semibold d-block text-truncate',
                     'style': 'min-width: 0;',
                     'href': url_for('main.room_page', room_id=room.id),
                     'title': room.title,
                     'data-testid': 'room-link-%d' % room.id}, room.title),
            el('span', {'class': 'flex-shrink-0'}, badges)]),
        el('div', {'class': 'text-body-secondary small'}, meta)]
    if row['tags']:
        badge = 'badge text-bg-light border me-1'
        parts.append(el('div', {'class': 'mt-1',
                                'data-testid': 'room-tags-%d' % room.id},
                        [el('span', {'class': badge}, '#' + tag)
                         for tag in row['tags']]))
    return el('li', {'class': 'list-group-item',
                     'data-testid': 'room-row-%d' % room.id}, parts)


def list_nodes(rows, labels, prev_url, next_url, newer_label, older_label):
    """The rooms of a page of the Live list, with the page links."""
    if not rows:
        return [el('p', {'data-testid': 'rooms-empty'},
                   _('No rooms here yet.') + ' ',
                   el('a', {'href': url_for('main.room_new')},
                      _('Start or schedule one.')))]
    return [el('ul', {'class': 'list-group mb-3',
                      'data-testid': 'rooms-list'},
               [room_item(row, labels) for row in rows]),
            pagination_node(prev_url, next_url, newer_label, older_label)]
