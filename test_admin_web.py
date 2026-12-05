#!/usr/bin/env python
import re
import unittest
from unittest import mock
from flask import url_for
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post, Bookmark
from config import Config

SHOWN_BODY = 'shown post by alice'
HIDDEN_BODY = 'hidden post by alice'
HIDDEN_BADGE = '<span class="badge text-bg-secondary">Hidden</span>'
ADMIN_LABEL = '<span class="badge text-bg-primary">Admin</span>'
PAGES = ['/index', '/explore', '/user/alice', '/bookmarks', '/search?q=post']


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def button_labels(html):
    return re.findall(r'<button[^>]*>\s*([^<]*?)\s*</button>', html)


def post_control(html, kind, post_id):
    match = re.search(
        r'<button[^>]*data-testid="%s-post-%d"[^>]*>\s*([^<]*?)\s*</button>'
        % (kind, post_id), html)
    return match.group(1) if match else None


class AdminWebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            alice = self.add_user('alice')
            bob = self.add_user('bob')
            carol = self.add_user('carol', is_admin=True)
            bob.follow(alice)
            carol.follow(alice)
            shown = Post(body=SHOWN_BODY, author=alice, language='en')
            hidden = Post(body=HIDDEN_BODY, author=alice, language='en',
                          hidden=True)
            db.session.add_all([shown, hidden])
            db.session.flush()
            for user in (alice, bob, carol):
                db.session.add_all([Bookmark(user=user, post=shown),
                                    Bookmark(user=user, post=hidden)])
            db.session.commit()
            self.shown_id = shown.id
            self.hidden_id = hidden.id
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        self.carol_client = self.sign_in('carol')
        self.use_elasticsearch([self.hidden_id, self.shown_id])
        with self.app.test_request_context():
            self.index_url = url_for('main.index')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def add_user(self, username, is_admin=False):
        user = User(username=username, email=username + '@example.com',
                    is_admin=is_admin)
        user.set_password('cat')
        db.session.add(user)
        return user

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def use_elasticsearch(self, post_ids):
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.return_value = {
            'hits': {'total': {'value': len(post_ids)},
                     'hits': [{'_id': str(post_id)} for post_id in post_ids]}}

    def get_html(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def post_hidden(self, post_id):
        with self.app.app_context():
            return db.session.get(Post, post_id).hidden

    def is_admin(self, username):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(User.is_admin).where(User.username == username))

    def bookmarked(self, username, post_id):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            return user.get_bookmark(post_id) is not None

    def hide(self, client, post_id, **data):
        return client.post('/post/%d/hide' % post_id, data=data)

    def unhide(self, client, post_id, **data):
        return client.post('/post/%d/unhide' % post_id, data=data)

    def make_admin(self, client, username, **data):
        return client.post('/user/%s/make_admin' % username, data=data)


