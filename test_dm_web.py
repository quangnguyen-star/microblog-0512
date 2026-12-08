#!/usr/bin/env python
from datetime import datetime, timedelta
from html import unescape
import io
import re
import unittest
from unittest import mock
from PIL import Image
import sqlalchemy as sa
from app import create_app, db
from app.messaging.rules import (
    BODY_MAX, IMAGE_MAX_BYTES, RATE_CONVERSATIONS, RATE_MESSAGES)
from app.models import (
    Conversation, ConversationParticipant, DirectMessage, DirectMessageImage,
    User, UserBlock)
from app.moderation import utcnow
from config import Config

GENERIC = "You can't message this user."
FORM_EXPIRED = 'The form has expired. Reload the page and try again.'
GIF_URL = 'https://media.giphy.com/media/abc123/giphy.gif'
PAGE_SIZE = 50


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GIPHY_API_KEY = None


def png_bytes():
    buffer = io.BytesIO()
    Image.new('RGB', (40, 30), (200, 30, 30)).save(buffer, 'PNG')
    return buffer.getvalue()


def has_testid(html, testid):
    return 'data-testid="%s"' % testid in html


def element_text(html, testid):
    """The text inside the element carrying the testid, None when absent."""
    match = re.search(
        r'<(\w+)[^>]*data-testid="%s"[^>]*>(.*?)</\1>' % re.escape(testid),
        html, re.S)
    if match is None:
        return None
    return unescape(re.sub(r'<[^>]+>', '', match.group(2))).strip()


def compose_text(html):
    """What the compose box holds; the first line break after the opening
    tag is not part of the value."""
    match = re.search(
        r'<textarea[^>]*data-testid="message-compose"[^>]*>(.*?)</textarea>',
        html, re.S)
    text = unescape(match.group(1))
    return text[2:] if text.startswith('\r\n') else text


def row_ids(html):
    return [int(row_id) for row_id in
            re.findall(r'data-testid="conversation-row-(\d+)"', html)]


def thread_ids(html):
    return [int(message_id) for message_id in
            re.findall(r'data-testid="message-(\d+)"', html)]


def pager_href(body, label):
    match = re.search(
        r'<a class="page-link" href="([^"]*)">\s*'
        r'(?:<span[^>]*>[^<]*</span>)?\s*%s' % label, body)
    return unescape(match.group(1)) if match else None


def back_link(html):
    """Where the 400 page for a refused form sends the user back to."""
    match = re.search(
        r'<a[^>]*href="([^"]*)"[^>]*data-testid="csrf-error-back"', html)
    return unescape(match.group(1)) if match else None


def badge(html):
    """The nav badge as (count, visible)."""
    match = re.search(
        r'<span id="message_count"[^>]*visibility:\s*(\w+)[^>]*>\s*(\d+)\s*'
        r'</span>', html)
    return int(match.group(2)), match.group(1) == 'visible'


def form_html(html, action):
    """What sits inside the form posting to `action`."""
    match = re.search(
        r'<form[^>]*action="%s"[^>]*>(.*?)</form>' % re.escape(action),
        html, re.S)
    return match.group(1)


def csrf_token(html):
    field = re.search(r'<input[^>]*name="csrf_token"[^>]*>', html)
    return re.search(r'value="([^"]+)"', field.group(0)).group(1)


class DmWebCase(unittest.TestCase):
    """alice and bob follow each other; carol follows nobody."""

    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.carol = self.make_user('carol')
        self.befriend(self.alice, self.bob)
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        self.carol_client = self.sign_in('carol')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_user(self, username, **fields):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com',
                        **fields)
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            return user.id

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def befriend(self, a_id, b_id):
        with self.app.app_context():
            a = db.session.get(User, a_id)
            b = db.session.get(User, b_id)
            a.follow(b)
            b.follow(a)
            db.session.commit()

    def follow(self, follower_id, followed_id):
        with self.app.app_context():
            db.session.get(User, follower_id).follow(
                db.session.get(User, followed_id))
            db.session.commit()

    def plant_block(self, blocker_id, blocked_id):
        with self.app.app_context():
            db.session.add(UserBlock(blocker_id=blocker_id,
                                     blocked_id=blocked_id))
            db.session.commit()

    def make_conversation(self, a_id, b_id, last_message_at=None):
        with self.app.app_context():
            low, high = Conversation.pair_ids(a_id, b_id)
            conversation = Conversation(
                user_low_id=low, user_high_id=high, created_by_id=a_id,
                last_message_at=last_message_at or utcnow())
            conversation.participants.append(
                ConversationParticipant(user_id=low))
            conversation.participants.append(
                ConversationParticipant(user_id=high))
            db.session.add(conversation)
            db.session.commit()
            return conversation.id

    def plant(self, cid, sender_id, body='hello', minutes_ago=1,
              created_at=None, **fields):
        with self.app.app_context():
            message = DirectMessage(
                conversation_id=cid, sender_id=sender_id, body=body,
                created_at=created_at
                or utcnow() - timedelta(minutes=minutes_ago), **fields)
            db.session.add(message)
            db.session.commit()
            return message.id

    def plant_many(self, cid, sender_id, count):
        started = utcnow() - timedelta(days=1)
        with self.app.app_context():
            rows = [DirectMessage(
                conversation_id=cid, sender_id=sender_id,
                body='message %03d' % n,
                created_at=started + timedelta(minutes=n))
                for n in range(count)]
            db.session.add_all(rows)
            db.session.commit()
            return [row.id for row in rows]

    def plant_image(self, message_id):
        with self.app.app_context():
            db.session.add(DirectMessageImage(
                message_id=message_id, mime='image/png', width=1, height=1,
                data=b'x'))
            db.session.commit()

    def message_count(self, cid):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(DirectMessage)
                .where(DirectMessage.conversation_id == cid))

    def message_row(self, message_id):
        with self.app.app_context():
            message = db.session.get(DirectMessage, message_id)
            return {'deleted': message.deleted_at is not None,
                    'seen': message.seen_at is not None}

    def cleared_at(self, cid, user_id):
        with self.app.app_context():
            return db.session.get(ConversationParticipant,
                                  (cid, user_id)).cleared_at

    def conversation_ids(self):
        with self.app.app_context():
            return list(db.session.scalars(
                sa.select(Conversation.id).order_by(Conversation.id)))

    def get(self, client, url, status=200):
        response = client.get(url)
        self.assertEqual(response.status_code, status)
        return response

    def get_html(self, client, url, status=200):
        return self.get(client, url, status).get_data(as_text=True)

    def send(self, client, cid, **data):
        return client.post('/messages/%d/send' % cid, data=data)


