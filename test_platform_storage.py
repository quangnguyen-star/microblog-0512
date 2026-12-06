#!/usr/bin/env python
from datetime import datetime
import inspect
import logging
import unittest
from unittest import mock
from itsdangerous import URLSafeSerializer
import requests
import sqlalchemy as sa
from app import create_app, db, gemini, jobs, storage
from app.models import GeminiCall, JobRun, StoredFile, User
from config import Config

FAKE_KEY = 'test-gemini-key'
PROMPT_TEXT = 'private prompt text about the room'
POST_TARGET = 'app.gemini.requests.post'
TIME_TARGET = 'app.storage.time.time'
START = 1_800_000_000
NOW = datetime(2026, 12, 6, 10, 30, 15)
DAY = 86400
FEATURES = ('room_recap', 'tier_helper', 'sponsor_check', 'weekly_insights',
            'list_suggest')
# name: (entry point, interval key)
CREATOR_JOBS = {
    'rooms_tick': ('app.rooms.jobs:rooms_tick', 'ROOMS_TICK_JOB_SECONDS'),
    'room_recaps': ('app.rooms.recap:room_recaps_job',
                    'ROOM_RECAPS_JOB_SECONDS'),
    'chat_purge': ('app.rooms.chat:chat_purge_job', 'CHAT_PURGE_JOB_SECONDS'),
    'renewals': ('app.creator.jobs:renewals_job', 'RENEWALS_JOB_SECONDS'),
    'payouts': ('app.creator.payouts:payouts_job', 'PAYOUTS_JOB_SECONDS'),
    'sponsor_offers': ('app.sponsor.offer_jobs:sponsor_offers_job',
                       'SPONSOR_OFFERS_JOB_SECONDS'),
    'sponsor_pacing': ('app.sponsor.pacing:sponsor_pacing_job',
                       'SPONSOR_PACING_JOB_SECONDS'),
    'analytics_rollup': ('app.analytics.rollup:rollup_job',
                         'ANALYTICS_ROLLUP_JOB_SECONDS'),
    'analytics_purge': ('app.analytics.jobs:purge_job',
                        'ANALYTICS_PURGE_JOB_SECONDS'),
    'analytics_exports': ('app.analytics.exports:exports_job',
                          'ANALYTICS_EXPORTS_JOB_SECONDS'),
    'analytics_insights': ('app.analytics.insights:insights_job',
                           'ANALYTICS_INSIGHTS_JOB_SECONDS'),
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


def answer(text='hello'):
    return {'candidates': [{'content': {'parts': [{'text': text}]}}],
            'usageMetadata': {'promptTokenCount': 3,
                              'candidatesTokenCount': 2}}


def upstream(status_code=200, payload=None):
    response = mock.Mock(status_code=status_code)
    response.json.return_value = payload
    return response


def stored_count():
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(StoredFile))


class PlatformCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        alice = User(username='alice', email='alice@example.com')
        bob = User(username='bob', email='bob@example.com')
        db.session.add_all([alice, bob])
        db.session.commit()
        self.alice_id = alice.id
        self.bob_id = bob.id
        self.logs = LogCapture()
        self.app.logger.addHandler(self.logs)

    def tearDown(self):
        self.app.logger.removeHandler(self.logs)
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def put(self, data=b'a,b\n1,2\n', owner_id=None):
        return storage.put('export', owner_id or self.alice_id, 'posts.csv',
                           'text/csv', data)


