#!/usr/bin/env python
from datetime import timedelta
import html
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from unittest import mock
from urllib.parse import urlsplit
import sqlalchemy as sa
from app import create_app, db
from app.main import room_routes, room_trees
from app.models import (
    AudioRoom, AudioRoomChat, AudioRoomMember, AudioRoomRecap, AuditLog,
    Notice, Post, User)
from app.moderation import utcnow
from app.rooms import chat, service, summary
from config import Config

ROOT = os.path.dirname(os.path.abspath(__file__))
NAMES = ('host', 'bob', 'carol', 'dave', 'erin', 'zed')
OVERSIZE_IDS = (0, 2 ** 63, 10 ** 30)
FETCH = {'X-Requested-With': 'fetch'}
BASE_URL = 'https://example.test'
ICE_SERVER = 'stun:stun.test:3478'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    PUBLIC_BASE_URL = BASE_URL
    ROOM_ICE_SERVERS = [ICE_SERVER]


def testids(page):
    return set(re.findall(r'data-testid="([^"]*)"', page))


def tag_of(page, testid):
    match = re.search(r'<[^>]*data-testid="%s"[^>]*>' % re.escape(testid),
                      page)
    return match.group(0) if match else None


def row_text(page, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>\s*([^<]*?)\s*<' % re.escape(testid), page)
    return html.unescape(match.group(1)) if match else None


def path_of(response):
    return urlsplit(response.headers['Location']).path


def strings_of(nodes):
    """Every piece of text of a node tree."""
    found = []
    for node in nodes:
        if isinstance(node, str):
            found.append(node)
        else:
            found.extend(strings_of(node['children']))
    return found


def elements_of(nodes):
    """Every element of a node tree."""
    found = []
    for node in nodes:
        if not isinstance(node, str):
            found.append(node)
            found.extend(elements_of(node['children']))
    return found


def dump(nodes):
    return json.dumps(nodes)


# Runs the helpers of room.js under node, with a stand-in for the DOM, to check
# what a browser would do with them.
HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

class Fake {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.children = [];
    this.text = null;
  }
  setAttribute(name, value) { this.attrs[name] = value; }
  appendChild(child) { this.children.push(child); return child; }
  set textContent(value) { this.text = value; }
}
const location = {pathname: '/live/5', search: '?tab=chat', href: ''};
const sandbox = {
  document: {
    addEventListener() {},
    createTextNode: (text) => ({text: text}),
    createElement: (tag) => new Fake(tag),
    createDocumentFragment: () => ({fragment: true})
  },
  window: {location: location},
  Math, Number, Object, String, Array, Set, console, encodeURIComponent
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync(process.env.ROOM_JS, 'utf8') +
  '\n;this.api = {buildNode, showNodes, roomBackoff, roomOutcome,' +
  ' roomRetryAfter, roomSignIn, roomPollDue};', sandbox);
const api = sandbox.api;
const node = (tag, attrs, children) =>
  ({tag: tag, attrs: attrs || {}, children: children || []});

// Text is text, and only known attributes and paths of the site get through.
const link = api.buildNode(node('a', {
  href: '/user/x', class: 'c', 'data-testid': 'a', 'aria-hidden': 'true',
  onclick: 'x()', srcdoc: 'x', autofocus: '', formmethod: 'get'
}, ['<img src=x onerror=y>']));
assert.strictEqual(link.text, '<img src=x onerror=y>');
assert.deepStrictEqual(Object.keys(link.attrs).sort(),
  ['aria-hidden', 'class', 'data-testid', 'href']);
['//evil.test/x', '/\\evil.test', 'https://evil.test', 'javascript:alert(1)',
 'user/x', ''].forEach((address) => {
  ['href', 'formaction'].forEach((name) => {
    const bad = api.buildNode(node('button', {[name]: address}, ['x']));
    assert.strictEqual(bad.attrs[name], undefined, name + ' ' + address);
  });
});
const good = api.buildNode(node('button', {formaction: '/live/1/join?a=b'}));
assert.strictEqual(good.attrs.formaction, '/live/1/join?a=b');
assert.ok(api.buildNode(node('script', {}, ['x'])).fragment);
const bare = api.buildNode(node('span', {'data-reload': true}, [
  'a', node('bdi', {}, ['b'])]));
assert.strictEqual(bare.attrs['data-reload'], '');
assert.strictEqual(bare.children.length, 2);

// Signing in again comes back to the page, not to the poll.
api.roomSignIn('/auth/login');
assert.strictEqual(location.href, '/auth/login?next=%2Flive%2F5%3Ftab%3Dchat');
assert.strictEqual(api.roomSignIn.length, 1);

// What a hidden tab polls.
const minute = 60000;
assert.strictEqual(api.roomPollDue(false, false, 0, 1), true);
assert.strictEqual(api.roomPollDue(true, true, 1, 2), true);
assert.strictEqual(api.roomPollDue(true, false, 0, minute), false);
assert.strictEqual(api.roomPollDue(true, false, 0, 9 * minute), false);
assert.strictEqual(api.roomPollDue(true, false, 0, 10 * minute), true);

// A redraw keeps a reader where they were unless they are at the bottom.
const target = {
  dataset: {version: 'a'}, children: [{}], scrollHeight: 1000,
  scrollTop: 100, clientHeight: 200,
  get firstChild() { return this.children[0] || null; },
  removeChild() { this.children.shift(); this.scrollTop = 0; },
  appendChild(child) { this.children.push(child); return child; }
};
api.showNodes(target, [node('p', {}, ['x'])], 'a');
assert.strictEqual(target.children.length, 1, 'same version, no redraw');
assert.strictEqual(target.scrollTop, 100);
api.showNodes(target, [node('p', {}, ['x'])], 'b');
assert.strictEqual(target.dataset.version, 'b');
assert.strictEqual(target.scrollTop, 100, 'a reader who scrolled up stays');
target.scrollTop = 800;
api.showNodes(target, [node('p', {}, ['y'])], 'c');
assert.strictEqual(target.scrollTop, 1000, 'a reader at the bottom follows');

// Backoff: jitter, the Retry-After floor, a minute at most, reset on success.
const backoff = api.roomBackoff(2000);
assert.strictEqual(backoff.delay(), 2000);
backoff.failed(0);
let wait = backoff.delay();
assert.ok(wait >= 2000 && wait <= 4000, wait);
for (let i = 0; i < 10; i += 1) { backoff.failed(0); }
wait = backoff.delay();
assert.ok(wait >= 30000 && wait <= 60000, wait);
backoff.failed(45);
assert.ok(backoff.delay() >= 45000);
backoff.succeeded();
assert.strictEqual(backoff.delay(), 2000);

const answer = (o) => Object.assign({ok: true, redirected: false}, o, {
  headers: {get: (name) => ({
    'Content-Type': o.type, 'Retry-After': o.retry})[name] || null}});
assert.strictEqual(api.roomOutcome(answer({type: 'application/json'})), 'ok');
assert.strictEqual(api.roomOutcome(answer({type: 'text/html'})), 'signed-out');
assert.strictEqual(
  api.roomOutcome(answer({type: 'text/html', redirected: true})),
  'signed-out');
assert.strictEqual(
  api.roomOutcome(answer({type: 'text/html', ok: false})), 'failed');