class MessagesPageCase(DmWebCase):
    def test_login_is_required(self):
        response = self.app.test_client().get('/messages')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_without_conversations_the_page_says_so(self):
        html = self.get_html(self.alice_client, '/messages')
        self.assertRegex(html, r'<h1>\s*Messages\s*</h1>')
        self.assertEqual(element_text(html, 'conversations-empty'),
                         'No conversations yet.')
        self.assertEqual(row_ids(html), [])

    def test_a_conversation_is_hidden_until_it_has_a_message(self):
        self.make_conversation(self.alice, self.bob)
        html = self.get_html(self.alice_client, '/messages')
        self.assertEqual(row_ids(html), [])
        self.assertTrue(has_testid(html, 'conversations-empty'))

    def test_rows_link_to_the_thread_and_come_newest_message_first(self):
        self.befriend(self.alice, self.carol)
        now = utcnow()
        older = self.make_conversation(
            self.alice, self.bob, now - timedelta(hours=2))
        self.plant(older, self.bob, 'older talk', minutes_ago=120)
        newer = self.make_conversation(
            self.alice, self.carol, now - timedelta(hours=1))
        self.plant(newer, self.carol, 'newer talk', minutes_ago=60)
        html = self.get_html(self.alice_client, '/messages')
        self.assertEqual(row_ids(html), [newer, older])
        self.assertRegex(
            html, r'<a[^>]*href="/messages/%d"[^>]*>\s*carol\s*</a>' % newer)
        self.assertRegex(
            html, r'<a[^>]*href="/messages/%d"[^>]*>\s*bob\s*</a>' % older)
        self.assertFalse(has_testid(html, 'conversations-empty'))

    def test_the_unread_count_shows_only_above_zero(self):
        self.befriend(self.alice, self.carol)
        unread = self.make_conversation(self.alice, self.bob)
        self.plant(unread, self.bob, 'one')
        self.plant(unread, self.bob, 'two')
        self.plant(unread, self.alice, 'mine, never counted')
        read = self.make_conversation(self.alice, self.carol)
        self.plant(read, self.carol, 'already read', seen_at=utcnow())
        html = self.get_html(self.alice_client, '/messages')
        self.assertEqual(
            element_text(html, 'conversation-unread-%d' % unread), '2')
        self.assertFalse(has_testid(html, 'conversation-unread-%d' % read))
        self.assertEqual(badge(html), (2, True))

    def test_the_preview_forms(self):
        for name in ('dave', 'erin', 'finn'):
            self.befriend(self.alice, self.make_user(name))
        with self.app.app_context():
            names = {user.username: user.id
                     for user in db.session.scalars(sa.select(User))}
        words = self.make_conversation(self.alice, self.bob)
        self.plant(words, self.bob, 'plain words')
        gif = self.make_conversation(self.alice, names['dave'])
        self.plant(gif, names['dave'], '', gif_url=GIF_URL)
        image = self.make_conversation(self.alice, names['erin'])
        self.plant_image(self.plant(image, names['erin'], ''))
        deleted = self.make_conversation(self.alice, names['finn'])
        self.plant(deleted, names['finn'], 'a secret', deleted_at=utcnow(),
                   deleted_by_id=names['finn'])
        html = self.get_html(self.alice_client, '/messages')
        expected = {words: 'plain words', gif: 'GIF', image: 'Image',
                    deleted: 'message deleted'}
        for cid, text in expected.items():
            with self.subTest(preview=text):
                self.assertEqual(
                    element_text(html, 'conversation-preview-%d' % cid), text)
        self.assertNotIn('a secret', html)

    def test_a_long_preview_keeps_its_whole_text_and_is_cut_by_css(self):
        cid = self.make_conversation(self.alice, self.bob)
        body = 'long ' * 60
        self.plant(cid, self.bob, body)
        html = self.get_html(self.alice_client, '/messages')
        self.assertEqual(element_text(html, 'conversation-preview-%d' % cid),
                         body.strip())
        self.assertRegex(
            html, r'class="[^"]*text-truncate[^"]*"\s+'
            r'data-testid="conversation-preview-%d"' % cid)

    def test_the_list_is_paged_with_the_messages_wording(self):
        for number in range(30):
            peer = self.make_user('peer%02d' % number)
            cid = self.make_conversation(
                self.alice, peer, utcnow() - timedelta(minutes=number))
            self.plant(cid, peer, 'hello %02d' % number)
        first = self.get_html(self.alice_client, '/messages')
        self.assertEqual(len(row_ids(first)), 25)
        self.assertEqual(pager_href(first, 'Older messages'),
                         '/messages?page=2')
        self.assertIsNone(pager_href(first, 'Newer messages'))
        last = self.get_html(self.alice_client, '/messages?page=2')
        self.assertEqual(len(row_ids(last)), 5)
        self.assertEqual(pager_href(last, 'Newer messages'),
                         '/messages?page=1')
        self.assertIsNone(pager_href(last, 'Older messages'))
        self.assertTrue(set(row_ids(first)).isdisjoint(row_ids(last)))
        response = self.get(self.alice_client, '/messages?page=9', 302)
        self.assertEqual(response.headers['Location'], '/messages?page=2')
        self.assertNotIn('Newer posts', first)

    def test_the_nav_badge_still_renders(self):
        cid = self.make_conversation(self.alice, self.bob)
        html = self.get_html(self.alice_client, '/explore')
        self.assertEqual(badge(html), (0, False))
        self.plant(cid, self.bob, 'ping')
        html = self.get_html(self.alice_client, '/explore')
        self.assertEqual(badge(html), (1, True))
        self.assertIn('href="/messages"', html)