class PutAndGetTests(PlatformCase):
    def test_a_file_round_trips(self):
        stored = self.put(b'id,views\n7,12\n')
        file_id = stored.id
        self.assertIsInstance(file_id, int)
        db.session.commit()
        db.session.remove()
        found = storage.get(file_id)
        self.assertEqual(found.data, b'id,views\n7,12\n')
        self.assertEqual(found.size, 14)
        self.assertEqual(
            (found.kind, found.owner_id, found.filename, found.content_type),
            ('export', self.alice_id, 'posts.csv', 'text/csv'))
        self.assertIsNotNone(found.created_at)

    def test_binary_data_and_an_empty_file_are_kept_as_they_are(self):
        raw = bytes(range(256))
        stored_id = self.put(raw).id
        empty_id = self.put(b'').id
        db.session.commit()
        db.session.remove()
        self.assertEqual(storage.get(stored_id).data, raw)
        self.assertEqual(storage.get(stored_id).size, 256)
        self.assertEqual(storage.get(empty_id).data, b'')
        self.assertEqual(storage.get(empty_id).size, 0)

    def test_a_bytearray_and_a_memoryview_are_kept_as_bytes(self):
        first_id = self.put(bytearray(b'abc')).id
        second_id = self.put(memoryview(b'def')).id
        db.session.commit()
        db.session.remove()
        self.assertEqual(storage.get(first_id).data, b'abc')
        self.assertEqual(storage.get(second_id).data, b'def')

    def test_every_file_has_its_own_id(self):
        ids = {self.put().id, self.put().id, self.put(owner_id=self.bob_id).id}
        self.assertEqual(len(ids), 3)

    def test_a_file_is_not_committed_by_put(self):
        stored = self.put()
        file_id = stored.id
        self.assertIs(storage.get(file_id), stored)
        db.session.rollback()
        self.assertIsNone(storage.get(file_id))
        self.assertEqual(stored_count(), 0)

    def test_the_longest_texts_a_column_holds_are_accepted(self):
        file_id = storage.put(
            'k' * storage.KIND_MAX, self.alice_id,
            'f' * storage.FILENAME_MAX,
            'text/' + 'c' * (storage.CONTENT_TYPE_MAX - 5), b'x').id
        db.session.commit()
        db.session.remove()
        found = storage.get(file_id)
        self.assertEqual(len(found.kind), storage.KIND_MAX)
        self.assertEqual(len(found.filename), storage.FILENAME_MAX)
        self.assertEqual(len(found.content_type), storage.CONTENT_TYPE_MAX)

    def test_an_argument_no_row_can_hold_is_refused_and_nothing_is_staged(
            self):
        good = {'kind': 'export', 'owner_id': self.alice_id,
                'filename': 'posts.csv', 'content_type': 'text/csv',
                'data': b'x'}
        bad = [
            ('kind', ''), ('kind', None), ('kind', 7),
            ('kind', 'k' * (storage.KIND_MAX + 1)), ('kind', 'ex\nport'),
            ('filename', ''), ('filename', None),
            ('filename', 'f' * (storage.FILENAME_MAX + 1)),
            ('filename', 'posts.csv\r\nSet-Cookie: x=1'),
            ('filename', 'posts\x00.csv'),
            ('content_type', ''), ('content_type', 'csv'),
            ('content_type', 't/' + 'c' * storage.CONTENT_TYPE_MAX),
            ('content_type', 'text/csv\r\nX: y'),
            ('owner_id', 0), ('owner_id', -1), ('owner_id', True),
            ('owner_id', '1'), ('owner_id', None),
            ('owner_id', storage.MAX_ID + 1),
            ('data', 'text'), ('data', None), ('data', 12)]
        for name, value in bad:
            with self.subTest(**{name: value}):
                with self.assertRaises(ValueError):
                    storage.put(**dict(good, **{name: value}))
                self.assertEqual(len(db.session.new), 0)
        self.assertEqual(stored_count(), 0)


