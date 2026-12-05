#!/usr/bin/env python
import unittest
from unittest import mock
import requests
from app import create_app, db
from app.models import User, Post
from app.translate import translate
from config import Config

FAILED_TEXT = 'Error: the translation service failed.'
UNAVAILABLE_TEXT = 'Translation is unavailable right now.'
TRANSLATE_LINK = 'javascript:translate('


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    MS_TRANSLATOR_KEY = 'test-token'


class NoKeyConfig(TestConfig):
    MS_TRANSLATOR_KEY = None


def upstream_response(status_code=200, payload=None, json_error=None):
    response = mock.Mock(status_code=status_code)
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = payload
    return response


def working_payload(text):
    return [{'translations': [{'text': text, 'to': 'en'}]}]


class TranslateTestBase(unittest.TestCase):
    config_class = TestConfig

    def setUp(self):
        self.app = create_app(self.config_class)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def sign_in(self, username='alice'):
        user = User(username=username, email=username + '@example.com')
        user.set_password('cat')
        db.session.add(user)
        db.session.commit()
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client, user

    def add_post(self, user, body, language):
        post = Post(body=body, author=user, language=language)
        db.session.add(post)
        db.session.commit()
        return post


class TranslateFunctionCase(TranslateTestBase):
    def test_working_service_returns_translated_text(self):
        with mock.patch('app.translate.requests.post') as post:
            post.return_value = upstream_response(
                payload=working_payload('hello'))
            self.assertEqual(translate('hola', 'es', 'en'), 'hello')
        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith('/translate'))
        self.assertEqual(kwargs['params'], {'api-version': '3.0',
                                            'from': 'es', 'to': 'en'})
        self.assertEqual(kwargs['json'], [{'Text': 'hola'}])
        self.assertEqual(
            kwargs['headers']['Ocp-Apim-Subscription-Key'], 'test-token')
        self.assertEqual(kwargs['timeout'], 10)

    def test_timeout_returns_error_text(self):
        with mock.patch('app.translate.requests.post',
                        side_effect=requests.exceptions.Timeout()):
            self.assertEqual(translate('hola', 'es', 'en'), FAILED_TEXT)

    def test_connection_error_returns_error_text(self):
        with mock.patch('app.translate.requests.post',
                        side_effect=requests.exceptions.ConnectionError()):
            self.assertEqual(translate('hola', 'es', 'en'), FAILED_TEXT)

    def test_non_200_returns_error_text(self):
        for status_code in (400, 401, 429, 500, 503):
            with mock.patch('app.translate.requests.post') as post:
                post.return_value = upstream_response(
                    status_code=status_code, payload=working_payload('x'))
                self.assertEqual(translate('hola', 'es', 'en'), FAILED_TEXT)

    def test_malformed_json_returns_error_text(self):
        with mock.patch('app.translate.requests.post') as post:
            post.return_value = upstream_response(
                json_error=requests.exceptions.JSONDecodeError(
                    'Expecting value', '<html>', 0))
            self.assertEqual(translate('hola', 'es', 'en'), FAILED_TEXT)

    def test_unexpected_json_shape_returns_error_text(self):
        for payload in ({}, [], [{}], [{'translations': []}],
                        {'error': {'code': 400}}, 'oops', None):
            with mock.patch('app.translate.requests.post') as post:
                post.return_value = upstream_response(payload=payload)
                self.assertEqual(translate('hola', 'es', 'en'), FAILED_TEXT)


class TranslateRouteCase(TranslateTestBase):
    def post_translate(self, client):
        return client.post('/translate', json={'text': 'hola',
                                               'source_language': 'es',
                                               'dest_language': 'en'})

    def test_working_service(self):
        client, _ = self.sign_in()
        with mock.patch('app.translate.requests.post') as post:
            post.return_value = upstream_response(
                payload=working_payload('hello'))
            response = self.post_translate(client)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'text': 'hello'})

    def test_failing_service_is_never_a_500(self):
        client, _ = self.sign_in()
        failures = [
            {'side_effect': requests.exceptions.Timeout()},
            {'side_effect': requests.exceptions.ConnectionError()},
            {'return_value': upstream_response(status_code=500)},
            {'return_value': upstream_response(
                json_error=ValueError('not json'))},
        ]
        for failure in failures:
            with mock.patch('app.translate.requests.post', **failure):
                response = self.post_translate(client)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(), {'text': FAILED_TEXT})


class TranslateLinkCase(TranslateTestBase):
    def index_html(self, client):
        response = client.get('/index')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_link_renders_for_foreign_post_with_key(self):
        client, user = self.sign_in()
        post = self.add_post(user, 'hola mundo', 'es')
        html = self.index_html(client)
        self.assertIn(TRANSLATE_LINK, html)
        self.assertIn('id="translation%d"' % post.id, html)

    def test_link_hidden_for_post_in_viewer_locale(self):
        client, user = self.sign_in()
        self.add_post(user, 'hello world', 'en')
        self.assertNotIn(TRANSLATE_LINK, self.index_html(client))

    def test_link_hidden_for_post_without_language(self):
        client, user = self.sign_in()
        self.add_post(user, 'x', '')
        self.assertNotIn(TRANSLATE_LINK, self.index_html(client))

    def test_page_ships_failure_message_for_the_script(self):
        client, _ = self.sign_in()
        self.assertIn(UNAVAILABLE_TEXT, self.index_html(client))


class TranslateLinkWithoutKeyCase(TranslateTestBase):
    config_class = NoKeyConfig

    def test_no_link_for_foreign_post_without_key(self):
        client, user = self.sign_in()
        self.add_post(user, 'hola mundo', 'es')
        response = client.get('/index')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(TRANSLATE_LINK, response.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main(verbosity=2)
