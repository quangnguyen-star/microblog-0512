#!/usr/bin/env python
import base64
import unittest
from urllib.parse import urlsplit, parse_qs
from flask import url_for
import sqlalchemy as sa
from app import create_app, db
from app.models import User
from config import Config

INVALID = 'Invalid username or password'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def basic(username, password):
    raw = f'{username}:{password}'.encode()
    return {'Authorization': 'Basic ' + base64.b64encode(raw).decode()}


def bearer(token):
    return {'Authorization': f'Bearer {token}'}


class SignInWebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.make_user('testuser')
        self.client = self.app.test_client()
        with self.app.test_request_context():
            self.index_path = urlsplit(url_for('main.index')).path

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

    def login(self, username='testuser', password='cat', next_page=None):
        url = '/auth/login'
        if next_page is not None:
            url += '?next=' + next_page
        return self.client.post(url, data={
            'username': username, 'password': password})

    def location(self, response):
        return urlsplit(response.headers['Location'])

    def assert_signed_out(self):
        with self.client.session_transaction() as session:
            self.assertNotIn('_user_id', session)
        response = self.client.get(self.index_path)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.location(response).path, '/auth/login')

    def assert_rejected(self, username, password):
        response = self.login(username, password)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.location(response).path, '/auth/login')
        page = self.client.get(response.headers['Location'])
        self.assertEqual(page.status_code, 200)
        self.assertIn(INVALID, page.get_data(as_text=True))
        self.assert_signed_out()

    def test_valid_login_redirects_to_index(self):
        response = self.login()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.location(response).path, self.index_path)
        page = self.client.get(self.index_path)
        self.assertEqual(page.status_code, 200)
        with self.client.session_transaction() as session:
            self.assertIn('_user_id', session)

    def test_wrong_password_is_rejected(self):
        self.assert_rejected('testuser', 'dog')

    def test_unknown_user_is_rejected(self):
        self.assert_rejected('nobody', 'cat')

    def test_password_check_is_case_sensitive(self):
        self.assert_rejected('testuser', 'CAT')

    def test_empty_password_is_not_a_login(self):
        response = self.login(password='')
        self.assertEqual(response.status_code, 200)
        self.assert_signed_out()

    def test_rejection_message_is_shown_once(self):
        response = self.login('testuser', 'dog')
        first = self.client.get(response.headers['Location'])
        self.assertIn(INVALID, first.get_data(as_text=True))
        second = self.client.get('/auth/login')
        self.assertNotIn(INVALID, second.get_data(as_text=True))

    def test_relative_next_is_honoured(self):
        response = self.login(next_page='/user/testuser')
        self.assertEqual(response.status_code, 302)
        target = self.location(response)
        self.assertEqual(target.path, '/user/testuser')
        page = self.client.get(response.headers['Location'])
        self.assertEqual(page.status_code, 200)

    def test_absolute_next_is_ignored(self):
        for target in ('https://evil.example', 'https://evil.example/index',
                       '//evil.example'):
            with self.subTest(next=target):
                self.client = self.app.test_client()
                response = self.login(next_page=target)
                self.assertEqual(response.status_code, 302)
                location = self.location(response)
                self.assertEqual(location.path, self.index_path)
                self.assertNotIn('evil.example',
                                 response.headers['Location'])

    def test_login_page_redirects_when_signed_in(self):
        self.login()
        response = self.client.get('/auth/login')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.location(response).path, self.index_path)

    def test_login_page_is_shown_when_signed_out(self):
        response = self.client.get('/auth/login')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Sign In', response.get_data(as_text=True))

    def test_logout_returns_protected_page_to_login(self):
        self.login()
        self.assertEqual(self.client.get(self.index_path).status_code, 200)
        response = self.client.get('/auth/logout')
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session:
            self.assertNotIn('_user_id', session)
        response = self.client.get('/user/testuser')
        self.assertEqual(response.status_code, 302)
        location = self.location(response)
        self.assertEqual(location.path, '/auth/login')
        self.assertEqual(parse_qs(location.query)['next'],
                         ['/user/testuser'])

    def test_anonymous_request_to_protected_route_redirects_to_login(self):
        for path in (self.index_path, '/user/testuser', '/edit_profile'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                location = self.location(response)
                self.assertEqual(location.path, '/auth/login')
                self.assertEqual(parse_qs(location.query)['next'], [path])

    def test_login_after_redirect_returns_to_requested_page(self):
        response = self.client.get('/edit_profile')
        response = self.client.post(response.headers['Location'], data={
            'username': 'testuser', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.location(response).path, '/edit_profile')


class SignInApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            user = User(username='testuser', email='testuser@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            self.user_id = user.id
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def get_token(self, username='testuser', password='cat'):
        response = self.client.post('/api/tokens',
                                    headers=basic(username, password))
        self.assertEqual(response.status_code, 200)
        return response.get_json()['token']

    def stored_token(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(User.token).where(User.id == self.user_id))

    def call_with(self, token):
        return self.client.get(f'/api/users/{self.user_id}',
                               headers=bearer(token))

    def test_basic_auth_returns_a_token(self):
        response = self.client.post('/api/tokens',
                                    headers=basic('testuser', 'cat'))
        self.assertEqual(response.status_code, 200)
        token = response.get_json()['token']
        self.assertTrue(token)
        self.assertEqual(token, self.stored_token())
        self.assertEqual(self.call_with(token).status_code, 200)

    def test_token_is_reused_while_it_is_valid(self):
        self.assertEqual(self.get_token(), self.get_token())

    def test_wrong_password_returns_401(self):
        response = self.client.post('/api/tokens',
                                    headers=basic('testuser', 'dog'))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()['error'], 'Unauthorized')
        self.assertIsNone(self.stored_token())

    def test_unknown_user_returns_401(self):
        response = self.client.post('/api/tokens',
                                    headers=basic('nobody', 'cat'))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()['error'], 'Unauthorized')

    def test_missing_credentials_return_401(self):
        response = self.client.post('/api/tokens')
        self.assertEqual(response.status_code, 401)
        self.assertIsNone(self.stored_token())

    def test_unknown_token_returns_401(self):
        self.assertEqual(self.call_with('not-a-token').status_code, 401)
        response = self.client.delete('/api/tokens',
                                      headers=bearer('not-a-token'))
        self.assertEqual(response.status_code, 401)

    def test_delete_revokes_the_token(self):
        token = self.get_token()
        self.assertEqual(self.call_with(token).status_code, 200)
        response = self.client.delete('/api/tokens', headers=bearer(token))
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.get_data(), b'')
        self.assertEqual(self.call_with(token).status_code, 401)
        response = self.client.delete('/api/tokens', headers=bearer(token))
        self.assertEqual(response.status_code, 401)

    def test_delete_without_a_token_returns_401(self):
        response = self.client.delete('/api/tokens')
        self.assertEqual(response.status_code, 401)

    def test_a_new_token_is_issued_after_revocation(self):
        old = self.get_token()
        self.client.delete('/api/tokens', headers=bearer(old))
        new = self.get_token()
        self.assertNotEqual(old, new)
        self.assertEqual(self.call_with(new).status_code, 200)
        self.assertEqual(self.call_with(old).status_code, 401)


if __name__ == '__main__':
    unittest.main(verbosity=2)