class GetAndDeleteTests(PlatformCase):
    def test_an_unknown_id_finds_no_file(self):
        self.put()
        db.session.commit()
        self.assertIsNone(storage.get(999))
        self.assertFalse(storage.delete(999))

    def test_an_oversize_id_finds_no_file_and_does_not_raise(self):
        file_id = self.put().id
        db.session.commit()
        for value in (0, -1, 2 ** 63, 2 ** 64, 10 ** 30, True, False, None,
                      '1', 1.0, b'1'):
            with self.subTest(id=value):
                self.assertIsNone(storage.get(value))
                self.assertFalse(storage.delete(value))
        self.assertIsNotNone(storage.get(file_id))

    def test_the_largest_id_there_can_be_is_asked_for_and_finds_nothing(self):
        self.assertIsNone(storage.get(storage.MAX_ID))
        self.assertFalse(storage.delete(storage.MAX_ID))

    def test_delete_removes_the_file_and_only_that_file(self):
        first_id = self.put(b'one').id
        second_id = self.put(b'two').id
        db.session.commit()
        self.assertTrue(storage.delete(first_id))
        db.session.commit()
        db.session.remove()
        self.assertIsNone(storage.get(first_id))
        self.assertEqual(storage.get(second_id).data, b'two')

    def test_delete_is_seen_by_a_get_in_the_same_session(self):
        stored = self.put()
        db.session.commit()
        file_id = stored.id
        self.assertIs(storage.get(file_id), stored)
        self.assertTrue(storage.delete(file_id))
        self.assertIsNone(storage.get(file_id))

    def test_deleting_twice_deletes_once(self):
        file_id = self.put().id
        db.session.commit()
        self.assertTrue(storage.delete(file_id))
        self.assertFalse(storage.delete(file_id))

    def test_a_delete_is_not_committed_by_delete(self):
        file_id = self.put().id
        db.session.commit()
        self.assertTrue(storage.delete(file_id))
        db.session.rollback()
        self.assertEqual(storage.get(file_id).data, b'a,b\n1,2\n')