class ConversationPageCase(DmWebCase):
    def setUp(self):
        super().setUp()
        self.cid = self.make_conversation(self.alice, self.bob)
        self.url = '/messages/%d' % self.cid

    def test_the_heading_names_the_other_user(self):
        html = self.get_html(self.alice_client, self.url)
        self.assertRegex(html,
                         r'<h1[^>]*>\s*Conversation with bob\s*</h1>')
        html = self.get_html(self.bob_client, self.url)
        self.assertRegex(html,
                         r'<h1[^>]*>\s*Conversation with alice\s*</h1>')

    def test_opening_a_thread_marks_it_read_and_the_sender_sees_seen(self):
        first = self.plant(self.cid, self.bob, 'first')
        second = self.plant(self.cid, self.bob, 'second')
        before = self.get_html(self.alice_client, '/messages')
        self.assertEqual(
            element_text(before, 'conversation-unread-%d' % self.cid), '2')
        self.assertEqual(badge(before), (2, True))
        self.assertFalse(has_testid(
            self.get_html(self.bob_client, self.url),
            'message-seen-%d' % first))

        opened = self.get_html(self.alice_client, self.url)
        self.assertEqual(badge(opened), (0, False))
        for message_id in (first, second):
            self.assertFalse(
                has_testid(opened, 'message-seen-%d' % message_id))
        after = self.get_html(self.alice_client, '/messages')
        self.assertFalse(
            has_testid(after, 'conversation-unread-%d' % self.cid))

        seen = self.get_html(self.bob_client, self.url)
        for message_id in (first, second):
            self.assertEqual(
                element_text(seen, 'message-seen-%d' % message_id), 'Seen')

    def test_each_message_shows_its_time_and_text(self):
        message_id = self.plant(
            self.cid, self.bob, '<b>hi</b> & bye',
            created_at=datetime(2026, 1, 2, 9, 5, 30))
        html = self.get_html(self.alice_client, self.url)
        self.assertEqual(element_text(html, 'message-time-%d' % message_id),
                         '2026-01-02 09:05 UTC')
        self.assertEqual(element_text(html, 'message-body-%d' % message_id),
                         '<b>hi</b> & bye')
        self.assertNotIn('<b>hi</b>', html)

    def test_a_gif_and_an_image_render_without_a_body(self):
        gif = self.plant(self.cid, self.bob, '', gif_url=GIF_URL)
        image = self.plant(self.cid, self.bob, '')
        self.plant_image(image)
        html = self.get_html(self.alice_client, self.url)
        self.assertRegex(
            html, r'<img[^>]*src="%s"[^>]*alt="GIF"[^>]*'
            r'data-testid="message-gif-%d"' % (re.escape(GIF_URL), gif))
        self.assertRegex(
            html, r'<img[^>]*src="/messages/image/%d"[^>]*alt="Image"[^>]*'
            r'data-testid="message-image-%d"' % (image, image))
        for message_id in (gif, image):
            self.assertFalse(has_testid(html, 'message-body-%d' % message_id))
        self.assertFalse(has_testid(html, 'message-image-%d' % gif))
        self.assertFalse(has_testid(html, 'message-gif-%d' % image))

    def test_an_own_message_shows_delete_only_inside_the_window(self):
        fresh = self.plant(self.cid, self.alice, 'fresh', minutes_ago=5)
        stale = self.plant(self.cid, self.alice, 'stale', minutes_ago=11)
        theirs = self.plant(self.cid, self.bob, 'theirs', minutes_ago=1)
        html = self.get_html(self.alice_client, self.url)
        self.assertEqual(element_text(html, 'delete-message-%d' % fresh),
                         'Delete')
        self.assertFalse(has_testid(html, 'delete-message-%d' % stale))
        self.assertFalse(has_testid(html, 'delete-message-%d' % theirs))
        self.assertIn('action="/messages/%d/message/%d/delete"'
                      % (self.cid, fresh), html)

    def test_an_incoming_message_shows_a_report_link(self):
        theirs = self.plant(self.cid, self.bob, 'theirs')
        mine = self.plant(self.cid, self.alice, 'mine')
        html = self.get_html(self.alice_client, self.url)
        self.assertEqual(element_text(html, 'report-message-%d' % theirs),
                         'Report')
        self.assertRegex(
            html, r'<a[^>]*href="/messages/message/%d/report"[^>]*'
            r'data-testid="report-message-%d"' % (theirs, theirs))
        self.assertFalse(has_testid(html, 'report-message-%d' % mine))

    def test_deleting_inside_the_window_shows_the_tombstone_to_both(self):
        message_id = self.plant(self.cid, self.alice, 'regrettable')
        response = self.alice_client.post(
            '/messages/%d/message/%d/delete' % (self.cid, message_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.url)
        self.assertTrue(self.message_row(message_id)['deleted'])
        mine = self.get_html(self.alice_client, self.url)
        self.assertIn('Your message was deleted.', mine)
        for html in (mine, self.get_html(self.bob_client, self.url)):
            self.assertEqual(
                element_text(html, 'message-deleted-%d' % message_id),
                'message deleted')
            self.assertNotIn('regrettable', html)
            for testid in ('message-body', 'delete-message',
                           'report-message'):
                self.assertFalse(
                    has_testid(html, '%s-%d' % (testid, message_id)))

    def test_deleting_after_the_window_is_a_409_with_the_message(self):
        message_id = self.plant(self.cid, self.alice, 'too late',
                                minutes_ago=11)
        response = self.alice_client.post(
            '/messages/%d/message/%d/delete' % (self.cid, message_id))
        self.assertEqual(response.status_code, 409)
        html = response.get_data(as_text=True)
        self.assertEqual(
            element_text(html, 'message-error'),
            'A message can only be unsent within 10 minutes.')
        self.assertIn('role="alert"', html)
        self.assertTrue(has_testid(html, 'message-%d' % message_id))
        self.assertFalse(self.message_row(message_id)['deleted'])

    def test_deleting_twice_is_a_409(self):
        message_id = self.plant(self.cid, self.alice, 'once')
        url = '/messages/%d/message/%d/delete' % (self.cid, message_id)
        self.assertEqual(self.alice_client.post(url).status_code, 302)
        response = self.alice_client.post(url)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            element_text(response.get_data(as_text=True), 'message-error'),
            'This message was already unsent.')

    def test_only_the_sender_can_delete_a_message(self):
        message_id = self.plant(self.cid, self.bob, 'not yours')
        response = self.alice_client.post(
            '/messages/%d/message/%d/delete' % (self.cid, message_id))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            element_text(response.get_data(as_text=True), 'message-error'),
            'Only the sender can unsend a message.')
        self.assertFalse(self.message_row(message_id)['deleted'])

    def test_a_message_outside_the_named_conversation_is_always_the_same_404(
            self):
        self.befriend(self.alice, self.carol)
        self.befriend(self.bob, self.carol)
        strangers = self.make_conversation(self.bob, self.carol)
        theirs = self.plant(strangers, self.bob, 'not alice business')
        shared = self.make_conversation(self.alice, self.carol)
        elsewhere = self.plant(shared, self.alice, 'elsewhere')
        unknown = max(theirs, elsewhere) + 1000
        cases = (('a conversation the viewer is not in', theirs),
                 ('an unknown id', unknown),
                 ('a conversation the viewer is in', elsewhere))
        for label, message_id in cases:
            with self.subTest(message=label):
                response = self.alice_client.post(
                    '/messages/%d/message/%d/delete'
                    % (self.cid, message_id))
                self.assertEqual(response.status_code, 404)
                self.assertEqual(
                    element_text(response.get_data(as_text=True),
                                 'message-error'),
                    'This message does not exist.')
        self.assertFalse(self.message_row(theirs)['deleted'])
        self.assertFalse(self.message_row(elsewhere)['deleted'])

    def test_the_compose_form(self):
        html = self.get_html(self.alice_client, self.url)
        self.assertRegex(
            html, r'<form[^>]*action="/messages/%d/send"[^>]*' % self.cid)
        self.assertIn('enctype="multipart/form-data"', html)
        self.assertRegex(html, r'<label[^>]*for="body"[^>]*>Message</label>')
        textarea = re.search(
            r'<textarea[^>]*data-testid="message-compose"[^>]*>', html)
        self.assertIn('name="body"', textarea.group(0))
        self.assertIn('maxlength="%d"' % BODY_MAX, textarea.group(0))
        self.assertEqual(element_text(html, 'message-counter'),
                         '0 / %d' % BODY_MAX)
        self.assertIn('char_counter.js', html)
        gif_field = re.search(r'<input[^>]*name="gif_url"[^>]*>', html)
        self.assertIn('id="gif_url"', gif_field.group(0))
        self.assertIn('type="hidden"', gif_field.group(0))
        self.assertIn('id="gif-picker"', html)
        self.assertIn('id="gif-open"', html)
        self.assertRegex(
            html, r'<label[^>]*for="image"[^>]*>Image \(JPEG or PNG\)</label>')
        upload = re.search(r'<input[^>]*name="image"[^>]*>', html).group(0)
        self.assertIn('type="file"', upload)
        self.assertIn('accept="image/jpeg,image/png"', upload)
        self.assertEqual(element_text(html, 'message-send'), 'Send')
        self.assertEqual(element_text(html, 'delete-conversation'),
                         'Delete conversation')

    def test_the_picker_says_gifs_are_unavailable_without_a_key(self):
        html = self.get_html(self.alice_client, self.url)
        self.assertIn('data-unavailable="GIFs unavailable right now"', html)
        response = self.alice_client.get('/gifs/search?q=cat')
        self.assertEqual(response.status_code, 503)

    def test_a_new_thread_shows_an_empty_state(self):
        html = self.get_html(self.alice_client, self.url)
        self.assertTrue(has_testid(html, 'thread-empty'))


