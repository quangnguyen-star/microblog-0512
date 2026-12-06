#!/usr/bin/env python
from datetime import datetime, timedelta
import itertools
import logging
import os
import tempfile
from threading import Barrier, Event, Thread
import unittest
from unittest import mock
from flask import has_app_context
import requests
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import create_app, db, gemini, jobs, usage
from app.models import GeminiCall, JobRun, UsageCounter, User
from app.moderation import utcnow
from config import Config

FAKE_KEY = 'test-gemini-key'
POST_TARGET = 'app.gemini.requests.post'
NOW = datetime(2026, 12, 6, 10, 30, 15)
BUILTIN_JOBS = {
    'trending': ('app.feed.trending:trending_job', 'TRENDING_JOB_SECONDS'),
    'for_you': ('app.feed.for_you:for_you_job', 'FOR_YOU_JOB_SECONDS'),
    'digest': ('app.digest.jobs:digest_tick', 'DIGEST_JOB_SECONDS'),
    'articles': ('app.articles.publish:articles_job',
                 'ARTICLES_JOB_SECONDS'),
    'agents': ('app.agents.drafting:agents_tick', 'AGENTS_JOB_SECONDS'),
    'practice': ('app.practice.jobs:practice_job', 'PRACTICE_JOB_SECONDS'),
}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))

    def text(self):
        return '\n'.join(self.lines)


def answer(text='hello', prompt_tokens=11, output_tokens=7):
    return {'candidates': [{'content': {'parts': [{'text': text}]}}],
            'usageMetadata': {'promptTokenCount': prompt_tokens,
                              'candidatesTokenCount': output_tokens}}


def upstream(status_code=200, payload=None, json_error=None):
    response = mock.Mock(status_code=status_code)
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = payload
    return response


def serving(*responses):
    return mock.patch(POST_TARGET, side_effect=list(responses))


def gemini_rows():
    return db.session.scalars(
        sa.select(GeminiCall).order_by(GeminiCall.id)).all()


def counter_rows():
    return db.session.scalars(sa.select(UsageCounter)).all()


def job_row(name):
    return db.session.get(JobRun, name)


def stage_user(username):
    db.session.add(User(username=username, email=username + '@example.com'))


def user_exists(username):
    """Whether the user is in the database. Rolls back first, so that only
    what was committed counts and what is merely staged does not."""
    db.session.rollback()
    return db.session.scalar(
        sa.select(User.id).where(User.username == username)) is not None


def validate_ideas(data):
    if not isinstance(data, dict) or not isinstance(data.get('ideas'), list):
        raise ValueError('not the ideas shape')
    return [str(idea).strip() for idea in data['ideas']]


class PlatformCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        alice = User(username='alice', email='alice@example.com')
        db.session.add(alice)
        db.session.commit()
        self.alice_id = alice.id
        self.logs = LogCapture()
        self.app.logger.addHandler(self.logs)

    def tearDown(self):
        self.app.logger.removeHandler(self.logs)
        db.session.remove()
        db.drop_all()
        self.app_context.pop()


class GeminiEnabledTests(PlatformCase):
    def test_it_is_enabled_with_a_key(self):
        self.assertTrue(gemini.gemini_enabled())

    def test_it_is_not_enabled_without_one(self):
        for value in (None, '', '   '):
            with self.subTest(value=value):
                self.app.config['GEMINI_API_KEY'] = value
                self.assertFalse(gemini.gemini_enabled())