assert.strictEqual(api.roomRetryAfter(answer({retry: '7'})), 7);
assert.strictEqual(api.roomRetryAfter(answer({retry: '999'})), 60);
assert.strictEqual(api.roomRetryAfter(answer({retry: 'soon'})), 0);
console.log('room.js helpers ok');
"""


def read(path):
    with open(os.path.join(ROOT, path), encoding='utf-8') as handle:
        return handle.read()


class WebCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.users = {}
        for name in NAMES:
            user = User(username=name, email=name + '@example.com')
            user.set_password('cat')
            db.session.add(user)
            self.users[name] = user
        db.session.commit()
        self.clients = {}

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def uid(self, name):
        return self.users[name].id

    def client_of(self, name):
        if name not in self.clients:
            client = self.app.test_client()
            response = client.post('/auth/login', data={
                'username': name, 'password': 'cat'})
            self.assertEqual(response.status_code, 302)
            self.clients[name] = client
        return self.clients[name]

    def get(self, name, path, **kwargs):
        return self.client_of(name).get(path, **kwargs)

    def post(self, name, path, follow=False, **kwargs):
        return self.client_of(name).post(path, follow_redirects=follow,
                                         **kwargs)

    def act(self, name, room_id, action, follow=False, headers=None, **data):
        return self.post(name, '/live/%d/%s' % (room_id, action),
                         follow=follow, data=data, headers=headers)

    def text(self, response):
        return html.unescape(response.get_data(as_text=True))

    def open_room(self, *joined, host='host', audience='public',
                  title='Rooftop talk'):
        room = service.start_room_now(self.users[host], title, [], audience)
        for name in joined:
            service.join_room(self.users[name], room.id)
        return room.id

    def schedule(self, host='host', audience='public', title='Later talk'):
        starts = utcnow() + timedelta(hours=2)
        return service.schedule_room(
            self.users[host], title, [], starts, audience).id

    def room(self, room_id):
        db.session.expire_all()
        return db.session.get(AudioRoom, room_id)

    def member(self, room_id, name):
        db.session.expire_all()
        return db.session.scalar(sa.select(AudioRoomMember).where(
            AudioRoomMember.room_id == room_id,
            AudioRoomMember.user_id == self.uid(name)))

    def follow(self, follower, followed):
        self.users[follower].follow(self.users[followed])
        db.session.commit()

    def page(self, name, room_id):
        response = self.get(name, '/live/%d' % room_id)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)


class LivePageTests(WebCase):
    def test_login_is_needed(self):
        room_id = self.open_room()
        json_body = {'kind': 'offer', 'payload': {'oid': 'a', 'sdp': 'v=0'}}
        for method, path, kwargs in (
                ('get', '/live', {}), ('get', '/live/new', {}),
                ('get', '/live/list', {}),
                ('get', '/live/%d' % room_id, {}),
                ('get', '/live/%d/state' % room_id, {}),
                ('get', '/live/%d/signal' % room_id, {}),
                ('post', '/live/%d/signal' % room_id, {'json': json_body}),
                ('post', '/live/%d/join' % room_id, {}),
                ('post', '/live/%d/chat' % room_id, {'data': {'body': 'x'}})):
            response = getattr(self.app.test_client(), method)(path, **kwargs)
            self.assertEqual(response.status_code, 302, path)
            self.assertTrue(path_of(response).endswith('/auth/login'), path)
        self.assertEqual(db.session.scalar(sa.select(sa.func.count(
            AudioRoomMember.id))), 1)
        self.assertEqual(db.session.scalar(sa.select(sa.func.count(
            AudioRoomChat.id))), 0)

    def test_empty_list_says_what_to_do(self):
        page = self.get('bob', '/live').get_data(as_text=True)
        self.assertIn('rooms-empty', testids(page))
        self.assertIn('room-new', testids(page))

    def test_lists_live_rooms_before_scheduled_ones(self):
        later = self.schedule()
        now = self.open_room()
        page = self.get('bob', '/live').get_data(as_text=True)
        self.assertLess(page.index('room-row-%d"' % now),
                        page.index('room-row-%d"' % later))
        self.assertEqual(row_text(page, 'room-status-%d' % now), 'Live')
        self.assertEqual(row_text(page, 'room-status-%d' % later),
                         'Scheduled')
        self.assertEqual(row_text(page, 'room-host-%d' % now), 'host')
        self.assertIn('room-listeners-%d' % now, testids(page))
        self.assertNotIn('room-listeners-%d' % later, testids(page))

    def test_long_title_is_whole_in_the_page_and_shortened_by_css(self):
        title = 'T' * 80
        room_id = self.open_room(title=title)
        page = self.get('bob', '/live').get_data(as_text=True)
        link = tag_of(page, 'room-link-%d' % room_id)
        self.assertIn('text-truncate', link)
        self.assertIn('title="%s"' % title, link)
        self.assertEqual(row_text(page, 'room-link-%d' % room_id), title)

    def test_followers_only_room_is_listed_only_for_followers(self):
        self.follow('bob', 'host')
        room_id = self.open_room(audience='followers')
        row = 'room-row-%d' % room_id
        for name, listed in (('bob', True), ('host', True), ('carol', False)):
            page = self.get(name, '/live').get_data(as_text=True)
            self.assertEqual(row in testids(page), listed, name)
        self.assertEqual(self.get('bob', '/live/%d' % room_id).status_code,
                         200)
        for path in ('/live/%d', '/live/%d/state', '/live/%d/signal'):
            response = self.get('carol', path % room_id)
            self.assertEqual(response.status_code, 404, path)

    def test_status_filters(self):
        scheduled = self.schedule()
        live = self.open_room()
        ended = self.open_room(title='Over')
        service.end_room(self.users['host'], ended)
        cancelled = self.schedule(title='Called off')
        service.cancel_room(self.users['host'], cancelled)
        listed = {}
        for status in ('', 'live', 'scheduled', 'ended', 'cancelled'):
            page = self.get('bob', '/live?status=' + status).get_data(
                as_text=True)
            listed[status] = {i for i in (scheduled, live, ended, cancelled)
                              if 'room-row-%d"' % i in page}
        self.assertEqual(listed[''], {scheduled, live})
        self.assertEqual(listed['live'], {live})
        self.assertEqual(listed['scheduled'], {scheduled})
        self.assertEqual(listed['ended'], {ended})
        self.assertEqual(listed['cancelled'], {cancelled})

    def test_list_for_the_script_is_json_with_the_rows(self):
        room_id = self.open_room()
        response = self.get('bob', '/live/list')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        data = response.get_json()
        self.assertIn('room-row-%d' % room_id, dump(data['nodes']))
        self.assertEqual(data['version'], room_trees.digest(data['nodes']))
        past_the_end = self.get('bob', '/live/list?page=9')
        self.assertEqual(past_the_end.get_json(), {'reload': True})

    def test_page_past_the_end_goes_to_the_last_page(self):
        response = self.get('bob', '/live?page=9')
        self.assertEqual(response.status_code, 302)
        self.assertIn('page=1', response.headers['Location'])


class FormTests(WebCase):
    def starts(self, **delta):
        moment = utcnow() + timedelta(**delta)
        return moment.strftime('%Y-%m-%dT%H:%M')

    def submit(self, action, name='host', **fields):
        data = {'title': 'Jazz night', 'tags': '', 'audience': 'public',
                'starts_at': '', 'action': action}
        data.update(fields)
        return self.post(name, '/live/new', data=data)

    def rooms(self):
        db.session.expire_all()
        return list(db.session.scalars(sa.select(AudioRoom)))

    def test_form_has_labelled_fields_and_schedules_by_default(self):
        page = self.get('host', '/live/new').get_data(as_text=True)
        for field in ('title', 'tags', 'audience', 'starts_at'):
            self.assertRegex(page, r'<label[^>]*for="%s"' % field)
            self.assertIn('id="%s"' % field, page)
        self.assertIn('type="datetime-local"', page)
        self.assertLess(page.index('data-testid="room-schedule"'),
                        page.index('data-testid="room-start-now"'))

    def test_start_now_opens_a_live_room_and_tells_followers(self):
        self.follow('bob', 'host')
        response = self.submit('now', tags='Jazz, #music')
        (room,) = self.rooms()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(path_of(response), '/live/%d' % room.id)
        self.assertEqual(room.status, 'live')
        self.assertEqual(json.loads(room.tags_json), ['jazz', 'music'])
        self.assertEqual(self.member(room.id, 'host').role, 'host')
        told = db.session.scalars(sa.select(Notice).where(
            Notice.kind == 'room_started')).all()
        self.assertEqual([notice.user_id for notice in told],
                         [self.uid('bob')])

    def test_schedule_a_room_for_later(self):
        response = self.submit('schedule', audience='followers',
                               starts_at=self.starts(days=2))
        (room,) = self.rooms()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(room.status, 'scheduled')
        self.assertEqual(room.audience, 'followers')
        gap = room.starts_at - utcnow()
        self.assertTrue(timedelta(days=1, hours=23) < gap
                        < timedelta(days=2, minutes=1))

    def test_a_schedule_without_a_time_is_a_400_that_keeps_the_form(self):
        response = self.submit('schedule', title='Keep me', tags='a1, b2')
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(row_text(page, 'room-form-error'),
                         'Enter the start time as a date and time.')
        self.assertIn('value="Keep me"', page)
        self.assertIn('value="a1, b2"', page)
        self.assertEqual(self.rooms(), [])

    def test_title_limit_is_80_characters(self):
        response = self.submit('now', title='x' * 81)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(row_text(response.get_data(as_text=True),
                                  'room-form-error'),
                         'The title can be at most 80 characters.')
        self.assertEqual(self.rooms(), [])
        self.assertEqual(self.submit('now', title='x' * 80).status_code, 302)
        self.assertEqual(self.submit('now', title='  ').status_code, 400)

    def test_tag_limit_is_three(self):
        response = self.submit('now', tags='aa, bb, cc, dd')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(row_text(response.get_data(as_text=True),
                                  'room-form-error'),
                         'A room can have at most 3 tags.')
        self.assertEqual(self.submit('now', tags='aa bb,cc').status_code, 302)
        self.assertEqual(self.submit('now', tags='a b!').status_code, 400)

    def test_start_time_is_at_most_14_days_ahead_and_not_in_the_past(self):
        for delta in ({'days': 15}, {'hours': -2}):
            response = self.submit('schedule', starts_at=self.starts(**delta))
            self.assertEqual(response.status_code, 400, delta)
        self.assertEqual(self.rooms(), [])
        response = self.submit('schedule', starts_at=self.starts(days=13))
        self.assertEqual(response.status_code, 302)

    def test_a_bad_audience_is_a_400(self):
        response = self.submit('now', audience='friends')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.rooms(), [])


class RoomPageTests(WebCase):
    def test_unknown_and_oversize_ids_are_404_everywhere(self):
        for room_id in OVERSIZE_IDS + (999999,):
            for path in ('/live/%d', '/live/%d/state', '/live/%d/signal'):
                response = self.get('bob', path % room_id)
                self.assertEqual(response.status_code, 404, path % room_id)
            for action in ('join', 'end', 'chat', 'interest', 'recap-post'):
                response = self.act('bob', room_id, action)
                self.assertEqual(response.status_code, 404, action)

    def test_an_unknown_action_is_a_404(self):
        room_id = self.open_room()
        self.assertEqual(self.act('host', room_id, 'explode').status_code,
                         404)

    def test_live_room_page_for_a_visitor_a_listener_and_the_host(self):
        room_id = self.open_room()
        visitor = testids(self.page('bob', room_id))
        self.assertIn('join-room', visitor)
        self.assertNotIn('chat-input', visitor)
        self.assertNotIn('end-room', visitor)
        service.join_room(self.users['bob'], room_id)
        listener = testids(self.page('bob', room_id))
        for expected in ('raise-hand', 'leave-room', 'chat-input',
                         'chat-send', 'room-audio',
                         'stage-member-%d' % self.uid('host'),
                         'listener-%d' % self.uid('bob')):
            self.assertIn(expected, listener)
        for refused in ('join-room', 'end-room', 'invite-form'):
            self.assertNotIn(refused, listener)
        host = self.page('host', room_id)
        self.assertIn('end-room', testids(host))
        self.assertIn('invite-form', testids(host))
        self.assertEqual(row_text(host, 'role-%d' % self.uid('host')), 'Host')
        self.assertEqual(row_text(host, 'count-listeners'), '1')

    def test_page_names_its_script_and_ice_servers(self):
        room_id = self.open_room()
        page = self.page('bob', room_id)
        self.assertIn('static/webrtc.js', page)
        self.assertIn('static/room.js', page)
        self.assertIn(json.dumps([ICE_SERVER]), html.unescape(page))
        for name in ('room.js', 'webrtc.js'):
            response = self.app.test_client().get('/static/' + name)
            self.assertEqual(response.status_code, 200, name)
            response.close()

    def test_scheduled_room_page_and_interest(self):
        room_id = self.schedule()
        host = testids(self.page('host', room_id))
        self.assertTrue({'start-room', 'cancel-room', 'invite-form'} <= host)
        self.assertNotIn('interest-add', host)
        self.assertNotIn('join-room', host)
        self.assertIn('interest-add', testids(self.page('bob', room_id)))
        response = self.act('bob', room_id, 'interest')
        self.assertEqual(response.status_code, 302)
        asked = self.page('bob', room_id)
        self.assertIn('interest-remove', testids(asked))
        self.assertNotIn('interest-add', testids(asked))
        self.assertEqual(row_text(asked, 'interest-state'),
                         'You will be told when this room starts.')
        self.act('bob', room_id, 'uninterest')
        self.assertIn('interest-add', testids(self.page('bob', room_id)))

    def test_host_starts_and_cancels_scheduled_rooms(self):
        first, second = self.schedule(), self.schedule(title='Other')
        self.act('host', first, 'start')
        self.act('host', second, 'cancel')
        self.assertEqual(self.room(first).status, 'live')
        self.assertEqual(self.room(second).status, 'cancelled')
        banner = self.page('bob', second)
        self.assertEqual(row_text(banner, 'room-status'), 'Cancelled')
        self.assertIn('room-banner', testids(banner))
        self.assertEqual(self.act('bob', first, 'end').status_code, 403)

    def test_join_and_leave_and_a_room_that_is_not_live(self):
        room_id = self.open_room()
        response = self.act('bob', room_id, 'join')
        self.assertEqual(path_of(response), '/live/%d' % room_id)
        self.assertEqual(self.member(room_id, 'bob').role, 'listener')
        self.act('bob', room_id, 'leave')
        self.assertIsNotNone(self.member(room_id, 'bob').left_at)
        scheduled = self.schedule()
        response = self.act('bob', scheduled, 'join', follow=True)
        self.assertIn('This room is scheduled.', self.text(response))

    def test_the_501st_listener_sees_room_is_full(self):
        room_id = self.open_room()
        db.session.execute(sa.insert(AudioRoomMember), [
            {'room_id': room_id, 'user_id': 10000 + number,
             'role': 'listener', 'joined_at': utcnow()}
            for number in range(500)])
        db.session.commit()
        response = self.act('bob', room_id, 'join', follow=True)
        self.assertIn('Room is full', self.text(response))
        self.assertIsNone(self.member(room_id, 'bob'))
        response = self.act('bob', room_id, 'join', headers=FETCH)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()['message'], 'Room is full')

    def test_raised_hand_is_shown_and_staff_invite_or_lower_it(self):
        room_id = self.open_room('bob', 'carol')
        self.act('bob', room_id, 'hand')
        self.act('carol', room_id, 'hand')
        bob = self.uid('bob')
        host = self.page('host', room_id)
        self.assertEqual(row_text(host, 'count-hands'), '2')
        self.assertTrue({'hand-%d' % bob, 'invite-speaker-%d' % bob,
                         'lower-hand-%d' % bob} <= testids(host))
        listener = testids(self.page('carol', room_id))
        self.assertIn('hand-%d' % bob, listener)
        self.assertNotIn('invite-speaker-%d' % bob, listener)
        self.assertEqual(
            row_text(self.page('bob', room_id), 'my-hand'),
            'Your hand is raised.')
        self.act('host', room_id, 'lower-hand', user_id=str(self.uid('carol')))
        self.assertIsNone(self.member(room_id, 'carol').hand_raised_at)
        self.act('host', room_id, 'invite', user_id=str(bob))
        self.assertEqual(self.member(room_id, 'bob').role, 'speaker')
        self.assertIn('stage-member-%d' % bob,
                      testids(self.page('host', room_id)))

    def test_own_hand_can_be_lowered(self):
        room_id = self.open_room('bob')
        self.act('bob', room_id, 'hand')
        self.assertIn('lower-my-hand', testids(self.page('bob', room_id)))
        self.act('bob', room_id, 'lower-hand')
        self.assertIsNone(self.member(room_id, 'bob').hand_raised_at)

    def test_mute_unmute_move_and_remove_show_in_the_panel(self):
        room_id = self.open_room('bob', 'carol')
        bob, carol = str(self.uid('bob')), str(self.uid('carol'))
        self.act('host', room_id, 'invite', user_id=bob)
        self.act('host', room_id, 'mute', user_id=bob)
        self.assertTrue(self.member(room_id, 'bob').muted)
        page = self.page('host', room_id)
        self.assertIn('muted-' + bob, testids(page))
        self.assertIn('unmute-' + bob, testids(page))
        self.assertNotIn('mute-' + bob, testids(page))
        self.assertEqual(row_text(self.page('bob', room_id), 'my-muted'),
                         'You are muted.')
        self.act('host', room_id, 'unmute', user_id=bob)
        self.assertFalse(self.member(room_id, 'bob').muted)
        self.act('host', room_id, 'to-listener', user_id=bob)
        self.assertEqual(self.member(room_id, 'bob').role, 'listener')
        self.act('host', room_id, 'remove', user_id=carol)
        self.assertIsNotNone(self.member(room_id, 'carol').removed_at)
        removed = self.page('carol', room_id)
        self.assertIn('room-removed', testids(removed))
        self.assertNotIn('join-room', testids(removed))
        response = self.act('carol', room_id, 'join')
        self.assertEqual(response.status_code, 403)
        self.assertIn('You were removed from this room.',
                      self.text(response))

    def test_invite_by_username_for_a_user_who_is_not_in_the_room(self):
        room_id = self.open_room()
        self.act('host', room_id, 'invite', username='@carol', role='speaker')
        self.assertEqual(self.member(room_id, 'carol').role, 'speaker')
        response = self.act('host', room_id, 'invite', username='nobody',
                            follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('No user has that username.', self.text(response))
        response = self.act('host', room_id, 'invite', username='a\x00b',
                            follow=True)
        self.assertIn('No user has that username.', self.text(response))

    def test_a_cohost_acts_on_speakers_and_cannot_appoint_a_cohost(self):
        room_id = self.open_room('bob', 'carol')
        bob, carol = self.uid('bob'), self.uid('carol')
        self.act('host', room_id, 'invite', user_id=str(bob), role='cohost')
        self.act('host', room_id, 'invite', user_id=str(carol))
        cohost = testids(self.page('bob', room_id))
        self.assertIn('mute-%d' % carol, cohost)
        self.assertIn('invite-form', cohost)
        form = self.page('bob', room_id)
        self.assertNotIn('value="cohost"', form)
        self.assertNotIn('mute-%d' % bob, cohost)
        response = self.act('bob', room_id, 'invite', username='dave',
                            role='cohost')
        self.assertEqual(response.status_code, 403)
        self.assertIn('Only the host can do this.', self.text(response))
        self.assertIsNone(self.member(room_id, 'dave'))

    def test_controls_are_for_staff_and_the_service_refuses_the_rest(self):
        room_id = self.open_room('bob', 'carol')
        self.act('host', room_id, 'invite', user_id=str(self.uid('carol')))
        listener = testids(self.page('bob', room_id))
        self.assertFalse({name for name in listener
                          if name.startswith(('mute-', 'unmute-', 'remove-',
                                              'to-listener-'))})
        target = {'user_id': self.uid('carol')}
        for action, data in (('end', {}), ('mute', target),
                             ('remove', target),
                             ('invite', {'username': 'dave'})):
            response = self.act('bob', room_id, action, **data)
            self.assertEqual(response.status_code, 403, action)
        self.assertEqual(self.room(room_id).status, 'live')
        self.assertFalse(self.member(room_id, 'carol').muted)

    def test_a_bad_user_or_line_field_is_said_on_the_page(self):
        room_id = self.open_room()
        for action, data, said in (
                ('mute', {'user_id': 'abc'}, 'Choose a person.'),
                ('mute', {}, 'Choose a person.'),
                ('mute', {'user_id': str(2 ** 63)},
                 'This user is not in this room.'),
                ('chat-delete', {'line_id': 'x'}, 'Choose a message.'),
                ('chat-delete', {'line_id': str(2 ** 63)},
                 'This chat line does not exist.')):
            response = self.act('host', room_id, action, follow=True, **data)
            self.assertEqual(response.status_code, 200, action)
            self.assertIn(said, self.text(response))

    def test_leaving_a_room_that_is_no_longer_visible_goes_to_the_list(self):
        self.follow('bob', 'host')
        room_id = self.open_room('bob', audience='followers')
        self.users['bob'].unfollow(self.users['host'])
        db.session.commit()
        self.assertEqual(self.get('bob', '/live/%d' % room_id).status_code,
                         404)
        response = self.act('bob', room_id, 'leave')
        self.assertEqual(path_of(response), '/live')
        self.assertIsNotNone(self.member(room_id, 'bob').left_at)

    def test_script_requests_get_json_answers(self):
        room_id = self.open_room()
        done = self.act('bob', room_id, 'join', headers=FETCH)
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.get_json(),
                         {'ok': True, 'message': 'You joined the room.'})
        refused = self.act('bob', room_id, 'end', headers=FETCH)
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.get_json()['error'], 'Forbidden')
        self.assertEqual(refused.get_json()['message'],
                         'Only the host can do this.')
        missing = self.act('carol', 999999, 'join', headers=FETCH)
        self.assertEqual(missing.status_code, 404)


class CsrfTests(WebCase):
    def test_actions_and_signalling_need_the_page_token(self):
        room_id = self.open_room('bob')
        self.client_of('bob')
        self.app.config['WTF_CSRF_ENABLED'] = True
        page = self.page('bob', room_id)
        token = re.search(r'data-csrf="([^"]+)"', page).group(1)
        self.assertIn('name="csrf_token"', page)

        response = self.act('bob', room_id, 'hand', follow=True)
        self.assertIn('Your request could not be completed.',
                      self.text(response))
        self.assertIsNone(self.member(room_id, 'bob').hand_raised_at)
        response = self.act('bob', room_id, 'hand', csrf_token=token)
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(self.member(room_id, 'bob').hand_raised_at)

        url = '/live/%d/signal' % room_id
        body = {'kind': 'offer', 'payload': {'oid': 'a', 'sdp': 'v=0'},
                'to_user_id': self.uid('host')}
        refused = self.post('bob', url, json=body, headers=FETCH)
        self.assertEqual(refused.status_code, 400)
        sent = self.post('bob', url, json=body,
                         headers=dict(FETCH, **{'X-CSRFToken': token}))
        self.assertEqual(sent.status_code, 201)
        self.assertEqual(self.get('bob', url).status_code, 200)

    def test_state_hands_the_script_a_fresh_token(self):
        room_id = self.open_room('bob')
        self.client_of('bob')
        self.app.config['WTF_CSRF_ENABLED'] = True
        state = self.get('bob', '/live/%d/state' % room_id).get_json()
        self.assertTrue(state['csrf'])


class StateTests(WebCase):
    def test_state_is_the_room_as_the_script_reads_it(self):
        room_id = self.open_room('bob')
        self.act('bob', room_id, 'hand')
        service.invite(self.users['host'], room_id, self.uid('carol'),
                       'speaker')
        chat.post_line(self.users['bob'], room_id, 'hello <b>there</b>')
        response = self.get('bob', '/live/%d/state' % room_id)
        state = response.get_json()
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(state['status'], 'live')
        self.assertEqual(state['my_role'], 'listener')
        self.assertEqual(
            {(m['id'], m['role']) for m in state['members']},
            {(self.uid('host'), 'host'), (self.uid('bob'), 'listener'),
             (self.uid('carol'), 'speaker')})
        self.assertIn('stage-member-%d' % self.uid('carol'),
                      dump(state['panel']))
        self.assertIn('hand-%d' % self.uid('bob'), dump(state['panel']))
        self.assertIn('hello <b>there</b>', strings_of(state['chat']))
        self.assertNotIn('b', {node['tag'] for node
                              in elements_of(state['chat'])})
        self.assertNotIn('html', state)

    def test_the_page_and_the_poll_agree_so_nothing_is_swapped_for_nothing(
            self):
        room_id = self.open_room('bob')
        chat.post_line(self.users['bob'], room_id, 'hello')
        page = self.page('bob', room_id)
        state = self.get('bob', '/live/%d/state' % room_id).get_json()
        self.assertIn('data-version="%s"' % state['panel_version'], page)
        self.assertIn('data-version="%s"' % state['chat_version'], page)
        self.act('bob', room_id, 'hand')
        newer = self.get('bob', '/live/%d/state' % room_id).get_json()
        self.assertNotEqual(newer['panel_version'], state['panel_version'])
        self.assertEqual(newer['chat_version'], state['chat_version'])

    def test_state_for_a_visitor_has_no_role(self):
        room_id = self.open_room()
        state = self.get('bob', '/live/%d/state' % room_id).get_json()
        self.assertEqual(state['my_role'], '')
        self.assertIn('join-room', dump(state['panel']))

    def test_state_reports_the_status_change_that_reloads_the_page(self):
        room_id = self.open_room('bob')
        service.end_room(self.users['host'], room_id)
        state = self.get('bob', '/live/%d/state' % room_id).get_json()
        self.assertEqual(state['status'], 'ended')

    def test_only_a_staff_poll_keeps_the_room_attended(self):
        room_id = self.open_room('bob')
        old = utcnow() - timedelta(minutes=4)

        def set_seen():
            db.session.execute(sa.update(AudioRoom).where(
                AudioRoom.id == room_id).values(last_staff_seen_at=old))
            db.session.commit()

        set_seen()
        self.get('bob', '/live/%d/state' % room_id)
        self.assertEqual(self.room(room_id).last_staff_seen_at, old)
        self.get('host', '/live/%d/state' % room_id)
        self.assertGreater(self.room(room_id).last_staff_seen_at, old)
        set_seen()
        self.get('host', '/live/%d' % room_id)
        self.assertGreater(self.room(room_id).last_staff_seen_at, old)


class ChatTests(WebCase):
    def lines(self, room_id):
        db.session.expire_all()
        return list(db.session.scalars(sa.select(AudioRoomChat).where(
            AudioRoomChat.room_id == room_id).order_by(AudioRoomChat.id)))

    def test_a_member_posts_a_line_and_everyone_who_sees_the_room_reads_it(
            self):
        room_id = self.open_room('bob')
        response = self.act('bob', room_id, 'chat', body='  hello room  ')
        self.assertEqual(path_of(response), '/live/%d' % room_id)
        (line,) = self.lines(room_id)
        self.assertEqual(line.body, 'hello room')
        page = self.page('carol', room_id)
        self.assertEqual(row_text(page, 'chat-body-%d' % line.id),
                         'hello room')
        self.assertNotIn('chat-input', testids(page))

    def test_a_line_is_escaped_and_isolated(self):
        room_id = self.open_room('bob')
        body = '<script>alert(1)</script> \u202eevil'
        self.act('bob', room_id, 'chat', body=body)
        page = self.page('host', room_id)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)
        self.assertNotIn('<script>alert', page)
        self.assertRegex(page, r'<bdi data-testid="chat-body-\d+">')

    def test_the_limits_come_back_as_messages(self):
        room_id = self.open_room('bob')
        response = self.act('bob', room_id, 'chat', follow=True,
                            body='x' * 281)
        self.assertIn('A chat line can be at most 280 characters.',
                      self.text(response))
        self.assertEqual(self.lines(room_id), [])
        self.act('bob', room_id, 'chat', body='x' * 280)
        response = self.act('bob', room_id, 'chat', follow=True, body='again')
        self.assertIn('You can post one line every 5 seconds.',
                      self.text(response))
        scripted = self.act('bob', room_id, 'chat', headers=FETCH,
                            body='again')
        self.assertEqual(scripted.status_code, 429)
        self.assertIn(int(scripted.headers['Retry-After']), range(1, 6))
        self.assertEqual(len(self.lines(room_id)), 1)

    def test_chat_is_closed_to_visitors_and_to_an_ended_room(self):
        room_id = self.open_room('bob')
        response = self.act('carol', room_id, 'chat', body='hi')
        self.assertEqual(response.status_code, 403)
        self.assertIn('Join the room first.', self.text(response))
        service.end_room(self.users['host'], room_id)
        response = self.act('bob', room_id, 'chat', follow=True, body='hi')
        self.assertIn('This room is ended.', self.text(response))
        self.assertEqual(self.lines(room_id), [])

    def test_staff_delete_a_line_and_others_have_no_control(self):
        room_id = self.open_room('bob', 'carol')
        self.act('host', room_id, 'invite', user_id=str(self.uid('carol')),
                 role='cohost')
        self.act('bob', room_id, 'chat', body='rude words')
        (line,) = self.lines(room_id)
        control = 'chat-delete-%d' % line.id
        self.assertNotIn(control, testids(self.page('bob', room_id)))
        self.assertIn(control, testids(self.page('host', room_id)))
        self.assertIn(control, testids(self.page('carol', room_id)))
        self.assertEqual(self.act('bob', room_id, 'chat-delete',
                                  line_id=str(line.id)).status_code, 403)
        self.act('host', room_id, 'chat-delete', line_id=str(line.id))
        self.assertIsNotNone(self.lines(room_id)[0].deleted_at)
        self.assertNotIn('rude words', self.page('bob', room_id))
        entry = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'room_chat_deleted'))
        self.assertEqual(entry.actor_id, self.uid('host'))

    def test_the_host_can_delete_after_the_room_ended(self):
        room_id = self.open_room('bob')
        self.act('bob', room_id, 'chat', body='to go')
        (line,) = self.lines(room_id)
        service.end_room(self.users['host'], room_id)
        self.assertNotIn('chat-delete-%d' % line.id,
                         testids(self.page('bob', room_id)))
        self.assertIn('chat-delete-%d' % line.id,
                      testids(self.page('host', room_id)))
        self.assertNotIn('chat-input', testids(self.page('host', room_id)))
        self.act('host', room_id, 'chat-delete', line_id=str(line.id))
        self.assertIsNotNone(self.lines(room_id)[0].deleted_at)


class SignalTests(WebCase):
    def send(self, name, room_id, to, kind='offer', **extra):
        body = {'kind': kind, 'payload': {'oid': 'a', 'sdp': 'v=0'}}
        if to is not None:
            body['to_user_id'] = self.uid(to)
        body.update(extra)
        return self.post(name, '/live/%d/signal' % room_id, json=body)

    def test_members_relay_messages_with_their_join_token(self):
        room_id = self.open_room('bob')
        url = '/live/%d/signal' % room_id
        first = self.get('bob', url + '?since=0')
        self.assertEqual(first.status_code, 200)
        token = first.get_json()['token']
        self.assertEqual(first.get_json()['items'], [])
        self.assertEqual(first.headers['Cache-Control'], 'no-store')
        sent = self.send('host', room_id, 'bob')
        self.assertEqual(sent.status_code, 201)
        got = self.get('bob', url + '?since=0',
                       headers={'X-Room-Token': token}).get_json()
        (item,) = got['items']
        self.assertEqual(item['from_user_id'], self.uid('host'))
        self.assertEqual(item['kind'], 'offer')
        self.assertEqual(item['payload'], {'oid': 'a', 'sdp': 'v=0'})
        self.assertEqual(got['last_id'], item['id'])
        again = self.get('bob', url + '?since=%d' % got['last_id'])
        self.assertEqual(again.get_json()['items'], [])
        own = self.get('host', url + '?since=0').get_json()
        self.assertEqual(own['items'], [])

    def test_refusals_are_json_with_the_status_of_the_service(self):
        room_id = self.open_room('bob')
        outsider = self.send('carol', room_id, 'bob')
        self.assertEqual(outsider.status_code, 403)
        self.assertEqual(outsider.get_json()['error'], 'Forbidden')
        self.assertEqual(self.send('bob', room_id, 'carol').status_code, 404)
        self.assertEqual(self.send('bob', room_id, 'host', kind='dance')
                         .status_code, 400)
        wrong = self.get('bob', '/live/%d/signal' % room_id,
                         headers={'X-Room-Token': 'not-the-token'})
        self.assertEqual(wrong.status_code, 403)
        scheduled = self.schedule()
        self.assertEqual(self.get('host', '/live/%d/signal' % scheduled)
                         .status_code, 409)

    def test_signalling_stops_when_the_room_ends(self):
        room_id = self.open_room('bob')
        self.get('bob', '/live/%d/signal' % room_id)
        service.end_room(self.users['host'], room_id)
        self.assertEqual(self.get('bob', '/live/%d/signal' % room_id)
                         .status_code, 403)
        self.assertEqual(self.send('host', room_id, 'bob').status_code, 403)


class EndedPageTests(WebCase):
    def ended_room(self, ended_minutes_ago=115):
        """A room that ran 65 minutes and ended `ended_minutes_ago` minutes
        ago: listeners present from minute 5 to 30, 10 to 40 and 35 to 65 (at
        most two at once), a speaker who stayed and a speaker who left early
        and went back to listener."""
        started = utcnow() - timedelta(minutes=ended_minutes_ago + 65)
        room = AudioRoom(
            host_id=self.uid('host'), title='Finished talk', status='ended',
            starts_at=started, started_at=started,
            ended_at=started + timedelta(minutes=65), end_reason='host')
        db.session.add(room)
        db.session.flush()
        minute = timedelta(minutes=1)
        spans = (('host', 'host', 0, 65), ('erin', 'speaker', 0, 65),
                 ('zed', 'listener', 1, 3), ('bob', 'listener', 5, 30),
                 ('carol', 'listener', 10, 40), ('dave', 'listener', 35, 65))
        for name, role, joined, left in spans:
            db.session.add(AudioRoomMember(
                room_id=room.id, user_id=self.uid(name), role=role,
                joined_at=started + joined * minute,
                left_at=started + left * minute))
        AuditLog.record(self.users['host'], 'room_role_changed', target=room,
                        user_id=self.uid('zed'), from_role='listener',
                        to_role='speaker')
        db.session.commit()
        return room.id

    def test_numbers_of_an_ended_room(self):
        room_id = self.ended_room()
        page = self.page('bob', room_id)
        self.assertEqual(row_text(page, 'room-title'), 'Finished talk')
        self.assertEqual(row_text(page, 'room-host'), 'host')
        self.assertEqual(row_text(page, 'room-status'), 'Ended')
        self.assertEqual(row_text(page, 'ended-duration'), '1 h 5 min')
        self.assertEqual(row_text(page, 'ended-peak-listeners'), '2')
        self.assertEqual(row_text(page, 'ended-speakers'), '3')
        self.assertIn('ended-at', testids(page))
        for live_only in ('join-room', 'chat-input', 'end-room'):
            self.assertNotIn(live_only, testids(page))

    def test_the_numbers_are_computed_from_the_member_rows(self):
        room = self.room(self.ended_room())
        self.assertEqual(summary.ended_summary(room), {
            'duration': timedelta(minutes=65), 'peak_listeners': 2,
            'speakers': 3})
        now = utcnow()
        touching = [(now, now + timedelta(minutes=1)),
                    (now + timedelta(minutes=1), now + timedelta(minutes=2))]
        self.assertEqual(summary.peak_present(touching), 1)
        self.assertEqual(summary.peak_present([]), 0)

    def test_duration_in_words(self):
        with self.app.test_request_context():
            words = room_routes.duration_text
            self.assertEqual(words(timedelta(seconds=59)), 'Under a minute')
            self.assertEqual(words(timedelta(minutes=12, seconds=59)),
                             '12 min')
            self.assertEqual(words(timedelta(hours=2)), '2 h 0 min')
            self.assertIsNone(words(None))

    def recap(self, room_id, status='ready', summary_text=None, topics=(),
              **values):
        db.session.add(AudioRoomRecap(
            room_id=room_id, status=status, summary=summary_text,
            topics_json=json.dumps(list(topics)), **values))
        db.session.commit()

    def test_a_recap_with_a_summary_and_topics(self):
        room_id = self.ended_room()
        self.recap(room_id, summary_text='A talk about jazz and records.',
                   topics=['jazz', 'records'])
        page = self.page('bob', room_id)
        self.assertEqual(row_text(page, 'recap-summary'),
                         'A talk about jazz and records.')
        self.assertEqual(page.count('data-testid="recap-topic"'), 2)
        self.assertNotIn('recap-unavailable', testids(page))

    def test_a_room_without_a_usable_recap_says_unavailable(self):
        for status in ('unavailable', 'failed', 'ready'):
            db.session.query(AudioRoomRecap).delete()
            room_id = self.ended_room()
            self.recap(room_id, status=status)
            page = self.page('bob', room_id)
            self.assertEqual(row_text(page, 'recap-unavailable'),
                             'Recap unavailable', status)
            self.assertNotIn('data-reload-after', page)

    def test_a_recap_the_job_has_not_reached_is_unavailable_for_now(self):
        room_id = self.ended_room(ended_minutes_ago=1)
        page = self.page('bob', room_id)
        self.assertIn('Recap unavailable', row_text(page, 'recap-unavailable'))
        self.assertIn('still being prepared',
                      row_text(page, 'recap-unavailable'))
        self.assertIn('data-reload-after="30"', page)
        self.assertIn('data-unavailable="Recap unavailable"', page)

    def test_an_old_room_with_no_recap_stops_reloading_and_says_unavailable(
            self):
        for minutes in (31, 115):
            room_id = self.ended_room(ended_minutes_ago=minutes)
            page = self.page('bob', room_id)
            self.assertEqual(row_text(page, 'recap-unavailable'),
                             'Recap unavailable', minutes)
            self.assertNotIn('data-reload-after', page)
        room_id = self.ended_room(ended_minutes_ago=29)
        self.assertIn('data-reload-after="30"', self.page('bob', room_id))
        self.recap(self.ended_room(ended_minutes_ago=2), status='pending')
        self.assertIn('data-reload-after="30"',
                      self.page('bob', self.latest_room()))

    def latest_room(self):
        db.session.expire_all()
        return db.session.scalar(
            sa.select(AudioRoom.id).order_by(AudioRoom.id.desc()))

    def test_the_post_recap_button_waits_for_a_settled_recap(self):
        room_id = self.ended_room()
        self.assertNotIn('recap-post', testids(self.page('host', room_id)))
        self.recap(room_id, status='pending')
        self.assertNotIn('recap-post', testids(self.page('host', room_id)))
        db.session.query(AudioRoomRecap).update({'status': 'unavailable'})
        db.session.commit()
        self.assertIn('recap-post', testids(self.page('host', room_id)))

    def test_a_recap_that_names_a_user_is_never_shown(self):
        room_id = self.ended_room()
        self.recap(room_id, summary_text='bob made everyone laugh.',
                   topics=['carol on drums', 'drums', '@someone said hi'])
        page = self.page('dave', room_id)
        self.assertNotIn('recap-summary', testids(page))
        self.assertNotIn('bob made everyone laugh', page)
        self.assertNotIn('carol on drums', page)
        self.assertNotIn('someone said hi', page)
        self.assertEqual(page.count('data-testid="recap-topic"'), 1)
        self.assertEqual(row_text(page, 'recap-topic'), 'drums')

    def test_only_the_host_gets_the_post_recap_button_and_posts_once(self):
        room_id = self.ended_room()
        self.recap(room_id, status='unavailable')
        self.assertNotIn('recap-post', testids(self.page('bob', room_id)))
        host = self.page('host', room_id)
        self.assertIn('recap-post', testids(host))
        self.assertIn('<label class="form-label" for="recap-text">', host)
        refused = self.act('bob', room_id, 'recap-post', text='hi')
        self.assertEqual(refused.status_code, 403)
        response = self.act('host', room_id, 'recap-post', text='A great talk')
        self.assertEqual(path_of(response), '/live/%d' % room_id)
        db.session.expire_all()
        post = db.session.scalar(sa.select(Post))
        self.assertEqual(post.body, 'A great talk %s/live/%d'
                         % (BASE_URL, room_id))
        self.assertEqual(post.user_id, self.uid('host'))
        for name in ('host', 'bob'):
            page = self.page(name, room_id)
            self.assertIn('recap-post-link', testids(page))
            self.assertNotIn('recap-post', testids(page))
        again = self.act('host', room_id, 'recap-post', follow=True,
                         text='Twice')
        self.assertIn('The recap was already posted.', self.text(again))

    def test_text_of_a_recap_post_comes_from_the_title_or_the_host(self):
        room_id = self.ended_room()
        self.recap(room_id, status='unavailable')
        self.act('host', room_id, 'recap-post')
        db.session.expire_all()
        post = db.session.scalar(sa.select(Post))
        self.assertEqual(post.body, 'Recap: Finished talk %s/live/%d'
                         % (BASE_URL, room_id))
        db.session.query(AudioRoomRecap).delete()
        db.session.query(Post).delete()
        db.session.query(AudioRoom).update({'audience': 'followers'})
        self.recap(room_id, status='unavailable')
        response = self.act('host', room_id, 'recap-post', follow=True)
        self.assertIn('Write the text of the post', self.text(response))
        posts = db.session.scalar(sa.select(sa.func.count(Post.id)))
        self.assertEqual(posts, 0)

    def test_a_pending_recap_cannot_be_posted_yet(self):
        room_id = self.ended_room()
        response = self.act('host', room_id, 'recap-post', follow=True,
                            text='Soon')
        self.assertIn('not settled yet', self.text(response))

    def test_the_chat_of_an_ended_room_stays_readable(self):
        room_id = self.ended_room()
        line = AudioRoomChat(room_id=room_id, user_id=self.uid('bob'),
                             body='that was fun')
        db.session.add(line)
        db.session.commit()
        page = self.page('carol', room_id)
        self.assertEqual(row_text(page, 'chat-body-%d' % line.id),
                         'that was fun')

    def test_followers_only_ended_room_is_a_404_for_others(self):
        self.follow('bob', 'host')
        room_id = self.ended_room()
        db.session.query(AudioRoom).update({'audience': 'followers'})
        db.session.commit()
        self.assertEqual(self.get('bob', '/live/%d' % room_id).status_code,
                         200)
        self.assertEqual(self.get('carol', '/live/%d' % room_id).status_code,
                         404)


class LeaveBeaconTests(WebCase):
    def beacon(self, name, room_id, **fields):
        data = {'via': 'beacon'}
        data.update(fields)
        return self.post(name, '/live/%d/leave' % room_id, data=data,
                         content_type='multipart/form-data')

    def test_the_leave_beacon_needs_the_token_of_the_page(self):
        room_id = self.open_room('bob')
        self.client_of('bob')
        self.app.config['WTF_CSRF_ENABLED'] = True
        page = self.page('bob', room_id)
        token = re.search(r'data-csrf="([^"]+)"', page).group(1)
        self.assertIn('data-leave-url="/live/%d/leave"' % room_id, page)

        refused = self.beacon('bob', room_id)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.get_json()['message'],
                         'Your request could not be completed. '
                         'Please try again.')
        forged = 'forged'
        wrong = self.beacon('bob', room_id, csrf_token=forged)
        self.assertEqual(wrong.status_code, 400)
        self.assertIsNone(self.member(room_id, 'bob').left_at)

        done = self.beacon('bob', room_id, csrf_token=token)
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.get_json()['ok'], True)
        self.assertIsNotNone(self.member(room_id, 'bob').left_at)
        self.assertNotIn('You left the room.',
                         self.text(self.get('bob', '/live/%d' % room_id)))

    def test_a_beacon_is_the_ordinary_leave(self):
        room_id = self.open_room('bob', 'carol')
        invited = self.act('host', room_id, 'invite',
                           user_id=str(self.uid('carol')))
        self.assertEqual(invited.status_code, 302)
        self.assertEqual(self.member(room_id, 'carol').role, 'speaker')
        self.beacon('carol', room_id)
        self.assertEqual(self.member(room_id, 'carol').role, 'listener')
        self.assertIsNotNone(self.member(room_id, 'carol').left_at)
        again = self.beacon('carol', room_id)
        self.assertEqual(again.status_code, 200)
        stranger = self.beacon('dave', room_id)
        self.assertEqual(stranger.status_code, 200)
        self.assertIsNone(self.member(room_id, 'dave'))
        scheduled = self.schedule()
        self.assertEqual(self.beacon('dave', scheduled).status_code, 200)
        self.assertEqual(self.beacon('dave', 2 ** 63).status_code, 404)

    def test_a_beacon_leaves_only_the_user_who_sent_it(self):
        room_id = self.open_room('bob', 'carol')
        response = self.beacon('carol', room_id,
                               user_id=str(self.uid('bob')))
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(self.member(room_id, 'carol').left_at)
        self.assertIsNone(self.member(room_id, 'bob').left_at)
        self.assertEqual(self.member(room_id, 'bob').role, 'listener')

    def test_the_token_of_another_user_leaves_nobody(self):
        room_id = self.open_room('bob', 'carol')
        self.client_of('bob')
        self.client_of('carol')
        self.app.config['WTF_CSRF_ENABLED'] = True
        page = self.page('bob', room_id)
        bobs = re.search(r'data-csrf="([^"]+)"', page).group(1)
        self.page('carol', room_id)
        response = self.beacon('carol', room_id, csrf_token=bobs,
                               user_id=str(self.uid('bob')))
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.member(room_id, 'carol').left_at)
        self.assertIsNone(self.member(room_id, 'bob').left_at)

    def test_a_plain_leave_still_flashes_and_redirects(self):
        room_id = self.open_room('bob')
        response = self.act('bob', room_id, 'leave', follow=True)
        self.assertIn('You left the room.', self.text(response))


class ActionRouteTests(WebCase):
    FIELDS = {'user_id': '1', 'line_id': '1', 'username': 'host',
              'body': 'hi', 'role': 'speaker', 'text': 'hi'}

    def test_every_action_is_a_404_for_a_user_who_cannot_see_the_room(self):
        self.follow('bob', 'host')
        room_id = self.open_room('bob', audience='followers')
        for action in room_routes.ACTIONS:
            html = self.act('carol', room_id, action, **self.FIELDS)
            self.assertEqual(html.status_code, 404, action)
            script = self.act('carol', room_id, action, headers=FETCH,
                              **self.FIELDS)
            self.assertEqual(script.status_code, 404, action)
        signal = self.post('carol', '/live/%d/signal' % room_id, json={
            'kind': 'offer', 'payload': {'oid': 'a', 'sdp': 'v=0'}})
        self.assertEqual(signal.status_code, 404)
        self.assertEqual(self.member(room_id, 'bob').role, 'listener')
        self.assertIsNone(self.member(room_id, 'carol'))
        self.assertEqual(self.room(room_id).status, 'live')

    def test_an_action_route_does_not_answer_a_get(self):
        room_id = self.open_room()
        for action in room_routes.ACTIONS:
            response = self.get('host', '/live/%d/%s' % (room_id, action))
            self.assertEqual(response.status_code, 405, action)

    def test_every_action_needs_the_csrf_token(self):
        room_id = self.open_room('bob')
        self.act('bob', room_id, 'hand')
        self.client_of('host')
        self.app.config['WTF_CSRF_ENABLED'] = True
        before = self.room_snapshot(room_id)
        for action in room_routes.ACTIONS:
            html = self.act('host', room_id, action, **self.FIELDS)
            self.assertEqual(html.status_code, 302, action)
            script = self.act('host', room_id, action, headers=FETCH,
                              **self.FIELDS)
            self.assertEqual(script.status_code, 400, action)
            self.assertEqual(script.get_json()['message'],
                             'Your request could not be completed. '
                             'Please try again.', action)
        self.assertEqual(self.room_snapshot(room_id), before)
        self.assertEqual(db.session.scalar(sa.select(sa.func.count(
            AudioRoomChat.id))), 0)
        self.assertEqual(db.session.scalar(sa.select(sa.func.count(Post.id))),
                         0)

    def room_snapshot(self, room_id):
        db.session.expire_all()
        room = db.session.get(AudioRoom, room_id)
        members = db.session.execute(sa.select(
            AudioRoomMember.user_id, AudioRoomMember.role,
            AudioRoomMember.muted, AudioRoomMember.hand_raised_at,
            AudioRoomMember.left_at, AudioRoomMember.removed_at)
            .where(AudioRoomMember.room_id == room_id)
            .order_by(AudioRoomMember.user_id)).all()
        return room.status, [tuple(row) for row in members]


class InterestLookupTests(WebCase):
    def test_a_live_room_does_not_ask_whether_the_viewer_is_interested(self):
        live = self.open_room('bob')
        scheduled = self.schedule()
        with mock.patch.object(service, 'is_interested',
                               return_value=False) as asked:
            self.get('bob', '/live/%d' % live)
            self.get('bob', '/live/%d/state' % live)
            asked.assert_not_called()
            self.get('bob', '/live/%d' % scheduled)
            self.assertEqual(asked.call_count, 1)


class NodeTreeTests(WebCase):
    def trees(self):
        """The panel, the chat and the list of a busy live room, seen by its
        host, with a name and a line that try to be markup."""
        self.users['bob'].username = '<img src=x onerror=alert(1)>'
        db.session.commit()
        room_id = self.open_room('bob', 'carol', title='<b>Loud</b> room')
        self.act('carol', room_id, 'hand')
        service.invite(self.users['host'], room_id, self.uid('dave'),
                       'speaker')
        chat.post_line(self.users['bob'], room_id, '<script>x()</script>')
        state = self.get('host', '/live/%d/state' % room_id).get_json()
        listing = self.get('host', '/live/list').get_json()
        return state['panel'], state['chat'], listing['nodes']

    def test_text_is_only_ever_a_string_child(self):
        panel, chat_nodes, listing = self.trees()
        for nodes in (panel, chat_nodes, listing):
            tags = {node['tag'] for node in elements_of(nodes)}
            self.assertFalse(tags & {'img', 'script', 'iframe'}, tags)
        self.assertIn('<img src=x onerror=alert(1)>',
                      strings_of(panel) + strings_of(chat_nodes))
        self.assertIn('<script>x()</script>', strings_of(chat_nodes))
        self.assertIn('<b>Loud</b> room', strings_of(listing))
        titled = [node for node in elements_of(listing)
                  if 'title' in node['attrs']]
        self.assertEqual([node['attrs']['title'] for node in titled],
                         ['<b>Loud</b> room'])

    def test_every_tag_attribute_and_address_is_one_the_script_draws(self):
        script = read('app/static/room.js')

        def listed(name, opener, closer):
            body = re.search(r'%s = %s(.*?)%s' % (name, opener, closer),
                             script, re.S).group(1)
            return re.findall(r"'([\w-]+)'", body)

        tags = set(listed('ROOM_TAGS', r'new Set\(\[', r'\]\)'))
        attributes = set(listed('ROOM_ATTRIBUTES', r'new Set\(\[', r'\]\)'))
        prefixes = tuple(listed('ROOM_ATTRIBUTE_PREFIXES', r'\[', r'\]'))
        self.assertIn(r'const ROOM_PATH = /^\/(?![\/\\])/;', script)
        path = re.compile(r'^/(?![/\\])')
        for refused in ('//host', '/\\host', 'https://host', 'host'):
            self.assertIsNone(path.match(refused), refused)
        panel, chat_nodes, listing = self.trees()
        for nodes in (panel, chat_nodes, listing):
            for node in elements_of(nodes):
                self.assertIn(node['tag'], tags)
                for name, value in node['attrs'].items():
                    self.assertTrue(name in attributes
                                    or name.startswith(prefixes), name)
                    if name in ('href', 'formaction'):
                        self.assertRegex(value, path)

    def test_the_page_and_the_poll_draw_the_same_trees(self):
        room_id = self.open_room('bob')
        self.act('bob', room_id, 'hand')
        page = self.page('host', room_id)
        state = self.get('host', '/live/%d/state' % room_id).get_json()
        self.assertIn('data-version="%s"' % state['panel_version'], page)
        testids_polled = [node['attrs']['data-testid']
                          for node in elements_of(state['panel'])
                          if 'data-testid' in node['attrs']]
        self.assertIn('hand-%d' % self.uid('bob'), testids_polled)
        for testid in testids_polled:
            self.assertIn('data-testid="%s"' % testid, page)

    def test_the_scripts_never_write_html(self):
        for name in ('room.js', 'webrtc.js'):
            script = read('app/static/' + name)
            for forbidden in ('innerHTML', 'outerHTML', 'insertAdjacentHTML',
                              'document.write', 'DOMParser'):
                self.assertNotIn(forbidden, script, (name, forbidden))

    def test_the_digest_follows_the_content(self):
        one = [room_trees.el('p', {'class': None, 'id': 'a'}, 'x', None, 3)]
        self.assertEqual(one, [{'tag': 'p', 'attrs': {'id': 'a'},
                                'children': ['x', '3']}])
        two = [room_trees.el('p', {'id': 'a'}, 'x', '3')]
        self.assertEqual(room_trees.digest(one), room_trees.digest(two))
        three = [room_trees.el('p', {'id': 'a'}, 'y')]
        self.assertNotEqual(room_trees.digest(one), room_trees.digest(three))


class IceServerConfigTests(unittest.TestCase):
    def servers(self, value):
        """Config.ROOM_ICE_SERVERS in a fresh interpreter whose environment
        holds `value` for the variable, so what config.py reads from .env or
        from this process does not decide the answer."""
        done = subprocess.run(
            [sys.executable, '-c',
             'import json; from config import Config; '
             'print(json.dumps(Config.ROOM_ICE_SERVERS))'],
            cwd=ROOT, env=dict(os.environ, ROOM_ICE_SERVERS=value),
            capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def test_no_server_is_named_in_code_and_the_example_is_in_the_example(
            self):
        self.assertEqual(self.servers(''), [])
        self.assertNotIn('stun:', read('config.py'))
        self.assertIn('# ROOM_ICE_SERVERS=stun:', read('.env.example'))
        row = [line for line in read('docs/environments.md').splitlines()
               if '`ROOM_ICE_SERVERS`' in line]
        self.assertEqual(len(row), 1)
        self.assertIn('| empty |', row[0])
        self.assertIn('username and password', row[0])

    def test_the_variable_is_a_comma_separated_list(self):
        self.assertEqual(self.servers(' stun:a.test:1 , ,turn:b.test:2 '),
                         ['stun:a.test:1', 'turn:b.test:2'])


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ScriptTests(unittest.TestCase):
    def test_the_helpers_of_room_js_do_what_the_page_needs(self):
        done = subprocess.run(
            ['node', '-e', HARNESS], cwd=ROOT, capture_output=True,
            text=True, env=dict(
                os.environ,
                ROOM_JS=os.path.join(ROOT, 'app', 'static', 'room.js')))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('room.js helpers ok', done.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