class ThreadPagingCase(DmWebCase):
    def test_a_page_holds_fifty_messages_oldest_to_newest(self):
        cid = self.make_conversation(self.alice, self.bob)
        ids = self.plant_many(cid, self.bob, 120)
        url = '/messages/%d' % cid
        first = self.get_html(self.alice_client, url)
        self.assertEqual(thread_ids(first), ids[-PAGE_SIZE:])
        self.assertEqual(pager_href(first, 'Older messages'), url + '?page=2')
        self.assertIsNone(pager_href(first, 'Newer messages'))

        second = self.get_html(self.alice_client, url + '?page=2')
        self.assertEqual(thread_ids(second), ids[-100:-PAGE_SIZE])
        self.assertEqual(pager_href(second, 'Older messages'),
                         url + '?page=3')
        self.assertEqual(pager_href(second, 'Newer messages'),
                         url + '?page=1')

        third = self.get_html(self.alice_client, url + '?page=3')
        self.assertEqual(thread_ids(third), ids[:20])
        self.assertIsNone(pager_href(third, 'Older messages'))
        self.assertEqual(pager_href(third, 'Newer messages'),
                         url + '?page=2')

    def test_a_short_thread_has_no_pager(self):
        cid = self.make_conversation(self.alice, self.bob)
        self.plant_many(cid, self.bob, 3)
        html = self.get_html(self.alice_client, '/messages/%d' % cid)
        self.assertNotIn('Older messages', html)
        self.assertNotIn('Newer messages', html)

    def test_a_page_past_the_end_goes_to_the_last_page(self):
        cid = self.make_conversation(self.alice, self.bob)
        self.plant_many(cid, self.bob, 60)
        response = self.get(self.alice_client,
                            '/messages/%d?page=9' % cid, 302)
        self.assertEqual(response.headers['Location'],
                         '/messages/%d?page=2' % cid)