class VisibilityCase(AdminWebCase):
    def test_non_admins_never_receive_a_hidden_post(self):
        for name, client in (('alice', self.alice_client),
                             ('bob', self.bob_client)):
            for url in PAGES:
                with self.subTest(viewer=name, page=url):
                    html = self.get_html(client, url)
                    self.assertIn(SHOWN_BODY, html)
                    self.assertNotIn(HIDDEN_BODY, html)
                    self.assertNotIn(HIDDEN_BADGE, html)
                    labels = button_labels(html)
                    self.assertNotIn('Hide', labels)
                    self.assertNotIn('Unhide', labels)
                    self.assertIsNone(
                        post_control(html, 'hide', self.shown_id))
                    self.assertIsNone(
                        post_control(html, 'unhide', self.hidden_id))

    def test_admin_sees_a_hidden_post_marked_with_unhide(self):
        for url in PAGES:
            with self.subTest(page=url):
                html = self.get_html(self.carol_client, url)
                self.assertIn(HIDDEN_BODY, html)
                self.assertEqual(html.count(HIDDEN_BADGE), 1)
                self.assertEqual(
                    post_control(html, 'unhide', self.hidden_id), 'Unhide')
                self.assertIsNone(
                    post_control(html, 'hide', self.hidden_id))
                self.assertIn(SHOWN_BODY, html)
                self.assertEqual(
                    post_control(html, 'hide', self.shown_id), 'Hide')
                self.assertIsNone(
                    post_control(html, 'unhide', self.shown_id))

    def test_hide_removes_a_post_for_everyone_but_admins(self):
        response = self.hide(self.carol_client, self.shown_id,
                             next='/explore')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/explore#post%d' % self.shown_id)
        self.assertTrue(self.post_hidden(self.shown_id))
        for client in (self.alice_client, self.bob_client):
            for url in PAGES:
                with self.subTest(page=url):
                    self.assertNotIn(SHOWN_BODY, self.get_html(client, url))
        html = self.get_html(self.carol_client, '/explore')
        self.assertIn(SHOWN_BODY, html)
        self.assertEqual(post_control(html, 'unhide', self.shown_id),
                         'Unhide')

    def test_unhide_restores_a_post_for_everyone(self):
        response = self.unhide(self.carol_client, self.hidden_id,
                               next='/user/alice')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/user/alice#post%d' % self.hidden_id)
        self.assertFalse(self.post_hidden(self.hidden_id))
        for client in (self.alice_client, self.bob_client,
                       self.carol_client):
            for url in PAGES:
                with self.subTest(page=url):
                    html = self.get_html(client, url)
                    self.assertIn(HIDDEN_BODY, html)
                    self.assertNotIn(HIDDEN_BADGE, html)

    def test_hide_and_unhide_are_idempotent(self):
        for _ in range(2):
            self.assertEqual(
                self.hide(self.carol_client, self.shown_id).status_code, 302)
            self.assertTrue(self.post_hidden(self.shown_id))
        for _ in range(2):
            self.assertEqual(
                self.unhide(self.carol_client, self.shown_id).status_code,
                302)
            self.assertFalse(self.post_hidden(self.shown_id))

    def test_unsafe_next_falls_back_to_index(self):
        for target in ('//evil.example', 'https://evil.example',
                       '/\\evil.example', 'evil.example', ''):
            with self.subTest(next=target):
                response = self.hide(self.carol_client, self.shown_id,
                                     next=target)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    response.headers['Location'],
                    '%s#post%d' % (self.index_url, self.shown_id))

    def test_pager_counts_only_the_posts_a_viewer_can_see(self):
        self.app.config['POSTS_PER_PAGE'] = 2
        with self.app.app_context():
            alice = db.session.scalar(
                sa.select(User).where(User.username == 'alice'))
            db.session.add(Post(body='second shown post', author=alice,
                                language='en'))
            db.session.commit()
        html = self.get_html(self.bob_client, '/explore')
        self.assertIn(SHOWN_BODY, html)
        self.assertIn('second shown post', html)
        self.assertNotIn('href="/explore?page=2"', html)
        html = self.get_html(self.carol_client, '/explore')
        self.assertIn('href="/explore?page=2"', html)


