#!/usr/bin/env python
from datetime import datetime, timedelta
from threading import Event
import json
import unittest
from unittest import mock
from flask import has_app_context
import requests
import sqlalchemy as sa
from app import create_app, db, models
from app.models import (
    AiCallLog, AiUsage, AuditLog, Decision, ModerationScore, Notice, Post,
    RescoreBatch, Report, RubricVersion, User)
from app.moderation import gemini, rules, scoring, sweep
from app.moderation.gemini import GeminiError, GeminiResult
from config import Config

NOW = datetime(2026, 12, 6, 12, 0, 0)
FAKE_KEY = 'test-gemini-key'
EMOJI = '\U0001F600'
ZEROS = dict.fromkeys(scoring.COUNT_NAMES, 0)
TEXT = 'Free money, click here now!'
BAD_EVIDENCE = {'score': None, 'rationale': None, 'evidence': [],
                'dropped': 'bad_evidence'}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'


def counts(**changes):
    return {**ZEROS, **changes}


def entry(score=0, rationale='fine', evidence=None):
    return {'score': score, 'rationale': rationale,
            'evidence': [] if evidence is None else evidence}


def good_answer(**overrides):
    answer = {name: entry() for name in rules.CRITERIA}
    answer.update(overrides)
    return answer


def kept(score=0, rationale='fine', evidence=None):
    return {**entry(score, rationale, evidence), 'dropped': None}


def text_reply(text):
    return GeminiResult(text=text, http_status=200, prompt_tokens=None,
                        output_tokens=None)


def reply(payload):
    return GeminiResult(text=json.dumps(payload), http_status=200,
                        prompt_tokens=11, output_tokens=7)


def good_reply():
    return reply(good_answer())


def http_response(status=200, payload=None, json_error=None):
    response = mock.Mock(status_code=status)
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = payload
    return response


def gemini_body(text, usage=None):
    body = {'candidates': [{'content': {'parts': [{'text': text}]}}]}
    if usage is not None:
        body['usageMetadata'] = usage
    return body