class SendingCase(DmWebCase):
    def setUp(self):
        super().setUp()
        self.cid = self.make_conversation(self.alice, self.bob)
        self.url = '/messages/%d' % self.cid

    def test_sending_redirects_to_the_thread_where_it_shows(self):
        response = self.send(self.alice_client, self.cid, body='hello bob')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.url)
        html = self.get_html(self.bob_client, self.url)
        self.assertIn('hello bob', html)
        self.assertEqual(self.message_count(self.cid), 1)

    def test_a_gif_alone_sends(self):
        response = self.send(self.alice_client, self.cid, body='',
                             gif_url=GIF_URL)
        self.assertEqual(response.status_code, 302)
        html = self.get_html(self.bob_client, self.url)
        self.assertRegex(html, r'data-testid="message-gif-\d+"')

    def test_an_image_alone_sends_and_is_served(self):
        response = self.send(self.alice_client, self.cid, body='',
                             image=(io.BytesIO(png_bytes()), 'photo.png'))
        self.assertEqual(response.status_code, 302)
        html = self.get_html(self.bob_client, self.url)
        match = re.search(r'src="(/messages/image/\d+)"', html)
        self.assertIsNotNone(match)
        image = self.get(self.bob_client, match.group(1))
        self.assertEqual(image.mimetype, 'image/png')

    def test_a_message_can_carry_a_body_and_an_image(self):
        self.send(self.alice_client, self.cid, body='look at this',
                  image=(io.BytesIO(png_bytes()), 'photo.png'))
        html = self.get_html(self.bob_client, self.url)
        self.assertIn('look at this', html)
        self.assertRegex(html, r'data-testid="message-image-\d+"')

    def test_a_browser_line_break_counts_once_toward_the_limit(self):
        body = 'line\r\n' * 190
        self.assertGreater(len(body), BODY_MAX)
        self.assertLessEqual(len(body.replace('\r\n', '\n')), BODY_MAX)
        response = self.send(self.alice_client, self.cid, body=body)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.message_count(self.cid), 1)

    def refused(self, status, text, **data):
        response = self.send(self.alice_client, self.cid, **data)
        self.assertEqual(response.status_code, status)
        html = response.get_data(as_text=True)
        self.assertEqual(element_text(html, 'message-error'), text)
        self.assertEqual(self.message_count(self.cid), 0)
        return html

    def test_a_body_over_the_limit_is_a_400_that_keeps_the_text(self):
        body = 'x' * (BODY_MAX + 1)
        html = self.refused(
            400, 'The message can be at most %d characters.' % BODY_MAX,
            body=body)
        self.assertEqual(compose_text(html), body)

    def test_an_empty_message_is_a_400(self):
        self.refused(400, 'Write a message, or choose a GIF or an image.',
                     body='   ')

    def test_a_bad_gif_url_is_a_400_that_keeps_the_text(self):
        html = self.refused(400, 'Choose a GIF from GIPHY.',
                            body='hello there',
                            gif_url='https://evil.example.com/a.gif')
        self.assertEqual(compose_text(html), 'hello there')
        self.assertNotIn('evil.example.com', html)

    def test_a_bad_image_is_a_400_that_keeps_the_text(self):
        html = self.refused(
            400, 'Upload a JPEG or PNG image.', body='with a file',
            image=(io.BytesIO(b'this is not an image'), 'photo.png'))
        self.assertEqual(compose_text(html), 'with a file')

    def test_a_gif_and_an_image_together_are_a_400(self):
        html = self.refused(
            400, 'Send either a GIF or an image, not both.', body='both',
            gif_url=GIF_URL, image=(io.BytesIO(png_bytes()), 'photo.png'))
        self.assertEqual(compose_text(html), 'both')
        self.assertIn('value="%s"' % GIF_URL, html)

    def test_an_image_over_the_limit_is_a_413_that_keeps_the_text(self):
        data = b'\0' * (IMAGE_MAX_BYTES + 1)
        html = self.refused(
            413, 'The image is too large. The limit is 5 MB.',
            body='big one', image=(io.BytesIO(data), 'photo.png'))
        self.assertEqual(compose_text(html), 'big one')

    def test_a_request_over_the_size_limit_is_the_same_413(self):
        limit = 2048
        self.app.config['MAX_CONTENT_LENGTH'] = limit
        upload = (io.BytesIO(b'\0' * (2 * limit)), 'photo.png')
        response = self.send(self.alice_client, self.cid, body='big',
                             image=upload)
        self.assertGreater(response.request.content_length, limit)
        self.assertEqual(response.status_code, 413)
        html = response.get_data(as_text=True)
        self.assertNotIn('Request Entity Too Large', html)
        self.assertEqual(element_text(html, 'message-error'),
                         'The image is too large. The limit is 5 MB.')
        self.assertIn('role="alert"', html)
        self.assertRegex(html, r'<h1[^>]*>\s*Conversation with bob\s*</h1>')
        self.assertTrue(has_testid(html, 'message-compose'))
        self.assertTrue(has_testid(html, 'message-send'))
        self.assertNotIn('Retry-After', response.headers)
        self.assertEqual(self.message_count(self.cid), 0)

    def test_the_over_the_limit_page_still_carries_the_csrf_tokens(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        response = self.send(
            self.alice_client, self.cid, body='big',
            image=(io.BytesIO(b'\0' * 4096), 'photo.png'))
        self.assertEqual(response.status_code, 413)
        html = response.get_data(as_text=True)
        self.assertTrue(has_testid(html, 'message-error'))
        for action in ('/messages/%d/send' % self.cid,
                       '/messages/%d/delete' % self.cid):
            with self.subTest(form=action):
                self.assertIn('name="csrf_token"', form_html(html, action))

    def test_an_over_the_limit_request_to_a_stranger_thread_is_the_403_page(
            self):
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        response = self.send(
            self.carol_client, self.cid, body='big',
            image=(io.BytesIO(b'\0' * 4096), 'photo.png'))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            element_text(response.get_data(as_text=True), 'message-error'),
            'You are not part of this conversation.')

    def test_the_thirty_first_message_in_a_minute_is_a_429(self):
        for number in range(RATE_MESSAGES):
            response = self.send(self.alice_client, self.cid,
                                 body='message %d' % number)
            self.assertEqual(response.status_code, 302)
        response = self.send(self.alice_client, self.cid, body='one more')
        self.assertEqual(response.status_code, 429)
        html = response.get_data(as_text=True)
        self.assertEqual(element_text(html, 'message-error'), 'Slow down')
        self.assertGreaterEqual(int(response.headers['Retry-After']), 1)
        self.assertEqual(compose_text(html), 'one more')
        self.assertEqual(self.message_count(self.cid), RATE_MESSAGES)

    def test_a_blocked_sender_gets_the_generic_403(self):
        self.plant_block(self.bob, self.alice)
        response = self.send(self.alice_client, self.cid, body='hello')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            element_text(response.get_data(as_text=True), 'message-error'),
            GENERIC)
        self.assertEqual(self.message_count(self.cid), 0)

    def test_a_blocked_sender_with_a_bad_image_gets_the_403_not_a_400(self):
        self.plant_block(self.bob, self.alice)
        with mock.patch('app.main.message_routes.process_upload') as process:
            response = self.send(
                self.alice_client, self.cid, body='hello',
                image=(io.BytesIO(b'this is not an image'), 'photo.png'))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            element_text(response.get_data(as_text=True), 'message-error'),
            GENERIC)
        process.assert_not_called()
        self.assertEqual(self.message_count(self.cid), 0)

    def test_a_sender_who_is_no_longer_followed_back_is_refused_first(self):
        with self.app.app_context():
            db.session.get(User, self.bob).unfollow(
                db.session.get(User, self.alice))
            db.session.commit()
        with mock.patch('app.main.message_routes.process_upload') as process:
            response = self.send(
                self.alice_client, self.cid, body='hello',
                image=(io.BytesIO(b'this is not an image'), 'photo.png'))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            element_text(response.get_data(as_text=True), 'message-error'),
            GENERIC)
        process.assert_not_called()

    def test_a_missing_csrf_token_is_a_400_and_stores_nothing(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.send(self.alice_client, self.cid, body='hello')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            element_text(response.get_data(as_text=True), 'csrf-error'),
            FORM_EXPIRED)
        self.assertEqual(self.message_count(self.cid), 0)
        token = csrf_token(self.get_html(self.alice_client, self.url))
        response = self.send(self.alice_client, self.cid, body='hello',
                             csrf_token=token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.message_count(self.cid), 1)

    def test_deleting_needs_the_csrf_token_too(self):
        message_id = self.plant(self.cid, self.alice, 'kept')
        url = '/messages/%d/message/%d/delete' % (self.cid, message_id)
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.alice_client.post(url)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.message_row(message_id)['deleted'])
        token = csrf_token(self.get_html(self.alice_client, self.url))
        response = self.alice_client.post(url, data={'csrf_token': token})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.message_row(message_id)['deleted'])


