#!/usr/bin/env python
from datetime import datetime, timedelta
import io
from urllib.parse import parse_qs, urlsplit
import unittest
from flask import url_for
from PIL import Image
import sqlalchemy as sa
from werkzeug.http import HTTP_STATUS_CODES
from app import create_app, db
from app.messaging import rules
from app.models import (
    Conversation, ConversationParticipant, DirectMessage, DirectMessageImage,
    MessageReport, User, UserBlock)
from app.moderation import utcnow
from config import Config

GENERIC = "You can't message this user."
GIF = 'https://media.giphy.com/media/abc123/giphy.gif'
CONVERSATION_KEYS = {'id', 'with', 'last_message', 'unread_count',
                     'last_message_at'}
LAST_MESSAGE_KEYS = {'preview', 'sent_at', 'mine', 'deleted'}
MESSAGE_KEYS = {'id', 'conversation_id', 'sender', 'body', 'gif_url',
                'image_url', 'sent_at', 'seen_at', 'deleted', 'mine'}
NOT_OBJECTS = [{'json': ['bob']}, {'json': 'bob'}, {'json': 5},
               {'data': 'null', 'content_type': 'application/json'},
               {'data': 'username=bob'}, {}]
UNKNOWN_IDS = (999999, 0, 2 ** 63)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GIPHY_API_KEY = None


def png_bytes(size=(40, 30)):
    buffer = io.BytesIO()
    Image.new('RGB', size, (200, 30, 30)).save(buffer, 'PNG')
    return buffer.getvalue()


def query_of(url):
    return {key: values[0] for key, values in
            parse_qs(urlsplit(url).query).items()}


def ago(**delta):
    return utcnow() - timedelta(**delta)


class DmApiCase(unittest.TestCase):
    """The JSON API over in-memory SQLite.

    alice follows and is followed by bob, carol, erin and frank; dave only
    follows alice. snitch is a bystander that tests plant reports from.
    """

    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        self.ids = {}
        self.tokens = {}
        self.seen = []
        with self.app.app_context():
            db.create_all()
        for name in ('alice', 'bob', 'carol', 'dave', 'erin', 'frank',
                     'snitch'):
            self.add_user(name)
        self.add_user('admin', is_admin=True)
        for name in ('bob', 'carol', 'erin', 'frank'):
            self.befriend('alice', name)
        self.follow('dave', 'alice')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    # Building rows

    def add_user(self, name, **fields):
        with self.app.app_context():
            user = User(username=name, email=f'{name}@example.com', **fields)
            db.session.add(user)
            db.session.commit()
            self.ids[name] = user.id
            self.tokens[name] = user.get_token()
            db.session.commit()

    def follow(self, follower, followed):
        with self.app.app_context():
            db.session.get(User, self.ids[follower]).follow(
                db.session.get(User, self.ids[followed]))
            db.session.commit()

    def unfollow(self, follower, followed):
        with self.app.app_context():
            db.session.get(User, self.ids[follower]).unfollow(
                db.session.get(User, self.ids[followed]))
            db.session.commit()

    def befriend(self, first, second):
        self.follow(first, second)
        self.follow(second, first)

    def set_privacy(self, name, value):
        with self.app.app_context():
            db.session.get(User, self.ids[name]).message_privacy = value
            db.session.commit()

    def block(self, blocker, blocked):
        with self.app.app_context():
            db.session.add(UserBlock(blocker_id=self.ids[blocker],
                                     blocked_id=self.ids[blocked]))
            db.session.commit()

    def make_conversation(self, first, second):
        low, high = Conversation.pair_ids(self.ids[first], self.ids[second])
        with self.app.app_context():
            conversation = Conversation(
                user_low_id=low, user_high_id=high,
                created_by_id=self.ids[first])
            conversation.participants.append(
                ConversationParticipant(user_id=low))
            conversation.participants.append(
                ConversationParticipant(user_id=high))
            db.session.add(conversation)
            db.session.commit()
            return conversation.id

    def add_message(self, conversation_id, sender, body='hello', at=None,
                    image=None, **fields):
        at = at or utcnow()
        with self.app.app_context():
            message = DirectMessage(
                conversation_id=conversation_id, sender_id=self.ids[sender],
                body=body, created_at=at, **fields)
            if image is not None:
                message.image = DirectMessageImage(
                    mime='image/png', width=40, height=30, data=image)
            db.session.add(message)
            conversation = db.session.get(Conversation, conversation_id)
            if (conversation.last_message_at is None
                    or conversation.last_message_at < at):
                conversation.last_message_at = at
            db.session.commit()
            return message.id

    def add_report(self, message_id, reporter='snitch', status='open'):
        with self.app.app_context():
            db.session.add(MessageReport(
                message_id=message_id, reporter_id=self.ids[reporter],
                reason='spam', status=status))
            db.session.commit()

    def column(self, model, key, name):
        with self.app.app_context():
            return getattr(db.session.get(model, key), name)

    def count(self, model):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model))

    # Driving the API

    def send(self, method, url, user=None, **kwargs):
        headers = {}
        if user is not None:
            headers['Authorization'] = f'Bearer {self.tokens[user]}'
        response = getattr(self.client, method)(url, headers=headers,
                                                **kwargs)
        if response.is_json:
            self.seen.append(response.get_data(as_text=True))
        return response

    def thread_url(self, conversation_id):
        return f'/api/conversations/{conversation_id}/messages'

    def start(self, user, **body):
        return self.send('post', '/api/conversations', user, json=body)

    def read(self, user, conversation_id, **query):
        return self.send('get', self.thread_url(conversation_id), user,
                         query_string=query)

    def say(self, user, conversation_id, **body):
        return self.send('post', self.thread_url(conversation_id), user,
                         json=body)

    def unsend(self, user, conversation_id, message_id):
        return self.send(
            'delete', f'{self.thread_url(conversation_id)}/{message_id}',
            user)

    def image(self, user, message_id):
        return self.send('get', f'/api/messages/{message_id}/image', user)

    def assertError(self, response, status, message=None):
        self.assertEqual(response.status_code, status)
        payload = response.get_json()
        self.assertEqual(payload['error'], HTTP_STATUS_CODES[status])
        if message is not None:
            self.assertEqual(payload['message'], message)

    def assertAware(self, value):
        moment = datetime.fromisoformat(value)
        self.assertEqual(moment.utcoffset(), timedelta(0))


