#!/usr/bin/env python
import base64
import io
import os
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from flask import request
from app import create_app, db
from app.errors.handlers import handles_oversize
from app.lists import lists as list_service
from app.models import User, followers
from config import Config

ROOT = os.path.dirname(os.path.abspath(__file__))
EXPIRED = 'The form has expired. Reload the page and try again.'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = True
    GEMINI_API_KEY = None


class NoCsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = False


def token_of(html):
    return re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)


def meta_token_of(html):
    return re.search(r'<meta name="csrf-token" content="([^"]+)">',
                     html).group(1)


def source_of(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as handle:
        return handle.read()


class CsrfCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.alice_client = self.sign_in('alice')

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

    def sign_in(self, username):
        client = self.app.test_client()
        data = {'username': username, 'password': 'cat'}
        if self.app.config['WTF_CSRF_ENABLED']:
            data['csrf_token'] = token_of(
                client.get('/auth/login').get_data(as_text=True))
        response = client.post('/auth/login', data=data)
        self.assertEqual(response.status_code, 302)
        return client

    def user_count(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(User))

    def follow_count(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(followers))

    def page_token(self, client):
        return meta_token_of(client.get('/').get_data(as_text=True))


class RefusedRequestTests(CsrfCase):
    def test_a_form_without_a_token_is_a_400_page_and_changes_nothing(self):
        response = self.alice_client.post('/follow/bob')
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn(EXPIRED, html)
        self.assertEqual(self.follow_count(), 0)

    def test_a_wrong_token_is_refused_too(self):
        response = self.alice_client.post(
            '/follow/bob', data={'csrf_token': 'forged'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.follow_count(), 0)

    def test_the_400_page_links_back_to_the_page_the_form_was_on(self):
        response = self.alice_client.post(
            '/follow/bob',
            headers={'Referer': 'http://localhost/user/bob?x=1'})
        html = response.get_data(as_text=True)
        self.assertRegex(
            html,
            r'<a href="/user/bob\?x=1"[^>]*data-testid="csrf-error-back"')

    def test_the_way_back_is_the_home_page_without_a_referrer(self):
        html = self.alice_client.post('/follow/bob').get_data(as_text=True)
        self.assertRegex(
            html, r'<a href="/"[^>]*data-testid="csrf-error-back"')

    def test_the_way_back_never_leaves_the_site(self):
        for referrer in ('http://evil.example/user/bob',
                         'http://localhost//evil.example/x'):
            with self.subTest(referrer=referrer):
                html = self.alice_client.post(
                    '/follow/bob', headers={'Referer': referrer}
                ).get_data(as_text=True)
                self.assertRegex(
                    html, r'<a href="/"[^>]*data-testid="csrf-error-back"')

    def test_a_script_gets_json_telling_it_to_reload(self):
        for kwargs in ({'json': {'text': 'hello'}},
                       {'headers': {'Accept': 'application/json'}}):
            with self.subTest(kwargs=kwargs):
                response = self.alice_client.post('/ai/improve', **kwargs)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json(),
                                 {'error': EXPIRED, 'reload': True})

    def test_a_signed_out_post_is_sent_to_sign_in_like_login_required(self):
        response = self.app.test_client().post('/follow/bob')
        self.assertEqual(response.status_code, 302)
        location = response.headers['Location']
        self.assertIn('/auth/login', location)
        self.assertIn('next=', location)
        self.assertEqual(self.follow_count(), 0)

    def test_a_signed_out_json_post_is_sent_to_sign_in_too(self):
        response = self.app.test_client().post(
            '/ai/improve', json={'text': 'hello'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_the_sign_in_form_without_a_token_is_the_400_page(self):
        response = self.app.test_client().post(
            '/auth/login', data={'username': 'alice', 'password': 'cat'})
        self.assertEqual(response.status_code, 400)
        self.assertIn(EXPIRED, response.get_data(as_text=True))

    def test_the_400_page_has_the_nav_the_other_pages_have(self):
        html = self.alice_client.post('/follow/bob').get_data(as_text=True)
        self.assertIn('navbar-brand', html)
        self.assertIn('name="q"', html)

    def test_a_request_the_router_refuses_is_still_a_405(self):
        response = self.alice_client.post('/health')
        self.assertEqual(response.status_code, 405)


class AcceptedRequestTests(CsrfCase):
    def test_the_token_of_the_page_is_accepted_as_a_header(self):
        token = self.page_token(self.alice_client)
        response = self.alice_client.post(
            '/follow/bob', headers={'X-CSRFToken': token})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.follow_count(), 1)

    def test_the_token_of_a_form_is_accepted_as_a_field(self):
        html = self.alice_client.get('/user/bob').get_data(as_text=True)
        response = self.alice_client.post(
            '/follow/bob', data={'csrf_token': token_of(html)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.follow_count(), 1)

    def test_a_token_that_is_only_in_a_json_body_is_not_enough(self):
        token = self.page_token(self.alice_client)
        response = self.alice_client.post(
            '/ai/improve', json={'text': 'hello', 'csrf_token': token})
        self.assertEqual(response.status_code, 400)

    def test_improve_with_ai_goes_through_with_the_header(self):
        token = self.page_token(self.alice_client)
        with mock.patch('app.main.ai_routes.improve',
                        return_value='a better note') as improve:
            response = self.alice_client.post(
                '/ai/improve', json={'text': 'a note'},
                headers={'X-CSRFToken': token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'text': 'a better note'})
        improve.assert_called_once_with('a note')

    def test_improve_with_ai_without_a_key_is_still_the_503(self):
        token = self.page_token(self.alice_client)
        with mock.patch('app.main.ai_routes.improve', return_value=None):
            response = self.alice_client.post(
                '/ai/improve', json={'text': 'a note'},
                headers={'X-CSRFToken': token})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {'error': 'unavailable'})

    def test_the_translate_route_goes_through_with_the_header(self):
        token = self.page_token(self.alice_client)
        body = {'text': 'hola', 'source_language': 'es',
                'dest_language': 'en'}
        refused = self.alice_client.post('/translate', json=body)
        self.assertEqual(refused.status_code, 400)
        with mock.patch('app.main.routes.translate',
                        return_value='hello') as translate:
            response = self.alice_client.post(
                '/translate', json=body, headers={'X-CSRFToken': token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'text': 'hello'})
        translate.assert_called_once_with('hola', 'es', 'en')


class TokenRouteTests(CsrfCase):
    def test_it_gives_a_signed_in_session_its_token(self):
        response = self.alice_client.get('/csrf-token')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        token = response.get_json()['csrf_token']
        self.assertTrue(token)
        accepted = self.alice_client.post(
            '/follow/bob', headers={'X-CSRFToken': token})
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(self.follow_count(), 1)

    def test_a_token_of_another_session_is_refused(self):
        bob_client = self.sign_in('bob')
        token = bob_client.get('/csrf-token').get_json()['csrf_token']
        response = self.alice_client.post(
            '/follow/bob', headers={'X-CSRFToken': token})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.follow_count(), 0)

    def test_it_needs_a_signed_in_user(self):
        response = self.app.test_client().get('/csrf-token')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


class ExemptionTests(CsrfCase):
    def test_the_api_is_not_checked_because_it_has_no_cookie_login(self):
        client = self.app.test_client()
        created = client.post('/api/users', json={
            'username': 'carol', 'email': 'carol@example.com',
            'password': 'cat'})
        self.assertEqual(created.status_code, 201)
        basic = base64.b64encode(b'carol:cat').decode()
        response = client.post(
            '/api/tokens', headers={'Authorization': 'Basic ' + basic})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['token'])



