#!/usr/bin/env python
import importlib
import os
import re
import unittest
from time import time
from unittest import mock
import jwt
from app import create_app, db
from app.auth.email import describe_duration, send_password_reset_email
from app.models import User
import config
from config import Config

INVALID_LINK = ('That password reset link is invalid or has expired. '
                'Please request a new one.')
ALREADY_SIGNED_IN = ('You are already signed in. '
                     'Log out first to reset a password.')


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    RESET_PASSWORD_TOKEN_EXPIRES = 3600


class ResetPasswordCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            user = User(username='susan', email='susan@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            self.user_id = user.id
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def mint_token(self, expires_in=None):
        with self.app.app_context():
            user = db.session.get(User, self.user_id)
            if expires_in is None:
                return user.get_reset_password_token()
            return user.get_reset_password_token(expires_in=expires_in)

    def send_email(self):
        with self.app.test_request_context():
            user = db.session.get(User, self.user_id)
            with mock.patch('app.auth.email.send_email') as send_email:
                send_password_reset_email(user)
        self.assertEqual(send_email.call_count, 1)
        return send_email.call_args.kwargs

    def emailed_token(self, kwargs):
        match = re.search(r'/auth/reset_password/(\S+)', kwargs['text_body'])
        self.assertIsNotNone(match)
        return match.group(1)

    def get_html(self, url, **kwargs):
        response = self.client.get(url, follow_redirects=True, **kwargs)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def sign_in(self):
        response = self.client.post('/auth/login', data={'username': 'susan',
                                                         'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def password_matches(self, password):
        with self.app.app_context():
            user = db.session.get(User, self.user_id)
            return user.check_password(password)

    def assert_sent_to_request_page(self, token):
        response = self.client.get('/auth/reset_password/' + token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/auth/reset_password_request')
        html = self.get_html(response.headers['Location'])
        self.assertIn('<h1>Reset Password</h1>', html)
        self.assertIn(INVALID_LINK, html)

    def test_garbage_token_lands_on_request_page_with_message(self):
        self.assert_sent_to_request_page('not-a-real-token')

    def test_expired_token_lands_on_request_page_with_message(self):
        self.assert_sent_to_request_page(self.mint_token(expires_in=-1))

    def test_token_signed_with_another_key_is_rejected(self):
        forged = jwt.encode({'reset_password': self.user_id,
                             'exp': time() + 600},
                            'some-other-key', algorithm='HS256')
        self.assert_sent_to_request_page(forged)

    def test_token_without_a_reset_claim_is_rejected(self):
        token = jwt.encode({'exp': time() + 600},
                           self.app.config['SECRET_KEY'], algorithm='HS256')
        self.assert_sent_to_request_page(token)

    def test_token_for_a_deleted_user_is_rejected(self):
        token = self.mint_token()
        with self.app.app_context():
            db.session.delete(db.session.get(User, self.user_id))
            db.session.commit()
        self.assert_sent_to_request_page(token)

    def test_invalid_token_on_post_does_not_change_anything(self):
        response = self.client.post('/auth/reset_password/garbage',
                                    data={'password': 'dog',
                                          'password2': 'dog'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/auth/reset_password_request')
        self.assertTrue(self.password_matches('cat'))

    def test_failed_redirect_message_is_shown_once(self):
        self.client.get('/auth/reset_password/garbage')
        html = self.get_html('/auth/reset_password_request')
        self.assertEqual(html.count(INVALID_LINK), 1)
        html = self.get_html('/auth/reset_password_request')
        self.assertNotIn(INVALID_LINK, html)

    def test_fresh_token_shows_the_form_and_changes_the_password(self):
        token = self.mint_token()
        response = self.client.get('/auth/reset_password/' + token)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('name="password2"', html)
        self.assertNotIn(INVALID_LINK, html)

        response = self.client.post('/auth/reset_password/' + token,
                                    data={'password': 'dog',
                                          'password2': 'dog'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/auth/login')
        self.assertTrue(self.password_matches('dog'))
        self.assertFalse(self.password_matches('cat'))

    def test_mismatched_passwords_keep_the_form_and_the_old_password(self):
        token = self.mint_token()
        response = self.client.post('/auth/reset_password/' + token,
                                    data={'password': 'dog',
                                          'password2': 'bird'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.password_matches('cat'))

    def test_signed_in_user_is_told_to_log_out_first(self):
        self.sign_in()
        token = self.mint_token()
        response = self.client.get('/auth/reset_password/' + token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/')
        html = self.get_html('/')
        self.assertIn(ALREADY_SIGNED_IN, html)

    def test_signed_in_user_cannot_change_the_password_with_a_link(self):
        self.sign_in()
        token = self.mint_token()
        response = self.client.post('/auth/reset_password/' + token,
                                    data={'password': 'dog',
                                          'password2': 'dog'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.password_matches('cat'))

    def test_request_page_sends_the_email_and_keeps_its_wording(self):
        html = self.get_html('/auth/reset_password_request')
        self.assertIn('<h1>Reset Password</h1>', html)
        self.assertIn('Request Password Reset', html)
        with mock.patch('app.auth.email.send_email') as send_email:
            response = self.client.post('/auth/reset_password_request',
                                        data={'email': 'susan@example.com'},
                                        follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send_email.call_count, 1)
        self.assertIn('Check your email for the instructions to reset your '
                      'password', response.get_data(as_text=True))

    def test_email_token_uses_the_configured_lifetime(self):
        kwargs = self.send_email()
        claims = jwt.decode(self.emailed_token(kwargs),
                            self.app.config['SECRET_KEY'],
                            algorithms=['HS256'])
        self.assertAlmostEqual(claims['exp'] - time(), 3600, delta=10)

        self.app.config['RESET_PASSWORD_TOKEN_EXPIRES'] = 900
        kwargs = self.send_email()
        claims = jwt.decode(self.emailed_token(kwargs),
                            self.app.config['SECRET_KEY'],
                            algorithms=['HS256'])
        self.assertAlmostEqual(claims['exp'] - time(), 900, delta=10)

    def test_both_email_bodies_say_how_long_the_link_is_valid(self):
        kwargs = self.send_email()
        self.assertIn('valid for 1 hour', kwargs['text_body'])
        self.assertIn('valid for 1 hour', kwargs['html_body'])

        self.app.config['RESET_PASSWORD_TOKEN_EXPIRES'] = 1800
        kwargs = self.send_email()
        self.assertIn('valid for 30 minutes', kwargs['text_body'])
        self.assertIn('valid for 30 minutes', kwargs['html_body'])

    def test_both_email_bodies_carry_the_same_link(self):
        kwargs = self.send_email()
        token = self.emailed_token(kwargs)
        self.assertIn('/auth/reset_password/' + token, kwargs['html_body'])

    def test_email_link_is_valid_at_59_minutes_and_rejected_at_61(self):
        now = time()
        with mock.patch('app.models.time', return_value=now - 59 * 60):
            token_59 = self.emailed_token(self.send_email())
        with mock.patch('app.models.time', return_value=now - 61 * 60):
            token_61 = self.emailed_token(self.send_email())

        with self.app.app_context():
            self.assertEqual(
                User.verify_reset_password_token(token_59).id, self.user_id)
            self.assertIsNone(User.verify_reset_password_token(token_61))
        self.assert_sent_to_request_page(token_61)
        response = self.client.get('/auth/reset_password/' + token_59)
        self.assertEqual(response.status_code, 200)

    def test_default_and_environment_override(self):
        self.addCleanup(importlib.reload, config)
        with mock.patch.dict(os.environ,
                             {'RESET_PASSWORD_TOKEN_EXPIRES': '120'}):
            reloaded = importlib.reload(config)
            self.assertEqual(reloaded.Config.RESET_PASSWORD_TOKEN_EXPIRES,
                             120)
        with mock.patch.dict(os.environ):
            os.environ.pop('RESET_PASSWORD_TOKEN_EXPIRES', None)
            reloaded = importlib.reload(config)
            self.assertEqual(reloaded.Config.RESET_PASSWORD_TOKEN_EXPIRES,
                             3600)


class DescribeDurationCase(unittest.TestCase):
    def test_whole_hours(self):
        self.assertEqual(describe_duration(3600), '1 hour')
        self.assertEqual(describe_duration(7200), '2 hours')

    def test_minutes(self):
        self.assertEqual(describe_duration(60), '1 minute')
        self.assertEqual(describe_duration(1800), '30 minutes')
        self.assertEqual(describe_duration(5400), '90 minutes')

    def test_seconds(self):
        self.assertEqual(describe_duration(1), '1 second')
        self.assertEqual(describe_duration(45), '45 seconds')


if __name__ == '__main__':
    unittest.main(verbosity=2)