class PermissionCase(AdminWebCase):
    def test_non_admins_get_403_and_change_nothing(self):
        for name, client in (('alice', self.alice_client),
                             ('bob', self.bob_client)):
            with self.subTest(viewer=name):
                self.assertEqual(
                    self.hide(client, self.shown_id).status_code, 403)
                self.assertEqual(
                    self.unhide(client, self.hidden_id).status_code, 403)
                self.assertEqual(
                    self.make_admin(client, 'bob').status_code, 403)
                self.assertFalse(self.post_hidden(self.shown_id))
                self.assertTrue(self.post_hidden(self.hidden_id))
                self.assertFalse(self.is_admin('bob'))

    def test_the_admin_check_comes_before_the_lookup(self):
        for client in (self.alice_client, self.bob_client):
            self.assertEqual(self.hide(client, 9999).status_code, 403)
            self.assertEqual(self.unhide(client, 9999).status_code, 403)
            self.assertEqual(
                self.make_admin(client, 'nobody').status_code, 403)

    def test_unknown_post_or_user_is_404_for_an_admin(self):
        self.assertEqual(self.hide(self.carol_client, 9999).status_code, 404)
        self.assertEqual(
            self.unhide(self.carol_client, 9999).status_code, 404)
        self.assertEqual(
            self.make_admin(self.carol_client, 'nobody').status_code, 404)

    def test_anonymous_is_redirected_to_login(self):
        client = self.app.test_client()
        for response in (self.hide(client, self.shown_id),
                         self.unhide(client, self.hidden_id),
                         self.make_admin(client, 'bob')):
            self.assertEqual(response.status_code, 302)
            self.assertTrue(
                response.headers['Location'].startswith('/auth/login'))
        self.assertFalse(self.post_hidden(self.shown_id))
        self.assertFalse(self.is_admin('bob'))

    def test_non_admin_cannot_bookmark_or_unbookmark_a_hidden_post(self):
        for client in (self.alice_client, self.bob_client):
            self.assertEqual(
                client.post('/bookmark/%d' % self.hidden_id).status_code,
                404)
            self.assertEqual(
                client.post('/unbookmark/%d' % self.hidden_id).status_code,
                404)
        self.assertTrue(self.bookmarked('bob', self.hidden_id))

    def test_non_admin_can_still_bookmark_a_visible_post(self):
        response = self.bob_client.post('/unbookmark/%d' % self.shown_id)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.bookmarked('bob', self.shown_id))
        response = self.bob_client.post('/bookmark/%d' % self.shown_id)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.bookmarked('bob', self.shown_id))

    def test_admin_can_remove_a_bookmark_on_a_hidden_post(self):
        response = self.carol_client.post('/unbookmark/%d' % self.hidden_id)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.bookmarked('carol', self.hidden_id))


class MakeAdminCase(AdminWebCase):
    def test_making_someone_admin_works_and_is_idempotent(self):
        response = self.make_admin(self.carol_client, 'bob')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/bob')
        self.assertTrue(self.is_admin('bob'))
        html = self.get_html(self.carol_client, '/user/bob')
        self.assertIn('bob is now an admin.', html)
        response = self.make_admin(self.carol_client, 'bob')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.is_admin('bob'))

    def test_make_admin_keeps_a_same_site_next(self):
        response = self.make_admin(self.carol_client, 'bob', next='/explore')
        self.assertEqual(response.headers['Location'], '/explore')
        response = self.make_admin(self.carol_client, 'alice',
                                   next='//evil.example')
        self.assertEqual(response.headers['Location'], self.index_url)

    def test_a_new_admin_receives_hidden_posts(self):
        self.assertNotIn(HIDDEN_BODY,
                         self.get_html(self.bob_client, '/explore'))
        self.make_admin(self.carol_client, 'bob')
        html = self.get_html(self.bob_client, '/explore')
        self.assertIn(HIDDEN_BODY, html)
        self.assertEqual(post_control(html, 'unhide', self.hidden_id),
                         'Unhide')

    def test_button_shows_only_for_an_admin_on_a_non_admin_profile(self):
        html = self.get_html(self.carol_client, '/user/alice')
        self.assertIn('Make admin', button_labels(html))
        self.assertNotIn(ADMIN_LABEL, html)

    def test_an_admins_own_profile_shows_a_label_instead_of_the_button(self):
        html = self.get_html(self.carol_client, '/user/carol')
        self.assertIn(ADMIN_LABEL, html)
        self.assertNotIn('Make admin', button_labels(html))

    def test_an_existing_admins_profile_shows_a_label_instead_of_the_button(
            self):
        self.make_admin(self.carol_client, 'alice')
        html = self.get_html(self.carol_client, '/user/alice')
        self.assertIn(ADMIN_LABEL, html)
        self.assertNotIn('Make admin', button_labels(html))

    def test_non_admins_never_see_the_button_or_the_label(self):
        for url in ('/user/alice', '/user/bob', '/user/carol'):
            with self.subTest(page=url):
                html = self.get_html(self.bob_client, url)
                self.assertNotIn('Make admin', button_labels(html))
                self.assertNotIn(ADMIN_LABEL, html)


if __name__ == '__main__':
    unittest.main(verbosity=2)