class AnonymousPostTests(CsrfCase):
    def public_token(self, client):
        response = client.get('/csrf-token/public')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return response.get_json()['csrf_token']

    def test_the_read_beacon_without_a_token_is_refused_not_sent_to_sign_in(
            self):
        response = self.app.test_client().post('/a/999999/read')
        self.assertEqual(response.status_code, 400)
        self.assertIn('data-testid="csrf-error"',
                      response.get_data(as_text=True))

    def test_the_read_beacon_with_the_token_of_its_session_is_counted(self):
        client = self.app.test_client()
        response = client.post('/a/999999/read', headers={
            'X-CSRFToken': self.public_token(client)})
        self.assertEqual(response.status_code, 204)

    def test_the_read_beacon_with_the_token_of_another_session_is_refused(
            self):
        token = self.public_token(self.app.test_client())
        response = self.app.test_client().post(
            '/a/999999/read', headers={'X-CSRFToken': token})
        self.assertEqual(response.status_code, 400)

    def test_the_unsubscribe_without_a_token_is_refused_whatever_the_digest(
            self):
        response = self.app.test_client().post('/d/nosuchtoken/unsubscribe')
        self.assertEqual(response.status_code, 400)
        self.assertIn('data-testid="csrf-error"',
                      response.get_data(as_text=True))

    def test_the_unsubscribe_with_a_token_reaches_the_digest_lookup(self):
        client = self.app.test_client()
        response = client.post(
            '/d/nosuchtoken/unsubscribe',
            data={'csrf_token': self.public_token(client)})
        self.assertEqual(response.status_code, 404)

    def test_a_page_that_needs_a_sign_in_still_sends_to_it(self):
        response = self.app.test_client().post('/follow/bob')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