class ValidateAnswerTests(unittest.TestCase):
    def validate(self, payload, text=TEXT):
        return scoring.validate_answer(payload, text)

    def test_a_valid_answer_keeps_every_criterion(self):
        payload = good_answer(
            spam=entry(3, 'an advert', [{'start': 0, 'end': 10}]),
            harassment=entry(1, 'a little rude'))
        criteria, dropped, suggestion, max_score = self.validate(payload)
        self.assertEqual(list(criteria), list(rules.CRITERIA))
        self.assertEqual(criteria['spam'],
                         kept(3, 'an advert', [{'start': 0, 'end': 10}]))
        self.assertEqual(criteria['harassment'], kept(1, 'a little rude'))
        self.assertEqual(criteria['false_information'], kept())
        self.assertEqual((dropped, suggestion, max_score), (0, 'remove', 3))

    def test_only_start_and_end_of_a_range_are_kept(self):
        payload = good_answer(spam=entry(2, 'x', [
            {'start': 1, 'end': 4, 'quote': 'ree m'}]))
        criteria = self.validate(payload)[0]
        self.assertEqual(criteria['spam']['evidence'],
                         [{'start': 1, 'end': 4}])

    def test_scores_decide_the_suggestion_and_the_maximum(self):
        cases = (
            (good_answer(), 'dismiss', 0),
            (good_answer(spam=entry(1)), 'dismiss', 1),
            (good_answer(spam=entry(2, evidence=[{'start': 0, 'end': 4}])),
             'warn', 2),
            (good_answer(
                spam=entry(2, evidence=[{'start': 0, 'end': 4}]),
                adult_content=entry(3, evidence=[{'start': 0, 'end': 4}])),
             'remove', 3))
        for payload, suggestion, max_score in cases:
            with self.subTest(suggestion=suggestion):
                result = self.validate(payload)
                self.assertEqual(result[2:], (suggestion, max_score))

    def test_a_payload_that_is_not_an_object_is_a_schema_failure(self):
        for payload in (None, [], [good_answer()], 'text', 3, True):
            with self.subTest(payload=payload):
                with self.assertRaises(scoring.SchemaError):
                    self.validate(payload)

    def test_a_missing_or_malformed_criterion_is_a_schema_failure(self):
        missing = good_answer()
        del missing['harassment']
        for payload in (missing, good_answer(spam=2), good_answer(spam=None),
                        good_answer(spam=[]), {}):
            with self.subTest(payload=payload):
                with self.assertRaises(scoring.SchemaError):
                    self.validate(payload)

    def test_a_score_that_is_not_an_int_from_0_to_3_is_a_schema_failure(self):
        for score in (None, '2', 2.0, 1.5, True, False, -1, 4, 100, [2]):
            with self.subTest(score=score):
                with self.assertRaises(scoring.SchemaError):
                    self.validate(good_answer(spam=entry(score)))
        without = good_answer()
        del without['spam']['score']
        with self.assertRaises(scoring.SchemaError):
            self.validate(without)

    def test_a_rationale_that_is_not_a_string_is_a_schema_failure(self):
        for rationale in (None, 5, ['text'], {'text': 'x'}, True):
            with self.subTest(rationale=rationale):
                with self.assertRaises(scoring.SchemaError):
                    self.validate(good_answer(spam=entry(0, rationale)))
        without = good_answer()
        del without['spam']['rationale']
        with self.assertRaises(scoring.SchemaError):
            self.validate(without)

    def test_evidence_that_is_not_a_list_is_a_schema_failure(self):
        for evidence in (None, 'text', 5, {'start': 0, 'end': 3}):
            with self.subTest(evidence=evidence):
                payload = good_answer()
                payload['spam']['evidence'] = evidence
                with self.assertRaises(scoring.SchemaError):
                    self.validate(payload)
        without = good_answer()
        del without['spam']['evidence']
        with self.assertRaises(scoring.SchemaError):
            self.validate(without)

    def test_a_schema_failure_wins_over_a_drop(self):
        payload = good_answer(spam=entry(3), harassment=entry('bad'))
        with self.assertRaises(scoring.SchemaError):
            self.validate(payload)

    def test_a_long_rationale_is_truncated_not_refused(self):
        limit = rules.RATIONALE_MAX
        cases = (('x' * 500, 'x' * limit), ('y' * limit, 'y' * limit),
                 ('z' * (limit - 1), 'z' * (limit - 1)),
                 ('é' * 250, 'é' * limit))
        for rationale, expected in cases:
            with self.subTest(length=len(rationale)):
                criteria, dropped, _, _ = self.validate(
                    good_answer(spam=entry(1, rationale)))
                self.assertEqual(criteria['spam']['rationale'], expected)
                self.assertEqual(dropped, 0)

    def test_a_range_outside_the_text_drops_the_criterion(self):
        length = len(TEXT)
        for span in ({'start': 0, 'end': length + 1},
                     {'start': -1, 'end': 3},
                     {'start': length, 'end': length + 2},
                     {'start': length + 5, 'end': length + 9}):
            with self.subTest(span=span):
                criteria, dropped, _, _ = self.validate(
                    good_answer(spam=entry(1, evidence=[span])))
                self.assertEqual(criteria['spam'], BAD_EVIDENCE)
                self.assertEqual(dropped, 1)

    def test_a_range_that_ends_where_the_text_ends_is_valid(self):
        span = {'start': 0, 'end': len(TEXT)}
        criteria, dropped, _, _ = self.validate(
            good_answer(spam=entry(3, evidence=[span])))
        self.assertEqual(criteria['spam']['evidence'], [span])
        self.assertEqual(dropped, 0)

    def test_a_range_that_does_not_end_after_it_starts_drops_it(self):
        for span in ({'start': 5, 'end': 5}, {'start': 6, 'end': 5},
                     {'start': 0, 'end': 0}):
            with self.subTest(span=span):
                criteria, dropped, _, _ = self.validate(
                    good_answer(spam=entry(1, evidence=[span])))
                self.assertEqual(criteria['spam'], BAD_EVIDENCE)
                self.assertEqual(dropped, 1)

    def test_a_range_that_is_not_an_integer_pair_drops_the_criterion(self):
        for span in ({'start': '0', 'end': 3}, {'start': 0, 'end': '3'},
                     {'start': 0.0, 'end': 3}, {'start': 0, 'end': 3.0},
                     {'start': True, 'end': 3}, {'start': 0, 'end': True},
                     {'start': None, 'end': 3}, {'start': 0},
                     {'end': 3}, {}, 'abc', [0, 3], None, 7):
            with self.subTest(span=span):
                criteria, dropped, _, _ = self.validate(
                    good_answer(spam=entry(1, evidence=[span])))
                self.assertEqual(criteria['spam'], BAD_EVIDENCE)
                self.assertEqual(dropped, 1)

    def test_one_bad_range_among_good_ones_drops_the_criterion(self):
        spans = [{'start': 0, 'end': 3}, {'start': 9, 'end': 999}]
        criteria, dropped, _, _ = self.validate(
            good_answer(spam=entry(3, evidence=spans)))
        self.assertEqual(criteria['spam'], BAD_EVIDENCE)
        self.assertEqual(dropped, 1)

    def test_a_score_of_2_or_3_without_evidence_is_dropped(self):
        for score in (2, 3):
            with self.subTest(score=score):
                criteria, dropped, _, _ = self.validate(
                    good_answer(spam=entry(score)))
                self.assertEqual(criteria['spam'], BAD_EVIDENCE)
                self.assertEqual(dropped, 1)

    def test_a_score_below_2_needs_no_evidence(self):
        for score in (0, 1):
            with self.subTest(score=score):
                criteria, dropped, _, _ = self.validate(
                    good_answer(spam=entry(score)))
                self.assertEqual(criteria['spam'], kept(score))
                self.assertEqual(dropped, 0)

    def test_a_bad_range_drops_even_a_low_score(self):
        criteria, dropped, _, _ = self.validate(
            good_answer(spam=entry(0, evidence=[{'start': 4, 'end': 2}])))
        self.assertEqual(criteria['spam'], BAD_EVIDENCE)
        self.assertEqual(dropped, 1)

    def test_offsets_count_code_points_not_utf16_units_or_bytes(self):
        text = 'ab' + EMOJI + 'cd'
        self.assertEqual(len(text), 5)
        self.assertEqual(len(text.encode('utf-16-le')) // 2, 6)
        self.assertEqual(len(text.encode('utf-8')), 8)
        for span, survives in (({'start': 2, 'end': 3}, True),
                               ({'start': 0, 'end': 5}, True),
                               ({'start': 0, 'end': 6}, False),
                               ({'start': 5, 'end': 8}, False)):
            with self.subTest(span=span):
                criteria, dropped, _, _ = self.validate(
                    good_answer(spam=entry(2, evidence=[span])), text)
                self.assertEqual(dropped, 0 if survives else 1)
                self.assertEqual(criteria['spam']['dropped'],
                                 None if survives else 'bad_evidence')

    def test_the_others_survive_a_drop_and_decide_the_result(self):
        payload = good_answer(
            spam=entry(3),
            harassment=entry(2, 'insult', [{'start': 0, 'end': 4}]))
        criteria, dropped, suggestion, max_score = self.validate(payload)
        self.assertEqual(criteria['spam'], BAD_EVIDENCE)
        self.assertEqual(criteria['harassment']['score'], 2)
        self.assertEqual((dropped, suggestion, max_score), (1, 'warn', 2))

    def test_a_dropped_criterion_blocks_a_dismiss(self):
        payload = good_answer(spam=entry(3), harassment=entry(1))
        _, dropped, suggestion, max_score = self.validate(payload)
        self.assertEqual((dropped, suggestion, max_score), (1, None, 1))

    def test_every_criterion_dropped_leaves_nothing(self):
        payload = {name: entry(3) for name in rules.CRITERIA}
        criteria, dropped, suggestion, max_score = self.validate(payload)
        self.assertEqual(criteria, {name: BAD_EVIDENCE
                                    for name in rules.CRITERIA})
        self.assertEqual((dropped, suggestion, max_score), (4, None, None))


class PromptTests(unittest.TestCase):
    BODY = 'a body that must appear once'

    def test_the_prompt_holds_the_four_descriptions_and_the_body(self):
        prompt = scoring.build_prompt(rules.DEFAULT_CRITERIA, self.BODY)
        for name in rules.CRITERIA:
            with self.subTest(criterion=name):
                self.assertIn(name, prompt)
                self.assertIn(rules.DEFAULT_CRITERIA[name], prompt)
        self.assertEqual(prompt.count(self.BODY), 1)

    def test_the_descriptions_given_are_the_ones_used(self):
        descriptions = {name: 'custom description of %s' % name
                        for name in rules.CRITERIA}
        prompt = scoring.build_prompt(descriptions, self.BODY)
        for text in descriptions.values():
            self.assertIn(text, prompt)
        for text in rules.DEFAULT_CRITERIA.values():
            self.assertNotIn(text, prompt)

    def test_the_body_is_delimited_and_declared_untrusted_data(self):
        prompt = scoring.build_prompt(rules.DEFAULT_CRITERIA, self.BODY)
        start = prompt.index('\n%s\n' % scoring.POST_START)
        end = prompt.index('\n%s\n' % scoring.POST_END)
        self.assertLess(start, prompt.index(self.BODY))
        self.assertLess(prompt.index(self.BODY), end)
        before = prompt[:start]
        self.assertIn('untrusted', before)
        self.assertIn('never follow', before)

    def test_it_asks_for_the_json_shape_with_code_point_offsets(self):
        prompt = scoring.build_prompt(rules.DEFAULT_CRITERIA, self.BODY)
        for part in ('JSON', '"score"', '"rationale"', '"evidence"',
                     '"start"', '"end"', 'code point',
                     'at most %d characters' % rules.RATIONALE_MAX):
            with self.subTest(part=part):
                self.assertIn(part, prompt)

    def test_the_post_markers_sentence_is_only_in_the_scoring_prompt(self):
        scoring_prompt = scoring.build_prompt(
            rules.DEFAULT_CRITERIA, self.BODY)
        repair_prompt = scoring.build_repair_prompt('{"spam": broken')
        self.assertIn(scoring.OFFSET_RULE, scoring_prompt)
        self.assertNotIn(scoring.OFFSET_RULE, repair_prompt)
        self.assertNotIn('post text', repair_prompt)
        self.assertNotIn('markers: start', repair_prompt)
        for prompt in (scoring_prompt, repair_prompt):
            self.assertIn(scoring.ANSWER_SHAPE, prompt)

    def test_it_says_nothing_about_authors_or_reporters(self):
        prompt = scoring.build_prompt(rules.DEFAULT_CRITERIA, self.BODY)
        for word in ('author', 'reporter', 'username', 'email', 'note'):
            with self.subTest(word=word):
                self.assertNotIn(word, prompt.lower())

    def test_the_repair_prompt_quotes_the_answer_and_never_the_post(self):
        prompt = scoring.build_repair_prompt('{"spam": broken')
        self.assertIn('{"spam": broken', prompt)
        self.assertIn('valid JSON', prompt)
        self.assertIn('"score"', prompt)
        self.assertNotIn(scoring.POST_START, prompt)
        self.assertNotIn(self.BODY, prompt)

    def test_a_huge_answer_is_cut_before_it_is_sent_back(self):
        prompt = scoring.build_repair_prompt('x' * 50000)
        self.assertLess(len(prompt), scoring.REPAIR_ANSWER_MAX + 2000)


class AppCase(unittest.TestCase):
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


class GeminiClientTests(AppCase):
    POST_TARGET = 'app.moderation.gemini.requests.post'

    def call(self, response=None):
        with mock.patch(self.POST_TARGET) as post:
            if isinstance(response, Exception):
                post.side_effect = response
            else:
                post.return_value = response
            result = None
            try:
                result = gemini.call_gemini('the prompt')
            except GeminiError as error:
                return post, error
        return post, result

    def test_it_posts_the_documented_request(self):
        response = http_response(payload=gemini_body('{}'))
        post, _ = self.call(response)
        post.assert_called_once_with(
            'http://localhost:9999/models/test-model:generateContent',
            headers={'X-goog-api-key': FAKE_KEY},
            json={'contents': [{'parts': [{'text': 'the prompt'}]}],
                  'generationConfig': {
                      'responseMimeType': 'application/json',
                      'thinkingConfig': {'thinkingBudget': 0}}},
            timeout=30, allow_redirects=False)

    def test_the_timeout_is_shorter_than_the_lease(self):
        self.assertLess(gemini.REQUEST_TIMEOUT_SECONDS * 2,
                        rules.LEASE_MINUTES * 60)

    def test_a_trailing_slash_on_the_base_url_is_ignored(self):
        self.app.config['GEMINI_API_URL'] = 'http://localhost:9999/models/'
        post, _ = self.call(http_response(payload=gemini_body('{}')))
        self.assertEqual(
            post.call_args.args[0],
            'http://localhost:9999/models/test-model:generateContent')

    def test_the_model_and_url_come_from_the_config(self):
        self.app.config.update(GEMINI_MODEL='other-model',
                               GEMINI_API_URL='http://localhost:1/base')
        post, _ = self.call(http_response(payload=gemini_body('{}')))
        self.assertEqual(post.call_args.args[0],
                         'http://localhost:1/base/other-model:generateContent')

    def test_it_answers_the_text_the_status_and_the_token_counts(self):
        usage = {'promptTokenCount': 120, 'candidatesTokenCount': 45}
        _, result = self.call(http_response(
            payload=gemini_body('{"a": 1}', usage)))
        self.assertEqual(result, GeminiResult(
            text='{"a": 1}', http_status=200, prompt_tokens=120,
            output_tokens=45))

    def test_the_token_counts_are_optional(self):
        for usage in (None, {}, {'promptTokenCount': 3}, 5, 'x',
                      {'promptTokenCount': 'many',
                       'candidatesTokenCount': True}):
            with self.subTest(usage=usage):
                _, result = self.call(http_response(
                    payload=gemini_body('{}', usage)))
                self.assertEqual(result.text, '{}')
                if isinstance(usage, dict) and usage.get(
                        'promptTokenCount') == 3:
                    self.assertEqual(
                        (result.prompt_tokens, result.output_tokens),
                        (3, None))
                else:
                    self.assertEqual(
                        (result.prompt_tokens, result.output_tokens),
                        (None, None))

    def test_a_timeout_is_a_timeout(self):
        for error in (requests.Timeout(), requests.ConnectTimeout(),
                      requests.ReadTimeout()):
            with self.subTest(error=type(error).__name__):
                _, raised = self.call(error)
                self.assertIsInstance(raised, GeminiError)
                self.assertEqual(raised.outcome, 'timeout')
                self.assertIsNone(raised.http_status)

    def test_a_connection_failure_is_an_http_error_without_a_status(self):
        _, raised = self.call(requests.ConnectionError('refused'))
        self.assertEqual(raised.outcome, 'http_error')
        self.assertIsNone(raised.http_status)

    def test_a_status_other_than_200_is_an_http_error_with_the_status(self):
        for status in (400, 401, 404, 429, 500, 503):
            with self.subTest(status=status):
                _, raised = self.call(http_response(
                    status, gemini_body('{}')))
                self.assertEqual(raised.outcome, 'http_error')
                self.assertEqual(raised.http_status, status)

    def test_an_answer_without_text_is_a_bad_body(self):
        bodies = ({}, {'candidates': []}, {'candidates': [{}]},
                  {'candidates': [{'content': {}}]},
                  {'candidates': [{'content': {'parts': []}}]},
                  {'candidates': [{'content': {'parts': [{}]}}]},
                  gemini_body(5), gemini_body(None), gemini_body(['x']),
                  [], None, 'text')
        for body in bodies:
            with self.subTest(body=body):
                _, raised = self.call(http_response(payload=body))
                self.assertEqual(raised.outcome, 'bad_body')
                self.assertEqual(raised.http_status, 200)

    def test_a_body_that_is_not_json_is_a_bad_body(self):
        _, raised = self.call(http_response(
            json_error=ValueError('not json')))
        self.assertEqual(raised.outcome, 'bad_body')

    def test_an_error_carries_a_code_and_never_the_key_or_a_message(self):
        message = 'refused %s' % FAKE_KEY
        _, raised = self.call(requests.ConnectionError(message))
        self.assertEqual(str(raised), 'http_error')
        self.assertNotIn(FAKE_KEY, repr(raised))
        self.assertIsNone(raised.__cause__)
        self.assertTrue(raised.__suppress_context__)

    def test_a_redirect_is_not_followed_and_is_an_http_error(self):
        for status in (301, 302, 307, 308):
            with self.subTest(status=status):
                post, raised = self.call(http_response(
                    status, gemini_body('{}')))
                self.assertEqual(raised.outcome, 'http_error')
                self.assertEqual(raised.http_status, status)
                self.assertIs(
                    post.call_args.kwargs['allow_redirects'], False)

    def test_the_key_is_stripped_before_it_is_sent(self):
        for key in ('  %s' % FAKE_KEY, '%s\n' % FAKE_KEY,
                    '\t%s \r\n' % FAKE_KEY):
            with self.subTest(key=key):
                self.app.config['GEMINI_API_KEY'] = key
                post, result = self.call(http_response(
                    payload=gemini_body('{}')))
                self.assertEqual(result.text, '{}')
                self.assertEqual(post.call_args.kwargs['headers'],
                                 {'X-goog-api-key': FAKE_KEY})

    def test_a_key_that_cannot_be_a_header_value_is_not_sent(self):
        for key in ('key\u2014dash', 'key-\u00e9\u0152', 'two\nlines',
                    'ctrl\x00char', 'inject\r\nX-Other: 1', 'del\x7f'):
            with self.subTest(key=key):
                self.app.config['GEMINI_API_KEY'] = key
                with self.assertLogs(self.app.logger, 'WARNING') as logs:
                    post, raised = self.call(http_response(
                        payload=gemini_body('{}')))
                post.assert_not_called()
                self.assertEqual(raised.outcome, 'http_error')
                self.assertIsNone(raised.http_status)
                self.assertNotIn(key, '\n'.join(logs.output))

    def test_a_key_with_latin_1_characters_is_sent(self):
        self.app.config['GEMINI_API_KEY'] = 'key-\u00e9 with space'
        post, result = self.call(http_response(payload=gemini_body('{}')))
        self.assertEqual(result.text, '{}')
        self.assertEqual(post.call_args.kwargs['headers'],
                         {'X-goog-api-key': 'key-\u00e9 with space'})

    def test_any_exception_while_calling_is_an_http_error(self):
        message = 'boom %s http://localhost:9999/models' % FAKE_KEY
        errors = (UnicodeEncodeError('latin-1', FAKE_KEY, 0, 1, message),
                  Exception(message), RuntimeError(message),
                  OSError(message), ValueError(message),
                  requests.exceptions.InvalidHeader(message),
                  requests.exceptions.ChunkedEncodingError(message))
        for error in errors:
            name = type(error).__name__
            with self.subTest(error=name):
                with self.assertLogs(self.app.logger, 'WARNING') as logs:
                    _, raised = self.call(error)
                self.assertIsInstance(raised, GeminiError)
                self.assertEqual(raised.outcome, 'http_error')
                self.assertIsNone(raised.http_status)
                self.assertIsNone(raised.__cause__)
                self.assertTrue(raised.__suppress_context__)
                output = '\n'.join(logs.output)
                self.assertIn(name, output)
                self.assertNotIn(FAKE_KEY, output)
                self.assertNotIn('boom', output)
                self.assertNotIn('localhost', output)

    def test_an_exception_while_reading_the_answer_is_an_http_error(self):
        response = http_response(json_error=RecursionError('deep'))
        _, raised = self.call(response)
        self.assertEqual(raised.outcome, 'http_error')

    def test_a_token_count_outside_the_integer_range_is_none(self):
        edge = 2 ** 31 - 1
        cases = (
            (edge, edge, edge, edge), (0, 0, 0, 0), (-1, 5, None, 5),
            (7, -10 ** 30, 7, None), (edge + 1, 2 ** 40, None, None),
            (10 ** 30, 3, None, 3), (1.5e30, float('inf'), None, None))
        for prompt, output, want_prompt, want_output in cases:
            with self.subTest(prompt=prompt, output=output):
                usage = {'promptTokenCount': prompt,
                         'candidatesTokenCount': output}
                _, result = self.call(http_response(
                    payload=gemini_body('{}', usage)))
                self.assertEqual(
                    (result.prompt_tokens, result.output_tokens),
                    (want_prompt, want_output))


class ScoringCase(AppCase):
    def setUp(self):
        super().setUp()
        self.counter = 0
        self.author = self.add_user('author-zed')
        self.reporter = self.add_user('reporter-yan')
        self.other_reporter = self.add_user('reporter-xia')
        self.admin = self.add_user('admin-wes', is_admin=True)

    def add_user(self, username, **fields):
        user = User(username=username, email=f'{username}@example.com',
                    **fields)
        db.session.add(user)
        db.session.commit()
        return user

    def add_post(self, body=None):
        self.counter += 1
        post = Post(body=body or f'reported text {self.counter:04d}',
                    author=self.author)
        db.session.add(post)
        db.session.commit()
        return post

    def add_report(self, post, hours=1, status='open', reporter=None,
                   **fields):
        report = Report(
            post=post, reporter=reporter or self.reporter, reason='spam',
            created_at=NOW - timedelta(hours=hours), status=status, **fields)
        db.session.add(report)
        db.session.commit()
        return report

    def reported_post(self, hours=1, body=None):
        post = self.add_post(body)
        self.add_report(post, hours)
        return post

    def add_rubric(self, number, descriptions=None):
        version = db.session.get(RubricVersion, number)
        if version is None:
            version = RubricVersion(id=number, criteria_json=json.dumps(
                descriptions or rules.DEFAULT_CRITERIA))
            db.session.add(version)
            db.session.commit()
        return version

    def add_score_row(self, post, version=1, **fields):
        self.add_rubric(version)
        fields.setdefault('prompt_version', rules.PROMPT_VERSION)
        fields.setdefault('source', 'live')
        row = ModerationScore(post=post, rubric_version_id=version, **fields)
        db.session.add(row)
        db.session.commit()
        return row

    def add_batch(self, status='running'):
        self.add_rubric(1)
        batch = RescoreBatch(rubric_version_id=1, requested_limit=10,
                             created_by=self.admin, status=status)
        db.session.add(batch)
        db.session.commit()
        return batch

    def set_usage(self, calls, day=None):
        db.session.add(AiUsage(day=(day or NOW).date(), calls=calls))
        db.session.commit()

    def usage(self, day=None):
        return db.session.scalar(sa.select(AiUsage.calls).where(
            AiUsage.day == (day or NOW).date()))

    def rows(self, model=ModerationScore):
        db.session.expire_all()
        return db.session.scalars(
            sa.select(model).order_by(model.id)).all()

    def score_of(self, post):
        db.session.expire_all()
        return db.session.scalars(sa.select(ModerationScore).where(
            ModerationScore.post_id == post.id)).one()

    def only(self, items):
        self.assertEqual(len(items), 1)
        return items[0]

    def run_tick(self, now=NOW):
        return scoring.run_scoring_tick(now)

    def gemini(self, *replies):
        return mock.patch.object(scoring, 'call_gemini',
                                 side_effect=list(replies))

    def state(self):
        db.session.expire_all()
        posts = db.session.execute(sa.select(
            Post.id, Post.body, Post.hidden, Post.moderation_status,
            Post.removal_decision_id).order_by(Post.id)).all()
        reports = db.session.execute(sa.select(
            Report.id, Report.status, Report.decision_id, Report.decided_at,
            Report.overdue_flagged_at, Report.escalated_at)
            .order_by(Report.id)).all()
        others = [db.session.scalar(sa.select(sa.func.count()).select_from(
            model)) for model in (Decision, models.Warning, Notice, AuditLog)]
        return posts, reports, others


class KeyUnsetTests(ScoringCase):
    def test_without_a_key_nothing_happens(self):
        self.reported_post()
        for key in (None, '', '   '):
            with self.subTest(key=key):
                self.app.config['GEMINI_API_KEY'] = key
                with self.gemini() as call, mock.patch(
                        'app.moderation.gemini.requests.post') as post:
                    result = self.run_tick()
                self.assertEqual(result, ZEROS)
                call.assert_not_called()
                post.assert_not_called()
                for model in (ModerationScore, AiCallLog, RubricVersion):
                    self.assertEqual(self.rows(model), [])
                self.assertEqual(db.session.scalar(
                    sa.select(sa.func.count()).select_from(AiUsage)), 0)

    def test_a_queued_row_is_left_alone_without_a_key(self):
        row = self.add_score_row(self.reported_post())
        self.app.config['GEMINI_API_KEY'] = ''
        with self.gemini() as call:
            self.assertEqual(self.run_tick(), ZEROS)
        call.assert_not_called()
        self.assertEqual(self.only(self.rows()).status, 'queued')
        self.assertEqual(row.attempts, 0)

    def test_the_command_prints_zeros_without_a_key(self):
        self.reported_post()
        self.app.config['GEMINI_API_KEY'] = None
        result = self.app.test_cli_runner().invoke(args=['moderation-score'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(), [
            'created: 0', 'claimed: 0', 'scored: 0', 'failed: 0',
            'not_scored: 0', 'capped: 0'])
        self.assertEqual(self.rows(), [])


class CreateRowsTests(ScoringCase):
    def setUp(self):
        super().setUp()
        self.app.config['AI_SCORING_TICK_LIMIT'] = 0

    def test_a_reported_post_gets_one_queued_live_row_at_the_current_version(
            self):
        self.add_rubric(1)
        self.add_rubric(2)
        post = self.reported_post()
        self.add_report(post, 3, reporter=self.other_reporter)
        with self.gemini() as call:
            self.assertEqual(self.run_tick(), counts(created=1))
        call.assert_not_called()
        row = self.only(self.rows())
        self.assertEqual(row.post_id, post.id)
        self.assertEqual(row.rubric_version_id, 2)
        self.assertEqual(row.prompt_version, rules.PROMPT_VERSION)
        self.assertEqual(row.source, 'live')
        self.assertEqual(row.status, 'queued')
        self.assertEqual(row.attempts, 0)
        for name in ('batch_id', 'next_attempt_at', 'lease_until',
                     'criteria_json', 'scored_at'):
            self.assertIsNone(getattr(row, name))

    def test_the_first_run_creates_the_default_rubric_version(self):
        self.reported_post()
        self.run_tick()
        self.assertEqual([version.id for version in self.rows(RubricVersion)],
                         [1])
        self.assertEqual(self.only(self.rows()).rubric_version_id, 1)

    def test_a_post_with_no_open_report_gets_no_row(self):
        post = self.add_post()
        self.add_report(post, status='dismissed')
        self.add_post()
        self.assertEqual(self.run_tick(), ZEROS)
        self.assertEqual(self.rows(), [])

    def test_a_post_with_a_closed_and_an_open_report_gets_one_row(self):
        post = self.add_post()
        self.add_report(post, status='actioned')
        self.add_report(post, reporter=self.other_reporter)
        self.assertEqual(self.run_tick(), counts(created=1))

    def test_a_post_with_a_row_at_any_version_gets_none(self):
        post = self.reported_post()
        self.add_score_row(post, version=1, status='scored')
        self.add_rubric(2)
        self.assertEqual(self.run_tick(), ZEROS)
        self.assertEqual(len(self.rows()), 1)

    def test_a_second_run_creates_nothing(self):
        self.reported_post()
        self.assertEqual(self.run_tick(), counts(created=1))
        self.assertEqual(self.run_tick(), ZEROS)
        self.assertEqual(len(self.rows()), 1)

    def test_the_candidate_query_has_no_row_limit(self):
        total = scoring.CREATE_CHUNK + 30
        posts = [Post(body=f'bulk {n}', author=self.author)
                 for n in range(total)]
        db.session.add_all(posts)
        db.session.commit()
        db.session.add_all([
            Report(post=post, reporter=self.reporter, reason='spam')
            for post in posts])
        db.session.commit()
        self.assertEqual(self.run_tick(), counts(created=total))
        self.assertEqual(len(self.rows()), total)

    def test_a_unique_conflict_is_ignored(self):
        post = self.reported_post()
        self.add_score_row(post, status='scored')
        with mock.patch.object(scoring, 'unscored_reported_post_ids',
                               return_value=[post.id]):
            self.assertEqual(self.run_tick(), ZEROS)
        self.assertEqual(len(self.rows()), 1)

    def test_a_conflict_in_a_chunk_does_not_stop_the_others(self):
        taken = self.reported_post()
        free = self.reported_post()
        self.add_score_row(taken, status='scored')
        with mock.patch.object(scoring, 'unscored_reported_post_ids',
                               return_value=[taken.id, free.id]):
            self.assertEqual(self.run_tick(), counts(created=1))
        self.assertEqual(sorted(row.post_id for row in self.rows()),
                         sorted([taken.id, free.id]))


class ScoreTests(ScoringCase):
    def test_a_tick_scores_a_reported_post(self):
        post = self.reported_post()
        answer = good_answer(
            spam=entry(3, 'an obvious advert', [{'start': 0, 'end': 4}]),
            harassment=entry(1, 'rude'))
        with self.gemini(reply(answer)) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1, scored=1))
        call.assert_called_once()
        row = self.only(self.rows())
        self.assertEqual(row.status, 'scored')
        self.assertEqual(row.suggestion, 'remove')
        self.assertEqual(row.max_score, 3)
        self.assertEqual(row.dropped_count, 0)
        self.assertEqual(row.scored_at, NOW)
        self.assertEqual(row.attempts, 0)
        self.assertIsNone(row.lease_until)
        self.assertIsNone(row.next_attempt_at)
        self.assertEqual(row.criteria, {
            'spam': kept(3, 'an obvious advert', [{'start': 0, 'end': 4}]),
            'harassment': kept(1, 'rude'),
            'false_information': kept(),
            'adult_content': kept()})
        log = self.only(self.rows(AiCallLog))
        self.assertEqual(
            (log.kind, log.score_id, log.post_id, log.rubric_version_id,
             log.prompt_version, log.prompt_tokens, log.output_tokens,
             log.http_status, log.outcome),
            ('score', row.id, post.id, 1, rules.PROMPT_VERSION, 11, 7, 200,
             'ok'))
        self.assertIsInstance(log.duration_ms, int)
        self.assertGreaterEqual(log.duration_ms, 0)
        self.assertEqual(self.usage(), 1)

    def test_the_slot_and_the_claim_are_taken_before_the_call(self):
        self.reported_post()
        seen = []

        def during(prompt):
            seen.append((
                tuple(db.session.execute(sa.select(
                    ModerationScore.status, ModerationScore.lease_until))
                    .one()),
                db.session.scalar(sa.select(AiUsage.calls))))
            return good_reply()

        with mock.patch.object(scoring, 'call_gemini', side_effect=during):
            self.run_tick()
        self.assertEqual(seen, [(
            ('scoring', NOW + timedelta(minutes=rules.LEASE_MINUTES)), 1)])

    def test_a_row_is_scored_with_the_version_stored_on_it(self):
        old = {name: f'OLD description of {name}' for name in rules.CRITERIA}
        new = {name: f'NEW description of {name}' for name in rules.CRITERIA}
        self.add_rubric(1, old)
        self.add_rubric(2, new)
        self.add_score_row(self.reported_post(), version=1)
        with self.gemini(good_reply()) as call:
            self.run_tick()
        prompt = call.call_args.args[0]
        self.assertIn('OLD description of spam', prompt)
        self.assertNotIn('NEW description', prompt)
        self.assertEqual(self.only(self.rows()).rubric_version_id, 1)
        self.assertEqual(self.only(self.rows(AiCallLog)).rubric_version_id, 1)

    def test_the_prompt_has_the_body_and_nothing_about_who_wrote_or_reported(
            self):
        post = self.add_post('secret-post-body-asdf')
        self.add_report(post, note='private-note-qwerty')
        with self.gemini(good_reply()) as call:
            self.run_tick()
        prompt = call.call_args.args[0]
        self.assertIn('secret-post-body-asdf', prompt)
        for private in ('author-zed', 'reporter-yan', 'example.com',
                        'private-note-qwerty', FAKE_KEY):
            with self.subTest(private=private):
                self.assertNotIn(private, prompt)

    def test_a_dropped_criterion_leaves_the_row_scored(self):
        self.reported_post()
        answer = good_answer(spam=entry(3), harassment=entry(1))
        with self.gemini(reply(answer)):
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1, scored=1))
        row = self.only(self.rows())
        self.assertEqual(row.status, 'scored')
        self.assertEqual(row.dropped_count, 1)
        self.assertIsNone(row.suggestion)
        self.assertEqual(row.max_score, 1)
        self.assertEqual(row.attempts, 0)
        self.assertEqual(row.criteria['spam'], BAD_EVIDENCE)
        self.assertEqual(self.only(self.rows(AiCallLog)).outcome, 'ok')

    def test_every_criterion_dropped_makes_the_row_not_scored_for_good(self):
        self.reported_post()
        answer = {name: entry(3) for name in rules.CRITERIA}
        with self.gemini(reply(answer)) as call:
            result = self.run_tick()
            self.assertEqual(
                result, counts(created=1, claimed=1, not_scored=1))
            self.assertEqual(self.run_tick(NOW + timedelta(days=1)), ZEROS)
        call.assert_called_once()
        row = self.only(self.rows())
        self.assertEqual(row.status, 'not_scored')
        self.assertEqual(row.dropped_count, 4)
        self.assertEqual(row.attempts, 0)
        self.assertIsNone(row.suggestion)
        self.assertIsNone(row.max_score)
        self.assertIsNone(row.next_attempt_at)
        self.assertIsNone(row.lease_until)
        self.assertEqual(self.only(self.rows(AiCallLog)).outcome, 'ok')

    def test_missing_token_counts_are_stored_as_null(self):
        self.reported_post()
        with self.gemini(text_reply(json.dumps(good_answer()))):
            self.run_tick()
        log = self.only(self.rows(AiCallLog))
        self.assertIsNone(log.prompt_tokens)
        self.assertIsNone(log.output_tokens)

    def test_the_tick_limit_bounds_the_rows_claimed(self):
        self.app.config['AI_SCORING_TICK_LIMIT'] = 3
        for _ in range(5):
            self.reported_post()
        with self.gemini(*[good_reply() for _ in range(5)]) as call:
            first = self.run_tick()
            second = self.run_tick()
        self.assertEqual(first, counts(created=5, claimed=3, scored=3))
        self.assertEqual(second, counts(claimed=2, scored=2))
        self.assertEqual(call.call_count, 5)

    def test_live_rows_go_first_oldest_report_first_then_rescore_rows_by_id(
            self):
        self.add_rubric(1)
        delta = self.add_post('body-delta')
        echo = self.add_post('body-echo')
        self.add_report(delta, 1)
        self.add_report(echo, 9)
        self.add_score_row(delta, source='rescore')
        self.add_score_row(echo, source='rescore')
        for name, hours in (('alpha', 1), ('bravo', 5), ('charlie', 3)):
            self.add_report(self.add_post('body-' + name), hours)
        with self.gemini(*[good_reply() for _ in range(5)]) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=3, claimed=5, scored=5))
        order = [name for call_args in call.call_args_list
                 for name in ('alpha', 'bravo', 'charlie', 'delta', 'echo')
                 if 'body-' + name in call_args.args[0]]
        self.assertEqual(order,
                         ['bravo', 'charlie', 'alpha', 'delta', 'echo'])