class SignedTokenTests(PlatformCase):
    def token(self, ttl=DAY, file_id=5, user_id=None):
        with mock.patch(TIME_TARGET, return_value=START):
            return storage.signed_token(file_id, user_id or self.alice_id, ttl)

    def read(self, token, at=START, **kwargs):
        kwargs.setdefault('user_id', self.alice_id)
        with mock.patch(TIME_TARGET, return_value=at):
            return storage.read_token(token, **kwargs)

    def test_a_token_names_its_file_and_its_user(self):
        token = self.token()
        self.assertEqual(self.read(token), (5, self.alice_id))

    def test_a_token_is_good_for_a_day_by_default(self):
        token = self.token()
        self.assertEqual(self.read(token, START + DAY - 1),
                         (5, self.alice_id))
        self.assertIsNone(self.read(token, START + DAY))
        self.assertIsNone(self.read(token, START + 10 * DAY))

    def test_the_ttl_is_the_one_the_token_was_made_with(self):
        short = self.token(ttl=60)
        long = self.token(ttl=7 * DAY)
        self.assertIsNotNone(self.read(short, START + 59))
        self.assertIsNone(self.read(short, START + 60))
        self.assertIsNotNone(self.read(long, START + 7 * DAY - 1))
        self.assertIsNone(self.read(long, START + 7 * DAY))

    def test_a_token_is_good_for_the_ttl_it_was_made_with_at_a_fractional_time(
            self):
        for made in (START + 0.2, START + 0.5, START + 0.999):
            with mock.patch(TIME_TARGET, return_value=made):
                token = storage.signed_token(5, self.alice_id, 60)
            with self.subTest(made=made):
                self.assertEqual(self.read(token, made + 59.9),
                                 (5, self.alice_id))
                self.assertEqual(self.read(token, made + 60 - 0.001),
                                 (5, self.alice_id))
                self.assertIsNone(self.read(token, made + 61))

    def test_a_token_made_at_a_whole_second_ends_on_that_second(self):
        token = self.token(ttl=60)
        self.assertIsNotNone(self.read(token, START + 59.999))
        self.assertIsNone(self.read(token, START + 60))

    def test_a_token_made_for_another_user_is_refused(self):
        token = self.token()
        self.assertEqual(self.read(token, user_id=self.alice_id),
                         (5, self.alice_id))
        self.assertIsNone(self.read(token, user_id=self.bob_id))
        self.assertIsNone(self.read(token, user_id=0))

    def test_a_visitor_who_is_not_signed_in_never_passes_a_token(self):
        token = self.token()
        for user_id in (None, 0, -1, True, '', str(self.alice_id),
                        storage.MAX_ID + 1):
            with self.subTest(user_id=user_id):
                self.assertIsNone(self.read(token, user_id=user_id))

    def test_the_user_is_required_to_read_a_token(self):
        token = self.token()
        with mock.patch(TIME_TARGET, return_value=START):
            with self.assertRaises(TypeError):
                storage.read_token(token)

    def test_a_token_changed_in_any_part_is_refused(self):
        token = self.token()
        payload, _, signature = token.rpartition('.')
        swapped = 'X' if payload[0] != 'X' else 'Y'
        for changed in (swapped + token[1:],
                        payload + '.' + swapped + signature[1:],
                        payload + '.', payload, '.' + signature,
                        token + 'A', token[:-8]):
            with self.subTest(token=changed):
                self.assertIsNone(self.read(changed))

    def test_a_token_for_one_user_cannot_be_given_the_signature_of_another(
            self):
        mine = self.token()
        theirs = self.token(user_id=self.bob_id)
        forged = theirs.rpartition('.')[0] + '.' + mine.rpartition('.')[2]
        self.assertIsNone(self.read(forged, user_id=self.bob_id))

    def test_a_token_signed_with_another_key_is_refused(self):
        token = self.token()
        self.app.config['SECRET_KEY'] = 'another-secret'
        self.assertIsNone(self.read(token))
        self.assertEqual(self.read(self.token()), (5, self.alice_id))

    def test_a_token_of_another_use_of_the_key_is_refused(self):
        key = self.app.config['SECRET_KEY']
        other = URLSafeSerializer(key, salt='something-else').dumps(
            [5, self.alice_id, START + DAY])
        self.assertIsNone(self.read(other))
        same = URLSafeSerializer(key, salt=storage.TOKEN_SALT).dumps(
            [5, self.alice_id, START + DAY])
        self.assertEqual(self.read(same), (5, self.alice_id))

    def test_a_signed_payload_of_the_wrong_shape_is_refused(self):
        serializer = storage.serializer()
        future = START + DAY
        for payload in ({'file': 5}, [], [5], [5, 1], [5, 1, future, 0],
                        ['5', 1, future], [5, '1', future], [5, 1, 'soon'],
                        [5, 1, True], [True, 1, future], [5, True, future],
                        [0, 1, future], [5, 0, future],
                        [storage.MAX_ID + 1, 1, future], None, 'text', 7,
                        [5, 1, START - 1]):
            with self.subTest(payload=payload):
                self.assertIsNone(
                    self.read(serializer.dumps(payload), user_id=1))

    def test_anything_that_is_not_a_token_is_refused_without_raising(self):
        for value in (None, '', ' ', 'x', 'a.b', 'a.b.c', '.', '..', 123,
                      b'bytes', ['a'], 'café', 'x' * (
                          storage.TOKEN_MAX + 1)):
            with self.subTest(token=value):
                self.assertIsNone(self.read(value))

    def test_a_token_is_made_of_url_safe_characters(self):
        self.assertRegex(self.token(), r'\A[A-Za-z0-9_.-]+\Z')
        self.assertLessEqual(len(self.token()), storage.TOKEN_MAX)

    def test_a_token_makes_the_same_answer_whatever_became_of_its_file(self):
        file_id = self.put().id
        db.session.commit()
        token = self.token(file_id=file_id)
        self.assertTrue(storage.delete(file_id))
        db.session.commit()
        self.assertEqual(self.read(token), (file_id, self.alice_id))
        self.assertIsNone(storage.get(file_id))

    def test_a_token_is_refused_for_an_id_no_row_can_have(self):
        for file_id, user_id in ((0, 1), (-1, 1), (1, 0), (1, -1),
                                 (storage.MAX_ID + 1, 1),
                                 (1, storage.MAX_ID + 1), (True, 1),
                                 (1, True), ('1', 1), (1, '1'), (None, 1),
                                 (1, None)):
            with self.subTest(file_id=file_id, user_id=user_id):
                with self.assertRaises(ValueError):
                    storage.signed_token(file_id, user_id)

    def test_a_token_is_refused_for_a_ttl_below_a_second(self):
        for ttl in (0, -1, -DAY, 0.5, 1.5, True, '60', None):
            with self.subTest(ttl=ttl):
                with self.assertRaises(ValueError):
                    storage.signed_token(5, self.alice_id, ttl)

    def test_a_token_is_never_logged(self):
        token = self.token()
        self.read(token)
        self.read(token[:-3])
        self.assertEqual(self.logs.lines, [])


