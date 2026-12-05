#!/usr/bin/env python
import unittest
from datetime import datetime, timezone
import sqlalchemy as sa
from flask import url_for
from app import create_app, db
from app.models import User, Post
from config import Config

LIVE = 'Your post is now live!'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class PostingCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.carol = self.make_user('carol')
        self.make_follow(self.bob, self.alice)
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        self.carol_client = self.sign_in('carol')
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

    def make_follow(self, follower_id, followed_id):
        with self.app.app_context():
            follower = db.session.get(User, follower_id)
            follower.follow(db.session.get(User, followed_id))
            db.session.commit()

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def publish(self, client, body, **kwargs):
        return client.post('/index', data={'post': body}, **kwargs)

    def get_html(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def count_posts(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(Post))

    def only_post(self):
        with self.app.app_context():
            post = db.session.scalar(sa.select(Post))
            return {
                'id': post.id,
                'body': post.body,
                'user_id': post.user_id,
                'author': post.author.username,
                'timestamp': post.timestamp,
                'language': post.language,
                'hidden': post.hidden,
            }

    def assert_rejected(self, body):
        response = self.publish(self.alice_client, body)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Location', response.headers)
        self.assertNotIn(LIVE, response.get_data(as_text=True))
        self.assertEqual(self.count_posts(), 0)

    def test_post_is_created_with_author_and_timestamp(self):
        before = datetime.now(timezone.utc).replace(tzinfo=None)
        response = self.publish(self.alice_client, 'hello from alice')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.index_url)

        self.assertEqual(self.count_posts(), 1)
        post = self.only_post()
        self.assertEqual(post['body'], 'hello from alice')
        self.assertEqual(post['user_id'], self.alice)
        self.assertEqual(post['author'], 'alice')
        self.assertFalse(post['hidden'])
        self.assertIsNotNone(post['timestamp'])
        stamped = post['timestamp'].replace(tzinfo=None)
        self.assertGreaterEqual(stamped, before)
        self.assertLessEqual(
            stamped, datetime.now(timezone.utc).replace(tzinfo=None))

    def test_flash_is_shown_after_redirect(self):
        response = self.publish(self.alice_client, 'hello from alice',
                                follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn(LIVE, html)
        self.assertIn('hello from alice', html)

    def test_post_shows_on_every_feed_that_should_carry_it(self):
        self.publish(self.alice_client, 'hello from alice')
        for client, url, who in (
                (self.alice_client, self.index_url, 'author home'),
                (self.alice_client, '/user/alice', 'author profile'),
                (self.alice_client, '/explore', 'author explore'),
                (self.bob_client, self.index_url, 'follower home'),
                (self.bob_client, '/user/alice', 'follower viewing profile'),
                (self.bob_client, '/explore', 'follower explore'),
                (self.carol_client, '/explore', 'stranger explore'),
                (self.carol_client, '/user/alice', 'stranger profile')):
            with self.subTest(feed=who):
                self.assertIn('hello from alice',
                              self.get_html(client, url))

    def test_post_is_not_in_the_home_timeline_of_a_non_follower(self):
        self.publish(self.alice_client, 'hello from alice')
        self.assertNotIn('hello from alice',
                         self.get_html(self.carol_client, self.index_url))

    def test_body_of_140_characters_is_accepted(self):
        body = 'x' * 140
        response = self.publish(self.alice_client, body)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count_posts(), 1)
        self.assertEqual(self.only_post()['body'], body)

    def test_body_of_141_characters_is_rejected(self):
        self.assert_rejected('x' * 141)

    def test_empty_body_is_rejected(self):
        self.assert_rejected('')

    def test_whitespace_only_body_is_rejected(self):
        self.assert_rejected('   \t  ')

    def test_anonymous_post_redirects_to_login_and_creates_no_row(self):
        client = self.app.test_client()
        response = self.publish(client, 'hello from nobody')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers['Location'].startswith('/auth/login'))
        self.assertEqual(self.count_posts(), 0)

    def test_html_in_body_is_escaped_on_render(self):
        body = '<script>alert(1)</script> Tom & <b>Jerry</b>'
        escaped = ('&lt;script&gt;alert(1)&lt;/script&gt; '
                   'Tom &amp; &lt;b&gt;Jerry&lt;/b&gt;')
        response = self.publish(self.alice_client, body)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.only_post()['body'], body)
        for client, url in ((self.alice_client, self.index_url),
                            (self.alice_client, '/user/alice'),
                            (self.alice_client, '/explore'),
                            (self.bob_client, self.index_url)):
            with self.subTest(url=url):
                html = self.get_html(client, url)
                self.assertIn(escaped, html)
                self.assertNotIn('<script>alert(1)</script>', html)
                self.assertNotIn('<b>Jerry</b>', html)

    def test_body_with_undetectable_language_still_saves(self):
        response = self.publish(self.alice_client, '12345 67890')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count_posts(), 1)
        post = self.only_post()
        self.assertEqual(post['body'], '12345 67890')
        self.assertFalse(post['language'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