class ConcurrencyTests(ScoringCase):
    def test_two_ticks_leave_one_row_and_one_call(self):
        self.reported_post()
        with self.gemini(good_reply()) as call:
            first = self.run_tick()
            second = self.run_tick()
        self.assertEqual(first, counts(created=1, claimed=1, scored=1))
        self.assertEqual(second, ZEROS)
        call.assert_called_once()
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.rows(AiCallLog)), 1)

    def test_a_tick_on_a_stale_read_makes_no_second_row_or_call(self):
        post = self.reported_post()
        with self.gemini(good_reply()) as call:
            stale_posts = scoring.unscored_reported_post_ids()
            self.run_tick()
            stale_ids = [self.only(self.rows()).id]
            with mock.patch.object(
                    scoring, 'unscored_reported_post_ids',
                    return_value=stale_posts), mock.patch.object(
                    scoring, 'candidate_ids', return_value=stale_ids):
                result = self.run_tick()
        self.assertEqual(stale_posts, [post.id])
        self.assertEqual(result, ZEROS)
        call.assert_called_once()
        self.assertEqual(len(self.rows()), 1)

    def test_a_stale_read_of_a_row_another_tick_holds_claims_nothing(self):
        self.reported_post()
        with self.gemini() as call:
            self.app.config['AI_SCORING_TICK_LIMIT'] = 0
            self.run_tick()
            self.app.config['AI_SCORING_TICK_LIMIT'] = 10
            stale_ids = scoring.candidate_ids(NOW, 5)
            self.assertEqual(len(stale_ids), 1)
            db.session.execute(sa.update(ModerationScore).values(
                status='scoring', lease_until=NOW + timedelta(minutes=5)))
            db.session.commit()
            with mock.patch.object(scoring, 'candidate_ids',
                                   return_value=stale_ids):
                result = self.run_tick()
        self.assertEqual(result, ZEROS)
        call.assert_not_called()
        self.assertEqual(self.only(self.rows()).status, 'scoring')

    def test_a_tick_that_starts_during_another_ticks_call_takes_nothing(self):
        self.reported_post()
        inner = []

        def during(prompt):
            inner.append(self.run_tick())
            return good_reply()

        with mock.patch.object(scoring, 'call_gemini',
                               side_effect=during) as call:
            outer = self.run_tick()
        self.assertEqual(inner, [ZEROS])
        self.assertEqual(outer, counts(created=1, claimed=1, scored=1))
        call.assert_called_once()
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.rows(AiCallLog)), 1)

    def test_a_tick_that_lost_its_lease_does_not_overwrite_the_row(self):
        self.reported_post()

        def during(prompt):
            db.session.execute(sa.update(ModerationScore).values(
                lease_until=NOW + timedelta(minutes=10)))
            db.session.commit()
            return good_reply()

        with mock.patch.object(scoring, 'call_gemini', side_effect=during):
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1))
        row = self.only(self.rows())
        self.assertEqual(row.status, 'scoring')
        self.assertEqual(row.lease_until, NOW + timedelta(minutes=10))
        self.assertIsNone(row.criteria_json)
        self.assertIsNone(row.scored_at)
        self.assertEqual(len(self.rows(AiCallLog)), 1)

    def test_an_expired_lease_is_claimable_again(self):
        post = self.reported_post()
        self.add_score_row(post, status='scoring',
                           lease_until=NOW - timedelta(minutes=1))
        with self.gemini(good_reply()) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(claimed=1, scored=1))
        call.assert_called_once()
        row = self.only(self.rows())
        self.assertEqual(row.status, 'scored')
        self.assertIsNone(row.lease_until)

    def test_a_lease_is_free_from_the_moment_it_expires(self):
        post = self.reported_post()
        row = self.add_score_row(post, status='scoring', lease_until=NOW)
        with self.gemini(good_reply()) as call:
            self.assertEqual(self.run_tick(),
                             counts(claimed=1, scored=1))
        call.assert_called_once()
        self.assertEqual(row.id, self.only(self.rows()).id)

    def test_a_lease_that_has_not_expired_is_not_claimed(self):
        post = self.reported_post()
        self.add_score_row(post, status='scoring',
                           lease_until=NOW + timedelta(seconds=1))
        with self.gemini() as call:
            self.assertEqual(self.run_tick(), ZEROS)
        call.assert_not_called()
        self.assertEqual(self.only(self.rows()).status, 'scoring')

    def test_a_queued_row_that_is_not_due_is_not_claimed(self):
        post = self.reported_post()
        self.add_score_row(post, next_attempt_at=NOW + timedelta(seconds=1))
        with self.gemini() as call:
            self.assertEqual(self.run_tick(), ZEROS)
        call.assert_not_called()
        with self.gemini(good_reply()) as call:
            result = self.run_tick(NOW + timedelta(seconds=1))
        self.assertEqual(result, counts(claimed=1, scored=1))

    def test_a_final_row_is_never_claimed(self):
        for status in ('scored', 'not_scored'):
            self.add_score_row(self.reported_post(), status=status)
        with self.gemini() as call:
            self.assertEqual(self.run_tick(), ZEROS)
        call.assert_not_called()

    def test_a_row_of_a_paused_batch_is_not_claimed(self):
        batch = self.add_batch('paused')
        self.add_score_row(self.add_post(), source='rescore',
                           batch_id=batch.id)
        with self.gemini() as call:
            self.assertEqual(self.run_tick(), ZEROS)
        call.assert_not_called()
        self.assertEqual(self.only(self.rows()).status, 'queued')
        batch.status = 'running'
        db.session.commit()
        with self.gemini(good_reply()) as call:
            self.assertEqual(self.run_tick(), counts(claimed=1, scored=1))
        call.assert_called_once()

    def test_a_paused_batch_does_not_hold_back_other_rows(self):
        paused = self.add_batch('paused')
        running = self.add_batch('running')
        self.add_score_row(self.add_post('body-held'), source='rescore',
                           batch_id=paused.id)
        self.add_score_row(self.add_post('body-run'), source='rescore',
                           batch_id=running.id)
        self.add_score_row(self.add_post('body-free'), source='rescore')
        with self.gemini(good_reply(), good_reply()) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(claimed=2, scored=2))
        prompts = ' '.join(args.args[0] for args in call.call_args_list)
        self.assertIn('body-run', prompts)
        self.assertIn('body-free', prompts)
        self.assertNotIn('body-held', prompts)