class JobRegistrationTests(PlatformCase):
    def setUp(self):
        super().setUp()
        registry = mock.patch.dict(jobs._jobs)
        registry.start()
        self.addCleanup(registry.stop)

    def test_the_creator_jobs_are_registered_with_their_keys_and_entry_points(
            self):
        registered = {name: (job.fn, job.seconds)
                      for name, job in jobs._jobs.items()}
        for name, expected in CREATOR_JOBS.items():
            self.assertEqual(registered.get(name), expected, name)
        self.assertLessEqual(set(CREATOR_JOBS), set(jobs.list_jobs()))
        for name in jobs.list_jobs():
            self.assertLessEqual(len(name), jobs.NAME_MAX, name)
        self.assertEqual(len(jobs.list_jobs()), len(set(jobs.list_jobs())))

    def test_every_entry_point_resolves_to_a_callable_taking_now(self):
        for name, (path, _) in CREATOR_JOBS.items():
            function = jobs.resolve(path)
            self.assertTrue(callable(function), name)
            self.assertIn('now', inspect.signature(function).parameters, name)

    def test_every_interval_comes_from_the_config_and_is_on_by_default(self):
        for name, (_, key) in CREATOR_JOBS.items():
            job = jobs._jobs[name]
            self.assertGreater(jobs.interval_of(self.app, job), 0, name)
            self.assertEqual(jobs.interval_of(self.app, job),
                             self.app.config[key], name)
            self.app.config[key] = 7
            self.assertEqual(jobs.interval_of(self.app, job), 7, name)
            self.app.config[key] = 0
            self.assertEqual(jobs.interval_of(self.app, job), 0, name)

    def test_each_job_runs_its_entry_point_with_the_time_it_is_given(self):
        for name, (path, _) in CREATOR_JOBS.items():
            module, _, attr = path.partition(':')
            with mock.patch('%s.%s' % (module, attr),
                            return_value={'done': 1}) as function:
                self.assertEqual(jobs.run_job(name, NOW), {'done': 1}, name)
            function.assert_called_once_with(now=NOW)
            row = db.session.get(JobRun, name)
            self.assertIsNone(row.last_error, name)
            self.assertIsNone(row.locked_until, name)
            self.assertIsNotNone(row.last_finished_at, name)

    def test_a_job_that_raises_names_its_error_class_on_its_row(self):
        with mock.patch('app.rooms.jobs.rooms_tick',
                        side_effect=NotImplementedError('detail')):
            with self.assertRaises(NotImplementedError):
                jobs.run_job('rooms_tick')
        row = db.session.get(JobRun, 'rooms_tick')
        self.assertEqual(row.last_error, 'NotImplementedError')
        self.assertIsNone(row.locked_until)