class GeminiRequestTests(PlatformCase):
    def test_the_request_has_the_documented_shape(self):
        with serving(upstream(payload=answer())) as post:
            gemini.call('say hi', feature='tests')
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(
            args, ('http://localhost:9999/models/test-model:generateContent',))
        self.assertEqual(kwargs['headers'], {'X-goog-api-key': FAKE_KEY})
        self.assertEqual(kwargs['json'], {
            'contents': [{'parts': [{'text': 'say hi'}]}],
            'generationConfig': {'thinkingConfig': {'thinkingBudget': 0}}})
        self.assertEqual(kwargs['timeout'], 60)
        self.assertIs(kwargs['allow_redirects'], False)

    def test_json_mode_and_the_timeout_are_passed_on(self):
        with serving(upstream(payload=answer('{}'))) as post:
            gemini.call('say hi', feature='tests', json_mode=True, timeout=12)
        kwargs = post.call_args.kwargs
        self.assertEqual(kwargs['json']['generationConfig'], {
            'thinkingConfig': {'thinkingBudget': 0},
            'responseMimeType': 'application/json'})
        self.assertEqual(kwargs['timeout'], 12)

    def test_a_trailing_slash_on_the_base_url_is_dropped(self):
        self.app.config['GEMINI_API_URL'] = 'http://localhost:9999/models/'
        with serving(upstream(payload=answer())) as post:
            gemini.call('say hi', feature='tests')
        self.assertEqual(
            post.call_args.args,
            ('http://localhost:9999/models/test-model:generateContent',))

    def test_a_key_with_a_pasted_newline_is_sent_trimmed(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY + '\n'
        with serving(upstream(payload=answer())) as post:
            gemini.call('say hi', feature='tests')
        self.assertEqual(post.call_args.kwargs['headers'],
                         {'X-goog-api-key': FAKE_KEY})

    def test_the_result_carries_the_text_status_and_token_counts(self):
        with serving(upstream(payload=answer('Hi there'))):
            result = gemini.call('say hi', feature='tests')
        self.assertEqual(result, gemini.GeminiResult('Hi there', 200, 11, 7))

    def test_missing_or_absurd_token_counts_are_none(self):
        payloads = [
            {'candidates': answer()['candidates']},
            answer(prompt_tokens=-1, output_tokens=2 ** 40),
            answer(prompt_tokens=True, output_tokens='7'),
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with serving(upstream(payload=payload)):
                    result = gemini.call('say hi', feature='tests')
                self.assertEqual(result.text, 'hello')
                self.assertIsNone(result.prompt_tokens)
                self.assertIsNone(result.output_tokens)


class GeminiUnavailableTests(PlatformCase):
    def test_no_key_means_unavailable_and_no_http_call(self):
        for value in (None, '', '  '):
            with self.subTest(value=value):
                self.app.config['GEMINI_API_KEY'] = value
                with serving() as post:
                    with self.assertRaises(gemini.GeminiUnavailable):
                        gemini.call('say hi', feature='tests')
                    with self.assertRaises(gemini.GeminiUnavailable):
                        gemini.generate_json(
                            'say hi', validate_ideas, feature='tests')
                post.assert_not_called()
                self.assertEqual(gemini_rows(), [])


class GeminiRowTests(PlatformCase):
    def test_a_call_writes_one_row_without_any_text(self):
        with serving(upstream(payload=answer('secret answer'))):
            gemini.call('secret prompt', feature='tests',
                        user_id=self.alice_id, prompt_version='p1')
        [row] = gemini_rows()
        self.assertEqual(
            (row.feature, row.user_id, row.prompt_version, row.prompt_tokens,
             row.output_tokens, row.http_status, row.outcome),
            ('tests', self.alice_id, 'p1', 11, 7, 200, 'ok'))
        self.assertGreaterEqual(row.duration_ms, 0)
        values = ' '.join(str(getattr(row, column.name))
                          for column in GeminiCall.__table__.columns)
        self.assertNotIn('secret', values)

    def test_every_call_writes_its_own_row(self):
        with serving(upstream(payload=answer()),
                     upstream(payload=answer())):
            gemini.call('one', feature='tests')
            gemini.call('two', feature='other')
        self.assertEqual([row.feature for row in gemini_rows()],
                         ['tests', 'other'])

    def test_a_failed_row_write_does_not_fail_the_call(self):
        with serving(upstream(payload=answer())), \
                mock.patch('app.gemini.GeminiCall', side_effect=RuntimeError):
            result = gemini.call('say hi', feature='tests')
        self.assertEqual(result.text, 'hello')
        self.assertIn('Gemini call row not written: RuntimeError',
                      self.logs.text())


    def test_a_failed_row_write_keeps_the_callers_staged_work(self):
        stage_user('bob')
        with serving(upstream(payload=answer())):
            result = gemini.call('say hi', feature=None)
        self.assertEqual(result.text, 'hello')
        self.assertIn('Gemini call row not written: IntegrityError',
                      self.logs.text())
        self.assertEqual(gemini_rows(), [])
        self.assertTrue(user_exists('bob'))

    def test_the_callers_staged_work_is_committed_with_the_row(self):
        stage_user('bob')
        with serving(upstream(payload=answer())):
            gemini.call('say hi', feature='tests')
        self.assertEqual(len(gemini_rows()), 1)
        self.assertTrue(user_exists('bob'))

    def test_staged_work_that_cannot_be_flushed_is_the_callers_error(self):
        db.session.add(User(username='alice', email='alice@example.com'))
        with serving(upstream(payload=answer())):
            with self.assertRaises(IntegrityError):
                gemini.call('say hi', feature='tests')
        db.session.rollback()


class GeminiFailureTests(PlatformCase):
    def fails_with(self, outcome, *responses):
        with serving(*responses):
            with self.assertRaises(gemini.GeminiError) as caught:
                gemini.call('say hi', feature='tests')
        self.assertEqual(caught.exception.outcome, outcome)
        return caught.exception

    def test_a_timeout_is_the_timeout_outcome(self):
        for error in (requests.Timeout(), requests.ConnectTimeout(),
                      requests.ReadTimeout()):
            with self.subTest(error=type(error).__name__):
                self.fails_with('timeout', error)
                row = gemini_rows()[-1]
                self.assertEqual(
                    (row.outcome, row.http_status, row.prompt_tokens),
                    ('timeout', None, None))

    def test_a_status_other_than_200_is_http_error_with_the_status(self):
        for status in (302, 400, 403, 429, 500, 503):
            with self.subTest(status=status):
                error = self.fails_with(
                    'http_error', upstream(status_code=status))
                self.assertEqual(error.http_status, status)
                row = gemini_rows()[-1]
                self.assertEqual((row.outcome, row.http_status),
                                 ('http_error', status))

    def test_a_connection_failure_is_http_error_without_a_status(self):
        errors = (
            requests.ConnectionError(), RuntimeError('boom'),
            requests.exceptions.InvalidHeader('bad header'),
            UnicodeEncodeError('latin-1', '\u043a', 0, 1, 'not latin-1'))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.fails_with('http_error', error)
                row = gemini_rows()[-1]
                self.assertEqual((row.outcome, row.http_status),
                                 ('http_error', None))

    def test_a_malformed_body_is_bad_body(self):
        bodies = [
            {'json_error': ValueError('not json')},
            {'payload': {}},
            {'payload': {'candidates': []}},
            {'payload': {'candidates': [{}]}},
            {'payload': {'candidates': [{'content': {'parts': []}}]}},
            {'payload': []},
            {'payload': None},
            {'payload': answer(5)},
            {'payload': answer('')},
            {'payload': answer('   ')},
        ]
        for body in bodies:
            with self.subTest(body=body):
                error = self.fails_with('bad_body', upstream(**body))
                self.assertEqual(error.http_status, 200)
                row = gemini_rows()[-1]
                self.assertEqual((row.outcome, row.http_status),
                                 ('bad_body', 200))


    def test_a_body_that_cannot_be_read_is_bad_body_with_a_row(self):
        errors = (RecursionError(), RuntimeError('boom'),
                  AttributeError('boom'),
                  UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                failure = self.fails_with(
                    'bad_body', upstream(json_error=error))
                self.assertEqual(failure.http_status, 200)
                row = gemini_rows()[-1]
                self.assertEqual((row.outcome, row.http_status),
                                 ('bad_body', 200))
                self.assertIn(type(error).__name__, self.logs.text())

    def test_a_key_that_cannot_be_a_header_is_http_error_with_a_row(self):
        keys = ('\u043a\u043b\u044e\u0447', 'abc\ndef', 'abc\rdef')
        for key in keys:
            with self.subTest(key=repr(key)):
                self.app.config['GEMINI_API_KEY'] = key
                with self.assertRaises(gemini.GeminiError) as caught:
                    gemini.call('say hi', feature='tests')
                self.assertEqual(caught.exception.outcome, 'http_error')
                self.assertIsNone(caught.exception.http_status)
                row = gemini_rows()[-1]
                self.assertEqual((row.outcome, row.http_status),
                                 ('http_error', None))
                self.assertNotIn(key, self.logs.text())


class GeminiSecretTests(PlatformCase):
    def leaks(self):
        yield requests.Timeout('timed out calling http://x/?key=' + FAKE_KEY)
        yield requests.ConnectionError('refused http://x/?key=' + FAKE_KEY)
        yield RuntimeError(FAKE_KEY)
        yield upstream(status_code=500, payload={'error': FAKE_KEY})
        yield upstream(json_error=ValueError('bad key ' + FAKE_KEY))
        yield upstream(payload=answer(FAKE_KEY + '?'))

    def test_the_key_reaches_no_error_log_or_row(self):
        for leak in self.leaks():
            with self.subTest(leak=repr(leak)[:40]):
                with serving(leak):
                    try:
                        gemini.call('say hi', feature='tests')
                    except gemini.GeminiError as error:
                        seen = [str(error), repr(error)]
                    else:
                        seen = []
                seen.append(self.logs.text())
                seen.extend(
                    str(getattr(row, column.name))
                    for row in gemini_rows()
                    for column in GeminiCall.__table__.columns)
                self.assertNotIn(FAKE_KEY, ' '.join(seen))

    def test_a_failure_is_logged_by_class_and_outcome(self):
        with serving(RuntimeError(FAKE_KEY)):
            with self.assertRaises(gemini.GeminiError):
                gemini.call('say hi', feature='tests')
        self.assertIn('RuntimeError', self.logs.text())
        self.assertIn('http_error', self.logs.text())
        self.assertNotIn(FAKE_KEY, self.logs.text())


class GenerateJsonTests(PlatformCase):
    def test_a_valid_first_answer_makes_one_call(self):
        with serving(upstream(payload=answer('{"ideas": [" a ", "b"]}'))) \
                as post:
            result = gemini.generate_json(
                'make ideas', validate_ideas, feature='tests')
        self.assertEqual(result, ['a', 'b'])
        post.assert_called_once()
        self.assertEqual(
            post.call_args.kwargs['json']['generationConfig']
            ['responseMimeType'], 'application/json')
        self.assertEqual([row.outcome for row in gemini_rows()], ['ok'])

    def test_what_validate_returns_is_returned_even_when_empty(self):
        with serving(upstream(payload=answer('{"ideas": []}'))) as post:
            result = gemini.generate_json(
                'make ideas', validate_ideas, feature='tests')
        self.assertEqual(result, [])
        post.assert_called_once()

    def test_bad_json_makes_exactly_one_repair_call(self):
        with serving(upstream(payload=answer('not json')),
                     upstream(payload=answer('{"ideas": ["x"]}'))) as post:
            result = gemini.generate_json(
                'make ideas', validate_ideas, feature='tests')
        self.assertEqual(result, ['x'])
        self.assertEqual(post.call_count, 2)
        sent = [call.kwargs['json']['contents'][0]['parts'][0]['text']
                for call in post.call_args_list]
        self.assertEqual(sent, ['make ideas',
                                'make ideas' + gemini.REPAIR_NOTE])
        self.assertEqual([row.outcome for row in gemini_rows()],
                         ['bad_schema', 'ok'])

    def test_a_bad_shape_makes_exactly_one_repair_call(self):
        with serving(upstream(payload=answer('["a"]')),
                     upstream(payload=answer('{"ideas": ["x"]}'))) as post:
            result = gemini.generate_json(
                'make ideas', validate_ideas, feature='tests')
        self.assertEqual(result, ['x'])
        self.assertEqual(post.call_count, 2)

    def test_json_too_deep_to_parse_counts_as_bad_json(self):
        deep = '[' * 100000 + ']' * 100000
        with serving(upstream(payload=answer(deep)),
                     upstream(payload=answer('{"ideas": ["x"]}'))) as post:
            result = gemini.generate_json(
                'make ideas', validate_ideas, feature='tests')
        self.assertEqual(result, ['x'])
        self.assertEqual(post.call_count, 2)

    def test_any_exception_from_validate_is_a_schema_failure(self):
        errors = (TypeError('secret detail'), KeyError('ideas'),
                  AttributeError('secret detail'), IndexError('x'),
                  RuntimeError('secret detail'))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                before = len(gemini_rows())
                validate = mock.Mock(side_effect=error)
                with serving(upstream(payload=answer('{"ideas": []}')),
                             upstream(payload=answer('{"ideas": []}'))) \
                        as post:
                    with self.assertRaises(gemini.GeminiError) as caught:
                        gemini.generate_json(
                            'make ideas', validate, feature='tests')
                self.assertEqual(caught.exception.outcome, 'bad_schema')
                self.assertEqual(post.call_count, 2)
                self.assertEqual(validate.call_count, 2)
                self.assertEqual(
                    [(row.outcome, row.http_status)
                     for row in gemini_rows()[before:]],
                    [('bad_schema', 200)] * 2)
                self.assertIn(type(error).__name__, self.logs.text())
        self.assertNotIn('secret detail', self.logs.text())

    def test_a_validator_that_indexes_a_wrong_answer_gets_one_repair(self):
        validators = (lambda data: data['ideas'],
                      lambda data: data.get('ideas'))
        for validate in validators:
            for text in ('[]', '"x"', '{}', '5', 'null'):
                with self.subTest(text=text):
                    before = len(gemini_rows())
                    with serving(upstream(payload=answer(text)),
                                 upstream(payload=answer(
                                     '{"ideas": ["a"]}'))) as post:
                        try:
                            result = gemini.generate_json(
                                'make ideas', validate, feature='tests')
                        except gemini.GeminiError:
                            self.fail('the repair call was not made')
                    self.assertEqual(result, ['a'])
                    self.assertEqual(post.call_count, 2)
                    self.assertEqual(
                        [row.outcome for row in gemini_rows()[before:]],
                        ['bad_schema', 'ok'])

    def test_a_json_fence_is_stripped_before_parsing(self):
        fenced = ('```json\n{"ideas": ["a"]}\n```',
                  '```\n{"ideas": ["a"]}\n```',
                  '  ```JSON\n{"ideas": ["a"]}\n```\n',
                  '```json {"ideas": ["a"]}```')
        for text in fenced:
            with self.subTest(text=text):
                with serving(upstream(payload=answer(text))) as post:
                    result = gemini.generate_json(
                        'make ideas', validate_ideas, feature='tests')
                self.assertEqual(result, ['a'])
                post.assert_called_once()

    def test_backticks_inside_the_json_are_left_alone(self):
        with serving(upstream(
                payload=answer('{"ideas": ["```x```"]}'))) as post:
            result = gemini.generate_json(
                'make ideas', validate_ideas, feature='tests')
        self.assertEqual(result, ['```x```'])
        post.assert_called_once()

    def test_two_bad_answers_are_bad_schema_after_two_calls(self):
        with serving(upstream(payload=answer('nope')),
                     upstream(payload=answer('{"ideas": 5}'))) as post:
            with self.assertRaises(gemini.GeminiError) as caught:
                gemini.generate_json(
                    'make ideas', validate_ideas, feature='tests')
        self.assertEqual(caught.exception.outcome, 'bad_schema')
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            [(row.outcome, row.http_status) for row in gemini_rows()],
            [('bad_schema', 200), ('bad_schema', 200)])

    def test_repair_off_gives_up_after_one_call(self):
        with serving(upstream(payload=answer('nope'))) as post:
            with self.assertRaises(gemini.GeminiError) as caught:
                gemini.generate_json('make ideas', validate_ideas,
                                     feature='tests', repair=False)
        self.assertEqual(caught.exception.outcome, 'bad_schema')
        post.assert_called_once()

    def test_a_failed_call_is_not_repaired(self):
        for failure in (requests.Timeout(), upstream(status_code=500),
                        upstream(payload={})):
            with self.subTest(failure=repr(failure)[:30]):
                with serving(failure) as post:
                    with self.assertRaises(gemini.GeminiError) as caught:
                        gemini.generate_json(
                            'make ideas', validate_ideas, feature='tests')
                self.assertNotEqual(caught.exception.outcome, 'bad_schema')
                post.assert_called_once()

    def test_a_failed_repair_call_keeps_its_own_outcome(self):
        with serving(upstream(payload=answer('nope')),
                     requests.Timeout()) as post:
            with self.assertRaises(gemini.GeminiError) as caught:
                gemini.generate_json(
                    'make ideas', validate_ideas, feature='tests')
        self.assertEqual(caught.exception.outcome, 'timeout')
        self.assertEqual(post.call_count, 2)

    def test_the_options_reach_every_call_and_row(self):
        with serving(upstream(payload=answer('nope')),
                     upstream(payload=answer('{"ideas": []}'))) as post:
            gemini.generate_json(
                'make ideas', validate_ideas, feature='plan',
                user_id=self.alice_id, timeout=33, prompt_version='p2')
        self.assertEqual([call.kwargs['timeout']
                          for call in post.call_args_list], [33, 33])
        self.assertEqual(
            [(row.feature, row.user_id, row.prompt_version)
             for row in gemini_rows()],
            [('plan', self.alice_id, 'p2')] * 2)


class UsageTests(PlatformCase):
    def at(self, moment):
        return mock.patch('app.usage.utcnow', return_value=moment)

    def test_it_counts_up_to_the_cap_and_then_refuses(self):
        results = [usage.reserve('translate', 1, 3, 'hour') for _ in range(5)]
        self.assertEqual(results, [True, True, True, False, False])
        self.assertEqual(usage.used('translate', 1, 'hour'), 3)
        self.assertEqual([row.count for row in counter_rows()], [3])

    def test_nothing_is_used_before_the_first_reserve(self):
        self.assertEqual(usage.used('translate', 1, 'hour'), 0)
        self.assertEqual(counter_rows(), [])

    def test_a_cap_of_zero_or_less_refuses_and_writes_nothing(self):
        for cap in (0, -1):
            with self.subTest(cap=cap):
                self.assertFalse(usage.reserve('translate', 1, cap, 'hour'))
        self.assertEqual(counter_rows(), [])

    def test_subjects_and_scopes_count_apart(self):
        self.assertTrue(usage.reserve('translate', 1, 1, 'day'))
        self.assertFalse(usage.reserve('translate', 1, 1, 'day'))
        self.assertTrue(usage.reserve('translate', 2, 1, 'day'))
        self.assertTrue(usage.reserve('plan', 1, 1, 'day'))
        self.assertEqual(usage.used('translate', 1, 'day'), 1)
        self.assertEqual(usage.used('plan', 2, 'day'), 0)

    def test_an_unknown_window_is_refused(self):
        with self.assertRaises(ValueError):
            usage.reserve('translate', 1, 5, 'week')
        with self.assertRaises(ValueError):
            usage.used('translate', 1, 'week')
        self.assertEqual(counter_rows(), [])

    def test_the_buckets_are_named_by_the_utc_window(self):
        with self.at(NOW):
            for window in ('hour', 'day', 'month'):
                usage.reserve('translate', 1, 5, window)
        buckets = sorted(row.bucket for row in counter_rows())
        self.assertEqual(buckets, ['day:2026-12-06', 'hour:2026-12-06T10',
                                   'month:2026-12'])

    def test_each_window_rolls_at_its_utc_boundary(self):
        rolls = [
            ('hour', datetime(2026, 12, 6, 10, 59, 59),
             datetime(2026, 12, 6, 11, 0, 0)),
            ('day', datetime(2026, 12, 6, 23, 59, 59),
             datetime(2026, 12, 7, 0, 0, 0)),
            ('month', datetime(2026, 12, 31, 23, 59, 59),
             datetime(2027, 1, 1, 0, 0, 0)),
        ]
        for window, before, after in rolls:
            with self.subTest(window=window):
                with self.at(before):
                    self.assertTrue(usage.reserve('roll', 1, 1, window))
                    self.assertFalse(usage.reserve('roll', 1, 1, window))
                    self.assertEqual(usage.used('roll', 1, window), 1)
                with self.at(after):
                    self.assertEqual(usage.used('roll', 1, window), 0)
                    self.assertTrue(usage.reserve('roll', 1, 1, window))
                    self.assertFalse(usage.reserve('roll', 1, 1, window))

    def test_a_window_does_not_roll_early(self):
        with self.at(datetime(2026, 12, 6, 10, 0, 0)):
            self.assertTrue(usage.reserve('roll', 1, 2, 'day'))
        with self.at(datetime(2026, 12, 6, 23, 59, 59)):
            self.assertTrue(usage.reserve('roll', 1, 2, 'day'))
            self.assertFalse(usage.reserve('roll', 1, 2, 'day'))
            self.assertEqual(usage.used('roll', 1, 'day'), 2)

    def test_the_last_slot_goes_to_one_of_two_sequential_callers(self):
        with self.at(NOW):
            db.session.add(UsageCounter(
                scope='translate', subject_id=1, bucket='hour:2026-12-06T10',
                count=4))
            db.session.commit()
            first = usage.reserve('translate', 1, 5, 'hour')
            second = usage.reserve('translate', 1, 5, 'hour')
        self.assertEqual((first, second), (True, False))
        self.assertEqual([row.count for row in counter_rows()], [5])


class UsageStagedWorkTests(PlatformCase):
    """`reserve` commits the caller's session, the same way on every path."""

    def test_staged_work_is_committed_when_the_counter_row_is_new(self):
        stage_user('bob')
        self.assertTrue(usage.reserve('translate', 1, 5, 'day'))
        self.assertTrue(user_exists('bob'))

    def test_staged_work_is_committed_when_the_counter_row_exists(self):
        self.assertTrue(usage.reserve('translate', 1, 5, 'day'))
        stage_user('bob')
        self.assertTrue(usage.reserve('translate', 1, 5, 'day'))
        self.assertTrue(user_exists('bob'))
        self.assertEqual(usage.used('translate', 1, 'day'), 2)

    def test_staged_work_is_committed_when_the_cap_is_reached(self):
        self.assertTrue(usage.reserve('translate', 1, 1, 'day'))
        stage_user('bob')
        self.assertFalse(usage.reserve('translate', 1, 1, 'day'))
        self.assertTrue(user_exists('bob'))

    def test_staged_work_is_committed_when_the_cap_is_below_one(self):
        stage_user('bob')
        self.assertFalse(usage.reserve('translate', 1, 0, 'day'))
        self.assertTrue(user_exists('bob'))

    def test_creating_the_row_never_rolls_the_session_back(self):
        stage_user('bob')
        usage.ensure_counter('translate', 1, 'day:2026-12-06')
        usage.ensure_counter('translate', 1, 'day:2026-12-06')
        db.session.commit()
        self.assertTrue(user_exists('bob'))
        self.assertEqual([row.count for row in counter_rows()], [0])

    def test_a_refused_call_touches_nothing_the_caller_staged(self):
        stage_user('bob')
        with self.assertRaises(ValueError):
            usage.reserve('translate', None, 5, 'day')
        with self.assertRaises(ValueError):
            usage.reserve('translate', 1, 5, 'week')
        self.assertFalse(user_exists('bob'))

    def test_a_missing_or_blank_scope_or_subject_raises(self):
        refused = ((None, 1), ('', 1), ('   ', 1), (5, 1), ('x' * 33, 1),
                   ('x', None), ('x', '1'), ('x', 1.5))
        for scope, subject in refused:
            with self.subTest(scope=scope, subject=subject):
                with self.assertRaises(ValueError):
                    usage.reserve(scope, subject, 5, 'day')
        self.assertEqual(counter_rows(), [])

    def test_a_subject_of_zero_and_the_longest_scope_are_fine(self):
        self.assertTrue(usage.reserve('x' * 32, 0, 1, 'day'))
        self.assertEqual(usage.used('x' * 32, 0, 'day'), 1)


class FileDatabaseCase(unittest.TestCase):
    """A real file database, so that threads hold connections of their own."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        uri = 'sqlite:///' + os.path.join(folder.name, 'platform.db')
        config = type('FileConfig', (TestConfig,),
                      {'SQLALCHEMY_DATABASE_URI': uri})
        self.app = create_app(config)
        with self.app.app_context():
            db.create_all()
        self.addCleanup(self.dispose)

    def dispose(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def race(self, work, workers):
        """Run `work()` in `workers` threads that start together, and return
        what each returned."""
        barrier = Barrier(workers)
        results = []
        errors = []

        def run():
            try:
                with self.app.app_context():
                    barrier.wait(timeout=10)
                    results.append(work())
            except Exception as exc:
                errors.append(repr(exc))

        threads = [Thread(target=run) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), workers)
        return results


class ConcurrentUsageTests(FileDatabaseCase):
    def test_two_racers_for_the_last_slot_get_exactly_one(self):
        with mock.patch('app.usage.utcnow', return_value=NOW):
            with self.app.app_context():
                db.session.add(UsageCounter(
                    scope='translate', subject_id=1,
                    bucket='hour:2026-12-06T10', count=4))
                db.session.commit()
            results = self.race(
                lambda: usage.reserve('translate', 1, 5, 'hour'), 2)
            with self.app.app_context():
                self.assertEqual(usage.used('translate', 1, 'hour'), 5)
        self.assertEqual(sorted(results), [False, True])

    def test_racers_on_a_new_counter_never_pass_the_cap(self):
        with mock.patch('app.usage.utcnow', return_value=NOW):
            results = self.race(
                lambda: usage.reserve('translate', 1, 2, 'hour'), 6)
            with self.app.app_context():
                self.assertEqual(usage.used('translate', 1, 'hour'), 2)
        self.assertEqual(sorted(results), [False] * 4 + [True] * 2)

    def test_racers_keep_their_staged_work_whichever_way_they_go(self):
        numbers = itertools.count()

        def work():
            username = 'racer%d' % next(numbers)
            stage_user(username)
            return username, usage.reserve('translate', 1, 2, 'hour')

        with mock.patch('app.usage.utcnow', return_value=NOW):
            results = self.race(work, 6)
            with self.app.app_context():
                saved = db.session.scalars(sa.select(User.username)).all()
                self.assertEqual(usage.used('translate', 1, 'hour'), 2)
        self.assertEqual(sorted(saved), sorted(name for name, _ in results))
        self.assertEqual(sorted(taken for _, taken in results),
                         [False] * 4 + [True] * 2)


class JobsCase(PlatformCase):
    def setUp(self):
        super().setUp()
        registry = mock.patch.dict(jobs._jobs)
        registry.start()
        self.addCleanup(registry.stop)

    def probe(self, result=None, seconds=60):
        fn = mock.Mock(return_value=result)
        jobs.register_job('probe', fn, seconds)
        return fn


class RegistryTests(JobsCase):
    def test_the_six_jobs_are_registered_with_their_keys_and_entry_points(
            self):
        registered = {name: (job.fn, job.seconds)
                      for name, job in jobs._jobs.items()}
        for name, expected in BUILTIN_JOBS.items():
            self.assertEqual(registered.get(name), expected, name)
        self.assertLessEqual(set(BUILTIN_JOBS), set(jobs.list_jobs()))

    def test_every_entry_point_resolves_to_a_callable(self):
        for name, (path, _) in BUILTIN_JOBS.items():
            self.assertTrue(callable(jobs.resolve(path)), name)

    def test_the_intervals_come_from_config(self):
        for name, (_, key) in BUILTIN_JOBS.items():
            self.assertEqual(jobs.interval_of(self.app, jobs._jobs[name]),
                             self.app.config[key], name)
        self.app.config['TRENDING_JOB_SECONDS'] = 7
        self.assertEqual(
            jobs.interval_of(self.app, jobs._jobs['trending']), 7)

    def test_an_interval_is_a_number_or_a_config_key(self):
        self.probe(seconds=45)
        self.assertEqual(jobs.interval_of(self.app, jobs._jobs['probe']), 45)
        jobs.register_job('probe', mock.Mock(), 'PROBE_SECONDS')
        self.assertEqual(jobs.interval_of(self.app, jobs._jobs['probe']), 0)
        self.app.config['PROBE_SECONDS'] = 9
        self.assertEqual(jobs.interval_of(self.app, jobs._jobs['probe']), 9)

    def test_a_second_registration_replaces_the_first(self):
        self.probe()
        later = self.probe(result={'later': 1})
        self.assertEqual(jobs.list_jobs().count('probe'), 1)
        self.assertEqual(jobs.run_job('probe'), {'later': 1})
        later.assert_called_once()

    def test_a_job_name_must_fit_the_table(self):
        for name in ('', 'x' * 33):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    jobs.register_job(name, mock.Mock(), 60)

    def test_registering_a_path_that_does_not_import_is_fine(self):
        jobs.register_job('ghost', 'no.such.module:job', 60)
        self.assertIn('ghost', jobs.list_jobs())

    def test_a_path_names_a_module_and_an_attribute(self):
        self.assertIs(jobs.resolve('os.path:basename'), os.path.basename)
        fn = mock.Mock()
        self.assertIs(jobs.resolve(fn), fn)


class RunJobTests(JobsCase):
    def test_it_runs_the_job_with_now_and_returns_its_result(self):
        fn = self.probe(result={'done': 3})
        self.assertEqual(jobs.run_job('probe', now=NOW), {'done': 3})
        fn.assert_called_once_with(now=NOW)

    def test_now_defaults_to_none_for_the_job_to_decide(self):
        fn = self.probe()
        self.assertIsNone(jobs.run_job('probe'))
        fn.assert_called_once_with(now=None)

    def test_an_unknown_name_is_a_key_error(self):
        with self.assertRaises(KeyError):
            jobs.run_job('nope')

    def test_a_run_notes_its_times_and_frees_the_lease(self):
        self.probe()
        before = utcnow()
        jobs.run_job('probe')
        row = job_row('probe')
        self.assertIsNone(row.locked_until)
        self.assertIsNone(row.last_error)
        self.assertGreaterEqual(row.last_started_at, before)
        self.assertGreaterEqual(row.last_finished_at, row.last_started_at)

    def test_two_sequential_runs_both_run(self):
        fn = self.probe(result={'done': 1})
        self.assertEqual(jobs.run_job('probe'), {'done': 1})
        self.assertEqual(jobs.run_job('probe'), {'done': 1})
        self.assertEqual(fn.call_count, 2)

    def test_a_held_lease_gives_none_and_runs_nothing(self):
        fn = self.probe(result={'done': 1})
        held = utcnow() + timedelta(hours=1)
        db.session.add(JobRun(name='probe', locked_until=held))
        db.session.commit()
        self.assertIsNone(jobs.run_job('probe'))
        fn.assert_not_called()
        self.assertEqual(job_row('probe').locked_until, held)

    def test_a_lease_that_ran_out_is_taken_over(self):
        fn = self.probe(result={'done': 1})
        db.session.add(JobRun(
            name='probe', locked_until=utcnow() - timedelta(minutes=1)))
        db.session.commit()
        self.assertEqual(jobs.run_job('probe'), {'done': 1})
        fn.assert_called_once()

    def test_the_lease_is_held_while_the_job_runs(self):
        seen = {}

        def job(now=None):
            seen['lease'] = db.session.scalar(
                sa.select(JobRun.locked_until).where(
                    JobRun.name == 'probe'))
            seen['nested'] = jobs.run_job('probe')
            return {'done': 1}

        jobs.register_job('probe', job, 60)
        self.assertEqual(jobs.run_job('probe'), {'done': 1})
        self.assertGreater(seen['lease'], utcnow())
        self.assertIsNone(seen['nested'])

    def test_a_lease_another_runner_took_is_not_released(self):
        other = utcnow() + timedelta(hours=2)

        def job(now=None):
            db.session.execute(
                sa.update(JobRun).where(JobRun.name == 'probe')
                .values(locked_until=other))
            db.session.commit()

        jobs.register_job('probe', job, 60)
        jobs.run_job('probe')
        self.assertEqual(job_row('probe').locked_until, other)

    def test_a_failing_job_raises_notes_its_class_and_frees_the_lease(self):
        fn = self.probe()
        fn.side_effect = RuntimeError('secret detail')
        with self.assertRaises(RuntimeError):
            jobs.run_job('probe')
        row = job_row('probe')
        self.assertEqual(row.last_error, 'RuntimeError')
        self.assertIsNone(row.locked_until)
        fn.side_effect = None
        fn.return_value = {'done': 1}
        self.assertEqual(jobs.run_job('probe'), {'done': 1})
        self.assertIsNone(job_row('probe').last_error)

    def test_a_job_that_left_the_session_failed_still_frees_the_lease(self):
        seen = {}

        def job(now=None):
            db.session.add(User(username='alice', email='alice@example.com'))
            try:
                db.session.flush()
            except IntegrityError:
                pass
            seen['active'] = db.session.is_active
            return {'done': 1}

        jobs.register_job('probe', job, 60)
        self.assertEqual(jobs.run_job('probe'), {'done': 1})
        self.assertFalse(seen['active'])
        row = job_row('probe')
        self.assertIsNone(row.locked_until)
        self.assertIsNone(row.last_error)
        self.assertIsNotNone(row.last_finished_at)

    def test_a_failed_session_does_not_hide_a_jobs_own_error(self):
        def job(now=None):
            db.session.add(User(username='alice', email='alice@example.com'))
            try:
                db.session.flush()
            except IntegrityError:
                raise ValueError('after a failed flush') from None

        jobs.register_job('probe', job, 60)
        with self.assertRaises(ValueError):
            jobs.run_job('probe')
        row = job_row('probe')
        self.assertEqual(row.last_error, 'ValueError')
        self.assertIsNone(row.locked_until)

    def test_a_job_that_exits_does_not_keep_the_lease(self):
        for error in (SystemExit(1), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                fn = self.probe()
                fn.side_effect = error
                with self.assertRaises(type(error)):
                    jobs.run_job('probe')
                row = job_row('probe')
                self.assertEqual(row.last_error, type(error).__name__)
                self.assertIsNone(row.locked_until)
                fn.side_effect = None
                fn.return_value = {'done': 1}
                self.assertEqual(jobs.run_job('probe'), {'done': 1})

    def test_attempt_job_tells_a_held_lease_from_a_job_with_no_result(self):
        self.probe()
        self.assertEqual(jobs.attempt_job('probe'), (True, None))
        db.session.execute(sa.update(JobRun).values(
            locked_until=utcnow() + timedelta(hours=1)))
        db.session.commit()
        self.assertEqual(jobs.attempt_job('probe'), (False, None))

    def test_a_key_error_inside_a_job_is_the_jobs_own(self):
        fn = self.probe()
        fn.side_effect = KeyError('week_key')
        with self.assertRaises(KeyError):
            jobs.run_job('probe')
        self.assertEqual(job_row('probe').last_error, 'KeyError')

    def test_an_entry_point_that_does_not_import_is_a_failed_run(self):
        jobs.register_job('ghost', 'no.such.module:job', 60)
        with self.assertRaises(ImportError):
            jobs.run_job('ghost')
        row = job_row('ghost')
        self.assertEqual(row.last_error, 'ModuleNotFoundError')
        self.assertIsNone(row.locked_until)


class ClaimLeaseTests(JobsCase):
    def claim(self, seconds, interval=None):
        """Claim and release the lease of `probe` `seconds` after NOW."""
        moment = NOW + timedelta(seconds=seconds)
        with mock.patch('app.jobs.utcnow', return_value=moment):
            until = jobs.claim_lease('probe', interval)
            if until is not None:
                jobs.release_lease('probe', until, None)
        return until is not None

    def test_an_interval_is_checked_by_the_claim_itself(self):
        self.assertTrue(self.claim(0, 60))
        self.assertFalse(self.claim(30, 60))
        self.assertFalse(self.claim(58, 60))
        self.assertTrue(self.claim(59, 60))
        self.assertFalse(self.claim(100, 60))
        self.assertTrue(self.claim(118, 60))

    def test_a_short_interval_gives_up_at_most_half_of_it(self):
        self.assertTrue(self.claim(0, 2))
        self.assertFalse(self.claim(0.9, 2))
        self.assertTrue(self.claim(1, 2))

    def test_without_an_interval_only_the_lease_counts(self):
        self.assertTrue(self.claim(0))
        self.assertTrue(self.claim(1))
        self.assertTrue(self.claim(1, None))
        self.assertTrue(self.claim(1, 0))

    def test_a_refused_claim_leaves_the_row_as_it_was(self):
        self.assertTrue(self.claim(0, 60))
        before = (job_row('probe').last_started_at,
                  job_row('probe').last_finished_at)
        self.assertFalse(self.claim(10, 60))
        row = job_row('probe')
        self.assertEqual((row.last_started_at, row.last_finished_at), before)
        self.assertIsNone(row.locked_until)


class ConcurrentLeaseTests(FileDatabaseCase):
    def test_racers_for_the_lease_get_exactly_one(self):
        results = self.race(lambda: jobs.claim_lease('probe'), 4)
        self.assertEqual(len([r for r in results if r is not None]), 1)


class SchedulerCase(JobsCase):
    def setUp(self):
        super().setUp()
        started = mock.patch.object(jobs, '_scheduler_started', False)
        started.start()
        self.addCleanup(started.stop)

    def live_app(self):
        app = create_app(TestConfig)
        app.config.update(TESTING=False)
        return app


class StartSchedulerTests(SchedulerCase):
    def setUp(self):
        super().setUp()
        jobs._jobs.clear()

    def test_create_app_under_testing_starts_nothing(self):
        self.probe()
        with mock.patch('app.jobs.Thread') as thread:
            create_app(TestConfig)
        thread.assert_not_called()

    def test_nothing_starts_under_testing(self):
        self.probe()
        with mock.patch('app.jobs.Thread') as thread:
            self.assertIsNone(jobs.start_job_scheduler(self.app))
        thread.assert_not_called()

    def test_nothing_starts_when_every_interval_is_zero_or_less(self):
        jobs.register_job('probe', mock.Mock(), 'PROBE_SECONDS')
        jobs.register_job('other', mock.Mock(), 0)
        for seconds in (0, -1, None):
            with self.subTest(seconds=seconds):
                app = self.live_app()
                app.config['PROBE_SECONDS'] = seconds
                with mock.patch('app.jobs.Thread') as thread:
                    self.assertIsNone(jobs.start_job_scheduler(app))
                thread.assert_not_called()

    def test_nothing_starts_with_no_jobs(self):
        with mock.patch('app.jobs.Thread') as thread:
            self.assertIsNone(jobs.start_job_scheduler(self.live_app()))
        thread.assert_not_called()

    def test_a_daemon_thread_runs_the_loop_with_the_poll_and_a_stop(self):
        self.probe(seconds=60)
        app = self.live_app()
        with mock.patch('app.jobs.Thread') as thread:
            result = jobs.start_job_scheduler(app)
        thread.assert_called_once()
        kwargs = thread.call_args.kwargs
        self.assertIs(kwargs['target'], jobs.jobs_loop)
        self.assertTrue(kwargs['daemon'])
        loop_app, poll, stop = kwargs['args']
        self.assertIs(loop_app, app)
        self.assertEqual(poll, jobs.POLL_SECONDS)
        self.assertIsInstance(stop, Event)
        thread.return_value.start.assert_called_once_with()
        self.assertIs(result, thread.return_value)

    def test_a_short_interval_shortens_the_poll(self):
        self.probe(seconds=2)
        with mock.patch('app.jobs.Thread') as thread:
            jobs.start_job_scheduler(self.live_app())
        self.assertEqual(thread.call_args.kwargs['args'][1], 2)

    def test_a_second_start_in_the_same_process_does_nothing(self):
        self.probe()
        with mock.patch('app.jobs.Thread') as thread:
            self.assertIsNotNone(jobs.start_job_scheduler(self.live_app()))
            self.assertIsNone(jobs.start_job_scheduler(self.live_app()))
            self.assertIsNone(jobs.start_job_scheduler(self.live_app()))
        thread.assert_called_once()

    def test_a_thread_that_fails_to_start_does_not_claim_the_process(self):
        self.probe()
        app = self.live_app()
        with mock.patch('app.jobs.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                jobs.start_job_scheduler(app)
            thread.return_value.start.side_effect = None
            self.assertIsNotNone(jobs.start_job_scheduler(app))


class Clock:
    """A clock the test sets. `moment()` is the wall time on the same scale
    (NOW when the clock reads where it started), for `app.jobs.utcnow`."""

    def __init__(self):
        self.start = self.now = 1000.0

    def __call__(self):
        return self.now

    def moment(self):
        return NOW + timedelta(seconds=self.now - self.start)


class RunDueJobsTests(SchedulerCase):
    def setUp(self):
        super().setUp()
        jobs._jobs.clear()
        self.clock = Clock()
        self.last_run = {}
        moment = mock.patch('app.jobs.utcnow', side_effect=self.clock.moment)
        moment.start()
        self.addCleanup(moment.stop)

    def tick(self):
        jobs.run_due_jobs(self.app, self.last_run, self.clock)

    def test_a_job_first_runs_one_interval_after_it_was_first_seen(self):
        fn = self.probe(seconds=60)
        self.tick()
        self.clock.now = 1059
        self.tick()
        fn.assert_not_called()
        self.clock.now = 1060
        self.tick()
        fn.assert_called_once_with(now=None)

    def test_a_job_runs_again_every_interval(self):
        fn = self.probe(seconds=60)
        self.tick()
        for now in (1060, 1061, 1119, 1120, 1180):
            self.clock.now = now
            self.tick()
        self.assertEqual(fn.call_count, 3)

    def test_the_scheduler_thread_gives_a_job_an_app_context(self):
        seen = []

        def job(now=None):
            seen.append(has_app_context())

        jobs.register_job('probe', job, 10)
        self.tick()
        self.clock.now = 1010
        worker = Thread(target=self.tick)
        worker.start()
        worker.join(timeout=30)
        self.assertEqual(seen, [True])

    def test_the_interval_is_read_from_config_each_time(self):
        fn = self.probe(seconds='PROBE_SECONDS')
        self.app.config['PROBE_SECONDS'] = 100
        self.tick()
        self.clock.now = 1050
        self.tick()
        self.app.config['PROBE_SECONDS'] = 30
        self.tick()
        fn.assert_called_once()

    def test_a_job_with_an_interval_of_zero_or_less_never_runs(self):
        off = mock.Mock()
        negative = mock.Mock()
        jobs.register_job('off', off, 0)
        jobs.register_job('negative', negative, -5)
        self.tick()
        self.clock.now = 5000
        self.tick()
        off.assert_not_called()
        negative.assert_not_called()

    def test_a_failed_job_is_logged_by_class_and_the_others_still_run(self):
        failing = mock.Mock(side_effect=RuntimeError('secret detail'))
        after = mock.Mock()
        jobs.register_job('failing', failing, 10)
        jobs.register_job('after', after, 10)
        self.tick()
        self.clock.now = 1010
        self.tick()
        failing.assert_called_once()
        after.assert_called_once()
        self.assertIn('background job failing failed: RuntimeError',
                      self.logs.text())
        self.assertNotIn('secret detail', self.logs.text())

    def test_a_job_whose_lease_is_held_is_skipped_quietly(self):
        fn = self.probe(seconds=10)
        db.session.add(JobRun(
            name='probe', locked_until=NOW + timedelta(hours=1)))
        db.session.commit()
        self.tick()
        self.clock.now = 1010
        self.tick()
        fn.assert_not_called()
        self.assertEqual(self.logs.lines, [])

    def test_a_job_another_process_started_within_the_interval_is_skipped(
            self):
        fn = self.probe(seconds=60)
        db.session.add(JobRun(
            name='probe', last_started_at=NOW + timedelta(seconds=30)))
        db.session.commit()
        self.tick()
        self.clock.now = 1060
        self.tick()
        fn.assert_not_called()
        self.assertEqual(self.logs.lines, [])
        self.clock.now = 1120
        self.tick()
        fn.assert_called_once_with(now=None)


class ConcurrentSchedulerTests(FileDatabaseCase):
    """Several processes, each with its own scheduler timer, on one
    database."""

    def setUp(self):
        super().setUp()
        registry = mock.patch.dict(jobs._jobs)
        registry.start()
        self.addCleanup(registry.stop)
        self.runs = []
        jobs.register_job('probe', lambda now=None: self.runs.append(1), 60)
        self.clock = Clock()
        moment = mock.patch('app.jobs.utcnow', side_effect=self.clock.moment)
        moment.start()
        self.addCleanup(moment.stop)

    def process(self):
        """The tick of one simulated process: its own last_run, the shared
        database."""
        last_run = {}
        return lambda: jobs.run_due_jobs(self.app, last_run, self.clock)

    def test_two_processes_that_are_both_due_start_a_job_once(self):
        tick_a = self.process()
        tick_b = self.process()
        tick_a()
        tick_b()
        for step in range(1, 5):
            self.clock.now = 1000.0 + 60 * step
            order = (tick_a, tick_b) if step % 2 else (tick_b, tick_a)
            for tick in order:
                tick()
            self.assertEqual(len(self.runs), step)

    def test_a_process_out_of_phase_does_not_double_the_rate(self):
        tick_a = self.process()
        tick_b = self.process()
        tick_a()
        self.clock.now = 1020.0
        tick_b()
        for now in range(1030, 1301, 10):
            self.clock.now = float(now)
            tick_a()
            tick_b()
        self.assertEqual(len(self.runs), 5)

    def test_processes_racing_at_the_same_moment_start_a_job_once(self):
        def tick():
            jobs.run_due_jobs(self.app, {'probe': 0.0}, self.clock)

        self.race(tick, 4)
        self.assertEqual(len(self.runs), 1)

    def test_a_manual_run_only_waits_for_a_held_lease(self):
        tick = self.process()
        tick()
        self.clock.now = 1060.0
        tick()
        self.assertEqual(len(self.runs), 1)
        with self.app.app_context():
            self.assertEqual(jobs.attempt_job('probe'), (True, None))
            jobs.run_job('probe')
            db.session.execute(sa.update(JobRun).values(
                locked_until=NOW + timedelta(hours=1)))
            db.session.commit()
            self.assertEqual(jobs.attempt_job('probe'), (False, None))
        self.assertEqual(len(self.runs), 3)


class ScriptedStop:
    """A stop event that lets the loop wait `rounds` times, then stops it."""

    def __init__(self, calls, rounds):
        self.calls = calls
        self.rounds = rounds

    def wait(self, poll):
        self.calls.append(('wait', poll))
        self.rounds -= 1
        return self.rounds < 0


class JobsLoopTests(SchedulerCase):
    def test_it_waits_first_then_runs_the_due_jobs_until_stopped(self):
        calls = []

        def run_due(app, last_run):
            calls.append(('run', app))

        with mock.patch.object(jobs, 'run_due_jobs', side_effect=run_due):
            jobs.jobs_loop(self.app, 7, ScriptedStop(calls, 2))
        self.assertEqual(calls, [
            ('wait', 7), ('run', self.app), ('wait', 7), ('run', self.app),
            ('wait', 7)])


class JobsCommandTests(JobsCase):
    def setUp(self):
        super().setUp()
        self.runner = self.app.test_cli_runner()

    def test_jobs_list_shows_every_job_with_its_interval(self):
        self.probe(seconds=45)
        result = self.runner.invoke(args=['jobs', 'list'])
        self.assertEqual(result.exit_code, 0, result.output)
        lines = result.output.splitlines()
        names = [line.split()[0] for line in lines]
        self.assertLessEqual(set(BUILTIN_JOBS), set(names))
        self.assertEqual(names.count('probe'), 1)
        self.assertIn(
            'probe  interval=45  last_started=-  last_finished=-  '
            'last_error=-', lines)
        for name, (_, key) in BUILTIN_JOBS.items():
            self.assertIn('%s  interval=%d  ' % (name, self.app.config[key]),
                          '\n'.join(lines))

    def test_jobs_list_shows_how_the_last_run_went(self):
        self.probe(seconds=0)
        db.session.add(JobRun(
            name='probe', last_started_at=NOW,
            last_finished_at=NOW + timedelta(seconds=2),
            last_error='RuntimeError'))
        db.session.commit()
        result = self.runner.invoke(args=['jobs', 'list'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(
            'probe  interval=0  last_started=2026-12-06T10:30:15Z  '
            'last_finished=2026-12-06T10:30:17Z  last_error=RuntimeError',
            result.output.splitlines())

    def test_jobs_list_follows_a_run(self):
        self.probe(result={'done': 1}, seconds=60)
        self.runner.invoke(args=['jobs', 'run', 'probe'])
        line = next(
            line for line in self.runner.invoke(
                args=['jobs', 'list']).output.splitlines()
            if line.startswith('probe '))
        self.assertNotIn('last_started=-', line)
        self.assertNotIn('last_finished=-', line)
        self.assertIn('last_error=-', line)

    def test_jobs_run_runs_one_job_and_prints_its_counts(self):
        fn = self.probe(result={'sent': 2, 'failed': 0})
        result = self.runner.invoke(args=['jobs', 'run', 'probe'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(),
                         ['sent: 2', 'failed: 0'])
        fn.assert_called_once_with(now=None)

    def test_jobs_run_says_so_when_another_runner_holds_the_job(self):
        fn = self.probe(result={'sent': 2})
        db.session.add(JobRun(
            name='probe', locked_until=utcnow() + timedelta(hours=1)))
        db.session.commit()
        result = self.runner.invoke(args=['jobs', 'run', 'probe'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(),
                         ['probe: not run, another runner holds it'])
        fn.assert_not_called()

    def test_jobs_run_says_so_when_the_job_returned_nothing(self):
        for returned in (None, {}):
            with self.subTest(returned=returned):
                fn = self.probe(result=returned)
                result = self.runner.invoke(args=['jobs', 'run', 'probe'])
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(result.output.splitlines(),
                                 ['probe: done, it returned no counts'])
                fn.assert_called_once_with(now=None)

    def test_jobs_run_names_the_class_of_a_failing_job_without_a_traceback(
            self):
        for error in (RuntimeError('secret detail'), NotImplementedError(),
                      KeyError('week_key')):
            with self.subTest(error=type(error).__name__):
                fn = self.probe()
                fn.side_effect = error
                result = self.runner.invoke(args=['jobs', 'run', 'probe'])
                self.assertEqual(result.exit_code, 1)
                self.assertIsInstance(result.exception, SystemExit)
                self.assertEqual(
                    result.output.splitlines(),
                    ['probe: failed (%s)' % type(error).__name__])
                row = job_row('probe')
                self.assertEqual(row.last_error, type(error).__name__)
                self.assertIsNone(row.locked_until)

    def test_jobs_run_names_the_class_of_an_entry_point_that_is_missing(self):
        jobs.register_job('ghost', 'no.such.module:job', 60)
        result = self.runner.invoke(args=['jobs', 'run', 'ghost'])
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.output.splitlines(),
                         ['ghost: failed (ModuleNotFoundError)'])

    def test_jobs_run_does_not_look_at_when_the_job_last_started(self):
        fn = self.probe(result={'sent': 1})
        db.session.add(JobRun(name='probe', last_started_at=utcnow()))
        db.session.commit()
        result = self.runner.invoke(args=['jobs', 'run', 'probe'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(), ['sent: 1'])
        fn.assert_called_once()

    def test_jobs_run_refuses_a_name_that_is_not_registered(self):
        result = self.runner.invoke(args=['jobs', 'run', 'nope'])
        self.assertEqual(result.exit_code, 2)
        self.assertIn('there is no job named nope', result.output)


if __name__ == '__main__':
    unittest.main(verbosity=2)