class AuthenticationTest(DmApiCase):
    def test_every_endpoint_answers_401_without_a_valid_token(self):
        cid = self.make_conversation('alice', 'bob')
        mid = self.add_message(cid, 'alice', image=png_bytes())
        endpoints = [
            ('get', '/api/conversations'),
            ('post', '/api/conversations'),
            ('get', self.thread_url(cid)),
            ('post', self.thread_url(cid)),
            ('delete', f'{self.thread_url(cid)}/{mid}'),
            ('post', '/api/users/bob/block'),
            ('delete', '/api/users/bob/block'),
            ('get', f'/api/messages/{mid}/image')]
        for method, url in endpoints:
            with self.subTest(method=method, url=url):
                response = self.send(method, url)
                self.assertError(response, 401)
                self.assertEqual(response.get_json(),
                                 {'error': 'Unauthorized'})
                bad = getattr(self.client, method)(
                    url, headers={'Authorization': 'Bearer nope'})
                self.assertEqual(bad.status_code, 401)
                self.assertEqual(bad.get_json(), {'error': 'Unauthorized'})
        self.assertEqual(self.count(DirectMessage), 1)
        self.assertEqual(self.count(UserBlock), 0)

    def test_the_route_names_are_the_contract(self):
        with self.app.test_request_context():
            self.assertEqual(url_for('api.get_conversations'),
                             '/api/conversations')
            self.assertEqual(
                url_for('api.get_conversation_messages', conversation_id=4),
                '/api/conversations/4/messages')
            self.assertEqual(url_for('api.get_message_image', message_id=9),
                             '/api/messages/9/image')