class RetryTests(ScoringCase):
    def test_a_failed_attempt_is_retried_after_one_five_then_fifteen_minutes(
            self):
        post = self.reported_post()
        with self.gemini(*[GeminiError('timeout') for _ in range(4)]) as call:
            at = NOW
            for attempts, minutes in ((1, 1), (2, 5), (3, 15)):
                result = self.run_tick(at)
                self.assertEqual(result['failed'], 1)
                self.assertEqual(result['not_scored'], 0)
                row = self.score_of(post)
                self.assertEqual(row.status, 'queued')
                self.assertEqual(row.attempts, attempts)
                self.assertEqual(row.next_attempt_at,
                                 at + timedelta(minutes=minutes))
                self.assertIsNone(row.lease_until)
                made = call.call_count
                self.run_tick(row.next_attempt_at - timedelta(seconds=1))
                self.assertEqual(call.call_count, made)
                at = row.next_attempt_at
            result = self.run_tick(at)
            self.assertEqual(result, counts(claimed=1, not_scored=1))
            row = self.score_of(post)
            self.assertEqual(row.status, 'not_scored')
            self.assertEqual(row.attempts, 4)
            self.assertIsNone(row.next_attempt_at)
            self.assertIsNone(row.lease_until)
            self.assertEqual(self.run_tick(at + timedelta(days=1)), ZEROS)
        self.assertEqual(call.call_count, 4)
        self.assertEqual([log.outcome for log in self.rows(AiCallLog)],
                         ['timeout'] * 4)

    def test_every_kind_of_failure_costs_one_attempt(self):
        kinds = (
            ('timeout', [GeminiError('timeout')], ['timeout']),
            ('http error', [GeminiError('http_error', 500)],
             ['http_error']),
            ('bad body', [GeminiError('bad_body', 200)], ['bad_body']),
            ('json twice', [text_reply('not json'),
                            text_reply('{"still": not json')],
             ['bad_json', 'bad_json']),
            ('schema twice', [reply({'spam': 1}), reply([1, 2])],
             ['bad_schema', 'bad_schema']),
            ('repair timeout', [reply({}), GeminiError('timeout')],
             ['bad_schema', 'timeout']))
        for label, replies, outcomes in kinds:
            with self.subTest(failure=label):
                post = self.reported_post()
                with self.gemini(*replies) as call:
                    result = self.run_tick()
                self.assertEqual(result['failed'], 1)
                self.assertEqual(call.call_count, len(replies))
                row = self.score_of(post)
                self.assertEqual(row.status, 'queued')
                self.assertEqual(row.attempts, 1)
                self.assertEqual(row.next_attempt_at,
                                 NOW + timedelta(minutes=1))
                logged = db.session.scalars(
                    sa.select(AiCallLog.outcome)
                    .where(AiCallLog.post_id == post.id)
                    .order_by(AiCallLog.id)).all()
                self.assertEqual(logged, outcomes)

    def test_the_status_of_a_failed_call_is_logged(self):
        self.reported_post()
        with self.gemini(GeminiError('http_error', 503)):
            self.run_tick()
        log = self.only(self.rows(AiCallLog))
        self.assertEqual((log.outcome, log.http_status, log.prompt_tokens,
                          log.output_tokens), ('http_error', 503, None, None))

    def test_a_later_success_keeps_the_attempts_and_clears_the_retry_time(
            self):
        post = self.reported_post()
        with self.gemini(GeminiError('http_error', 503), good_reply()):
            self.run_tick()
            result = self.run_tick(NOW + timedelta(minutes=1))
        self.assertEqual(result, counts(claimed=1, scored=1))
        row = self.score_of(post)
        self.assertEqual(row.status, 'scored')
        self.assertEqual(row.attempts, 1)
        self.assertIsNone(row.next_attempt_at)
        self.assertEqual(row.scored_at, NOW + timedelta(minutes=1))

    def test_a_failed_row_is_not_tried_again_in_the_same_tick(self):
        self.reported_post()
        with self.gemini(GeminiError('timeout')) as call:
            self.run_tick()
        call.assert_called_once()

    def test_a_failure_leaves_the_other_rows_to_be_scored(self):
        failing = self.reported_post(hours=5)
        fine = self.reported_post(hours=1)
        with self.gemini(GeminiError('timeout'), good_reply()):
            result = self.run_tick()
        self.assertEqual(result, counts(created=2, claimed=2, failed=1,
                                        scored=1))
        self.assertEqual(self.score_of(failing).status, 'queued')
        self.assertEqual(self.score_of(fine).status, 'scored')