class OversizeTests(CsrfCase):
    def make_list(self, owner_id, name='Mine'):
        with self.app.app_context():
            owner = db.session.get(User, owner_id)
            return list_service.create_list(owner, name, None, False).id

    def test_the_csv_import_still_says_the_file_is_too_large(self):
        list_id = self.make_list(self.alice)
        token = self.page_token(self.alice_client)
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        response = self.alice_client.post(
            '/lists/%d/import' % list_id,
            data={'file': (io.BytesIO(b'bob\n' * 1024), 'handles.csv'),
                  'csrf_token': token},
            content_type='multipart/form-data')
        self.assertGreater(response.request.content_length, 2048)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/lists/%d/members' % list_id))
        page = self.alice_client.get(response.headers['Location'])
        self.assertIn('That file is too large.', page.get_data(as_text=True))

    def test_the_csv_import_of_someone_elses_list_is_still_a_404(self):
        list_id = self.make_list(self.bob)
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        response = self.alice_client.post(
            '/lists/%d/import' % list_id,
            data={'file': (io.BytesIO(b'bob\n' * 1024), 'handles.csv')},
            content_type='multipart/form-data')
        self.assertEqual(response.status_code, 404)

    def test_any_other_route_answers_the_plain_413(self):
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        response = self.alice_client.post(
            '/follow/bob', data={'padding': 'a' * 4096})
        self.assertEqual(response.status_code, 413)
        self.assertIn('Request Entity Too Large',
                      response.get_data(as_text=True))
        self.assertEqual(self.follow_count(), 0)

    def test_an_api_route_answers_the_json_413_whatever_the_accept_header(
            self):
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        body = {'username': 'x' * 4096, 'email': 'x@example.com',
                'password': 'cat'}
        for headers in ({}, {'Accept': 'text/html'},
                        {'Accept': 'application/json'}):
            with self.subTest(headers=headers):
                response = self.app.test_client().post(
                    '/api/users', json=body, headers=headers)
                self.assertEqual(response.status_code, 413)
                self.assertEqual(response.get_json(),
                                 {'error': 'Request Entity Too Large'})
        self.assertEqual(self.user_count(), 2)


class OversizeRecursionTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.calls = []

        @handles_oversize
        def stubborn():
            self.calls.append(request.endpoint)
            return str(len(request.form))

        self.app.add_url_rule('/oversize-stub', 'stubborn', stubborn,
                              methods=['POST'])

    def test_a_marked_view_that_raises_the_413_again_gets_the_plain_413(self):
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        response = self.app.test_client().post(
            '/oversize-stub', data={'padding': 'a' * 4096})
        self.assertEqual(response.status_code, 413)
        self.assertIn('Request Entity Too Large',
                      response.get_data(as_text=True))
        self.assertEqual(self.calls, ['stubborn'])


class PageTokenTests(CsrfCase):
    def test_a_signed_in_page_carries_the_token_and_the_script(self):
        html = self.alice_client.get('/').get_data(as_text=True)
        self.assertIn('<script src="/static/csrf.js', html)
        token = meta_token_of(html)
        response = self.alice_client.post(
            '/follow/bob', headers={'X-CSRFToken': token})
        self.assertEqual(response.status_code, 302)

    def test_a_signed_out_page_has_the_script_but_no_token(self):
        html = self.app.test_client().get('/auth/login').get_data(
            as_text=True)
        self.assertIn('<script src="/static/csrf.js', html)
        self.assertNotIn('name="csrf-token"', html)

    def test_the_script_reads_the_meta_tag(self):
        response = self.alice_client.get('/static/csrf.js')
        self.assertEqual(response.status_code, 200)
        source = response.get_data(as_text=True)
        response.close()
        self.assertIn('function csrfToken()', source)
        self.assertIn('meta[name="csrf-token"]', source)

    def test_the_scripts_that_post_json_send_the_header(self):
        for parts in (('app', 'static', 'ai_improve.js'),
                      ('app', 'static', 'post_ext.js')):
            with self.subTest(script=parts[-1]):
                self.assertIn("'X-CSRFToken'", source_of(*parts))
        html = self.alice_client.get('/').get_data(as_text=True)
        translate = html[html.index("fetch('/translate'"):]
        self.assertIn("'X-CSRFToken': csrfToken()",
                      translate[:translate.index('});')])
        self.assertIn("'X-CSRFToken': csrfToken()",
                      source_of('app', 'static', 'ai_improve.js'))

    def test_the_room_script_shows_the_message_of_a_refused_script(self):
        self.assertIn('data.message || data.error',
                      source_of('app', 'static', 'room.js'))

    def test_the_content_plan_script_finds_the_message_of_the_400_page(self):
        self.assertIn('[data-testid="csrf-error"]',
                      source_of('app', 'static', 'content_plan.js'))

    def test_the_read_beacon_script_asks_for_a_token_and_sends_it(self):
        source = source_of('app', 'static', 'article_read.js')
        self.assertIn('dataset.tokenEndpoint', source)
        self.assertIn("'X-CSRFToken': issued.csrf_token", source)


class SwitchedOffTests(CsrfCase):
    config = NoCsrfConfig

    def test_nothing_is_checked_and_no_token_is_put_in_the_page(self):
        response = self.alice_client.post('/follow/bob')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.follow_count(), 1)
        html = self.alice_client.get('/').get_data(as_text=True)
        self.assertNotIn('name="csrf-token"', html)
        self.assertIn('<script src="/static/csrf.js', html)


if __name__ == '__main__':
    unittest.main(verbosity=2)
