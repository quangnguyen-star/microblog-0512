#!/usr/bin/env python
import re
import unittest
from flask import url_for
from app import create_app, db
from app.models import (
    Conversation, ConversationParticipant, DirectMessage, Post, User)
from app.moderation import utcnow
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def toggle_button(html, post_id):
    match = re.search(
        r'<button[^>]*data-testid="bookmark-toggle-%d"[^>]*>' % post_id, html)
    return match.group(0) if match else None


def toggle_order(html):
    return [int(post_id) for post_id in
            re.findall(r'data-testid="bookmark-toggle-(\d+)"', html)]


class BookmarksWebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        with self.app.test_request_context():
            self.index_url = url_for('main.index')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_user(self, username):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            return user.id

    def make_post(self, user_id, body):
        with self.app.app_context():
            post = Post(body=body, user_id=user_id, language='en')
            db.session.add(post)
            db.session.commit()
            return post.id

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def bookmarked_post_ids(self, user_id):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            return [post.id for post in
                    db.session.scalars(user.bookmarked_posts())]

    def get_html(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def bookmark(self, client, post_id, **data):
        return client.post('/bookmark/%d' % post_id, data=data)

    def unbookmark(self, client, post_id, **data):
        return client.post('/unbookmark/%d' % post_id, data=data)

    def test_toggle_on_and_off(self):
        post_id = self.make_post(self.bob, 'hello from bob')

        html = self.get_html(self.alice_client, '/explore')
        button = toggle_button(html, post_id)
        self.assertIn('aria-label="Bookmark post"', button)
        self.assertIn('aria-pressed="false"', button)
        self.assertIn('name="next" value="/explore"', html)

        response = self.bookmark(self.alice_client, post_id, next='/explore')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/explore#post%d' % post_id)
        self.assertEqual(self.bookmarked_post_ids(self.alice), [post_id])
        html = self.get_html(self.alice_client, '/explore')
        button = toggle_button(html, post_id)
        self.assertIn('aria-label="Remove bookmark"', button)
        self.assertIn('aria-pressed="true"', button)

        response = self.unbookmark(self.alice_client, post_id,
                                   next='/explore')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/explore#post%d' % post_id)
        self.assertEqual(self.bookmarked_post_ids(self.alice), [])
        html = self.get_html(self.alice_client, '/explore')
        button = toggle_button(html, post_id)
        self.assertIn('aria-label="Bookmark post"', button)
        self.assertIn('aria-pressed="false"', button)

    def test_double_submit_does_not_flip_state(self):
        post_id = self.make_post(self.bob, 'hello from bob')
        for _ in range(2):
            response = self.bookmark(self.alice_client, post_id)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.bookmarked_post_ids(self.alice), [post_id])
        for _ in range(2):
            response = self.unbookmark(self.alice_client, post_id)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.bookmarked_post_ids(self.alice), [])

    def test_unknown_post_is_404(self):
        self.assertEqual(self.bookmark(self.alice_client, 9999).status_code,
                         404)
        self.assertEqual(self.unbookmark(self.alice_client, 9999).status_code,
                         404)

    def test_unsafe_next_falls_back_to_index(self):
        post_id = self.make_post(self.bob, 'hello from bob')
        for target in ('//evil.example', 'https://evil.example',
                       '/\\evil.example', 'evil.example', '/ok\nnext', ''):
            with self.subTest(next=target):
                for send in (self.bookmark, self.unbookmark):
                    response = send(self.alice_client, post_id, next=target)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers['Location'],
                                     '%s#post%d' % (self.index_url, post_id))

    def test_same_site_next_is_kept(self):
        post_id = self.make_post(self.bob, 'hello from bob')
        response = self.bookmark(self.alice_client, post_id,
                                 next='/user/bob?page=2')
        self.assertEqual(response.headers['Location'],
                         '/user/bob?page=2#post%d' % post_id)

    def test_anonymous_is_redirected_to_login(self):
        post_id = self.make_post(self.bob, 'hello from bob')
        client = self.app.test_client()
        for response in (client.get('/bookmarks'),
                         self.bookmark(client, post_id),
                         self.unbookmark(client, post_id)):
            self.assertEqual(response.status_code, 302)
            self.assertTrue(
                response.headers['Location'].startswith('/auth/login'))
        self.assertEqual(self.bookmarked_post_ids(self.alice), [])

    def test_bookmarks_page_lists_only_my_posts_in_bookmark_order(self):
        first = self.make_post(self.bob, 'first')
        second = self.make_post(self.bob, 'second')
        third = self.make_post(self.bob, 'third')
        never = self.make_post(self.alice, 'never bookmarked')
        for post_id in (first, third, second):
            self.bookmark(self.alice_client, post_id)
        for post_id in (never, first):
            self.bookmark(self.bob_client, post_id)

        html = self.get_html(self.alice_client, '/bookmarks')
        self.assertEqual(toggle_order(html), [second, third, first])
        self.assertNotIn('You have no bookmarks yet.', html)
        for post_id in (first, second, third):
            self.assertIn('aria-pressed="true"',
                          toggle_button(html, post_id))

    def test_other_users_bookmark_does_not_leak(self):
        post_id = self.make_post(self.bob, 'hello from bob')
        self.bookmark(self.bob_client, post_id)

        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('aria-pressed="false"', toggle_button(html, post_id))
        html = self.get_html(self.alice_client, '/bookmarks')
        self.assertEqual(toggle_order(html), [])
        self.assertIn('You have no bookmarks yet.', html)

        html = self.get_html(self.bob_client, '/explore')
        self.assertIn('aria-pressed="true"', toggle_button(html, post_id))
        html = self.get_html(self.bob_client, '/bookmarks')
        self.assertEqual(toggle_order(html), [post_id])

    def test_empty_state(self):
        html = self.get_html(self.alice_client, '/bookmarks')
        self.assertIn('<h1>Bookmarks</h1>', html)
        self.assertIn('You have no bookmarks yet.', html)
        self.assertIn('href="/bookmarks"', html)

    def test_bookmarks_page_paginates(self):
        self.app.config['POSTS_PER_PAGE'] = 2
        post_ids = [self.make_post(self.bob, 'post %d' % n)
                    for n in range(3)]
        for post_id in post_ids:
            self.bookmark(self.alice_client, post_id)

        html = self.get_html(self.alice_client, '/bookmarks')
        self.assertEqual(toggle_order(html), [post_ids[2], post_ids[1]])
        self.assertIn('href="/bookmarks?page=2"', html)

        html = self.get_html(self.alice_client, '/bookmarks?page=2')
        self.assertEqual(toggle_order(html), [post_ids[0]])
        self.assertIn('href="/bookmarks?page=1"', html)
        self.assertIn('name="next" value="/bookmarks?page=2"', html)

    def test_icon_state_on_profile_page(self):
        post_id = self.make_post(self.bob, 'hello from bob')
        self.bookmark(self.alice_client, post_id)
        html = self.get_html(self.alice_client, '/user/bob')
        self.assertIn('aria-pressed="true"', toggle_button(html, post_id))
        self.assertIn('name="next" value="/user/bob"', html)

    def test_search_without_results_renders(self):
        html = self.get_html(self.alice_client, '/search?q=hello')
        self.assertIn('Search Results', html)
        self.assertNotIn('bookmark-toggle', html)

    def test_messages_page_has_no_bookmark_icon(self):
        with self.app.app_context():
            low, high = Conversation.pair_ids(self.alice, self.bob)
            conversation = Conversation(
                user_low_id=low, user_high_id=high, created_by_id=self.bob,
                last_message_at=utcnow())
            conversation.participants.append(
                ConversationParticipant(user_id=low))
            conversation.participants.append(
                ConversationParticipant(user_id=high))
            db.session.add(conversation)
            db.session.flush()
            db.session.add(DirectMessage(
                conversation_id=conversation.id, sender_id=self.bob,
                body='hi alice'))
            db.session.commit()
        html = self.get_html(self.alice_client, '/messages')
        self.assertIn('hi alice', html)
        self.assertNotIn('bookmark-toggle', html)

    def test_csrf_token_is_required_and_rendered(self):
        post_id = self.make_post(self.bob, 'hello from bob')
        self.app.config['WTF_CSRF_ENABLED'] = True

        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('id="csrf_token"', html)
        field = re.search(r'<input[^>]*name="csrf_token"[^>]*>', html)
        token = re.search(r'value="([^"]+)"', field.group(0)).group(1)

        response = self.bookmark(self.alice_client, post_id, next='/explore')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.bookmarked_post_ids(self.alice), [])

        response = self.bookmark(self.alice_client, post_id, next='/explore',
                                 csrf_token=token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.bookmarked_post_ids(self.alice), [post_id])


if __name__ == '__main__':
    unittest.main(verbosity=2)