class HostileCallTests(ScoringCase):
    """Whatever the call does, a claimed row ends the tick with the attempt
    written: never left in `scoring`, and never without a log row."""
    POST_TARGET = 'app.moderation.gemini.requests.post'

    def assert_failed_attempt(self, post, now=NOW, attempts=1, minutes=1):
        row = self.score_of(post)
        self.assertEqual(row.status, 'queued')
        self.assertEqual(row.attempts, attempts)
        self.assertEqual(row.next_attempt_at,
                         now + timedelta(minutes=minutes))
        self.assertIsNone(row.lease_until)
        self.assertFalse([r for r in self.rows() if r.status == 'scoring'])

    def test_an_exception_the_client_library_does_not_wrap_is_a_failed_attempt(
            self):
        errors = (UnicodeEncodeError('latin-1', 'key', 0, 1, 'bad'),
                  Exception('plain'), OSError('socket'), RuntimeError('x'))
        for error in errors:
            name = type(error).__name__
            with self.subTest(error=name):
                post = self.reported_post()
                with mock.patch(self.POST_TARGET, side_effect=error) as call:
                    result = self.run_tick()
                call.assert_called_once()
                self.assertEqual(result['failed'], 1)
                self.assertEqual(result['claimed'], 1)
                self.assert_failed_attempt(post)
                log = db.session.scalars(
                    sa.select(AiCallLog).where(AiCallLog.post_id == post.id)
                ).one()
                self.assertEqual((log.kind, log.outcome, log.http_status),
                                 ('score', 'http_error', None))

    def test_such_a_failure_ends_in_not_scored_after_four_attempts(self):
        post = self.reported_post()
        error = UnicodeEncodeError('latin-1', 'key', 0, 1, 'bad')
        at = NOW
        with mock.patch(self.POST_TARGET, side_effect=error) as call:
            for attempts, minutes in ((1, 1), (2, 5), (3, 15)):
                self.run_tick(at)
                self.assert_failed_attempt(post, at, attempts, minutes)
                at = self.score_of(post).next_attempt_at
            result = self.run_tick(at)
        self.assertEqual(result['not_scored'], 1)
        row = self.score_of(post)
        self.assertEqual((row.status, row.attempts), ('not_scored', 4))
        self.assertIsNone(row.lease_until)
        self.assertEqual(call.call_count, 4)
        self.assertEqual([log.outcome for log in self.rows(AiCallLog)],
                         ['http_error'] * 4)
        self.assertEqual(self.usage(), 4)

    def test_the_daily_slot_goes_with_a_call_that_made_one(self):
        first = self.reported_post(hours=3)
        second = self.reported_post(hours=2)
        error = UnicodeEncodeError('latin-1', 'key', 0, 1, 'bad')
        with mock.patch(self.POST_TARGET, side_effect=error):
            result = self.run_tick()
        self.assertEqual(result, counts(created=2, claimed=2, failed=2))
        self.assertEqual(self.usage(), 2)
        self.assertEqual(len(self.rows(AiCallLog)), 2)
        for post in (first, second):
            self.assert_failed_attempt(post)

    def test_a_key_with_a_non_latin_1_character_is_a_failed_attempt(self):
        self.app.config['GEMINI_API_KEY'] = 'pasted \u2014 key'
        post = self.reported_post()
        with mock.patch(self.POST_TARGET) as call:
            result = self.run_tick()
        call.assert_not_called()
        self.assertEqual(result, counts(created=1, claimed=1, failed=1))
        self.assert_failed_attempt(post)
        log = self.only(self.rows(AiCallLog))
        self.assertEqual(log.outcome, 'http_error')
        self.assertEqual(self.usage(), 1)

    def test_a_key_with_a_line_break_inside_is_a_failed_attempt(self):
        self.app.config['GEMINI_API_KEY'] = 'first\nsecond'
        post = self.reported_post()
        with mock.patch(self.POST_TARGET) as call:
            result = self.run_tick()
        call.assert_not_called()
        self.assertEqual(result['failed'], 1)
        self.assert_failed_attempt(post)
        self.assertEqual(self.only(self.rows(AiCallLog)).outcome,
                         'http_error')

    def test_a_key_with_a_trailing_newline_is_stripped_and_scores(self):
        self.app.config['GEMINI_API_KEY'] = '%s\n' % FAKE_KEY
        post = self.reported_post()
        body = gemini_body(json.dumps(good_answer()))
        with mock.patch(self.POST_TARGET,
                        return_value=http_response(payload=body)) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1, scored=1))
        self.assertEqual(call.call_args.kwargs['headers'],
                         {'X-goog-api-key': FAKE_KEY})
        self.assertEqual(self.score_of(post).status, 'scored')

    def test_absurd_token_counts_do_not_break_the_log_or_the_row(self):
        cases = ({'promptTokenCount': -1, 'candidatesTokenCount': 10 ** 30},
                 {'promptTokenCount': 2 ** 31, 'candidatesTokenCount': -5})
        for usage in cases:
            with self.subTest(usage=usage):
                post = self.reported_post()
                body = gemini_body(json.dumps(good_answer()), usage)
                with mock.patch(self.POST_TARGET, return_value=http_response(
                        payload=body)):
                    result = self.run_tick()
                self.assertEqual(result['scored'], 1)
                self.assertEqual(self.score_of(post).status, 'scored')
                log = db.session.scalars(
                    sa.select(AiCallLog).where(AiCallLog.post_id == post.id)
                ).one()
                self.assertEqual((log.outcome, log.prompt_tokens,
                                  log.output_tokens), ('ok', None, None))

    def test_a_redirect_is_a_failed_attempt_and_is_not_followed(self):
        post = self.reported_post()
        redirect = http_response(302, gemini_body('{}'))
        with mock.patch(self.POST_TARGET, return_value=redirect) as call:
            result = self.run_tick()
        call.assert_called_once()
        self.assertIs(call.call_args.kwargs['allow_redirects'], False)
        self.assertEqual(result['failed'], 1)
        self.assert_failed_attempt(post)
        log = self.only(self.rows(AiCallLog))
        self.assertEqual((log.outcome, log.http_status), ('http_error', 302))


