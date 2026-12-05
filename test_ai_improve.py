#!/usr/bin/env python
import logging
import re
import time
import unittest
from unittest import mock
import requests
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post
from config import Config

FAKE_KEY = 'test-gemini-key'
EMPTY = {'error': 'empty'}
UNAVAILABLE = {'error': 'unavailable'}
POST_TARGET = 'app.ai.requests.post'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'


class NoKeyConfig(TestConfig):
    GEMINI_API_KEY = None


class EmptyKeyConfig(TestConfig):
    GEMINI_API_KEY = ''


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))

    def text(self):
        return '\n'.join(self.lines)


def upstream_response(status_code=200, payload=None, json_error=None,
                      body=''):
    response = mock.Mock(status_code=status_code, text=body,
                         content=body.encode())
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = payload
    return response


def gemini_payload(text):
    return {'candidates': [{'content': {'parts': [{'text': text}]}}]}


class ImproveTestBase(unittest.TestCase):
    config_class = TestConfig

    def setUp(self):
        self.app = create_app(self.config_class)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.log = LogCapture()
        self.root_logger = logging.getLogger()
        self.root_level = self.root_logger.level
        self.root_logger.setLevel(logging.DEBUG)
        self.root_logger.addHandler(self.log)

    def tearDown(self):
        self.root_logger.removeHandler(self.log)
        self.root_logger.setLevel(self.root_level)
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
        return client

    def improve(self, client, text='helo wrold'):
        return client.post('/ai/improve', json={'text': text})

    def count_posts(self):
        return db.session.scalar(sa.select(sa.func.count()).select_from(Post))

    def home(self, client):
        response = client.get('/index')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)


