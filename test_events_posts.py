#!/usr/bin/env python
from datetime import timedelta
from html import unescape
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.events import service
from app.models import (
    Bookmark, Conversation, ConversationParticipant, DirectMessage, Event,
    EventRsvp, Post, User, event_cohost)
from app.moderation import utcnow
from config import Config

NO_EVENT = 'No event'
EVENT_ERROR = 'That event cannot be linked. Choose one from the list.'
LIVE = 'Your post is now live!'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    POSTS_PER_PAGE = 10


def has_testid(html, testid):
    return 'data-testid="%s"' % testid in html


def testid_text(html, testid):
    match = re.search(r'data-testid="%s"[^>]*>(.*?)</' % re.escape(testid),
                      html, re.S)
    return unescape(match.group(1)).strip() if match else None


def card_html(html, post_id):
    """The markup of one post's event card, or None when it has none."""
    match = re.search(
        r'<div class="card card-body[^"]*" data-testid="event-card-post-%d">'
        r'(.*?)</div>\s*</div>' % post_id, html, re.S)
    return match.group(0) if match else None


def select_options(html):
    """The (value, label) pairs of the post box select, None when the select
    is not on the page."""
    match = re.search(
        r'<select[^>]*data-testid="post-event-select"[^>]*>(.*?)</select>',
        html, re.S)
    if match is None:
        return None
    return [(value, unescape(label)) for value, label in re.findall(
        r'<option[^>]*value="([^"]*)"[^>]*>(.*?)</option>', match.group(1),
        re.S)]


def start_of(event):
    return event.starts_at.strftime('%Y-%m-%d %H:%M') + ' UTC'


class EventPostsCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        for name in ('alice', 'bob', 'carol'):
            self.add_user(name)
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        self.carol_client = self.sign_in('carol')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def add_user(self, username, **fields):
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

    def user_id(self, username):
        return db.session.scalar(
            sa.select(User.id).where(User.username == username))

    def make_event(self, host='alice', title='Rooftop meetup', days=2,
                   hours=3, status='published', place='The roof'):
        """An event row, written directly so that it can be in any state.
        days is the offset of its start from now; a negative one is past."""
        with self.app.app_context():
            start = utcnow().replace(second=0, microsecond=0) \
                + timedelta(days=days)
            event = Event(creator_id=self.user_id(host), title=title,
                          place=place, starts_at=start,
                          ends_at=start + timedelta(hours=hours),
                          status=status)
            db.session.add(event)
            db.session.commit()
            return event.id

    def make_ended_event(self, **fields):
        return self.make_event(days=-2, status='published', **fields)

    def respond(self, username, event_id, status='going'):
        with self.app.app_context():
            db.session.add(EventRsvp(event_id=event_id, status=status,
                                     user_id=self.user_id(username)))
            db.session.commit()

    def add_cohost(self, username, event_id):
        with self.app.app_context():
            db.session.execute(event_cohost.insert().values(
                event_id=event_id, user_id=self.user_id(username)))
            db.session.commit()

    def make_post(self, username, body, event_id=None):
        with self.app.app_context():
            post = Post(body=body, author=db.session.scalar(
                sa.select(User).where(User.username == username)),
                language='en', event_id=event_id)
            db.session.add(post)
            db.session.commit()
            return post.id

    def get_html(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def publish(self, client, body='hello there', **fields):
        data = {'post': body}
        data.update(fields)
        return client.post('/index', data=data)

    def posts(self):
        with self.app.app_context():
            return [(post.body, post.event_id) for post in db.session.scalars(
                sa.select(Post).order_by(Post.id))]

    def event_of(self, event_id):
        with self.app.app_context():
            return db.session.get(Event, event_id)

    def use_elasticsearch(self, post_ids):
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.return_value = {
            'hits': {'total': {'value': len(post_ids)},
                     'hits': [{'_id': str(post_id)} for post_id in post_ids]}}


class PostBoxSelectCase(EventPostsCase):
    def test_it_lists_the_hosted_and_going_published_events_soonest_first(self):
        later = self.make_event('alice', 'Later one', days=5)
        sooner = self.make_event('alice', 'Sooner one', days=1)
        joined = self.make_event('bob', 'Bob hosts', days=3)
        self.respond('alice', joined, 'going')
        html = self.get_html(self.alice_client, '/index')
        options = select_options(html)
        self.assertEqual([value for value, _ in options],
                         ['', str(sooner), str(joined), str(later)])
        self.assertEqual([label.split(' (')[0] for _, label in options[1:]],
                         ['Sooner one', 'Bob hosts', 'Later one'])

    def test_a_co_host_is_offered_the_event_too(self):
        event = self.make_event('alice', 'Shared')
        self.add_cohost('carol', event)
        options = select_options(self.get_html(self.carol_client, '/index'))
        self.assertEqual([value for value, _ in options], ['', str(event)])

    def test_it_leaves_out_every_event_the_user_may_not_link(self):
        mine = self.make_event('alice', 'Mine')
        self.make_event('bob', 'Bobs only')
        self.make_event('alice', 'A draft', status='draft')
        self.make_event('alice', 'Called off', status='cancelled')
        self.make_event('alice', 'Marked ended', status='ended')
        self.make_ended_event(host='alice', title='Over by the clock')
        for answer, title in (('maybe', 'Maybe'), ('not_going', 'Not going'),
                              ('waitlist', 'On the waitlist')):
            event = self.make_event('bob', title)
            self.respond('alice', event, answer)
        going_but_over = self.make_ended_event(host='bob', title='Went to it')
        self.respond('alice', going_but_over, 'going')
        going_but_called_off = self.make_event(
            'bob', 'Going but off', status='cancelled')
        self.respond('alice', going_but_called_off, 'going')
        options = select_options(self.get_html(self.alice_client, '/index'))
        self.assertEqual([value for value, _ in options], ['', str(mine)])

    def test_the_first_option_is_no_event_with_an_empty_value(self):
        self.make_event('alice', 'Mine')
        options = select_options(self.get_html(self.alice_client, '/index'))
        self.assertEqual(options[0], ('', NO_EVENT))

    def test_an_option_carries_the_title_and_the_utc_start(self):
        event_id = self.make_event('alice', 'Rooftop meetup')
        options = select_options(self.get_html(self.alice_client, '/index'))
        value, label = options[1]
        self.assertEqual(value, str(event_id))
        self.assertIn('Rooftop meetup', label)
        self.assertIn(start_of(self.event_of(event_id)), label)
        self.assertRegex(label, r'\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC')

    def test_the_select_has_its_label_and_test_id(self):
        self.make_event('alice')
        html = self.get_html(self.alice_client, '/index')
        self.assertRegex(
            html, r'<label[^>]*for="event_id"[^>]*>Link an event '
                  r'\(optional\)</label>')
        self.assertRegex(html, r'<select[^>]*id="event_id"[^>]*>')
        self.assertRegex(html, r'<select[^>]*name="event_id"[^>]*>')

    def test_the_select_is_inside_the_post_form(self):
        self.make_event('alice')
        html = self.get_html(self.alice_client, '/index')
        form = re.search(r'<form action="" method="post">(.*?)</form>', html,
                         re.S).group(1)
        self.assertIn('data-testid="post-event-select"', form)
        self.assertLess(form.index('name="post"'),
                        form.index('data-testid="post-event-select"'))
        self.assertLess(form.index('data-testid="post-event-select"'),
                        form.index('name="submit"'))

    def test_it_is_left_out_when_the_user_has_no_linkable_events(self):
        self.make_event('bob', 'Not for alice')
        self.make_event('alice', 'A draft', status='draft')
        html = self.get_html(self.alice_client, '/index')
        self.assertIsNone(select_options(html))
        self.assertNotIn('post-event-select', html)
        self.assertNotIn('Link an event', html)

    def test_the_rest_of_the_post_form_is_as_before(self):
        for with_event in (False, True):
            with self.subTest(with_event=with_event):
                if with_event:
                    self.make_event('alice')
                html = self.get_html(self.alice_client, '/index')
                self.assertRegex(
                    html, r'<label[^>]*for="post"[^>]*>Say something</label>')
                self.assertRegex(html, r'<textarea[^>]*name="post"')
                self.assertRegex(
                    html, r'<input[^>]*name="submit"[^>]*value="Submit"')
                self.assertIn('data-testid="post-tools"', html)
                self.assertIn('Improve with AI', html)
                self.assertIn('data-testid="gif-picker"', html)
                self.assertIn('name="gif_url"', html)

    def test_the_post_box_is_not_on_explore(self):
        self.make_event('alice')
        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('post-event-select', html)

    def test_a_blocked_user_sees_the_blocked_state_and_no_select(self):
        self.make_event('alice')
        with self.app.app_context():
            alice = db.session.scalar(
                sa.select(User).where(User.username == 'alice'))
            alice.posting_blocked_until = utcnow() + timedelta(days=1)
            db.session.commit()
        html = self.get_html(self.alice_client, '/index')
        self.assertTrue(has_testid(html, 'posting-blocked'))
        self.assertNotIn('post-event-select', html)
        self.assertNotIn('name="post"', html)


class PostingWithAnEventCase(EventPostsCase):
    def test_a_valid_event_is_stored_with_the_post(self):
        event_id = self.make_event('alice')
        response = self.publish(self.alice_client, event_id=str(event_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.posts(), [('hello there', event_id)])

    def test_an_event_the_user_is_going_to_can_be_linked(self):
        event_id = self.make_event('bob', 'Bob hosts')
        self.respond('alice', event_id, 'going')
        response = self.publish(self.alice_client, event_id=str(event_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.posts(), [('hello there', event_id)])

    def test_a_co_hosted_event_can_be_linked(self):
        event_id = self.make_event('alice', 'Shared')
        self.add_cohost('carol', event_id)
        response = self.publish(self.carol_client, event_id=str(event_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.posts(), [('hello there', event_id)])

    def test_an_empty_value_means_no_event(self):
        self.make_event('alice')
        response = self.publish(self.alice_client, event_id='')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.posts(), [('hello there', None)])

    def test_a_post_without_the_field_keeps_todays_behaviour(self):
        for has_event in (False, True):
            with self.subTest(has_event=has_event):
                if has_event:
                    self.make_event('alice')
                response = self.publish(self.alice_client,
                                        body='plain %s' % has_event)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.posts()[-1],
                                 ('plain %s' % has_event, None))
        html = self.get_html(self.alice_client, '/index')
        self.assertNotIn('event-card-', html)

    def test_the_success_message_shows_after_posting_with_an_event(self):
        event_id = self.make_event('alice')
        response = self.alice_client.post(
            '/index', data={'post': 'hi', 'event_id': str(event_id)},
            follow_redirects=True)
        self.assertIn(LIVE, response.get_data(as_text=True))

    def test_an_event_that_may_not_be_linked_is_a_form_error(self):
        other = self.make_event('bob', 'Not alice')
        draft = self.make_event('alice', 'A draft', status='draft')
        cancelled = self.make_event('alice', 'Called off', status='cancelled')
        ended = self.make_ended_event(host='alice')
        marked_ended = self.make_event('alice', 'Marked', status='ended')
        maybe = self.make_event('bob', 'Maybe')
        self.respond('alice', maybe, 'maybe')
        forged = [str(other), str(draft), str(cancelled), str(ended),
                  str(marked_ended), str(maybe), '99999', '0', '-1', 'abc',
                  '1.5', ' ', '1e3', '9' * 5000]
        self.make_event('alice', 'The one that can be linked')
        for value in forged:
            with self.subTest(event_id=value[:20]):
                response = self.publish(self.alice_client, event_id=value)
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertEqual(testid_text(html, 'post-event-error'),
                                 EVENT_ERROR)
                self.assertEqual(self.posts(), [])

    def test_the_error_shows_even_when_the_select_is_left_out(self):
        other = self.make_event('bob', 'Not alice')
        response = self.publish(self.alice_client, event_id=str(other))
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIsNone(select_options(html))
        self.assertEqual(testid_text(html, 'post-event-error'), EVENT_ERROR)
        self.assertEqual(self.posts(), [])

    def test_a_refused_post_keeps_its_text_and_can_be_sent_again(self):
        event_id = self.make_event('alice')
        ended = self.make_ended_event(host='alice')
        response = self.publish(self.alice_client, body='keep this text',
                                event_id=str(ended))
        html = response.get_data(as_text=True)
        self.assertIn('keep this text', html)
        self.assertEqual(
            [value for value, _ in select_options(html)], ['', str(event_id)])
        response = self.publish(self.alice_client, body='keep this text',
                                event_id=str(event_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.posts(), [('keep this text', event_id)])

    def test_an_event_that_ended_after_the_page_loaded_is_refused(self):
        event_id = self.make_event('alice')
        self.get_html(self.alice_client, '/index')
        with self.app.app_context():
            event = db.session.get(Event, event_id)
            event.starts_at = utcnow() - timedelta(hours=5)
            event.ends_at = utcnow() - timedelta(hours=2)
            db.session.commit()
        response = self.publish(self.alice_client, event_id=str(event_id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.posts(), [])

    def test_other_form_errors_still_apply_with_an_event(self):
        event_id = self.make_event('alice')
        for body in ('', 'x' * 141):
            with self.subTest(length=len(body)):
                response = self.publish(self.alice_client, body=body,
                                        event_id=str(event_id))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.posts(), [])

    def test_a_blocked_user_cannot_post_with_an_event(self):
        event_id = self.make_event('alice')
        with self.app.app_context():
            alice = db.session.scalar(
                sa.select(User).where(User.username == 'alice'))
            alice.posting_blocked_until = utcnow() + timedelta(days=1)
            db.session.commit()
        response = self.publish(self.alice_client, event_id=str(event_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.posts(), [])


class EventCardCase(EventPostsCase):
    def setUp(self):
        super().setUp()
        self.event_id = self.make_event('alice', 'Rooftop meetup',
                                        place='The roof')
        self.post_id = self.make_post('alice', 'see you there', self.event_id)
        with self.app.app_context():
            db.session.get(User, self.user_id('bob')).follow(
                db.session.get(User, self.user_id('alice')))
            db.session.add(Bookmark(user_id=self.user_id('bob'),
                                    post_id=self.post_id))
            db.session.commit()
        self.use_elasticsearch([self.post_id])

    def pages(self):
        return (('home', self.bob_client, '/index'),
                ('own home', self.alice_client, '/index'),
                ('explore', self.carol_client, '/explore'),
                ('profile', self.carol_client, '/user/alice'),
                ('search', self.carol_client, '/search?q=there'),
                ('bookmarks', self.bob_client, '/bookmarks'))

    def test_the_card_is_on_home_explore_profile_search_and_bookmarks(self):
        for name, client, url in self.pages():
            with self.subTest(page=name):
                html = self.get_html(client, url)
                self.assertTrue(
                    has_testid(html, 'event-card-post-%d' % self.post_id))
                self.assertIn('see you there', html)

    def test_the_card_shows_the_title_the_start_the_place_and_a_link(self):
        event = self.event_of(self.event_id)
        for name, client, url in self.pages():
            with self.subTest(page=name):
                card = card_html(self.get_html(client, url), self.post_id)
                self.assertIsNotNone(card)
                self.assertRegex(
                    card, r'<a href="/events/%d"[^>]*>Rooftop meetup</a>'
                    % self.event_id)
                self.assertIn(start_of(event), card)
                self.assertIn('The roof', card)

    def test_the_card_sits_under_the_post_text_next_to_the_gif(self):
        with self.app.app_context():
            db.session.get(Post, self.post_id).gif_url = \
                'https://media.giphy.com/media/abc123/giphy.gif'
            db.session.commit()
        html = self.get_html(self.carol_client, '/explore')
        self.assertLess(html.index('see you there'),
                        html.index('data-testid="post-gif-%d"' % self.post_id))
        self.assertLess(html.index('data-testid="post-gif-%d"' % self.post_id),
                        html.index('event-card-post-%d' % self.post_id))

    def test_an_upcoming_published_event_has_no_badge(self):
        for name, client, url in self.pages():
            with self.subTest(page=name):
                html = self.get_html(client, url)
                self.assertFalse(
                    has_testid(html, 'event-card-badge-%d' % self.post_id))

    def test_a_cancelled_event_has_a_cancelled_badge(self):
        with self.app.app_context():
            db.session.get(Event, self.event_id).status = 'cancelled'
            db.session.commit()
        for name, client, url in self.pages():
            with self.subTest(page=name):
                html = self.get_html(client, url)
                self.assertEqual(
                    testid_text(html, 'event-card-badge-%d' % self.post_id),
                    'Cancelled')

    def test_an_event_past_its_end_has_an_ended_badge(self):
        with self.app.app_context():
            event = db.session.get(Event, self.event_id)
            event.starts_at = utcnow() - timedelta(days=1, hours=3)
            event.ends_at = utcnow() - timedelta(days=1)
            db.session.commit()
        for name, client, url in self.pages():
            with self.subTest(page=name):
                html = self.get_html(client, url)
                self.assertEqual(
                    testid_text(html, 'event-card-badge-%d' % self.post_id),
                    'Ended')

    def test_an_event_stored_as_ended_has_an_ended_badge(self):
        with self.app.app_context():
            db.session.get(Event, self.event_id).status = 'ended'
            db.session.commit()
        html = self.get_html(self.carol_client, '/explore')
        self.assertEqual(
            testid_text(html, 'event-card-badge-%d' % self.post_id), 'Ended')

    def test_a_post_with_no_event_has_no_card(self):
        plain = self.make_post('alice', 'nothing linked')
        html = self.get_html(self.carol_client, '/explore')
        self.assertIn('nothing linked', html)
        self.assertFalse(has_testid(html, 'event-card-post-%d' % plain))
        self.assertTrue(
            has_testid(html, 'event-card-post-%d' % self.post_id))

    def test_each_card_is_keyed_to_its_post(self):
        other_event = self.make_event('alice', 'Second event')
        other_post = self.make_post('alice', 'a second post', other_event)
        html = self.get_html(self.carol_client, '/explore')
        for post_id, title in ((self.post_id, 'Rooftop meetup'),
                               (other_post, 'Second event')):
            self.assertIn(title, card_html(html, post_id))
        self.assertNotIn('Second event', card_html(html, self.post_id))

    def test_the_title_and_place_are_escaped(self):
        with self.app.app_context():
            event = db.session.get(Event, self.event_id)
            event.title = '<script>alert(1)</script>'
            event.place = 'Room <b>9</b>'
            db.session.commit()
        html = self.get_html(self.carol_client, '/explore')
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertNotIn('Room <b>9</b>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)

    def test_a_deleted_event_leaves_a_post_with_no_card(self):
        cancelled = self.make_event('alice', 'Soon gone', status='cancelled')
        post_id = self.make_post('alice', 'about the gone one', cancelled)
        with self.app.app_context():
            alice = db.session.get(User, self.user_id('alice'))
            service.delete_event(alice, db.session.get(Event, cancelled))
        self.assertIn(('about the gone one', None), self.posts())
        for name, client, url in self.pages():
            with self.subTest(page=name):
                html = self.get_html(client, url)
                self.assertFalse(
                    has_testid(html, 'event-card-post-%d' % post_id))

    def test_a_post_pointing_at_a_missing_event_shows_no_card_and_no_error(self):
        dangling = self.make_post('alice', 'points nowhere', 424242)
        self.use_elasticsearch([self.post_id, dangling])
        for name, client, url in self.pages():
            with self.subTest(page=name):
                html = self.get_html(client, url)
                self.assertFalse(
                    has_testid(html, 'event-card-post-%d' % dangling))
        self.assertTrue(has_testid(
            self.get_html(self.carol_client, '/explore'),
            'event-card-post-%d' % self.post_id))

    def test_the_messages_page_still_renders(self):
        with self.app.app_context():
            alice_id, bob_id = self.user_id('alice'), self.user_id('bob')
            low, high = Conversation.pair_ids(alice_id, bob_id)
            conversation = Conversation(
                user_low_id=low, user_high_id=high, created_by_id=alice_id,
                last_message_at=utcnow())
            conversation.participants.append(
                ConversationParticipant(user_id=low))
            conversation.participants.append(
                ConversationParticipant(user_id=high))
            db.session.add(conversation)
            db.session.flush()
            db.session.add(DirectMessage(
                conversation_id=conversation.id, sender_id=alice_id,
                body='a private note'))
            db.session.commit()
        html = self.get_html(self.bob_client, '/messages')
        self.assertIn('a private note', html)
        self.assertNotIn('event-card-', html)

    def test_the_posts_of_a_page_load_their_events_in_one_query(self):
        for number in range(4):
            event = self.make_event('alice', 'Event %d' % number)
            self.make_post('alice', 'post %d' % number, event)
        self.make_post('alice', 'points nowhere', 424242)
        self.make_post('alice', 'no event at all')
        statements = []

        def record(conn, cursor, statement, *args):
            if re.search(r'\bFROM event\b', statement):
                statements.append(statement)

        with self.app.app_context():
            engine = db.engine
        db.event.listen(engine, 'before_cursor_execute', record)
        try:
            for url in ('/explore', '/user/alice'):
                del statements[:]
                html = self.get_html(self.alice_client, url)
                with self.subTest(page=url):
                    self.assertEqual(html.count('event-card-post-'), 5)
                    self.assertEqual(len(statements), 1, statements)
        finally:
            db.event.remove(engine, 'before_cursor_execute', record)


if __name__ == '__main__':
    unittest.main(verbosity=2)