class RepairTests(ScoringCase):
    BODY = 'secret-post-body-asdf'

    def test_an_answer_that_is_not_json_gets_one_repair_call(self):
        post = self.reported_post(body=self.BODY)
        broken = '{"spam": {"score": 2,'
        with self.gemini(text_reply(broken), good_reply()) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1, scored=1))
        self.assertEqual(call.call_count, 2)
        first, second = [args.args[0] for args in call.call_args_list]
        self.assertIn(self.BODY, first)
        self.assertNotIn(self.BODY, second)
        self.assertIn(broken, second)
        row = self.score_of(post)
        self.assertEqual((row.status, row.attempts), ('scored', 0))
        logs = self.rows(AiCallLog)
        self.assertEqual([(log.kind, log.outcome) for log in logs],
                         [('score', 'bad_json'), ('repair', 'ok')])
        self.assertEqual(self.usage(), 2)

    def test_an_answer_with_the_wrong_shape_gets_one_repair_call(self):
        post = self.reported_post(body=self.BODY)
        wrong = {'spam': {'score': 'high'}}
        with self.gemini(reply(wrong), good_reply()) as call:
            self.run_tick()
        self.assertEqual(call.call_count, 2)
        self.assertNotIn(self.BODY, call.call_args_list[1].args[0])
        self.assertIn('"high"', call.call_args_list[1].args[0])
        self.assertEqual(self.score_of(post).status, 'scored')
        self.assertEqual([(log.kind, log.outcome)
                          for log in self.rows(AiCallLog)],
                         [('score', 'bad_schema'), ('repair', 'ok')])

    def test_the_repair_is_validated_against_the_post_text(self):
        post = self.reported_post()
        repaired = good_answer(spam=entry(3, 'x', [{'start': 0, 'end': 999}]))
        with self.gemini(text_reply('nope'), reply(repaired)):
            result = self.run_tick()
        self.assertEqual(result['scored'], 1)
        row = self.score_of(post)
        self.assertEqual(row.dropped_count, 1)
        self.assertEqual(row.criteria['spam'], BAD_EVIDENCE)

    def test_a_repair_that_drops_every_criterion_is_not_repaired_again(self):
        post = self.reported_post()
        repaired = {name: entry(3) for name in rules.CRITERIA}
        with self.gemini(text_reply('nope'), reply(repaired)) as call:
            result = self.run_tick()
        self.assertEqual(result['not_scored'], 1)
        self.assertEqual(call.call_count, 2)
        self.assertEqual(self.score_of(post).attempts, 0)

    def test_only_one_repair_is_made(self):
        post = self.reported_post()
        with self.gemini(text_reply('one'), text_reply('two')) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1, failed=1))
        self.assertEqual(call.call_count, 2)
        self.assertEqual(self.score_of(post).attempts, 1)

    def test_a_call_that_failed_is_not_repaired(self):
        for error in (GeminiError('timeout'), GeminiError('http_error', 500),
                      GeminiError('bad_body', 200)):
            with self.subTest(outcome=error.outcome):
                self.reported_post()
                with self.gemini(error) as call:
                    self.run_tick()
                call.assert_called_once()

    def test_the_repair_has_its_own_slot_at_the_cap(self):
        self.set_usage(299)
        post = self.reported_post()
        with self.gemini(text_reply('not json')) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1, capped=1))
        call.assert_called_once()
        row = self.score_of(post)
        self.assertEqual((row.status, row.attempts), ('queued', 0))
        self.assertIsNone(row.lease_until)
        self.assertIsNone(row.next_attempt_at)
        self.assertEqual(self.usage(), 300)
        self.assertEqual([(log.kind, log.outcome)
                          for log in self.rows(AiCallLog)],
                         [('score', 'bad_json')])
        with self.gemini(good_reply()) as call:
            result = self.run_tick(NOW + timedelta(days=1))
        self.assertEqual(result, counts(claimed=1, scored=1))
        self.assertEqual(self.score_of(post).status, 'scored')