class ImproveSuccessCase(ImproveTestBase):
    def test_slow_successful_answer_returns_the_text(self):
        client = self.sign_in()

        def slow_answer(*args, **kwargs):
            time.sleep(0.2)
            return upstream_response(payload=gemini_payload('Hello world.'))

        started = time.monotonic()
        with mock.patch(POST_TARGET, side_effect=slow_answer):
            response = self.improve(client)
        self.assertGreaterEqual(time.monotonic() - started, 0.2)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'text': 'Hello world.'})

    def test_answer_is_stripped(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            post.return_value = upstream_response(
                payload=gemini_payload('  \n Hello world. \n'))
            response = self.improve(client)
        self.assertEqual(response.get_json(), {'text': 'Hello world.'})

    def test_long_answer_is_cut_to_140_characters(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            post.return_value = upstream_response(
                payload=gemini_payload('x' * 200))
            response = self.improve(client)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'text': 'x' * 140})

    def test_answer_is_stripped_before_it_is_cut(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            post.return_value = upstream_response(
                payload=gemini_payload('   ' + 'y' * 200))
            response = self.improve(client)
        self.assertEqual(response.get_json(), {'text': 'y' * 140})

    def test_answer_of_exactly_140_characters_is_kept(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            post.return_value = upstream_response(
                payload=gemini_payload('z' * 140))
            response = self.improve(client)
        self.assertEqual(response.get_json(), {'text': 'z' * 140})

    def test_no_post_is_created(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            post.return_value = upstream_response(
                payload=gemini_payload('Hello world.'))
            self.assertEqual(self.improve(client).status_code, 200)
        self.assertEqual(self.count_posts(), 0)


class ImproveRequestCase(ImproveTestBase):
    def send(self, text):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            post.return_value = upstream_response(
                payload=gemini_payload('ok'))
            response = self.improve(client, text)
        self.assertEqual(response.status_code, 200)
        return post.call_args

    def test_url_is_built_from_the_configured_base_and_model(self):
        args, _ = self.send('my draft')
        self.assertEqual(args[0], '%s/%s:generateContent' % (
            TestConfig.GEMINI_API_URL, TestConfig.GEMINI_MODEL))

    def test_key_travels_in_the_header_only(self):
        args, kwargs = self.send('my draft')
        self.assertNotIn(FAKE_KEY, args[0])
        self.assertEqual(kwargs['headers']['X-goog-api-key'], FAKE_KEY)
        self.assertNotIn('params', kwargs)
        self.assertNotIn(FAKE_KEY, repr(kwargs['json']))

    def test_call_has_a_60_second_timeout(self):
        _, kwargs = self.send('my draft')
        self.assertEqual(kwargs['timeout'], 60)

    def test_body_turns_thinking_off_and_carries_the_prompt(self):
        _, kwargs = self.send('my draft')
        body = kwargs['json']
        self.assertEqual(set(body), {'contents', 'generationConfig'})
        self.assertEqual(body['generationConfig'],
                         {'thinkingConfig': {'thinkingBudget': 0}})
        self.assertEqual(len(body['contents']), 1)
        self.assertEqual(len(body['contents'][0]['parts']), 1)
        prompt = body['contents'][0]['parts'][0]['text']
        self.assertIn('my draft', prompt)
        self.assertIn('same language', prompt)
        self.assertIn('140', prompt)

    def test_draft_is_cut_to_its_first_1000_characters(self):
        _, kwargs = self.send('a' * 1000 + 'b' * 500)
        prompt = kwargs['json']['contents'][0]['parts'][0]['text']
        self.assertIn('a' * 1000, prompt)
        self.assertNotIn('b', prompt.split('Draft:')[1])

    def test_over_long_draft_is_improved_not_refused(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            post.return_value = upstream_response(
                payload=gemini_payload('Shorter.'))
            response = self.improve(client, 'w' * 5000)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'text': 'Shorter.'})


class ImproveFailureCase(ImproveTestBase):
    def failures(self):
        malformed = requests.exceptions.JSONDecodeError(
            'Expecting value', '<html>', 0)
        for side_effect in (requests.exceptions.Timeout(),
                            requests.exceptions.ConnectionError(),
                            requests.exceptions.SSLError(),
                            RuntimeError('unexpected')):
            yield {'side_effect': side_effect}
        for status_code in (400, 401, 403, 404, 429, 500, 502, 503):
            yield {'return_value': upstream_response(
                status_code=status_code, payload=gemini_payload('ok'))}
        yield {'return_value': upstream_response(json_error=malformed)}
        yield {'return_value': upstream_response(
            json_error=ValueError('not json'))}
        for payload in (None, 'oops', [], {}, {'candidates': []},
                        {'candidates': [{}]},
                        {'candidates': [{'content': {}}]},
                        {'candidates': [{'content': {'parts': []}}]},
                        {'candidates': [{'content': {'parts': [{}]}}]},
                        {'error': {'code': 400}},
                        gemini_payload(5), gemini_payload(None)):
            yield {'return_value': upstream_response(payload=payload)}
        for blank in ('', '   ', ' \n\t '):
            yield {'return_value': upstream_response(
                payload=gemini_payload(blank))}

    def test_every_failure_is_a_503_never_a_500(self):
        client = self.sign_in()
        for failure in self.failures():
            with mock.patch(POST_TARGET, **failure):
                response = self.improve(client)
            self.assertEqual(response.status_code, 503, failure)
            self.assertEqual(response.get_json(), UNAVAILABLE, failure)

    def test_failures_create_no_post(self):
        client = self.sign_in()
        for failure in self.failures():
            with mock.patch(POST_TARGET, **failure):
                self.improve(client)
        self.assertEqual(self.count_posts(), 0)


class ImproveNoKeyCase(ImproveTestBase):
    config_class = NoKeyConfig

    def test_no_key_makes_no_outbound_call_and_answers_503(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            response = self.improve(client)
        post.assert_not_called()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), UNAVAILABLE)
        self.assertEqual(self.count_posts(), 0)


class ImproveEmptyKeyCase(ImproveNoKeyCase):
    config_class = EmptyKeyConfig


class ImproveInputCase(ImproveTestBase):
    def test_blank_or_missing_text_is_a_400(self):
        client = self.sign_in()
        bodies = [{}, {'text': ''}, {'text': '   \n\t'}, {'text': None},
                  {'text': 5}, {'text': ['a']}, {'draft': 'hello'}, ['hello']]
        with mock.patch(POST_TARGET) as post:
            for body in bodies:
                response = client.post('/ai/improve', json=body)
                self.assertEqual(response.status_code, 400, body)
                self.assertEqual(response.get_json(), EMPTY, body)
        post.assert_not_called()

    def test_non_json_body_is_a_400(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET) as post:
            responses = [
                client.post('/ai/improve'),
                client.post('/ai/improve', data='plain words',
                            content_type='text/plain'),
                client.post('/ai/improve', data={'text': 'hello'}),
                client.post('/ai/improve', data='{',
                            content_type='application/json'),
            ]
        post.assert_not_called()
        for response in responses:
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json(), EMPTY)
        self.assertEqual(self.count_posts(), 0)

    def test_endpoint_needs_login(self):
        client = self.app.test_client()
        with mock.patch(POST_TARGET) as post:
            response = self.improve(client)
        post.assert_not_called()
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_only_post_is_allowed(self):
        client = self.sign_in()
        self.assertEqual(client.get('/ai/improve').status_code, 405)