class StartingCase(DmWebCase):
    def test_a_mutual_follow_starts_one_conversation(self):
        response = self.alice_client.post('/messages/with/bob')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.conversation_ids(), [1])
        self.assertEqual(response.headers['Location'], '/messages/1')
        again = self.bob_client.post('/messages/with/alice')
        self.assertEqual(again.headers['Location'], '/messages/1')
        self.assertEqual(self.conversation_ids(), [1])

    def test_without_a_mutual_follow_it_is_the_generic_403_page(self):
        self.follow(self.alice, self.carol)
        for client, name in ((self.alice_client, 'carol'),
                             (self.carol_client, 'alice')):
            with self.subTest(to=name):
                response = client.post('/messages/with/%s' % name)
                self.assertEqual(response.status_code, 403)
                html = response.get_data(as_text=True)
                self.assertEqual(element_text(html, 'message-error'),
                                 GENERIC)
                self.assertRegex(
                    html, r'<a[^>]*href="/messages"[^>]*>\s*Back to Messages')
        self.assertEqual(self.conversation_ids(), [])

    def test_an_unknown_username_is_a_404(self):
        response = self.alice_client.post('/messages/with/nobody')
        self.assertEqual(response.status_code, 404)

    def test_the_conversation_limit_is_a_429_page(self):
        for number in range(RATE_CONVERSATIONS + 1):
            peer = self.make_user('peer%02d' % number)
            self.befriend(self.alice, peer)
        for number in range(RATE_CONVERSATIONS):
            response = self.alice_client.post(
                '/messages/with/peer%02d' % number)
            self.assertEqual(response.status_code, 302)
        response = self.alice_client.post(
            '/messages/with/peer%02d' % RATE_CONVERSATIONS)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            element_text(response.get_data(as_text=True), 'message-error'),
            'Slow down')
        self.assertGreaterEqual(int(response.headers['Retry-After']), 1)

    def test_a_missing_csrf_token_starts_nothing(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.alice_client.post(
            '/messages/with/bob',
            headers={'Referer': 'http://localhost/user/bob'})
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertEqual(element_text(html, 'csrf-error'), FORM_EXPIRED)
        self.assertEqual(back_link(html), '/user/bob')
        self.assertEqual(self.conversation_ids(), [])

    def test_login_is_required(self):
        response = self.app.test_client().post('/messages/with/bob')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


class DeleteConversationCase(DmWebCase):
    def test_it_hides_the_history_for_that_user_only(self):
        cid = self.make_conversation(self.alice, self.bob)
        self.plant(cid, self.bob, 'old news', minutes_ago=5)
        url = '/messages/%d' % cid
        response = self.alice_client.post(url + '/delete')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/messages')
        listing = self.get_html(self.alice_client, '/messages')
        self.assertIn('Conversation deleted.', listing)
        self.assertEqual(row_ids(listing), [])

        mine = self.get_html(self.alice_client, url)
        self.assertNotIn('old news', mine)
        self.assertTrue(has_testid(mine, 'thread-empty'))
        theirs = self.get_html(self.bob_client, url)
        self.assertIn('old news', theirs)
        self.assertEqual(row_ids(self.get_html(self.bob_client, '/messages')),
                         [cid])

        self.send(self.bob_client, cid, body='fresh start')
        mine = self.get_html(self.alice_client, url)
        self.assertIn('fresh start', mine)
        self.assertNotIn('old news', mine)

    def test_the_button_is_a_post_form_to_the_delete_route(self):
        cid = self.make_conversation(self.alice, self.bob)
        html = self.get_html(self.alice_client, '/messages/%d' % cid)
        self.assertRegex(
            html, r'<form[^>]*action="/messages/%d/delete"[^>]*'
            r'method="post"' % cid)

    def test_a_missing_csrf_token_deletes_nothing(self):
        cid = self.make_conversation(self.alice, self.bob)
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.alice_client.post(
            '/messages/%d/delete' % cid,
            headers={'Referer': 'http://localhost/messages/%d' % cid})
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertEqual(element_text(html, 'csrf-error'), FORM_EXPIRED)
        self.assertEqual(back_link(html), '/messages/%d' % cid)
        self.assertIsNone(self.cleared_at(cid, self.alice))


class AccessCase(DmWebCase):
    def setUp(self):
        super().setUp()
        self.cid = self.make_conversation(self.alice, self.bob)
        self.message_id = self.plant(self.cid, self.alice, 'private')
        self.admin = self.make_user('root', is_admin=True)
        self.admin_client = self.sign_in('root')

    def test_a_stranger_gets_the_403_page_on_every_route(self):
        message_url = '/messages/%d/message/%d/delete' % (
            self.cid, self.message_id)
        routes = (
            ('get', '/messages/%d' % self.cid, {}),
            ('post', '/messages/%d/send' % self.cid, {'body': 'hi'}),
            ('post', message_url, {}),
            ('post', '/messages/%d/delete' % self.cid, {}),
        )
        for name, client in (('carol', self.carol_client),
                             ('root', self.admin_client)):
            for method, url, data in routes:
                with self.subTest(user=name, method=method, url=url):
                    response = getattr(client, method)(url, data=data)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(
                        element_text(response.get_data(as_text=True),
                                     'message-error'),
                        'You are not part of this conversation.')
        self.assertEqual(self.message_count(self.cid), 1)
        self.assertFalse(self.message_row(self.message_id)['deleted'])
        self.assertIsNone(self.cleared_at(self.cid, self.alice))

    def test_an_unknown_or_impossible_id_is_a_404(self):
        huge = 10 ** 30
        for method, url in (
                ('get', '/messages/999'), ('get', '/messages/%d' % huge),
                ('post', '/messages/%d/send' % huge),
                ('post', '/messages/%d/delete' % huge),
                ('post', '/messages/%d/message/%d/delete'
                 % (self.cid, huge)),
                ('post', '/messages/%d/message/999/delete' % self.cid)):
            with self.subTest(method=method, url=url):
                response = getattr(self.alice_client, method)(url)
                self.assertEqual(response.status_code, 404)

    def test_the_thread_of_a_user_you_blocked_is_gone_for_you_only(self):
        self.plant_block(self.alice, self.bob)
        response = self.alice_client.get('/messages/%d' % self.cid)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(has_testid(response.get_data(as_text=True),
                                   'message-error'))
        self.get(self.bob_client, '/messages/%d' % self.cid)

    def test_a_thread_needs_a_login(self):
        response = self.app.test_client().get('/messages/%d' % self.cid)
        self.assertEqual(response.status_code, 302)


class LegacyCase(DmWebCase):
    def test_the_old_send_url_redirects_to_the_profile(self):
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = getattr(self.alice_client, method)(
                    '/send_message/bob')
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers['Location'], '/user/bob')

    def test_the_old_send_url_needs_a_login(self):
        response = self.app.test_client().get('/send_message/bob')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