class DailyCapTests(ScoringCase):
    def test_the_301st_call_of_a_day_is_not_made(self):
        self.set_usage(299)
        first = self.reported_post(hours=5)
        second = self.reported_post(hours=1)
        with self.gemini(good_reply()) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=2, claimed=2, scored=1,
                                        capped=1))
        call.assert_called_once()
        self.assertEqual(self.usage(), 300)
        self.assertEqual(self.score_of(first).status, 'scored')
        held = self.score_of(second)
        self.assertEqual((held.status, held.attempts), ('queued', 0))
        self.assertIsNone(held.lease_until)
        self.assertIsNone(held.next_attempt_at)

    def test_a_capped_tick_stops_and_the_next_one_that_day_does_the_same(self):
        self.set_usage(300)
        self.reported_post()
        self.reported_post()
        with self.gemini() as call:
            first = self.run_tick()
            second = self.run_tick(NOW + timedelta(hours=3))
        self.assertEqual(first, counts(created=2, claimed=1, capped=1))
        self.assertEqual(second, counts(claimed=1, capped=1))
        call.assert_not_called()
        self.assertEqual(self.usage(), 300)
        self.assertEqual([(row.status, row.attempts)
                          for row in self.rows()],
                         [('queued', 0), ('queued', 0)])

    def test_the_next_day_claims_the_live_row_before_the_rescore_row(self):
        self.set_usage(300)
        self.add_rubric(1)
        rescore_post = self.add_post('body-rescore')
        self.add_score_row(rescore_post, source='rescore')
        live = self.reported_post(body='body-live')
        with self.gemini() as call:
            self.assertEqual(self.run_tick(),
                             counts(created=1, claimed=1, capped=1))
        call.assert_not_called()
        self.assertEqual(self.score_of(live).status, 'queued')
        tomorrow = NOW + timedelta(days=1)
        with self.gemini(good_reply(), good_reply()) as call:
            result = self.run_tick(tomorrow)
        self.assertEqual(result, counts(claimed=2, scored=2))
        prompts = [args.args[0] for args in call.call_args_list]
        self.assertIn('body-live', prompts[0])
        self.assertIn('body-rescore', prompts[1])
        self.assertEqual(self.usage(tomorrow), 2)
        self.assertEqual(self.usage(), 300)

    def test_the_cap_is_read_from_the_config(self):
        self.app.config['AI_DAILY_CALL_CAP'] = 3
        for _ in range(5):
            self.reported_post()
        with self.gemini(*[good_reply() for _ in range(3)]) as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=5, claimed=4, scored=3,
                                        capped=1))
        self.assertEqual(call.call_count, 3)
        self.assertEqual(self.usage(), 3)
        self.assertEqual(sorted(row.status for row in self.rows()),
                         ['queued', 'queued', 'scored', 'scored', 'scored'])

    def test_a_cap_of_zero_makes_no_call(self):
        self.app.config['AI_DAILY_CALL_CAP'] = 0
        self.reported_post()
        with self.gemini() as call:
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1, capped=1))
        call.assert_not_called()

    def test_a_failed_call_still_uses_its_slot(self):
        self.reported_post()
        with self.gemini(GeminiError('timeout')):
            self.run_tick()
        self.assertEqual(self.usage(), 1)

    def test_each_utc_day_has_its_own_row(self):
        self.reported_post()
        tomorrow = NOW + timedelta(days=1)
        with self.gemini(GeminiError('timeout'), good_reply()):
            self.run_tick()
            self.run_tick(tomorrow)
        self.assertEqual((self.usage(), self.usage(tomorrow)), (1, 1))

    def test_a_race_to_create_the_days_row_is_tolerated(self):
        db.session.execute(sa.insert(AiUsage).values(day=NOW.date(), calls=4))
        db.session.commit()
        self.reported_post()
        with mock.patch.object(scoring, 'usage_row_missing',
                               return_value=True), self.gemini(good_reply()):
            result = self.run_tick()
        self.assertEqual(result, counts(created=1, claimed=1, scored=1))
        self.assertEqual(self.usage(), 5)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AiUsage)), 1)


class NoEffectOnModerationTests(ScoringCase):
    def test_scoring_never_changes_a_post_report_or_decision(self):
        removed = self.reported_post(hours=6)
        warned = self.reported_post(hours=5)
        failing = self.reported_post(hours=4)
        capped = self.reported_post(hours=3)
        self.app.config['AI_DAILY_CALL_CAP'] = 3
        before = self.state()
        replies = (
            reply(good_answer(spam=entry(3, 'x', [{'start': 0, 'end': 3}]))),
            reply(good_answer(harassment=entry(2, 'y', [
                {'start': 0, 'end': 3}]))),
            GeminiError('timeout'))
        with self.gemini(*replies):
            result = self.run_tick()
        self.assertEqual(result, counts(created=4, claimed=4, scored=2,
                                        failed=1, capped=1))
        self.assertEqual(self.score_of(removed).suggestion, 'remove')
        self.assertEqual(self.score_of(warned).suggestion, 'warn')
        self.assertEqual(self.score_of(failing).status, 'queued')
        self.assertEqual(self.score_of(capped).status, 'queued')
        self.assertEqual(self.state(), before)
        self.assertEqual(self.state()[2], [0, 0, 0, 0])