class ListConversationsTest(DmApiCase):
    def make_four(self):
        base = ago(hours=1)
        bob = self.make_conversation('alice', 'bob')
        self.add_message(bob, 'bob', 'first', base)
        self.add_message(bob, 'bob', 'x' * 1000, base + timedelta(minutes=1))
        carol = self.make_conversation('alice', 'carol')
        self.add_message(carol, 'alice', '', base + timedelta(minutes=2),
                         gif_url=GIF)
        erin = self.make_conversation('alice', 'erin')
        self.add_message(erin, 'erin', '', base + timedelta(minutes=3),
                         image=png_bytes())
        frank = self.make_conversation('alice', 'frank')
        self.add_message(frank, 'frank', 'oops', base + timedelta(minutes=4),
                         deleted_at=base + timedelta(minutes=5))
        return {'bob': bob, 'carol': carol, 'erin': erin, 'frank': frank}

    def test_items_are_newest_first_with_the_documented_shape(self):
        cids = self.make_four()
        response = self.send('get', '/api/conversations', 'alice')
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(set(payload), {'items', '_meta', '_links'})
        items = payload['items']
        self.assertEqual([item['id'] for item in items],
                         [cids['frank'], cids['erin'], cids['carol'],
                          cids['bob']])
        for item in items:
            self.assertEqual(set(item), CONVERSATION_KEYS)
            self.assertEqual(set(item['last_message']), LAST_MESSAGE_KEYS)
            self.assertEqual(set(item['with']), {'id', 'username'})
            self.assertAware(item['last_message_at'])
            self.assertAware(item['last_message']['sent_at'])
        frank, erin, carol, bob = items
        self.assertEqual(bob['with'],
                         {'id': self.ids['bob'], 'username': 'bob'})
        self.assertEqual(bob['last_message']['preview'], 'x' * 1000)
        self.assertEqual(bob['unread_count'], 2)
        self.assertFalse(bob['last_message']['mine'])
        self.assertEqual(carol['last_message']['preview'], 'GIF')
        self.assertTrue(carol['last_message']['mine'])
        self.assertEqual(carol['unread_count'], 0)
        self.assertEqual(erin['last_message']['preview'], 'Image')
        self.assertEqual(erin['unread_count'], 1)
        self.assertIsNone(frank['last_message']['preview'])
        self.assertTrue(frank['last_message']['deleted'])
        self.assertEqual(frank['unread_count'], 0)
        self.assertFalse(bob['last_message']['deleted'])

    def test_the_envelope_pages_and_clamps(self):
        self.make_four()
        payload = self.send('get', '/api/conversations?per_page=2',
                            'alice').get_json()
        self.assertEqual(payload['_meta'], {
            'page': 1, 'per_page': 2, 'total_pages': 2, 'total_items': 4})
        self.assertEqual(len(payload['items']), 2)
        self.assertIsNone(payload['_links']['prev'])
        self.assertEqual(query_of(payload['_links']['self']),
                         {'page': '1', 'per_page': '2'})
        self.assertEqual(query_of(payload['_links']['next']),
                         {'page': '2', 'per_page': '2'})
        second = self.send('get', '/api/conversations?page=2&per_page=2',
                           'alice').get_json()
        self.assertEqual(len(second['items']), 2)
        self.assertIsNone(second['_links']['next'])
        self.assertEqual(query_of(second['_links']['prev']),
                         {'page': '1', 'per_page': '2'})
        self.assertNotEqual(second['items'][0]['id'],
                            payload['items'][0]['id'])
        default = self.send('get', '/api/conversations', 'alice').get_json()
        self.assertEqual(default['_meta']['per_page'], 10)
        capped = self.send('get', '/api/conversations?per_page=1000',
                           'alice').get_json()
        self.assertEqual(capped['_meta']['per_page'], 100)
        floor = self.send('get', '/api/conversations?per_page=0&page=0',
                          'alice').get_json()
        self.assertEqual(floor['_meta']['per_page'], 1)
        self.assertEqual(floor['_meta']['page'], 1)
        past = self.send('get', '/api/conversations?page=9', 'alice')
        self.assertEqual(past.status_code, 200)
        self.assertEqual(past.get_json()['items'], [])

    def test_a_non_numeric_page_or_per_page_falls_back_to_the_defaults(self):
        self.make_four()
        url = '/api/conversations?page=abc&per_page=many'
        payload = self.send('get', url, 'alice').get_json()
        self.assertEqual(payload['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 1, 'total_items': 4})
        self.assertEqual(len(payload['items']), 4)

    def test_an_empty_list_is_an_empty_envelope(self):
        payload = self.send('get', '/api/conversations', 'carol').get_json()
        self.assertEqual(payload['items'], [])
        self.assertEqual(payload['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 0, 'total_items': 0})
        self.assertIsNone(payload['_links']['next'])
        self.assertIsNone(payload['_links']['prev'])

    def test_a_conversation_without_messages_is_not_listed(self):
        self.make_conversation('alice', 'bob')
        self.assertEqual(
            self.send('get', '/api/conversations',
                      'alice').get_json()['items'], [])

    def test_the_blocker_loses_the_conversation_and_the_blocked_keeps_it(
            self):
        cid = self.make_conversation('alice', 'bob')
        self.add_message(cid, 'bob', 'hi')
        self.block('alice', 'bob')
        mine = self.send('get', '/api/conversations', 'alice').get_json()
        self.assertEqual(mine['items'], [])
        theirs = self.send('get', '/api/conversations', 'bob').get_json()
        self.assertEqual([item['id'] for item in theirs['items']], [cid])

    def test_the_list_is_the_viewers_own(self):
        cid = self.make_conversation('alice', 'bob')
        self.add_message(cid, 'bob', 'hi')
        for name in ('carol', 'admin'):
            self.assertEqual(
                self.send('get', '/api/conversations',
                          name).get_json()['items'], [])


class StartConversationTest(DmApiCase):
    def test_a_new_conversation_is_201_and_an_existing_one_200(self):
        response = self.start('alice', username='bob')
        self.assertEqual(response.status_code, 201)
        item = response.get_json()
        self.assertEqual(set(item), CONVERSATION_KEYS)
        self.assertEqual(item['with'],
                         {'id': self.ids['bob'], 'username': 'bob'})
        self.assertIsNone(item['last_message'])
        self.assertEqual(item['unread_count'], 0)
        self.assertIsNone(item['last_message_at'])
        self.assertEqual(self.count(Conversation), 1)
        again = self.start('alice', username='bob')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()['id'], item['id'])
        other_side = self.start('bob', username='alice')
        self.assertEqual(other_side.status_code, 200)
        self.assertEqual(other_side.get_json()['id'], item['id'])
        self.assertEqual(other_side.get_json()['with']['username'], 'alice')
        self.assertEqual(self.count(Conversation), 1)

    def test_an_existing_conversation_comes_back_with_its_last_message(self):
        cid = self.make_conversation('alice', 'bob')
        self.add_message(cid, 'bob', 'are you there')
        item = self.start('alice', username='bob').get_json()
        self.assertEqual(item['id'], cid)
        self.assertEqual(item['last_message']['preview'], 'are you there')
        self.assertEqual(item['unread_count'], 1)
        self.assertAware(item['last_message_at'])

    def test_an_unknown_username_is_404(self):
        response = self.start('alice', username='nobody')
        self.assertError(response, 404)
        self.assertEqual(self.count(Conversation), 0)

    def test_every_refusal_is_the_same_generic_403(self):
        self.set_privacy('carol', 'nobody')
        self.block('alice', 'frank')
        self.block('erin', 'alice')
        refused = [
            ('alice', 'dave'),
            ('dave', 'alice'),
            ('alice', 'snitch'),
            ('alice', 'carol'),
            ('alice', 'frank'),
            ('frank', 'alice'),
            ('alice', 'erin'),
            ('alice', 'alice')]
        for sender, name in refused:
            with self.subTest(sender=sender, to=name):
                response = self.start(sender, username=name)
                self.assertError(response, 403, GENERIC)
                self.assertEqual(response.get_json(), {
                    'error': 'Forbidden', 'message': GENERIC})
        self.assertEqual(self.count(Conversation), 0)

    def test_the_conversation_limit_is_429_with_retry_after(self):
        existing = self.make_conversation('alice', 'bob')
        for number in range(rules.RATE_CONVERSATIONS):
            self.add_user(f'other{number}')
            self.make_conversation('alice', f'other{number}')
        response = self.start('alice', username='carol')
        self.assertError(response, 429, 'Slow down')
        wait = int(response.headers['Retry-After'])
        self.assertTrue(
            1 <= wait <= rules.RATE_CONVERSATIONS_WINDOW_HOURS * 3600)
        self.assertEqual(self.start('alice', username='bob').get_json()['id'],
                         existing)

    def test_a_body_that_is_not_a_json_object_is_400(self):
        for kwargs in NOT_OBJECTS:
            with self.subTest(kwargs=kwargs):
                response = self.send('post', '/api/conversations', 'alice',
                                     **kwargs)
                self.assertError(response, 400,
                                 'the body must be a JSON object')
        self.assertEqual(self.count(Conversation), 0)

    def test_a_missing_or_non_text_username_is_400(self):
        for body in ({}, {'username': 5}, {'username': ''},
                     {'username': None}, {'username': ['bob']}):
            with self.subTest(body=body):
                self.assertError(self.start('alice', **body), 400)


class ReadThreadTest(DmApiCase):
    def test_unknown_conversations_are_404(self):
        for cid in UNKNOWN_IDS:
            with self.subTest(cid=cid):
                self.assertError(self.read('alice', cid), 404,
                                 'This conversation does not exist.')

    def test_a_non_participant_including_an_admin_is_403(self):
        cid = self.make_conversation('alice', 'bob')
        self.add_message(cid, 'bob', 'private')
        for name in ('carol', 'admin'):
            with self.subTest(name=name):
                response = self.read(name, cid)
                self.assertError(response, 403,
                                 'You are not part of this conversation.')
                self.assertEqual(set(response.get_json()),
                                 {'error', 'message'})

    def test_a_non_numeric_page_falls_back_to_the_first(self):
        cid = self.make_conversation('alice', 'bob')
        ids = [self.add_message(cid, 'bob', f'm{number}')
               for number in range(3)]
        payload = self.read('alice', cid, page='abc').get_json()
        self.assertEqual(payload['_meta']['page'], 1)
        self.assertEqual([item['id'] for item in payload['items']],
                         ids[::-1])

    def test_page_two_of_a_51_message_thread_has_one_item(self):
        cid = self.make_conversation('alice', 'bob')
        base = ago(hours=1)
        ids = [self.add_message(cid, 'bob', f'm{number}',
                                base + timedelta(seconds=number))
               for number in range(51)]
        first = self.read('alice', cid).get_json()
        self.assertEqual(len(first['items']), 50)
        self.assertEqual([item['id'] for item in first['items']],
                         ids[:0:-1])
        self.assertEqual(first['_meta'], {
            'page': 1, 'per_page': 50, 'total_pages': 2, 'total_items': 51})
        self.assertEqual(query_of(first['_links']['next']), {'page': '2'})
        self.assertTrue(first['_links']['next'].startswith(
            f'/api/conversations/{cid}/messages'))
        self.assertIsNone(first['_links']['prev'])
        second = self.read('alice', cid, page=2).get_json()
        self.assertEqual([item['id'] for item in second['items']], [ids[0]])
        self.assertEqual(second['_meta']['page'], 2)
        self.assertIsNone(second['_links']['next'])
        self.assertEqual(query_of(second['_links']['prev']), {'page': '1'})
        past = self.read('alice', cid, page=3)
        self.assertEqual(past.status_code, 200)
        self.assertEqual(past.get_json()['items'], [])

    def test_an_item_has_the_documented_shape(self):
        cid = self.make_conversation('alice', 'bob')
        text = self.add_message(cid, 'bob', 'hello there')
        gif = self.add_message(cid, 'alice', '', gif_url=GIF)
        picture = self.add_message(cid, 'bob', '', image=png_bytes())
        items = {item['id']: item for item in
                 self.read('alice', cid).get_json()['items']}
        for item in items.values():
            self.assertEqual(set(item), MESSAGE_KEYS)
            self.assertEqual(item['conversation_id'], cid)
            self.assertAware(item['sent_at'])
            self.assertFalse(item['deleted'])
        self.assertEqual(items[text]['body'], 'hello there')
        self.assertEqual(items[text]['sender'],
                         {'id': self.ids['bob'], 'username': 'bob'})
        self.assertFalse(items[text]['mine'])
        self.assertIsNone(items[text]['gif_url'])
        self.assertIsNone(items[text]['image_url'])
        self.assertEqual(items[gif]['gif_url'], GIF)
        self.assertEqual(items[gif]['sender']['username'], 'alice')
        self.assertTrue(items[gif]['mine'])
        self.assertEqual(items[picture]['image_url'],
                         f'/api/messages/{picture}/image')
        self.assertIsNone(items[picture]['gif_url'])

    def test_reading_marks_seen_and_the_senders_item_then_shows_it(self):
        cid = self.make_conversation('alice', 'bob')
        base = ago(minutes=30)
        sent = self.add_message(cid, 'alice', 'from alice', base)
        incoming = self.add_message(cid, 'bob', 'from bob',
                                    base + timedelta(minutes=1))
        before = {item['id']: item for item in
                  self.read('alice', cid).get_json()['items']}
        self.assertIsNone(before[sent]['seen_at'])
        self.assertIsNone(before[incoming]['seen_at'])
        self.assertIsNotNone(self.column(DirectMessage, incoming, 'seen_at'))
        self.assertIsNone(self.column(DirectMessage, sent, 'seen_at'))
        theirs = {item['id']: item for item in
                  self.read('bob', cid).get_json()['items']}
        self.assertIsNone(theirs[sent]['seen_at'])
        self.assertFalse(theirs[sent]['mine'])
        self.assertAware(theirs[incoming]['seen_at'])
        after = {item['id']: item for item in
                 self.read('alice', cid).get_json()['items']}
        self.assertAware(after[sent]['seen_at'])
        self.assertIsNone(after[incoming]['seen_at'])
        listing = self.send('get', '/api/conversations',
                            'alice').get_json()['items']
        self.assertEqual(listing[0]['unread_count'], 0)

    def test_an_unsent_message_carries_no_content(self):
        cid = self.make_conversation('alice', 'bob')
        gone = {'deleted_at': utcnow(), 'deleted_by_id': self.ids['bob']}
        text = self.add_message(cid, 'bob', 'secret words', **gone)
        gif = self.add_message(cid, 'bob', '', gif_url=GIF, **gone)
        picture = self.add_message(cid, 'bob', 'secret picture',
                                   image=png_bytes(), **gone)
        response = self.read('alice', cid)
        items = {item['id']: item for item in response.get_json()['items']}
        self.assertEqual(set(items), {text, gif, picture})
        for item in items.values():
            self.assertEqual(set(item), MESSAGE_KEYS)
            self.assertTrue(item['deleted'])
            self.assertIsNone(item['body'])
            self.assertIsNone(item['gif_url'])
            self.assertIsNone(item['image_url'])
        raw = response.get_data(as_text=True)
        for hidden in ('secret words', 'secret picture', GIF):
            self.assertNotIn(hidden, raw)

    def test_the_blockers_thread_is_404_and_the_blocked_user_still_reads(
            self):
        cid = self.make_conversation('alice', 'bob')
        message = self.add_message(cid, 'bob', 'still here')
        self.block('alice', 'bob')
        self.assertError(self.read('alice', cid), 404)
        response = self.read('bob', cid)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in
                          response.get_json()['items']], [message])


class SendMessageTest(DmApiCase):
    def test_a_json_message_is_201_with_the_item(self):
        cid = self.make_conversation('alice', 'bob')
        response = self.say('alice', cid, body='  hi bob  ')
        self.assertEqual(response.status_code, 201)
        item = response.get_json()
        self.assertEqual(set(item), MESSAGE_KEYS)
        self.assertEqual(item['body'], 'hi bob')
        self.assertEqual(item['conversation_id'], cid)
        self.assertEqual(item['sender'],
                         {'id': self.ids['alice'], 'username': 'alice'})
        self.assertTrue(item['mine'])
        self.assertFalse(item['deleted'])
        self.assertIsNone(item['gif_url'])
        self.assertIsNone(item['image_url'])
        self.assertIsNone(item['seen_at'])
        self.assertAware(item['sent_at'])
        self.assertEqual(self.column(DirectMessage, item['id'], 'body'),
                         'hi bob')
        theirs = self.read('bob', cid).get_json()['items']
        self.assertEqual([entry['id'] for entry in theirs], [item['id']])

    def test_a_gif_works_with_no_giphy_key_configured(self):
        self.assertFalse(self.app.config['GIPHY_API_KEY'])
        cid = self.make_conversation('alice', 'bob')
        plain = self.say('alice', cid, body='no gif here')
        self.assertEqual(plain.status_code, 201)
        gif = self.say('alice', cid, gif_url=GIF)
        self.assertEqual(gif.status_code, 201)
        self.assertEqual(gif.get_json()['gif_url'], GIF)
        self.assertEqual(gif.get_json()['body'], '')
        both = self.say('bob', cid, body='look', gif_url=GIF)
        self.assertEqual(both.status_code, 201)
        self.assertEqual(both.get_json()['body'], 'look')
        self.assertEqual(both.get_json()['gif_url'], GIF)

    def test_bad_input_is_400(self):
        cid = self.make_conversation('alice', 'bob')
        cases = [
            ({}, 'Write a message, or choose a GIF or an image.'),
            ({'body': '   '}, 'Write a message, or choose a GIF or an image.'),
            ({'body': 'y' * (rules.BODY_MAX + 1)},
             'The message can be at most 1000 characters.'),
            ({'body': 5}, 'The message must be text.'),
            ({'body': 'hi', 'gif_url': 'https://example.com/a.gif'},
             'Choose a GIF from GIPHY.'),
            ({'body': 'hi', 'gif_url': 7}, 'Choose a GIF from GIPHY.')]
        for body, message in cases:
            with self.subTest(body=body):
                self.assertError(self.say('alice', cid, **body), 400,
                                 message)
        edge = self.say('alice', cid, body='y' * rules.BODY_MAX)
        self.assertEqual(edge.status_code, 201)
        self.assertEqual(self.count(DirectMessage), 1)

    def test_a_body_that_is_not_a_json_object_is_400(self):
        cid = self.make_conversation('alice', 'bob')
        for kwargs in NOT_OBJECTS:
            with self.subTest(kwargs=kwargs):
                response = self.send('post', self.thread_url(cid), 'alice',
                                     **kwargs)
                self.assertError(response, 400,
                                 'the body must be a JSON object')
        self.assertEqual(self.count(DirectMessage), 0)

    def test_unknown_conversations_are_404(self):
        for cid in UNKNOWN_IDS:
            with self.subTest(cid=cid):
                self.assertError(self.say('alice', cid, body='hi'), 404)

    def test_a_non_participant_including_an_admin_is_403(self):
        cid = self.make_conversation('alice', 'bob')
        for name in ('carol', 'admin'):
            with self.subTest(name=name):
                self.assertError(self.say(name, cid, body='hi'), 403)
        self.assertEqual(self.count(DirectMessage), 0)

    def test_the_blocked_user_gets_the_generic_403_and_the_blocker_a_404(
            self):
        cid = self.make_conversation('alice', 'bob')
        self.block('alice', 'bob')
        self.assertError(self.say('bob', cid, body='hi'), 403, GENERIC)
        self.assertError(self.say('alice', cid, body='hi'), 404)
        self.assertEqual(self.count(DirectMessage), 0)

    def test_every_other_refusal_is_the_same_generic_403(self):
        cid = self.make_conversation('alice', 'bob')
        self.set_privacy('bob', 'nobody')
        first = self.say('alice', cid, body='hi')
        self.assertError(first, 403, GENERIC)
        self.set_privacy('bob', 'follow_back')
        self.unfollow('bob', 'alice')
        second = self.say('alice', cid, body='hi')
        self.assertEqual(second.status_code, 403)
        self.assertEqual(second.get_json(), first.get_json())
        self.assertEqual(self.count(DirectMessage), 0)

    def test_the_message_limit_is_429_with_retry_after(self):
        cid = self.make_conversation('alice', 'bob')
        for _ in range(rules.RATE_MESSAGES):
            self.add_message(cid, 'alice', 'spam', ago(seconds=10))
        response = self.say('alice', cid, body='one too many')
        self.assertError(response, 429, 'Slow down')
        wait = int(response.headers['Retry-After'])
        self.assertTrue(1 <= wait <= rules.RATE_MESSAGES_WINDOW_SECONDS)
        self.assertEqual(self.count(DirectMessage), rules.RATE_MESSAGES)
        refused = self.say('carol', cid, body='hi')
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn('Retry-After', refused.headers)

    def test_a_multipart_image_is_stored_and_served(self):
        cid = self.make_conversation('alice', 'bob')
        response = self.send(
            'post', self.thread_url(cid), 'alice',
            data={'body': 'look at this',
                  'image': (io.BytesIO(png_bytes()), 'photo.png')})
        self.assertEqual(response.status_code, 201)
        item = response.get_json()
        self.assertEqual(item['body'], 'look at this')
        self.assertEqual(item['image_url'],
                         '/api/messages/%d/image' % item['id'])
        self.assertIsNone(item['gif_url'])
        self.assertEqual(self.column(DirectMessageImage, item['id'], 'mime'),
                         'image/png')
        for name in ('alice', 'bob'):
            with self.subTest(name=name):
                served = self.image(name, item['id'])
                self.assertEqual(served.status_code, 200)
                self.assertEqual(served.mimetype, 'image/png')
                self.assertEqual(served.headers['Cache-Control'],
                                 'private, no-store')
                self.assertEqual(served.headers['X-Content-Type-Options'],
                                 'nosniff')
                picture = Image.open(io.BytesIO(served.data))
                self.assertEqual(picture.format, 'PNG')
                self.assertEqual(picture.size, (40, 30))
        listed = self.send('get', '/api/conversations',
                           'bob').get_json()['items'][0]
        self.assertEqual(listed['last_message']['preview'], 'look at this')

    def test_an_image_alone_and_text_alone_both_work_as_multipart(self):
        cid = self.make_conversation('alice', 'bob')
        alone = self.send(
            'post', self.thread_url(cid), 'alice',
            data={'image': (io.BytesIO(png_bytes()), 'photo.png')})
        self.assertEqual(alone.status_code, 201)
        self.assertEqual(alone.get_json()['body'], '')
        self.assertIsNotNone(alone.get_json()['image_url'])
        listed = self.send('get', '/api/conversations',
                           'alice').get_json()['items'][0]
        self.assertEqual(listed['last_message']['preview'], 'Image')
        text = self.send('post', self.thread_url(cid), 'alice',
                         data={'body': 'just words', 'gif_url': ''},
                         content_type='multipart/form-data')
        self.assertEqual(text.status_code, 201)
        self.assertIsNone(text.get_json()['image_url'])
        self.assertIsNone(text.get_json()['gif_url'])

    def test_a_gif_and_an_image_together_are_400(self):
        cid = self.make_conversation('alice', 'bob')
        response = self.send(
            'post', self.thread_url(cid), 'alice',
            data={'gif_url': GIF,
                  'image': (io.BytesIO(png_bytes()), 'photo.png')})
        self.assertError(response, 400,
                         'Send either a GIF or an image, not both.')
        self.assertEqual(self.count(DirectMessage), 0)

    def test_a_file_that_is_not_an_image_is_400(self):
        cid = self.make_conversation('alice', 'bob')
        response = self.send(
            'post', self.thread_url(cid), 'alice',
            data={'body': 'hi',
                  'image': (io.BytesIO(b'definitely not a png'), 'a.png')})
        self.assertError(response, 400, 'Upload a JPEG or PNG image.')
        self.assertEqual(self.count(DirectMessage), 0)

    def test_an_image_over_5_mb_is_413(self):
        cid = self.make_conversation('alice', 'bob')
        over = b'0' * (rules.IMAGE_MAX_BYTES + 1)
        response = self.send(
            'post', self.thread_url(cid), 'alice',
            data={'image': (io.BytesIO(over), 'big.png')})
        self.assertError(response, 413,
                         'The image is too large. The limit is 5 MB.')
        self.assertEqual(self.count(DirectMessage), 0)

    def test_a_6_mb_upload_is_413(self):
        cid = self.make_conversation('alice', 'bob')
        huge = b'0' * (6 * 1024 * 1024)
        response = self.send(
            'post', self.thread_url(cid), 'alice',
            data={'image': (io.BytesIO(huge), 'huge.png')})
        self.assertError(response, 413)
        self.assertEqual(self.count(DirectMessage), 0)

    def test_a_refused_sender_is_not_asked_to_upload(self):
        cid = self.make_conversation('alice', 'bob')
        self.block('alice', 'bob')
        response = self.send(
            'post', self.thread_url(cid), 'bob',
            data={'image': (io.BytesIO(b'not an image at all'), 'a.png')})
        self.assertError(response, 403, GENERIC)

    def test_a_refused_sender_with_a_non_object_body_gets_the_generic_403(
            self):
        cid = self.make_conversation('alice', 'bob')
        self.block('alice', 'bob')
        for kwargs in NOT_OBJECTS:
            with self.subTest(kwargs=kwargs):
                response = self.send('post', self.thread_url(cid), 'bob',
                                     **kwargs)
                self.assertError(response, 403, GENERIC)
        self.assertEqual(self.count(DirectMessage), 0)

    def test_a_refused_sender_with_an_oversized_upload_gets_the_generic_403(
            self):
        cid = self.make_conversation('alice', 'bob')
        self.set_privacy('alice', 'nobody')
        huge = b'0' * (6 * 1024 * 1024)
        response = self.send(
            'post', self.thread_url(cid), 'bob',
            data={'image': (io.BytesIO(huge), 'huge.png')})
        self.assertError(response, 403, GENERIC)
        self.assertEqual(self.count(DirectMessage), 0)


class UnsendMessageTest(DmApiCase):
    def test_the_sender_unsends_and_gets_the_tombstone(self):
        cid = self.make_conversation('alice', 'bob')
        mid = self.add_message(cid, 'alice', 'oops', image=png_bytes())
        response = self.unsend('alice', cid, mid)
        self.assertEqual(response.status_code, 200)
        item = response.get_json()
        self.assertEqual(set(item), MESSAGE_KEYS)
        self.assertEqual(item['id'], mid)
        self.assertTrue(item['deleted'])
        self.assertTrue(item['mine'])
        self.assertIsNone(item['body'])
        self.assertIsNone(item['gif_url'])
        self.assertIsNone(item['image_url'])
        self.assertIsNotNone(self.column(DirectMessage, mid, 'deleted_at'))
        thread = self.read('bob', cid).get_json()['items']
        self.assertTrue(thread[0]['deleted'])
        self.assertIsNone(thread[0]['body'])
        self.assertEqual(self.image('bob', mid).status_code, 404)

    def test_unsending_twice_or_after_ten_minutes_is_409(self):
        cid = self.make_conversation('alice', 'bob')
        mid = self.add_message(cid, 'alice', 'oops')
        self.assertEqual(self.unsend('alice', cid, mid).status_code, 200)
        self.assertError(self.unsend('alice', cid, mid), 409,
                         'This message was already unsent.')
        old = self.add_message(cid, 'alice', 'long ago', ago(minutes=11))
        self.assertError(
            self.unsend('alice', cid, old), 409,
            'A message can only be unsent within 10 minutes.')
        self.assertIsNone(self.column(DirectMessage, old, 'deleted_at'))

    def test_only_the_sender_may_unsend(self):
        cid = self.make_conversation('alice', 'bob')
        mid = self.add_message(cid, 'alice', 'mine')
        self.assertError(self.unsend('bob', cid, mid), 403)
        for name in ('carol', 'admin'):
            with self.subTest(name=name):
                self.assertError(self.unsend(name, cid, mid), 403)
        self.assertIsNone(self.column(DirectMessage, mid, 'deleted_at'))

    def test_unknown_ids_are_404(self):
        cid = self.make_conversation('alice', 'bob')
        for mid in UNKNOWN_IDS:
            with self.subTest(mid=mid):
                self.assertError(self.unsend('alice', cid, mid), 404,
                                 'This message does not exist.')
            with self.subTest(cid=mid):
                self.assertError(self.unsend('alice', mid, 1), 404)

    def test_a_message_of_another_conversation_is_404(self):
        cid = self.make_conversation('alice', 'bob')
        other = self.make_conversation('alice', 'carol')
        mid = self.add_message(other, 'alice', 'elsewhere')
        self.assertError(self.unsend('alice', cid, mid), 404)
        self.assertIsNone(self.column(DirectMessage, mid, 'deleted_at'))

    def test_the_blockers_hidden_thread_is_404(self):
        cid = self.make_conversation('alice', 'bob')
        mid = self.add_message(cid, 'alice', 'mine')
        self.block('alice', 'bob')
        self.assertError(self.unsend('alice', cid, mid), 404)


class BlockEndpointsTest(DmApiCase):
    def test_block_and_unblock_answer_the_new_state(self):
        blocked = self.send('post', '/api/users/bob/block', 'alice')
        self.assertEqual(blocked.status_code, 200)
        self.assertEqual(blocked.get_json(), {'blocked': True})
        self.assertEqual(self.count(UserBlock), 1)
        again = self.send('post', '/api/users/bob/block', 'alice')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json(), {'blocked': True})
        self.assertEqual(self.count(UserBlock), 1)
        unblocked = self.send('delete', '/api/users/bob/block', 'alice')
        self.assertEqual(unblocked.status_code, 200)
        self.assertEqual(unblocked.get_json(), {'blocked': False})
        self.assertEqual(self.count(UserBlock), 0)
        twice = self.send('delete', '/api/users/bob/block', 'alice')
        self.assertEqual(twice.status_code, 200)
        self.assertEqual(twice.get_json(), {'blocked': False})

    def test_a_self_block_is_400(self):
        response = self.send('post', '/api/users/alice/block', 'alice')
        self.assertError(response, 400, 'You cannot block yourself.')
        self.assertEqual(self.count(UserBlock), 0)

    def test_an_unknown_username_is_404(self):
        for method in ('post', 'delete'):
            with self.subTest(method=method):
                response = self.send(method, '/api/users/nobody/block',
                                     'alice')
                self.assertError(response, 404)

    def test_a_block_hides_the_thread_for_the_blocker_only(self):
        cid = self.make_conversation('alice', 'bob')
        self.add_message(cid, 'bob', 'hi')
        self.send('post', '/api/users/bob/block', 'alice')
        self.assertError(self.read('alice', cid), 404)
        self.assertEqual(self.send('get', '/api/conversations',
                                   'alice').get_json()['items'], [])
        self.assertEqual(self.read('bob', cid).status_code, 200)
        self.assertError(self.say('bob', cid, body='hello?'), 403, GENERIC)
        self.assertError(self.start('bob', username='alice'), 403, GENERIC)
        self.send('delete', '/api/users/bob/block', 'alice')
        self.assertEqual(self.read('alice', cid).status_code, 200)
        self.assertEqual(self.say('bob', cid, body='hello').status_code, 201)

    def test_a_block_does_not_touch_the_follows(self):
        self.send('post', '/api/users/bob/block', 'alice')
        with self.app.app_context():
            alice = db.session.get(User, self.ids['alice'])
            bob = db.session.get(User, self.ids['bob'])
            self.assertTrue(alice.is_following(bob))
            self.assertTrue(bob.is_following(alice))