class ProfileButtonsCase(DmWebCase):
    def test_message_shows_only_for_a_mutual_follow(self):
        self.follow(self.alice, self.carol)
        mutual = self.get_html(self.alice_client, '/user/bob')
        self.assertEqual(element_text(mutual, 'message-user'), 'Message')
        self.assertIn('action="/messages/with/bob"', mutual)
        self.assertNotIn('Send private message', mutual)
        one_way = self.get_html(self.alice_client, '/user/carol')
        self.assertFalse(has_testid(one_way, 'message-user'))
        other_way = self.get_html(self.carol_client, '/user/alice')
        self.assertFalse(has_testid(other_way, 'message-user'))
        own = self.get_html(self.alice_client, '/user/alice')
        for testid in ('message-user', 'block-user', 'unblock-user'):
            self.assertFalse(has_testid(own, testid))

    def test_block_turns_into_unblock(self):
        html = self.get_html(self.alice_client, '/user/bob')
        self.assertEqual(element_text(html, 'block-user'), 'Block')
        self.assertIn('action="/block/bob"', html)
        self.assertFalse(has_testid(html, 'unblock-user'))
        self.alice_client.post('/block/bob')
        html = self.get_html(self.alice_client, '/user/bob')
        self.assertEqual(element_text(html, 'unblock-user'), 'Unblock')
        self.assertIn('action="/unblock/bob"', html)
        self.assertFalse(has_testid(html, 'block-user'))
        self.alice_client.post('/unblock/bob')
        html = self.get_html(self.alice_client, '/user/bob')
        self.assertTrue(has_testid(html, 'block-user'))

    def test_the_profile_forms_keep_the_token_without_repeating_its_id(self):
        self.plant_block(self.alice, self.bob)
        self.app.config['WTF_CSRF_ENABLED'] = True
        html = self.get_html(self.alice_client, '/user/bob')
        self.assertLessEqual(html.count('id="csrf_token"'), 1)
        for action in ('/messages/with/bob', '/unblock/bob'):
            with self.subTest(form=action):
                form = form_html(html, action)
                self.assertIn('name="csrf_token"', form)
                self.assertNotIn('id="csrf_token"', form)
        with self.app.app_context():
            block = db.session.get(UserBlock, (self.alice, self.bob))
            db.session.delete(block)
            db.session.commit()
        html = self.get_html(self.alice_client, '/user/bob')
        form = form_html(html, '/block/bob')
        self.assertIn('name="csrf_token"', form)
        self.assertNotIn('id="csrf_token"', form)

    def test_block_shows_to_a_user_without_a_mutual_follow(self):
        html = self.get_html(self.carol_client, '/user/alice')
        self.assertTrue(has_testid(html, 'block-user'))
        self.assertFalse(has_testid(html, 'message-user'))

    def test_the_message_button_stays_after_a_block_and_then_refuses(self):
        self.alice_client.post('/block/bob')
        for client, name in ((self.alice_client, 'bob'),
                             (self.bob_client, 'alice')):
            with self.subTest(viewer=name):
                html = self.get_html(client, '/user/%s' % name)
                self.assertTrue(has_testid(html, 'message-user'))
                response = client.post('/messages/with/%s' % name)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(
                    element_text(response.get_data(as_text=True),
                                 'message-error'), GENERIC)
        self.assertEqual(self.conversation_ids(), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