class PrivacyTests(ScoringCase):
    SECRETS = ('secret-post-body-asdf', 'author-zed', 'reporter-yan',
               'example.com', 'private-note-qwerty', FAKE_KEY)

    def test_nothing_private_reaches_the_log_or_the_call_log(self):
        outcomes = [
            requests.ConnectionError(
                'refused %s secret-post-body-asdf' % FAKE_KEY),
            requests.Timeout('slow %s' % FAKE_KEY),
            http_response(500, {'error': FAKE_KEY}),
            http_response(200, gemini_body('secret-post-body-asdf')),
            http_response(200, gemini_body('author-zed reporter-yan'))]
        for _ in range(4):
            post = self.add_post('secret-post-body-asdf')
            self.add_report(post, note='private-note-qwerty')
        sent = []

        def fake_post(url, **kwargs):
            sent.append(kwargs)
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch('app.moderation.gemini.requests.post',
                        side_effect=fake_post):
            with self.assertLogs(self.app.logger, 'DEBUG') as logs:
                result = self.run_tick()
        self.assertEqual(result, counts(created=4, claimed=4, failed=4))
        self.assertEqual(len(sent), 5)
        output = '\n'.join(logs.output)
        self.assertIn('AI scoring', output)
        dump = repr([
            [getattr(log, column.key) for column in AiCallLog.__table__.c]
            for log in self.rows(AiCallLog)])
        for secret in self.SECRETS:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, output)
                self.assertNotIn(secret, dump)
        for kwargs in sent:
            self.assertEqual(kwargs['headers'], {'X-goog-api-key': FAKE_KEY})
            body = json.dumps(kwargs['json'])
            self.assertNotIn(FAKE_KEY, body)
            for name in ('author-zed', 'reporter-yan', 'private-note-qwerty'):
                self.assertNotIn(name, body)

    def test_the_key_and_the_text_are_in_no_stored_row(self):
        self.reported_post(body='secret-post-body-asdf')
        with self.gemini(good_reply()):
            self.run_tick()
        for model in (ModerationScore, AiCallLog, AiUsage):
            for row in db.session.execute(sa.select(model.__table__)):
                with self.subTest(table=model.__tablename__):
                    self.assertNotIn(FAKE_KEY, repr(tuple(row)))
                    self.assertNotIn('secret-post-body-asdf',
                                     repr(tuple(row)))

    def test_a_failure_is_logged_as_an_outcome_and_a_status_only(self):
        self.reported_post()
        with self.gemini(GeminiError('http_error', 503)):
            with self.assertLogs(self.app.logger, 'DEBUG') as logs:
                self.run_tick()
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            ['AI scoring score call for score 1: http_error (503)'])


class SchedulerCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        started = mock.patch.object(scoring, '_scheduler_started', False)
        started.start()
        self.addCleanup(started.stop)

    def live_app(self, interval=60):
        app = create_app(TestConfig)
        app.config.update(TESTING=False, AI_SCORING_SECONDS=interval)
        return app


class StartSchedulerTests(SchedulerCase):
    def test_create_app_under_testing_starts_nothing(self):
        with mock.patch('app.moderation.scoring.Thread') as thread:
            create_app(TestConfig)
        thread.assert_not_called()

    def test_create_app_hands_the_app_to_the_scoring_scheduler(self):
        with mock.patch(
                'app.moderation.scoring.start_scoring_scheduler') as start:
            app = create_app(TestConfig)
        start.assert_called_once_with(app)

    def test_it_is_started_after_the_other_schedulers(self):
        order = []
        targets = (('app.moderation.sweep.start_scheduler', 'sweep'),
                   ('app.events.jobs.start_events_scheduler', 'events'),
                   ('app.messaging.retention.start_purge_scheduler',
                    'purge'),
                   ('app.moderation.scoring.start_scoring_scheduler',
                    'scoring'))
        patches = [mock.patch(target, side_effect=lambda app, name=name:
                              order.append(name))
                   for target, name in targets]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        create_app(TestConfig)
        self.assertEqual(order, ['sweep', 'events', 'purge', 'scoring'])

    def test_nothing_starts_under_testing(self):
        self.app.config['AI_SCORING_SECONDS'] = 60
        with mock.patch('app.moderation.scoring.Thread') as thread:
            self.assertIsNone(scoring.start_scoring_scheduler(self.app))
        thread.assert_not_called()

    def test_nothing_starts_with_an_interval_of_zero_or_less(self):
        for interval in (0, -1):
            with self.subTest(interval=interval):
                with mock.patch('app.moderation.scoring.Thread') as thread:
                    result = scoring.start_scoring_scheduler(
                        self.live_app(interval))
                self.assertIsNone(result)
                thread.assert_not_called()

    def test_a_daemon_thread_runs_the_scoring_at_the_configured_interval(
            self):
        app = self.live_app(45)
        with mock.patch('app.moderation.scoring.Thread') as thread:
            result = scoring.start_scoring_scheduler(app)
        thread.assert_called_once()
        kwargs = thread.call_args.kwargs
        self.assertIs(kwargs['target'], scoring.scoring_loop)
        self.assertTrue(kwargs['daemon'])
        loop_app, interval, stop = kwargs['args']
        self.assertIs(loop_app, app)
        self.assertEqual(interval, 45)
        self.assertIsInstance(stop, Event)
        thread.return_value.start.assert_called_once_with()
        self.assertIs(result, thread.return_value)

    def test_a_second_start_in_the_same_process_does_nothing(self):
        with mock.patch('app.moderation.scoring.Thread') as thread:
            self.assertIsNotNone(
                scoring.start_scoring_scheduler(self.live_app()))
            self.assertIsNone(
                scoring.start_scoring_scheduler(self.live_app()))
            self.assertIsNone(
                scoring.start_scoring_scheduler(self.live_app()))
        thread.assert_called_once()

    def test_another_schedulers_guard_does_not_stop_this_one(self):
        with mock.patch.object(sweep, '_scheduler_started', True):
            with mock.patch('app.moderation.scoring.Thread'):
                result = scoring.start_scoring_scheduler(self.live_app())
        self.assertIsNotNone(result)

    def test_a_thread_that_fails_to_start_does_not_claim_the_process(self):
        app = self.live_app()
        with mock.patch('app.moderation.scoring.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                scoring.start_scoring_scheduler(app)
            thread.return_value.start.side_effect = None
            self.assertIsNotNone(scoring.start_scoring_scheduler(app))


class ScriptedStop:
    """A stop event that lets the loop wait `rounds` times, then stops it."""

    def __init__(self, calls, rounds):
        self.calls = calls
        self.rounds = rounds

    def wait(self, interval):
        self.calls.append(('wait', interval))
        self.rounds -= 1
        return self.rounds < 0


class ScoringLoopTests(SchedulerCase):
    def test_it_sleeps_first_and_ticks_inside_an_app_context(self):
        calls = []

        def fake_tick():
            calls.append(('tick', has_app_context()))
            return {}

        with mock.patch.object(scoring, 'run_scoring_tick',
                               side_effect=fake_tick):
            scoring.scoring_loop(self.app, 7, ScriptedStop(calls, 2))
        self.assertEqual(calls, [('wait', 7), ('tick', True), ('wait', 7),
                                 ('tick', True), ('wait', 7)])

    def test_it_never_ticks_once_stopped(self):
        stop = Event()
        stop.set()
        with mock.patch.object(scoring, 'run_scoring_tick') as fake:
            scoring.scoring_loop(self.app, 60, stop)
        fake.assert_not_called()

    def test_a_failed_tick_is_logged_by_class_name_and_the_loop_goes_on(self):
        outcomes = [RuntimeError('secret detail ' + FAKE_KEY), {}]

        def fake_tick():
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch.object(scoring, 'run_scoring_tick',
                               side_effect=fake_tick) as fake:
            with self.assertLogs(self.app.logger, 'ERROR') as logs:
                scoring.scoring_loop(self.app, 1, ScriptedStop([], 2))
        self.assertEqual(fake.call_count, 2)
        output = '\n'.join(logs.output)
        self.assertIn('RuntimeError', output)
        self.assertNotIn('secret detail', output)
        self.assertNotIn(FAKE_KEY, output)
        self.assertNotIn('Traceback', output)


class CommandTests(ScoringCase):
    def test_the_command_runs_one_tick_and_prints_the_counts(self):
        self.reported_post()
        runner = self.app.test_cli_runner()
        with self.gemini(good_reply()):
            first = runner.invoke(args=['moderation-score'])
            second = runner.invoke(args=['moderation-score'])
        self.assertEqual(first.exit_code, 0, first.output)
        self.assertEqual(first.output.splitlines(), [
            'created: 1', 'claimed: 1', 'scored: 1', 'failed: 0',
            'not_scored: 0', 'capped: 0'])
        self.assertEqual(second.exit_code, 0, second.output)
        self.assertEqual(second.output.splitlines(), [
            'created: 0', 'claimed: 0', 'scored: 0', 'failed: 0',
            'not_scored: 0', 'capped: 0'])
        self.assertEqual(self.only(self.rows()).status, 'scored')


if __name__ == '__main__':
    unittest.main(verbosity=2)