class SchedulerAcceptanceTests(PlatformCase):
    def setUp(self):
        super().setUp()
        registry = mock.patch.dict(jobs._jobs)
        registry.start()
        self.addCleanup(registry.stop)

    def test_no_scheduler_thread_starts_under_testing(self):
        self.assertTrue(self.app.testing)
        with mock.patch('app.jobs.Thread') as thread:
            self.assertIsNone(jobs.start_job_scheduler(self.app))
        thread.assert_not_called()

    def test_running_a_job_twice_runs_it_twice(self):
        runs = []
        jobs.register_job('probe', lambda now=None: runs.append(now), 60)
        jobs.run_job('probe')
        jobs.run_job('probe')
        self.assertEqual(len(runs), 2)

    def test_a_failing_job_is_logged_by_class_only_and_the_loop_goes_on(self):
        ran = []

        def failing(now=None):
            raise RuntimeError('secret detail %s' % FAKE_KEY)

        jobs.register_job('failing', failing, 10)
        jobs.register_job('after', lambda now=None: ran.append(1), 10)
        last_run = {'failing': 0, 'after': 0}
        jobs.run_due_jobs(self.app, last_run, clock=lambda: 1000)
        self.assertEqual(ran, [1])
        self.assertIn('failing', self.logs.text())
        self.assertIn('RuntimeError', self.logs.text())
        self.assertNotIn('secret detail', self.logs.text())
        self.assertNotIn(FAKE_KEY, self.logs.text())
        self.assertEqual(
            db.session.get(JobRun, 'failing').last_error, 'RuntimeError')


class GeminiAcceptanceTests(PlatformCase):
    def rows(self):
        return db.session.scalars(
            sa.select(GeminiCall).order_by(GeminiCall.id)).all()

    def test_no_key_is_unavailable_and_nothing_is_sent_for_each_feature(self):
        self.app.config['GEMINI_API_KEY'] = None
        self.assertFalse(gemini.gemini_enabled())
        for feature in FEATURES:
            with self.subTest(feature=feature):
                with mock.patch(POST_TARGET) as post:
                    with self.assertRaises(gemini.GeminiUnavailable):
                        gemini.call(PROMPT_TEXT, feature=feature,
                                    prompt_version='p1')
                    with self.assertRaises(gemini.GeminiUnavailable):
                        gemini.generate_json(
                            PROMPT_TEXT, dict, feature=feature,
                            prompt_version='p1')
                post.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_a_blank_key_is_the_same_as_no_key(self):
        self.app.config['GEMINI_API_KEY'] = '  \n'
        with mock.patch(POST_TARGET) as post:
            with self.assertRaises(gemini.GeminiUnavailable):
                gemini.call(PROMPT_TEXT, feature='room_recap')
        post.assert_not_called()

    def test_each_feature_of_the_epic_is_recorded_under_its_name(self):
        for feature in FEATURES:
            with mock.patch(POST_TARGET, return_value=upstream(
                    200, answer())):
                gemini.call(PROMPT_TEXT, feature=feature,
                            user_id=self.alice_id, prompt_version='p1')
        self.assertEqual([row.feature for row in self.rows()],
                         list(FEATURES))
        self.assertEqual({row.prompt_version for row in self.rows()},
                         {'p1'})
        self.assertEqual({row.outcome for row in self.rows()}, {'ok'})

    def test_the_log_has_neither_the_key_nor_the_prompt(self):
        failures = [
            requests.ConnectionError(
                'http://localhost:9999/models?key=%s %s'
                % (FAKE_KEY, PROMPT_TEXT)),
            requests.Timeout('%s %s' % (FAKE_KEY, PROMPT_TEXT)),
            upstream(500, {'error': '%s %s' % (FAKE_KEY, PROMPT_TEXT)}),
            upstream(200, answer('%s %s' % (FAKE_KEY, PROMPT_TEXT)))]
        for failure in failures:
            effect = ({'side_effect': failure}
                      if isinstance(failure, Exception)
                      else {'return_value': failure})
            with mock.patch(POST_TARGET, **effect):
                with self.assertRaises(gemini.GeminiError):
                    gemini.generate_json(
                        PROMPT_TEXT, self.refuse, feature='sponsor_check',
                        user_id=self.alice_id, prompt_version='p1')
        with mock.patch(POST_TARGET, return_value=upstream(200, answer())):
            gemini.call(PROMPT_TEXT, feature='tier_helper')
        self.assertNotEqual(self.logs.lines, [])
        self.assertNotIn(FAKE_KEY, self.logs.text())
        self.assertNotIn(PROMPT_TEXT, self.logs.text())

    @staticmethod
    def refuse(data):
        raise ValueError('not the shape')


if __name__ == '__main__':
    unittest.main(verbosity=2)