class ImproveSecretCase(ImproveTestBase):
    def leaks(self):
        yield {'return_value': upstream_response(
            payload=gemini_payload('Hello world.'))}
        yield {'side_effect': requests.exceptions.Timeout(
            'timed out calling http://localhost/?key=' + FAKE_KEY)}
        yield {'side_effect': requests.exceptions.ConnectionError(
            'refused http://localhost/?key=' + FAKE_KEY)}
        yield {'side_effect': RuntimeError(FAKE_KEY)}
        yield {'return_value': upstream_response(
            status_code=500, body='rejected ' + FAKE_KEY,
            payload={'error': {'message': 'rejected ' + FAKE_KEY}})}
        yield {'return_value': upstream_response(
            status_code=403, body=FAKE_KEY,
            json_error=ValueError(FAKE_KEY))}
        yield {'return_value': upstream_response(
            payload={'error': {'message': 'bad key ' + FAKE_KEY}})}
        yield {'return_value': upstream_response(
            json_error=ValueError('bad key ' + FAKE_KEY))}
        yield {'return_value': upstream_response(
            payload=gemini_payload('  '))}

    def test_key_is_absent_from_every_response_body(self):
        client = self.sign_in()
        for leak in self.leaks():
            with mock.patch(POST_TARGET, **leak):
                response = self.improve(client)
            self.assertNotIn(FAKE_KEY, response.get_data(as_text=True))
            self.assertNotIn(FAKE_KEY, str(response.headers))

    def test_key_is_absent_from_the_log_on_every_path(self):
        client = self.sign_in()
        for leak in self.leaks():
            with mock.patch(POST_TARGET, **leak):
                self.improve(client)
        self.assertTrue(self.log.lines)
        self.assertNotIn(FAKE_KEY, self.log.text())

    def test_failure_log_names_only_the_class_or_the_status(self):
        client = self.sign_in()
        with mock.patch(POST_TARGET,
                        side_effect=requests.exceptions.ConnectionError(
                            'refused http://localhost/?key=' + FAKE_KEY)):
            self.improve(client)
        with mock.patch(POST_TARGET) as post:
            post.return_value = upstream_response(
                status_code=429, body='quota for ' + FAKE_KEY)
            self.improve(client)
        logged = self.log.text()
        self.assertIn('ConnectionError', logged)
        self.assertIn('429', logged)
        self.assertNotIn('refused', logged)
        self.assertNotIn('quota', logged)
        self.assertNotIn('Traceback', logged)

    def test_key_is_absent_from_the_home_page(self):
        client = self.sign_in()
        self.assertNotIn(FAKE_KEY, self.home(client))
        with mock.patch(POST_TARGET, side_effect=RuntimeError(FAKE_KEY)):
            self.improve(client)
        self.assertNotIn(FAKE_KEY, self.home(client))


class ImprovePageCase(ImproveTestBase):
    def tag(self, html, element_id):
        return re.search(r'<[a-z]+[^>]*id="%s"[^>]*>' % element_id,
                         html).group(0)

    def test_improve_button_sits_in_the_tools_row_and_starts_disabled(self):
        html = self.home(self.sign_in())
        button = self.tag(html, 'ai-improve-button')
        self.assertIn('type="button"', button)
        self.assertIn('disabled', button)
        self.assertIn('>Improve with AI</button>', html)
        tools = html.index('data-testid="post-tools"')
        self.assertLess(tools, html.index('id="ai-improve-button"'))
        self.assertLess(html.index('id="ai-improve-button"'),
                        html.index('value="Submit"'))

    def test_waiting_state_is_a_status_with_thinking_text(self):
        html = self.home(self.sign_in())
        status = self.tag(html, 'ai-improve-status')
        self.assertIn('role="status"', status)
        self.assertIn('hidden', status)
        self.assertIn('Thinking...', html)
        self.assertIn('spinner-border', html)

    def test_result_panel_has_use_and_discard_buttons(self):
        html = self.home(self.sign_in())
        self.assertIn('hidden', self.tag(html, 'ai-improve-result'))
        self.assertIn('>Use this</button>', html)
        self.assertIn('>Discard</button>', html)
        self.assertIn('type="button"', self.tag(html, 'ai-improve-use'))
        self.assertIn('type="button"', self.tag(html, 'ai-improve-discard'))

    def test_unavailable_message_is_shipped_hidden_for_the_script(self):
        html = self.home(self.sign_in())
        error = self.tag(html, 'ai-improve-error')
        self.assertIn('hidden', error)
        self.assertIn('AI help is unavailable right now', html)

    def test_page_points_the_script_at_the_endpoint(self):
        html = self.home(self.sign_in())
        self.assertIn('data-endpoint="/ai/improve"', html)
        self.assertIn('/static/ai_improve.js', html)

    def test_script_is_served_and_aborts_the_request_after_70_seconds(self):
        client = self.sign_in()
        response = client.get('/static/ai_improve.js')
        try:
            self.assertEqual(response.status_code, 200)
            script = response.get_data(as_text=True)
        finally:
            response.close()
        self.assertIn('AbortController', script)
        self.assertIn('70000', script)
        self.assertNotIn(FAKE_KEY, script)


if __name__ == '__main__':
    unittest.main(verbosity=2)