class MessageImageTest(DmApiCase):
    def make_picture(self):
        cid = self.make_conversation('alice', 'bob')
        return cid, self.add_message(cid, 'alice', 'look',
                                     image=png_bytes())

    def test_the_participants_get_the_bytes_with_the_headers(self):
        _, mid = self.make_picture()
        for name in ('alice', 'bob'):
            with self.subTest(name=name):
                response = self.image(name, mid)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, png_bytes())
                self.assertEqual(response.mimetype, 'image/png')
                self.assertEqual(response.headers['Cache-Control'],
                                 'private, no-store')
                self.assertEqual(response.headers['X-Content-Type-Options'],
                                 'nosniff')

    def test_a_non_participant_including_an_admin_is_403(self):
        _, mid = self.make_picture()
        for name in ('carol', 'admin'):
            with self.subTest(name=name):
                response = self.image(name, mid)
                self.assertError(response, 403, 'You cannot see this image.')
                self.assertEqual(response.mimetype, 'application/json')

    def test_an_admin_may_open_the_image_of_a_reported_message(self):
        _, mid = self.make_picture()
        self.add_report(mid)
        self.assertEqual(self.image('admin', mid).status_code, 200)
        self.assertError(self.image('carol', mid), 403)

    def test_a_missing_image_or_message_is_404(self):
        cid = self.make_conversation('alice', 'bob')
        plain = self.add_message(cid, 'alice', 'no picture')
        for mid in (plain,) + UNKNOWN_IDS:
            with self.subTest(mid=mid):
                self.assertError(self.image('alice', mid), 404)

    def test_the_blockers_view_is_404_and_the_blocked_still_sees_it(self):
        _, mid = self.make_picture()
        self.block('bob', 'alice')
        self.assertError(self.image('bob', mid), 404)
        self.assertEqual(self.image('alice', mid).status_code, 200)


class PrivacyTest(DmApiCase):
    def test_no_response_names_a_reporter(self):
        cid = self.make_conversation('alice', 'bob')
        base = ago(minutes=5)
        mine = self.add_message(cid, 'alice', 'plain words', base)
        picture = self.add_message(cid, 'alice', '', base, image=png_bytes())
        self.add_report(mine)
        self.add_report(picture, reporter='carol', status='closed')
        self.add_report(picture)
        self.send('get', '/api/conversations', 'alice')
        self.send('get', '/api/conversations', 'bob')
        self.read('alice', cid)
        self.read('bob', cid)
        self.say('bob', cid, body='a reply')
        self.unsend('alice', cid, mine)
        self.send('post', '/api/users/bob/block', 'alice')
        self.send('delete', '/api/users/bob/block', 'alice')
        self.start('alice', username='bob')
        self.image('admin', picture)
        self.image('carol', picture)
        self.assertEqual(self.image('bob', picture).status_code, 200)
        self.assertGreaterEqual(len(self.seen), 9)
        for text in self.seen:
            self.assertNotIn('snitch', text)
            self.assertNotIn('reporter', text)
            self.assertNotIn('report', text.lower())


if __name__ == '__main__':
    unittest.main(verbosity=2)
