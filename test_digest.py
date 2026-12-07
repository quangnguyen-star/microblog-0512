#!/usr/bin/env python
from datetime import date, datetime, timedelta, timezone
import inspect
from types import SimpleNamespace
import unittest
from unittest import mock
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError
from app import create_app, db, gemini, holidays, mail, usage
from app.digest import jobs, metrics, service, tracking
from app.digest.jobs import SendDay, digest_tick
from app.feed import ranking
from app.models import (
    Article, Digest, DigestClick, DigestLink, DigestOpen, ForYouEntry,
    ForYouRun, Post, User, UserBlock, UserMute)
from config import Config

# A Monday, in ISO week 2026-W11.
MONDAY = datetime(2026, 3, 9, 12, 0, 0)
WEEK = '2026-W11'
BASE = 'https://microblog.example'
ZEROS = {'sent': 0, 'failed': 0, 'skipped': 0, 'deferred': 0,
         'interrupted': 0}
# When the For you job last built the lists of the readers of the cases.
LIST_BUILT = MONDAY - timedelta(hours=1)
BODIES = ['first post', 'second post', 'third post', 'fourth post',
          'fifth post', 'sixth post']


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    PUBLIC_BASE_URL = BASE
    GEMINI_API_KEY = None


class Crash(BaseException):
    """What the death of a process looks like to the code it was running:
    nothing in the digest code catches it."""


def counts(**changes):
    return dict(ZEROS, **changes)


def person(**fields):
    """The columns send_day reads from a user."""
    values = {'timezone': 'UTC', 'digest_day': 1, 'country': 'GB'}
    values.update(fields)
    return SimpleNamespace(**values)


class DigestBase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.amy = self.add_user('amy')
        self.bob = self.add_user('bob')
        self.posts = [self.add_post(author, body) for author, body in zip(
            [self.amy, self.bob] * 3, BODIES)]
        self.holiday_on = self.patch(holidays, 'holiday_on', autospec=True,
                                     return_value=None)
        # gemini_enabled, GeminiError and GeminiUnavailable are the real
        # ones; only generate_json, which needs the network, is replaced, by
        # an autospec so a call that does not fit its signature fails here.
        self.reply = None
        self.replies = []
        self.during_call = None
        self.prompts = []
        self.open_transactions = []
        self.generate_json = self.patch(gemini, 'generate_json',
                                        autospec=True,
                                        side_effect=self.ask_gemini)
        self.real_rank_for_user = ranking.rank_for_user
        self.rank_for_user = self.patch(ranking, 'rank_for_user',
                                        autospec=True, return_value=[])
        service.UNRECORDED_SENDS.clear()
        self.addCleanup(service.UNRECORDED_SENDS.clear)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        patched = patcher.start()
        self.addCleanup(patcher.stop)
        return patched

    def add_user(self, username, **fields):
        user = User(username=username, email=f'{username}@example.com',
                    **fields)
        db.session.add(user)
        db.session.commit()
        return user

    def add_post(self, author, body, **fields):
        post = Post(body=body, author=author, **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def set_list(self, reader, posts, computed_at=LIST_BUILT):
        """A stored For you list of `posts`, built at `computed_at`."""
        db.session.add_all([
            ForYouEntry(user_id=reader.id, rank=rank, post_id=post.id,
                        score=1.0, factor='popular')
            for rank, post in enumerate(posts, 1)])
        db.session.add(ForYouRun(user_id=reader.id, computed_at=computed_at))
        db.session.commit()

    def refresh_lists(self, now):
        """What the For you job does every few minutes: the stored lists are
        built again at `now`."""
        db.session.execute(sa.update(ForYouRun).values(computed_at=now))
        db.session.commit()

    def add_reader(self, username='rita', posts=None, **fields):
        """A user whose digest is on for Mondays, with a stored For you list
        of the six posts of the case unless `posts` says otherwise."""
        fields.setdefault('digest_enabled', True)
        fields.setdefault('digest_day', 1)
        reader = self.add_user(username, **fields)
        self.set_list(reader, self.posts if posts is None else posts)
        return reader

    def tick(self, now=MONDAY):
        """Run the job; returns its counts and the emails it sent."""
        with mail.record_messages() as outbox:
            result = digest_tick(now)
        return result, list(outbox)

    def digest_of(self, reader):
        return db.session.scalar(
            sa.select(Digest).where(Digest.user_id == reader.id))

    def all_digests(self):
        return db.session.scalars(sa.select(Digest).order_by(Digest.id)).all()

    def send_one(self, **fields):
        reader = self.add_reader(**fields)
        self.tick()
        return reader, self.digest_of(reader)

    def ask_gemini(self, prompt, validate, **kwargs):
        """What gemini.generate_json does to its caller, minus the network:
        it commits the session, which expires every object the caller holds,
        and then answers with `self.reply` run through `validate`, or raises
        it when it is an exception. `replies` are used first, one a call; and
        `during_call` runs while the call is out, as another request would."""
        self.prompts.append((prompt, kwargs))
        self.open_transactions.append(db.session.in_transaction())
        db.session.commit()
        if self.during_call is not None:
            self.during_call()
        reply = self.replies.pop(0) if self.replies else self.reply
        if isinstance(reply, BaseException):
            raise reply
        return validate(reply)

    def set_key(self):
        self.app.config['GEMINI_API_KEY'] = 'test-key'

    def summary(self, text, post_ids):
        """Make Gemini answer every summary request with `text` and
        `post_ids`."""
        self.set_key()
        self.reply = {'summary': text, 'post_ids': post_ids}


class WeekKeyTest(unittest.TestCase):
    def test_it_is_the_iso_year_and_week(self):
        self.assertEqual(service.week_key(date(2026, 3, 9)), '2026-W11')
        self.assertEqual(service.week_key(date(2026, 1, 5)), '2026-W02')

    def test_the_iso_year_can_differ_from_the_calendar_year(self):
        self.assertEqual(service.week_key(date(2027, 1, 1)), '2026-W53')
        self.assertEqual(service.week_key(date(2024, 12, 30)), '2025-W01')

    def test_as_utc_gives_naive_utc(self):
        plus_two = timezone(timedelta(hours=2))
        aware = datetime(2026, 3, 9, 12, 0, tzinfo=plus_two)
        self.assertEqual(service.as_utc(aware), datetime(2026, 3, 9, 10, 0))
        self.assertEqual(service.as_utc(MONDAY), MONDAY)
        self.assertIsNone(service.as_utc().tzinfo)


class SendDayTest(DigestBase):
    def test_it_is_due_from_nine_local_time_until_the_chosen_day_ends(self):
        monday = date(2026, 3, 9)
        for when in (datetime(2026, 3, 9, 8, 59, 59),
                     datetime(2026, 3, 10, 12, 0)):
            self.assertIsNone(jobs.send_day(person(), when))
        for when in (datetime(2026, 3, 9, 9, 0),
                     datetime(2026, 3, 9, 23, 59, 59)):
            self.assertEqual(jobs.send_day(person(), when),
                             SendDay(monday, monday))
        self.assertIsNone(jobs.send_day(person(digest_day=2), MONDAY))

    def test_the_day_and_the_hour_are_the_users_own(self):
        la = person(timezone='America/Los_Angeles')
        self.assertIsNone(jobs.send_day(la, datetime(2026, 3, 9, 15, 59)))
        monday = date(2026, 3, 9)
        self.assertEqual(jobs.send_day(la, datetime(2026, 3, 9, 16, 0)),
                         SendDay(monday, monday))
        auckland = person(timezone='Pacific/Auckland')
        self.assertIsNone(
            jobs.send_day(auckland, datetime(2026, 3, 8, 19, 59)))
        self.assertEqual(jobs.send_day(auckland, datetime(2026, 3, 8, 20, 0)),
                         SendDay(monday, monday))

    def test_an_unknown_time_zone_is_utc(self):
        lost = person(timezone='Nowhere/Land')
        self.assertIsNone(jobs.send_day(lost, datetime(2026, 3, 9, 8, 59)))
        self.assertEqual(jobs.send_day(lost, datetime(2026, 3, 9, 9, 0)),
                         SendDay(date(2026, 3, 9), date(2026, 3, 9)))

    def test_a_holiday_on_the_chosen_day_moves_it_one_day_later(self):
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 9) else None)
        self.assertIsNone(jobs.send_day(person(), MONDAY))
        self.assertEqual(
            jobs.send_day(person(), datetime(2026, 3, 10, 12, 0)),
            SendDay(date(2026, 3, 10), date(2026, 3, 9)))
        self.assertIsNone(
            jobs.send_day(person(), datetime(2026, 3, 11, 12, 0)))
        self.holiday_on.assert_any_call(date(2026, 3, 9), 'GB')

    def test_the_day_moves_once_even_when_the_next_one_is_a_holiday_too(self):
        self.holiday_on.side_effect = lambda day, country: 'Holiday'
        self.assertIsNone(jobs.send_day(person(), MONDAY))
        self.assertEqual(
            jobs.send_day(person(), datetime(2026, 3, 10, 12, 0)),
            SendDay(date(2026, 3, 10), date(2026, 3, 9)))

    def test_a_failed_lookup_sends_on_time(self):
        self.holiday_on.side_effect = RuntimeError('no answer')
        with self.assertLogs(self.app.logger, 'WARNING'):
            self.assertEqual(jobs.send_day(person(), MONDAY),
                             SendDay(date(2026, 3, 9), date(2026, 3, 9)))
        self.assertIsNone(
            jobs.send_day(person(), datetime(2026, 3, 10, 12, 0)))

    def test_a_sunday_holiday_moves_to_a_monday_of_the_next_week(self):
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 8) else None)
        found = jobs.send_day(person(digest_day=7), MONDAY)
        self.assertEqual(found, SendDay(date(2026, 3, 9), date(2026, 3, 8)))
        self.assertEqual(service.week_key(found.sent_on), '2026-W11')
        self.assertEqual(service.week_key(found.chosen), '2026-W10')


class TickTest(DigestBase):
    def test_nobody_due_sends_nothing(self):
        self.assertEqual(self.tick(), (counts(), []))
        self.add_reader('off', digest_enabled=False)
        self.add_reader('tuesday', digest_day=2)
        self.assertEqual(self.tick(), (counts(), []))
        self.assertEqual(self.all_digests(), [])

    def test_a_due_reader_gets_one_digest_of_the_top_five(self):
        reader = self.add_reader()
        result, messages = self.tick()
        self.assertEqual(result, counts(sent=1))
        self.assertEqual(len(messages), 1)
        message = messages[0]
        self.assertEqual(message.recipients, ['rita@example.com'])
        self.assertEqual(message.subject, service.SUBJECT)
        self.assertEqual(message.sender, self.app.config['ADMINS'][0])
        self.assertNotIn('sixth post', message.body)
        positions = [message.body.index(body) for body in BODIES[:5]]
        self.assertEqual(positions, sorted(positions))
        digest = self.digest_of(reader)
        self.assertEqual(
            (digest.status, digest.week_key, digest.sent_at,
             digest.summary_status),
            ('sent', WEEK, MONDAY, 'unavailable'))
        self.rank_for_user.assert_not_called()

    def test_every_link_goes_through_the_digest_token(self):
        reader = self.add_reader()
        _, messages = self.tick()
        digest = self.digest_of(reader)
        links = db.session.scalars(
            sa.select(DigestLink).where(DigestLink.digest_id == digest.id)
            .order_by(DigestLink.n)).all()
        self.assertEqual([link.n for link in links], [1, 2, 3, 4, 5, 6])
        self.assertEqual([link.post_id for link in links],
                         [post.id for post in self.posts[:5]] + [None])
        self.assertEqual(links[0].url,
                         f'{BASE}/user/amy#post{self.posts[0].id}')
        self.assertEqual(links[1].url,
                         f'{BASE}/user/bob#post{self.posts[1].id}')
        self.assertEqual(links[5].url, f'{BASE}/for-you')
        token = digest.token
        self.assertGreaterEqual(len(token), 32)
        for part in (messages[0].html, messages[0].body):
            for n in range(1, 7):
                self.assertIn(f'{BASE}/d/{token}/{n}', part)
            self.assertIn(f'{BASE}/d/{token}/unsubscribe', part)
        self.assertIn(f'{BASE}/d/{token}/open.gif', messages[0].html)
        self.assertNotIn('open.gif', messages[0].body)
        for post in self.posts[:5]:
            self.assertNotIn(f'#post{post.id}', messages[0].html)

    def test_each_reader_has_a_token_of_their_own(self):
        for name in ('reader0', 'reader1', 'reader2'):
            self.add_reader(name)
        self.tick()
        tokens = {digest.token for digest in self.all_digests()}
        self.assertEqual(len(tokens), 3)

    def test_there_is_no_second_digest_in_a_week(self):
        self.add_reader()
        self.tick()
        self.assertEqual(self.tick(MONDAY + timedelta(hours=8)),
                         (counts(), []))
        self.refresh_lists(MONDAY + timedelta(days=7))
        result, messages = self.tick(MONDAY + timedelta(days=7))
        self.assertEqual(result, counts(sent=1))
        self.assertEqual([digest.week_key for digest in self.all_digests()],
                         [WEEK, '2026-W12'])

    def test_a_reader_who_turned_the_digest_off_is_not_claimed(self):
        reader = self.add_reader(digest_enabled=False)
        self.assertIsNone(service.send_digest(reader.id, WEEK, MONDAY))
        self.assertEqual(self.all_digests(), [])

    def test_a_holiday_moves_the_send_to_the_next_day(self):
        self.add_reader()
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 9) else None)
        self.assertEqual(self.tick(), (counts(), []))
        tuesday = datetime(2026, 3, 10, 12, 0)
        result, messages = self.tick(tuesday)
        self.assertEqual(result, counts(sent=1))
        self.assertEqual(len(messages), 1)
        self.assertEqual(self.all_digests()[0].sent_at, tuesday)

    def test_a_failed_lookup_sends_on_time(self):
        self.add_reader()
        self.holiday_on.side_effect = RuntimeError('no answer')
        result, messages = self.tick()
        self.assertEqual(result, counts(sent=1))
        self.assertEqual(len(messages), 1)

    def test_a_late_holiday_answer_does_not_make_a_second_digest(self):
        self.add_reader()
        self.assertEqual(self.tick()[0], counts(sent=1))
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 9) else None)
        self.assertEqual(self.tick(datetime(2026, 3, 10, 12, 0)),
                         (counts(), []))

    def test_a_sunday_moved_to_monday_keeps_the_week_of_the_sunday(self):
        self.add_reader(digest_day=7)
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 8) else None)
        self.assertEqual(self.tick(datetime(2026, 3, 8, 12, 0)),
                         (counts(), []))
        result, _ = self.tick(MONDAY)
        self.assertEqual(result, counts(sent=1))
        self.assertEqual(self.all_digests()[0].week_key, '2026-W10')
        self.assertEqual(self.tick(MONDAY + timedelta(hours=8)),
                         (counts(), []))

    def test_the_sunday_after_a_moved_one_gets_its_own_digest(self):
        self.add_reader(digest_day=7)
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 8) else None)
        self.assertEqual(self.tick(MONDAY)[0], counts(sent=1))
        result, messages = self.tick(datetime(2026, 3, 15, 12, 0))
        self.assertEqual((result, len(messages)), (counts(sent=1), 1))
        self.assertEqual(self.tick(datetime(2026, 3, 16, 12, 0)),
                         (counts(), []))
        self.refresh_lists(datetime(2026, 3, 22, 12, 0))
        result, _ = self.tick(datetime(2026, 3, 22, 12, 0))
        self.assertEqual(result, counts(sent=1))
        self.assertEqual([digest.week_key for digest in self.all_digests()],
                         ['2026-W10', '2026-W11', '2026-W12'])

    def test_a_late_sunday_holiday_does_not_make_a_second_digest(self):
        self.add_reader(digest_day=7)
        self.assertEqual(self.tick(datetime(2026, 3, 8, 12, 0))[0],
                         counts(sent=1))
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 8) else None)
        self.assertEqual(self.tick(MONDAY), (counts(), []))
        self.assertEqual([digest.week_key for digest in self.all_digests()],
                         ['2026-W10'])

    def test_a_reader_who_changes_the_day_after_a_moved_digest_gets_one_only(
            self):
        reader = self.add_reader(digest_day=7)
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 8) else None)
        self.assertEqual(self.tick(MONDAY)[0], counts(sent=1))
        self.assertEqual(self.all_digests()[0].week_key, '2026-W10')
        reader.digest_day = 2
        db.session.commit()
        self.assertEqual(self.tick(datetime(2026, 3, 10, 12, 0)),
                         (counts(), []))
        reader.digest_day = 3
        db.session.commit()
        self.assertEqual(self.tick(datetime(2026, 3, 11, 12, 0)),
                         (counts(), []))
        reader.digest_day = 2
        db.session.commit()
        self.refresh_lists(datetime(2026, 3, 17, 12, 0))
        result, _ = self.tick(datetime(2026, 3, 17, 12, 0))
        self.assertEqual(result, counts(sent=1))
        self.assertEqual([digest.week_key for digest in self.all_digests()],
                         ['2026-W10', '2026-W12'])

    def test_the_week_a_moved_digest_was_sent_in_is_the_readers_own(self):
        reader = self.add_reader(digest_day=7, timezone='Pacific/Auckland',
                                 country='NZ')
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 8) else None)
        # Monday 09:00 in Auckland is still Sunday evening in UTC.
        monday = datetime(2026, 3, 8, 20, 0)
        self.assertEqual(self.tick(monday)[0], counts(sent=1))
        self.assertEqual(self.digest_of(reader).created_at, monday)
        reader.digest_day = 2
        db.session.commit()
        tuesday = datetime(2026, 3, 9, 20, 0)
        self.assertEqual(self.tick(tuesday), (counts(), []))

    def test_the_claim_is_made_before_the_send(self):
        reader = self.add_reader()
        real_send = service.send_email
        seen = []

        def checking_send(*args, **kwargs):
            seen.append(db.session.scalar(
                sa.select(Digest.status).where(Digest.user_id == reader.id)))
            return real_send(*args, **kwargs)

        with mock.patch.object(service, 'send_email', checking_send):
            self.tick()
        self.assertEqual(seen, ['sending'])

    def test_a_restart_in_the_middle_of_the_batch_sends_no_duplicates(self):
        readers = [self.add_reader(f'reader{n}') for n in range(4)]
        real_send = service.send_email
        delivered = []

        def dying_send(*args, **kwargs):
            if len(delivered) == 2:
                raise Crash()
            delivered.append(kwargs['recipients'][0])
            return real_send(*args, **kwargs)

        with mail.record_messages() as outbox:
            with mock.patch.object(service, 'send_email', dying_send):
                with self.assertRaises(Crash):
                    digest_tick(MONDAY)
            db.session.rollback()
            result = digest_tick(MONDAY)
        self.assertEqual(result, counts(sent=1))
        self.assertEqual(
            [message.recipients[0] for message in outbox],
            ['reader0@example.com', 'reader1@example.com',
             'reader3@example.com'])
        states = {digest.user_id: digest.status
                  for digest in self.all_digests()}
        self.assertEqual(states[readers[2].id], 'sending')
        self.assertEqual(sorted(states.values()),
                         ['sending', 'sent', 'sent', 'sent'])

    def test_a_claim_nobody_finished_is_failed_later_and_never_sent(self):
        reader = self.add_reader()
        claimed = service.claim_digest(reader.id, WEEK, MONDAY)
        self.assertEqual(self.tick(MONDAY + timedelta(minutes=9)),
                         (counts(), []))
        self.assertEqual(self.digest_of(reader).status, 'sending')
        result, messages = self.tick(MONDAY + timedelta(minutes=11))
        self.assertEqual((result, messages), (counts(interrupted=1), []))
        digest = self.digest_of(reader)
        self.assertEqual((digest.id, digest.status, digest.error),
                         (claimed.id, 'failed', 'interrupted'))

    def test_a_failed_send_is_recorded_and_not_tried_again(self):
        reader = self.add_reader()
        failure = ConnectionRefusedError('smtp down for rita@example.com')
        with mock.patch.object(service, 'send_email',
                               side_effect=failure) as send:
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                result, _ = self.tick()
            again, _ = self.tick(MONDAY + timedelta(hours=1))
        self.assertEqual(result, counts(failed=1))
        self.assertEqual(again, counts())
        send.assert_called_once()
        digest = self.digest_of(reader)
        self.assertEqual((digest.status, digest.error, digest.sent_at),
                         ('failed', 'ConnectionRefusedError', None))
        self.assertNotIn('rita@example.com', '\n'.join(logs.output))

    def test_a_digest_that_cannot_be_built_does_not_stop_the_batch(self):
        first = self.add_reader('reader0')
        second = self.add_reader('reader1')
        real_render = service.render_digest
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise ValueError('bad template')
            return real_render(*args, **kwargs)

        with mock.patch.object(service, 'render_digest', flaky):
            with self.assertLogs(self.app.logger, 'WARNING'):
                result, messages = self.tick()
        self.assertEqual(result, counts(sent=1, failed=1))
        self.assertEqual([message.recipients[0] for message in messages],
                         ['reader1@example.com'])
        failed = self.digest_of(first)
        self.assertEqual((failed.status, failed.error),
                         ('failed', 'ValueError'))
        self.assertEqual(self.digest_of(second).status, 'sent')
        self.assertEqual(self.tick(MONDAY + timedelta(minutes=1)),
                         (counts(), []))

    def test_an_error_that_would_repeat_is_not_tried_again(self):
        reader = self.add_reader()
        self.summary('Posts by @amy.', [self.posts[0].id])
        error = ValueError('bad template')
        with mock.patch.object(service, 'render_digest',
                               side_effect=error) as render:
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                results = [self.tick(MONDAY + timedelta(minutes=n))
                           for n in range(5)]
        self.assertEqual(results[0], (counts(failed=1), []))
        self.assertEqual(results[1:], [(counts(), [])] * 4)
        render.assert_called_once()
        self.assertEqual(self.generate_json.call_count, 1)
        self.assertEqual(usage.used('digest_gemini', 0, 'day'), 1)
        digest = self.digest_of(reader)
        self.assertEqual((digest.status, digest.error),
                         ('failed', 'ValueError'))
        self.assertIn('ValueError', '\n'.join(logs.output))

    def test_an_error_that_is_not_transient_is_never_tried_again(self):
        errors = (ValueError('x'), TypeError('x'), KeyError('x'),
                  AttributeError('x'), RuntimeError('x'),
                  IntegrityError('INSERT', {}, Exception('x')))
        for index, error in enumerate(errors):
            name = type(error).__name__
            with self.subTest(name):
                reader = self.add_reader(f'reader{index}')
                with mock.patch.object(service, 'build_digest',
                                       side_effect=error):
                    with self.assertLogs(self.app.logger, 'WARNING'):
                        result, messages = self.tick()
                self.assertEqual((result, messages),
                                 (counts(failed=1), []))
                digest = self.digest_of(reader)
                self.assertEqual((digest.status, digest.error),
                                 ('failed', name))
                self.assertEqual(self.tick(MONDAY + timedelta(minutes=1)),
                                 (counts(), []))

    def test_a_transient_error_gives_the_week_back_and_it_is_tried_again(self):
        errors = (OperationalError('SELECT 1', {}, Exception('gone away')),
                  InterfaceError('SELECT 1', {}, Exception('closed')),
                  sa.exc.TimeoutError('pool is full'),
                  TimeoutError('too slow'))
        for index, error in enumerate(errors):
            name = type(error).__name__
            with self.subTest(name):
                reader = self.add_reader(f'reader{index}')
                with mock.patch.object(service, 'build_digest',
                                       side_effect=error):
                    with self.assertLogs(self.app.logger, 'WARNING'):
                        result, messages = self.tick()
                self.assertEqual((result, messages),
                                 (counts(failed=1), []))
                waiting = self.digest_of(reader)
                token = waiting.token
                self.assertEqual((waiting.status, waiting.error),
                                 ('retry', f'attempt 1: {name}'))
                self.assertEqual(
                    db.session.scalars(sa.select(DigestLink)).all(), [])
                result, messages = self.tick(MONDAY + timedelta(minutes=1))
                self.assertEqual((result, len(messages)),
                                 (counts(sent=1), 1))
                digest = self.digest_of(reader)
                self.assertEqual(
                    (digest.status, digest.error, digest.token,
                     digest.sent_at),
                    ('sent', None, token, MONDAY + timedelta(minutes=1)))

    def test_a_transient_error_is_tried_three_times_and_then_ends_the_week(
            self):
        reader = self.add_reader()
        self.summary('Posts by @amy.', [self.posts[0].id])
        error = OperationalError('UPDATE digest', {}, Exception('gone'))
        states = []
        with mock.patch.object(service, 'render_digest',
                               side_effect=error) as render:
            with self.assertLogs(self.app.logger, 'WARNING'):
                results = []
                for minute in range(5):
                    results.append(
                        self.tick(MONDAY + timedelta(minutes=minute)))
                    digest = self.digest_of(reader)
                    states.append((digest.status, digest.error))
        self.assertEqual(results, [(counts(failed=1), [])] * 3
                         + [(counts(), [])] * 2)
        self.assertEqual(states, [
            ('retry', 'attempt 1: OperationalError'),
            ('retry', 'attempt 2: OperationalError'),
            ('failed', 'OperationalError'),
            ('failed', 'OperationalError'),
            ('failed', 'OperationalError')])
        self.assertEqual(render.call_count, 3)
        self.assertEqual(self.generate_json.call_count, 3)
        self.assertEqual(usage.used('digest_gemini', 0, 'day'), 3)

    def test_the_tries_of_a_week_are_counted_for_each_user(self):
        error = OperationalError('SELECT 1', {}, Exception('gone away'))
        readers = [self.add_reader(f'reader{n}') for n in range(2)]
        with mock.patch.object(service, 'build_digest', side_effect=error):
            with self.assertLogs(self.app.logger, 'WARNING'):
                self.tick()
        result, messages = self.tick(MONDAY + timedelta(minutes=1))
        self.assertEqual((result, len(messages)), (counts(sent=2), 2))
        self.assertEqual(
            [self.digest_of(reader).status for reader in readers],
            ['sent', 'sent'])

    def test_a_week_waiting_for_a_try_is_taken_by_one_run_only(self):
        reader = self.add_reader()
        first = service.claim_digest(reader.id, WEEK, MONDAY)
        digest_id = first.id
        service.release_claim(digest_id, 1, 'OperationalError')
        self.assertEqual(self.digest_of(reader).status, 'retry')
        self.assertIsNone(service.claim_digest(reader.id, WEEK, MONDAY))
        later = MONDAY + timedelta(minutes=1)
        again = service.reclaim_digest(reader.id, WEEK, later)
        self.assertEqual(
            (again.id, again.status, again.created_at,
             service.attempts_made(again)),
            (digest_id, 'sending', later, 1))
        self.assertIsNone(service.reclaim_digest(reader.id, WEEK, later))

    def test_only_a_week_waiting_for_a_try_can_be_taken_again(self):
        reader = self.add_reader()
        claimed = service.claim_digest(reader.id, WEEK, MONDAY)
        self.assertIsNone(service.reclaim_digest(reader.id, WEEK, MONDAY))
        service.finish_digest(claimed.id, 'failed', MONDAY, error='Timeout')
        self.assertIsNone(service.reclaim_digest(reader.id, WEEK, MONDAY))
        self.assertEqual(self.digest_of(reader).status, 'failed')

    def test_a_claim_left_waiting_for_a_try_that_never_came_ends_as_failed(
            self):
        reader = self.add_reader()
        error = OperationalError('SELECT 1', {}, Exception('gone away'))
        with mock.patch.object(service, 'build_digest', side_effect=error):
            with self.assertLogs(self.app.logger, 'WARNING'):
                self.tick()
        reader.digest_enabled = False
        db.session.commit()
        result, _ = self.tick(MONDAY + timedelta(days=1, hours=23))
        self.assertEqual(result, counts())
        self.assertEqual(self.digest_of(reader).status, 'retry')
        result, _ = self.tick(MONDAY + timedelta(days=2, minutes=1))
        self.assertEqual(result, counts())
        digest = self.digest_of(reader)
        self.assertEqual((digest.status, digest.error),
                         ('failed', 'attempt 1: OperationalError'))
        self.assertEqual(metrics.week_metrics(WEEK)['failed'], 1)

    def test_a_claim_is_given_back_only_while_it_is_still_sending(self):
        reader = self.add_reader()
        claimed = service.claim_digest(reader.id, WEEK, MONDAY)
        digest_id = claimed.id
        service.finish_digest(digest_id, 'failed', MONDAY, error='Timeout')
        db.session.add(DigestLink(digest_id=digest_id, n=1,
                                  url=f'{BASE}/for-you'))
        db.session.commit()
        service.release_claim(digest_id, 1, 'OperationalError')
        digest = self.digest_of(reader)
        self.assertEqual((digest.status, digest.error),
                         ('failed', 'Timeout'))
        self.assertEqual(len(db.session.scalars(sa.select(DigestLink)).all()),
                         1)

    def test_a_config_error_before_the_claim_is_not_a_failed_send(self):
        reader = self.add_reader()
        self.app.config['ADMINS'] = []
        with self.assertRaises(IndexError):
            service.send_digest(reader.id, WEEK, MONDAY)
        self.assertEqual(self.all_digests(), [])

    def test_a_database_error_after_the_send_still_counts_as_sent(self):
        reader = self.add_reader()
        real_finish = service.finish_digest
        errors = [OperationalError('UPDATE digest', {}, Exception('gone'))]

        def flaky(*args, **kwargs):
            if errors:
                raise errors.pop()
            return real_finish(*args, **kwargs)

        with mock.patch.object(service, 'finish_digest', flaky):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                result, messages = self.tick()
        self.assertEqual((result, len(messages)), (counts(sent=1), 1))
        digest = self.digest_of(reader)
        self.assertEqual((digest.status, digest.sent_at), ('sent', MONDAY))
        self.assertIn('OperationalError', '\n'.join(logs.output))
        self.assertNotIn('gone', '\n'.join(logs.output))

    def test_a_digest_that_cannot_be_recorded_as_sent_is_still_counted(self):
        reader = self.add_reader()
        error = OperationalError('UPDATE digest', {}, Exception('gone'))
        with mock.patch.object(service, 'finish_digest',
                               side_effect=error) as finish:
            with self.assertLogs(self.app.logger, 'WARNING'):
                result, messages = self.tick()
        self.assertEqual((result, len(messages)), (counts(sent=1), 1))
        self.assertEqual(finish.call_count, 2)
        self.assertEqual(self.digest_of(reader).status, 'sending')
        self.assertEqual(self.tick(MONDAY + timedelta(minutes=1)),
                         (counts(), []))
        digest = self.digest_of(reader)
        self.assertEqual((digest.status, digest.sent_at),
                         ('sent', MONDAY))

    def test_a_send_that_could_not_be_recorded_is_not_failed_as_interrupted(
            self):
        reader = self.add_reader()
        error = OperationalError('UPDATE digest', {}, Exception('gone'))
        with mock.patch.object(service, 'finish_digest', side_effect=error):
            with self.assertLogs(self.app.logger, 'WARNING'):
                self.tick()
        self.assertEqual(self.digest_of(reader).status, 'sending')
        result, messages = self.tick(MONDAY + timedelta(minutes=11))
        self.assertEqual((result, messages), (counts(), []))
        digest = self.digest_of(reader)
        self.assertEqual((digest.status, digest.sent_at, digest.error),
                         ('sent', MONDAY, None))
        self.assertEqual(service.UNRECORDED_SENDS, {})
        figures = metrics.week_metrics(WEEK)
        self.assertEqual((figures['sent'], figures['failed']), (1, 0))

    def test_a_send_stays_unrecorded_while_the_database_cannot_take_it(self):
        reader = self.add_reader()
        error = OperationalError('UPDATE digest', {}, Exception('gone'))
        with mock.patch.object(service, 'finish_digest', side_effect=error):
            with self.assertLogs(self.app.logger, 'WARNING'):
                self.tick()
        digest_id = self.digest_of(reader).id
        with mock.patch.object(jobs, 'finish_digest', side_effect=error):
            with self.assertLogs(self.app.logger, 'WARNING'):
                result, _ = self.tick(MONDAY + timedelta(minutes=11))
        self.assertEqual(result, counts())
        self.assertEqual(self.digest_of(reader).status, 'sending')
        self.assertEqual(service.UNRECORDED_SENDS, {digest_id: MONDAY})
        result, _ = self.tick(MONDAY + timedelta(minutes=12))
        self.assertEqual(result, counts())
        self.assertEqual(self.digest_of(reader).status, 'sent')
        self.assertEqual(service.UNRECORDED_SENDS, {})

    def test_a_bot_is_never_sent_a_digest(self):
        bot = self.add_reader('botty', is_bot=True)
        self.assertEqual(self.tick(), (counts(), []))
        self.assertIsNone(service.send_digest(bot.id, WEEK, MONDAY))
        self.assertEqual(self.all_digests(), [])

    def test_an_error_outside_the_digest_does_not_stop_the_batch(self):
        self.add_reader('reader0')
        self.add_reader('reader1')
        with mock.patch.object(jobs, 'send_digest',
                               side_effect=[RuntimeError('x'), 'sent']):
            with self.assertLogs(self.app.logger, 'WARNING'):
                result, _ = self.tick()
        self.assertEqual(result, counts(sent=1, failed=1))


class DueUsersTest(DigestBase):
    def asked_about(self, now=MONDAY):
        """(the ids of the users send_day was asked about, due_users)."""
        with mock.patch.object(jobs, 'send_day',
                               wraps=jobs.send_day) as spy:
            due = jobs.due_users(now)
        return {call.args[0].id for call in spy.call_args_list}, due

    def test_only_users_who_could_be_due_are_read(self):
        due = self.add_reader('due')
        lost = self.add_reader('lost', timezone='Nowhere/Land')
        tokyo = self.add_reader('tokyo', timezone='Asia/Tokyo')
        tokyo_sunday = self.add_reader('tokyo_sunday', digest_day=7,
                                       timezone='Asia/Tokyo')
        for name, fields in (
                ('wednesday', {'digest_day': 3}),
                ('tuesday', {'digest_day': 2}),
                ('early', {'timezone': 'America/Los_Angeles'}),
                ('auckland', {'timezone': 'Pacific/Auckland'}),
                ('off', {'digest_enabled': False}),
                ('botty', {'is_bot': True})):
            self.add_reader(name, **fields)
        read, due_now = self.asked_about()
        self.assertEqual(read, {due.id, lost.id, tokyo.id, tokyo_sunday.id})
        self.assertEqual(due_now, [(due.id, WEEK), (lost.id, WEEK),
                                   (tokyo.id, WEEK)])

    def reads_of_digest(self, now=MONDAY):
        """(the user ids bound in each query that reads the digest table,
        due_users)."""
        reads = []

        def spy(connection, cursor, statement, parameters, context, many):
            if 'FROM digest' in statement:
                reads.append({value for value in parameters
                              if isinstance(value, int)})

        sa.event.listen(db.engine, 'before_cursor_execute', spy)
        try:
            due = jobs.due_users(now)
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', spy)
        return reads, due

    def test_only_the_claims_of_the_candidates_are_read(self):
        readers = [self.add_reader(f'due{n}') for n in range(3)]
        elsewhere = self.add_reader('tuesday', digest_day=2)
        service.claim_digest(elsewhere.id, WEEK, MONDAY)
        service.claim_digest(readers[0].id, WEEK, MONDAY)
        reads, due = self.reads_of_digest()
        self.assertEqual(reads, [{reader.id for reader in readers}])
        self.assertEqual(due, [(reader.id, WEEK) for reader in readers[1:]])

    def test_the_claims_are_read_in_chunks_of_candidates(self):
        readers = [self.add_reader(f'due{n}') for n in range(5)]
        for reader in (readers[1], readers[4]):
            service.claim_digest(reader.id, WEEK, MONDAY)
        with mock.patch.object(jobs, 'CLAIM_USERS_PER_QUERY', 2):
            reads, due = self.reads_of_digest()
        self.assertEqual(reads, [{readers[0].id, readers[1].id},
                                 {readers[2].id, readers[3].id},
                                 {readers[4].id}])
        self.assertEqual(due, [(readers[n].id, WEEK) for n in (0, 2, 3)])

    def test_nobody_due_reads_no_claims(self):
        self.add_reader('tuesday', digest_day=2)
        self.assertEqual(self.reads_of_digest(), ([], []))

    def test_a_chosen_day_a_holiday_moved_is_still_read_the_day_after(self):
        reader = self.add_reader()
        tuesday = datetime(2026, 3, 10, 12, 0)
        self.assertEqual(self.asked_about(tuesday), ({reader.id}, []))
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 9) else None)
        self.assertEqual(self.asked_about(tuesday),
                         ({reader.id}, [(reader.id, WEEK)]))
        wednesday = datetime(2026, 3, 11, 12, 0)
        self.assertEqual(self.asked_about(wednesday), (set(), []))

    def test_nobody_opted_in_reads_nobody(self):
        self.add_reader('off', digest_enabled=False)
        self.assertEqual(self.asked_about(), (set(), []))


class ClaimTest(DigestBase):
    def test_a_week_that_was_claimed_is_not_claimed_again(self):
        reader = self.add_reader()
        first = service.claim_digest(reader.id, WEEK, MONDAY)
        first_id, first_token = first.id, first.token
        self.assertIsNone(service.claim_digest(reader.id, WEEK, MONDAY))
        self.assertEqual(
            [(digest.id, digest.token) for digest in self.all_digests()],
            [(first_id, first_token)])
        self.assertIsNotNone(
            service.claim_digest(reader.id, '2026-W12', MONDAY))

    def test_a_claim_that_loses_the_race_gives_up_and_leaves_no_row(self):
        reader = self.add_reader()
        lost = IntegrityError('INSERT INTO digest', {}, Exception('unique'))
        with mock.patch.object(db.session, 'commit', side_effect=lost):
            self.assertIsNone(service.claim_digest(reader.id, WEEK, MONDAY))
        self.assertEqual(self.all_digests(), [])
        self.assertIsNotNone(service.claim_digest(reader.id, WEEK, MONDAY))

    def test_a_digest_another_run_claimed_first_is_left_to_it(self):
        reader = self.add_reader()
        service.claim_digest(reader.id, WEEK, MONDAY)
        with mock.patch.object(jobs, 'due_users',
                               return_value=[(reader.id, WEEK)]):
            result, messages = self.tick()
        self.assertEqual((result, messages), (counts(), []))
        self.assertEqual(len(self.all_digests()), 1)


class RateLimitTest(DigestBase):
    def test_the_limit_is_two_hundred_sends_in_sixty_seconds(self):
        self.assertEqual(jobs.RATE_LIMIT, 200)
        self.assertEqual(jobs.RATE_WINDOW, timedelta(seconds=60))

    def test_sends_over_the_limit_wait_until_the_window_has_moved_on(self):
        for n in range(5):
            self.add_reader(f'reader{n}')
        with mock.patch.object(jobs, 'RATE_LIMIT', 3):
            result, first = self.tick()
            self.assertEqual(result, counts(sent=3, deferred=2))
            result, second = self.tick(MONDAY + timedelta(seconds=59))
            self.assertEqual((result, second), (counts(deferred=2), []))
            result, third = self.tick(MONDAY + timedelta(seconds=60))
            self.assertEqual(result, counts(sent=2))
        recipients = [message.recipients[0]
                      for message in first + second + third]
        self.assertEqual(sorted(recipients),
                         [f'reader{n}@example.com' for n in range(5)])

    def test_a_digest_with_nothing_to_send_is_not_a_send(self):
        with mock.patch.object(jobs, 'RATE_LIMIT', 1):
            self.add_reader('reader0', posts=[])
            self.add_reader('reader1')
            result, messages = self.tick()
        self.assertEqual(result, counts(skipped=1, sent=1))
        self.assertEqual(len(messages), 1)

    def test_a_run_has_a_budget_of_three_hundred_seconds(self):
        self.assertEqual(jobs.BUDGET_SECONDS, 300)
        self.assertEqual(
            inspect.signature(digest_tick).parameters['budget'].default, 300)

    def test_a_run_starts_no_user_once_its_budget_is_spent(self):
        for n in range(5):
            self.add_reader(f'reader{n}')
        spent = [0.0]
        real_send = service.send_email

        def slow_send(*args, **kwargs):
            spent[0] += 100
            return real_send(*args, **kwargs)

        with mail.record_messages() as outbox:
            with mock.patch.object(service, 'send_email', slow_send):
                first = digest_tick(MONDAY, budget=250,
                                    clock=lambda: spent[0])
            self.assertEqual(first, counts(sent=3, deferred=2))
            second = digest_tick(MONDAY, budget=250, clock=lambda: 0.0)
        self.assertEqual(second, counts(sent=2))
        self.assertEqual(sorted(message.recipients[0] for message in outbox),
                         [f'reader{n}@example.com' for n in range(5)])

    def test_a_spent_budget_defers_everyone(self):
        self.add_reader('reader0')
        self.add_reader('reader1')
        with mail.record_messages() as outbox:
            result = digest_tick(MONDAY, budget=0, clock=lambda: 5.0)
        self.assertEqual((result, list(outbox)), (counts(deferred=2), []))
        self.assertEqual(self.all_digests(), [])


class ContentTest(DigestBase):
    def test_the_posts_are_the_top_five_of_the_stored_list_in_rank_order(self):
        reader = self.add_reader(posts=list(reversed(self.posts)))
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items],
                         [post.id for post in reversed(self.posts[1:])])
        self.assertEqual(
            content.items[-1],
            service.Item(self.posts[1].id, self.bob.id, 'bob', 'second post',
                         f'{BASE}/user/bob#post{self.posts[1].id}'))
        self.rank_for_user.assert_not_called()

    def test_posts_the_reader_may_not_see_are_left_out(self):
        carol, dave, erin = (self.add_user(name)
                             for name in ('carol', 'dave', 'erin'))
        hidden = self.add_post(self.amy, 'hidden post', hidden=True)
        muted = self.add_post(carol, 'muted post')
        blocked = self.add_post(dave, 'blocked post')
        blocking = self.add_post(erin, 'blocking post')
        admin = self.add_reader('admin', is_admin=True,
                                posts=[hidden] + self.posts)
        reader = self.add_reader(
            posts=[hidden, muted, blocked, blocking] + self.posts)
        db.session.add_all([
            UserMute(user_id=reader.id, muted_user_id=carol.id),
            UserBlock(blocker_id=reader.id, blocked_id=dave.id),
            UserBlock(blocker_id=erin.id, blocked_id=reader.id)])
        db.session.commit()
        wanted = [post.id for post in self.posts[:5]]
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items], wanted)
        content = service.build_digest(admin, MONDAY)
        self.assertEqual([item.post_id for item in content.items], wanted)

    def test_an_empty_list_is_replaced_by_a_fresh_ranking(self):
        reader = self.add_reader(posts=[])
        ranked = self.posts[1:6]
        self.rank_for_user.return_value = [
            SimpleNamespace(post=post) for post in ranked]
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items],
                         [post.id for post in ranked])
        args, kwargs = self.rank_for_user.call_args
        self.assertIs(args[0], reader)
        self.assertEqual(args[1], MONDAY)
        self.assertEqual(kwargs, {'limit': 5, 'week_likes': None})

    def test_the_real_ranking_fills_a_digest_with_no_stored_list(self):
        reader = self.add_reader(posts=[])
        self.rank_for_user.side_effect = self.real_rank_for_user
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items],
                         [post.id for post in reversed(self.posts[1:])])

    def test_a_list_built_over_a_week_ago_is_ranked_afresh(self):
        reader = self.add_reader()
        self.refresh_lists(MONDAY - timedelta(days=7, seconds=1))
        self.rank_for_user.return_value = [
            SimpleNamespace(post=self.posts[5])]
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items],
                         [self.posts[5].id])
        self.rank_for_user.assert_called_once()

    def test_a_list_built_a_week_ago_to_the_second_is_still_used(self):
        reader = self.add_reader()
        self.refresh_lists(MONDAY - timedelta(days=7))
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items],
                         [post.id for post in self.posts[:5]])
        self.rank_for_user.assert_not_called()

    def test_a_list_nobody_built_a_run_for_is_not_used(self):
        reader = self.add_reader()
        db.session.execute(sa.delete(ForYouRun))
        db.session.commit()
        self.rank_for_user.return_value = [
            SimpleNamespace(post=self.posts[5])]
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items],
                         [self.posts[5].id])

    def test_a_lapsed_reader_is_sent_the_real_ranking_not_the_old_list(self):
        reader = self.add_reader(posts=self.posts[:2])
        self.refresh_lists(MONDAY - timedelta(days=10))
        self.rank_for_user.side_effect = self.real_rank_for_user
        result, messages = self.tick()
        self.assertEqual((result, len(messages)), (counts(sent=1), 1))
        body = messages[0].body
        self.assertNotIn('first post', body)
        wanted = [post for post in reversed(self.posts[1:])]
        positions = [body.index(post.body) for post in wanted]
        self.assertEqual(positions, sorted(positions))
        digest = self.digest_of(reader)
        links = db.session.scalars(
            sa.select(DigestLink).where(DigestLink.digest_id == digest.id)
            .order_by(DigestLink.n)).all()
        self.assertEqual([link.post_id for link in links],
                         [post.id for post in wanted] + [None])
        self.rank_for_user.assert_called_once()

    def test_the_real_fallback_sends_a_digest_to_a_reader_with_no_list(self):
        reader = self.add_reader(posts=[])
        self.rank_for_user.side_effect = self.real_rank_for_user
        result, messages = self.tick()
        self.assertEqual((result, len(messages)), (counts(sent=1), 1))
        self.assertEqual(self.digest_of(reader).status, 'sent')
        for post in self.posts[1:]:
            self.assertIn(post.body, messages[0].body)
        self.assertNotIn('first post', messages[0].body)

    def test_the_weeks_likes_are_counted_once_and_given_to_every_ranking(self):
        real = ranking.WeekLikes
        self.rank_for_user.side_effect = self.real_rank_for_user
        for name in ('reader0', 'reader1', 'reader2'):
            self.add_reader(name, posts=[])
        with mock.patch.object(ranking, 'WeekLikes', wraps=real) as counted:
            result, messages = self.tick()
        self.assertEqual((result, len(messages)), (counts(sent=3), 3))
        counted.assert_called_once_with(MONDAY)
        given = [call.kwargs['week_likes']
                 for call in self.rank_for_user.call_args_list]
        self.assertEqual(len(given), 3)
        self.assertIsInstance(given[0], real)
        self.assertTrue(all(week_likes is given[0] for week_likes in given))

    def test_the_weeks_likes_are_not_counted_when_nobody_is_due(self):
        self.add_reader('tuesday', digest_day=2)
        with mock.patch.object(ranking, 'WeekLikes') as counted:
            self.assertEqual(self.tick(), (counts(), []))
        counted.assert_not_called()

    def test_the_weeks_likes_are_not_counted_when_all_have_lists(self):
        for name in ('reader0', 'reader1'):
            self.add_reader(name)
        with mock.patch.object(ranking, 'WeekLikes') as counted:
            result, messages = self.tick()
        self.assertEqual((result, len(messages)), (counts(sent=2), 2))
        counted.assert_not_called()
        self.rank_for_user.assert_not_called()

    def test_the_weeks_likes_are_counted_when_the_first_ranking_needs_them(
            self):
        real = ranking.WeekLikes
        self.rank_for_user.side_effect = self.real_rank_for_user
        self.add_reader('with_list')
        for name in ('no_list0', 'no_list1'):
            self.add_reader(name, posts=[])
        with mock.patch.object(ranking, 'WeekLikes', wraps=real) as counted:
            result, messages = self.tick()
        self.assertEqual((result, len(messages)), (counts(sent=3), 3))
        counted.assert_called_once_with(MONDAY)
        self.assertEqual(self.rank_for_user.call_count, 2)

    def test_a_failed_count_of_the_weeks_likes_fails_one_digest_only(self):
        real = ranking.WeekLikes
        self.rank_for_user.side_effect = self.real_rank_for_user
        first = self.add_reader('reader0', posts=[])
        second = self.add_reader('reader1', posts=[])
        tries = []

        def count(now):
            tries.append(now)
            if len(tries) == 1:
                raise OperationalError('SELECT 1', {},
                                       Exception('gone away'))
            return real(now)

        with mock.patch.object(ranking, 'WeekLikes', side_effect=count):
            with self.assertLogs(self.app.logger, 'WARNING'):
                result, messages = self.tick()
        self.assertEqual((result, len(messages)),
                         (counts(failed=1, sent=1), 1))
        self.assertEqual(len(tries), 2)
        waiting = self.digest_of(first)
        self.assertEqual((waiting.status, waiting.error),
                         ('retry', 'attempt 1: OperationalError'))
        self.assertEqual(self.digest_of(second).status, 'sent')
        result, messages = self.tick(MONDAY + timedelta(minutes=1))
        self.assertEqual((result, len(messages)), (counts(sent=1), 1))
        self.assertEqual(self.digest_of(first).status, 'sent')

    def test_a_list_with_nothing_the_reader_may_see_is_ranked_afresh(self):
        hidden = self.add_post(self.amy, 'hidden post', hidden=True)
        reader = self.add_reader(posts=[hidden])
        self.rank_for_user.return_value = [
            SimpleNamespace(post=self.posts[0])]
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items],
                         [self.posts[0].id])

    def add_companion(self, status, name):
        """The companion post of an article in `status`."""
        companion = self.add_post(self.amy, f'companion of {name}')
        db.session.add(Article(
            author_id=self.amy.id, title=name, slug=name, status=status,
            companion_post_id=companion.id))
        db.session.commit()
        return companion

    def test_the_companion_of_an_unpublished_article_is_left_out(self):
        for index, (status, shown) in enumerate(
                (('draft', False), ('scheduled', False),
                 ('published', True))):
            with self.subTest(status):
                companion = self.add_companion(status, f'title-{status}')
                reader = self.add_reader(f'reader{index}',
                                         posts=[companion] + self.posts)
                content = service.build_digest(reader, MONDAY)
                shown_ids = [item.post_id for item in content.items]
                self.assertEqual(companion.id in shown_ids, shown)
                self.assertEqual(len(shown_ids), 5)
                self.assertEqual(
                    any('companion of' in item.body
                        for item in content.items), shown)

    def test_a_fresh_ranking_is_held_to_what_the_reader_may_see(self):
        draft = self.add_companion('draft', 'a-draft')
        hidden = self.add_post(self.amy, 'hidden post', hidden=True)
        reader = self.add_reader(posts=[])
        self.rank_for_user.return_value = [
            SimpleNamespace(post=post)
            for post in (draft, hidden, self.posts[0])]
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([item.post_id for item in content.items],
                         [self.posts[0].id])

    def test_a_nul_character_is_dropped_from_what_a_post_says(self):
        post = SimpleNamespace(content_warning=None, body='a\x00b')
        warned = SimpleNamespace(content_warning='x\x00y', body='body')
        reader = SimpleNamespace(show_cw_always=False)
        self.assertEqual(service.shown_body(post, reader), 'ab')
        self.assertEqual(service.shown_body(warned, reader),
                         'Content warning: xy')

    def test_no_posts_means_no_email(self):
        reader = self.add_reader(posts=[])
        result, messages = self.tick()
        self.assertEqual((result, messages), (counts(skipped=1), []))
        digest = self.digest_of(reader)
        self.assertEqual(
            (digest.status, digest.summary_status, digest.sent_at),
            ('skipped', None, None))
        self.assertEqual(db.session.scalars(sa.select(DigestLink)).all(), [])
        self.assertEqual(self.tick(MONDAY + timedelta(hours=1)),
                         (counts(), []))

    def test_a_warned_post_shows_only_its_warning_unless_the_reader_asks(self):
        warned = self.add_post(self.amy, 'secret ending',
                               content_warning='spoilers')
        self.add_reader('reader0', posts=[warned])
        self.add_reader('reader1', posts=[warned], show_cw_always=True)
        _, messages = self.tick()
        by_recipient = {message.recipients[0]: message
                        for message in messages}
        closed = by_recipient['reader0@example.com']
        for part in (closed.body, closed.html):
            self.assertIn('Content warning: spoilers', part)
            self.assertNotIn('secret ending', part)
        opened = by_recipient['reader1@example.com']
        self.assertIn('secret ending', opened.body)
        self.assertIn('secret ending', opened.html)

    def test_post_text_is_escaped_in_the_html_and_raw_in_the_text(self):
        post = self.add_post(self.amy, '<b>bold</b> & "quoted"')
        self.add_reader(posts=[post])
        _, messages = self.tick()
        self.assertIn('&lt;b&gt;bold&lt;/b&gt; &amp; &#34;quoted&#34;',
                      messages[0].html)
        self.assertNotIn('<b>bold</b>', messages[0].html)
        self.assertIn('<b>bold</b> & "quoted"', messages[0].body)


class SummaryTest(DigestBase):
    def test_a_sound_summary_goes_into_the_email(self):
        reader = self.add_reader()
        text = 'Fresh posts from @amy and @bob about breakfast.'
        self.summary(text, [self.posts[0].id, self.posts[1].id])
        _, messages = self.tick()
        self.assertEqual(self.digest_of(reader).summary_status, 'ok')
        self.assertIn(text, messages[0].body)
        self.assertIn(text, messages[0].html)
        prompt, kwargs = self.prompts[0]
        self.assertEqual(kwargs, {'feature': 'digest', 'user_id': reader.id,
                                  'prompt_version': 'p1'})
        for body in BODIES[:5]:
            self.assertIn(body, prompt)
        self.assertNotIn('sixth post', prompt)

    def test_no_transaction_is_open_while_gemini_is_called(self):
        self.add_reader()
        self.summary('Posts by @amy.', [self.posts[0].id])
        self.tick()
        self.assertEqual(self.open_transactions, [False])

    def test_an_author_may_be_named_in_plain_words_and_in_any_case(self):
        first = self.posts[0].id
        for index, text in enumerate(
                ('Amy wrote about it.', 'Posts by @amy.', 'BOB and amy.')):
            reader = self.add_reader(f'reader{index}')
            self.summary(text, [first])
            _, messages = self.tick()
            self.assertEqual(self.digest_of(reader).summary_status, 'ok', text)
            self.assertIn(text, messages[0].body)

    def test_a_summary_that_fails_a_check_is_dropped_and_counted(self):
        self.add_user('carol')
        first, sixth = self.posts[0].id, self.posts[5].id
        cases = (('Posts about food.', [first, sixth]),
                 ('Posts by @carol today.', [first]),
                 ('Posts by @zed today.', [first]),
                 ('Mostly carol today.', [first]))
        for index, (text, post_ids) in enumerate(cases):
            with self.subTest(text):
                reader = self.add_reader(f'reader{index}')
                self.summary(text, post_ids)
                result, messages = self.tick()
                self.assertEqual(result, counts(sent=1))
                self.assertEqual(self.digest_of(reader).summary_status,
                                 'dropped')
                self.assertNotIn(text, messages[0].body)
                self.assertIn(self.posts[0].body, messages[0].body)
        self.assertEqual(
            metrics.week_metrics(WEEK)['summaries_dropped'], len(cases))

    def test_without_a_key_the_digest_goes_out_without_a_summary(self):
        reader = self.add_reader()
        result, messages = self.tick()
        self.assertEqual(result, counts(sent=1))
        self.generate_json.assert_not_called()
        self.assertEqual(self.digest_of(reader).summary_status, 'unavailable')
        self.assertEqual(usage.used('digest_gemini', 0, 'day'), 0)

    def test_a_failure_goes_out_without_a_summary(self):
        self.set_key()
        cases = (
            (gemini.GeminiError('timeout'), 'failed'),
            (gemini.GeminiError('bad_schema'), 'failed'),
            (gemini.GeminiUnavailable(), 'unavailable'),
            (ValueError('bad shape'), 'failed'))
        for index, (error, status) in enumerate(cases):
            with self.subTest(repr(error)):
                reader = self.add_reader(f'reader{index}')
                self.reply = error
                with mock.patch.object(self.app.logger, 'warning'):
                    result, messages = self.tick()
                self.assertEqual(result, counts(sent=1))
                self.assertEqual(len(messages), 1)
                self.assertEqual(self.digest_of(reader).summary_status, status)

    def test_the_shape_of_an_answer_is_checked(self):
        self.assertEqual(
            service.validate_summary({'summary': ' Hello. ', 'post_ids': [1]}),
            {'summary': 'Hello.', 'post_ids': [1]})
        for answer in (['summary'], {'post_ids': [1]}, {'summary': 'Hi'},
                       {'summary': '  ', 'post_ids': []},
                       {'summary': 3, 'post_ids': []},
                       {'summary': 'Hi', 'post_ids': 1},
                       {'summary': 'Hi', 'post_ids': ['1']},
                       {'summary': 'Hi', 'post_ids': [True]},
                       {'summary': 'Hi', 'post_ids': []},
                       {'summary': 'a' * 301, 'post_ids': [1]}):
            with self.subTest(answer):
                with self.assertRaises(ValueError):
                    service.validate_summary(answer)
        self.assertEqual(
            service.validate_summary({'summary': 'a' * 300, 'post_ids': [1]}),
            {'summary': 'a' * 300, 'post_ids': [1]})

    def test_a_summary_is_at_most_three_hundred_characters(self):
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        self.assertTrue(service.summary_is_sound('a' * 300, [1], items))
        self.assertFalse(service.summary_is_sound('a' * 301, [1], items))

    def test_a_summary_must_cite_a_post(self):
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        self.assertTrue(service.summary_is_sound('Posts by @amy.', [1], items))
        self.assertFalse(service.summary_is_sound('Posts by @amy.', [], items))

    def test_an_over_long_summary_goes_out_without_one(self):
        reader = self.add_reader()
        self.summary('a' * 301, [self.posts[0].id])
        with mock.patch.object(self.app.logger, 'warning'):
            result, messages = self.tick()
        self.assertEqual(result, counts(sent=1))
        self.assertEqual(self.digest_of(reader).summary_status, 'failed')
        self.assertNotIn('a' * 301, messages[0].body)

    def test_a_summary_without_post_ids_goes_out_without_one(self):
        reader = self.add_reader()
        self.summary('Posts by @amy.', [])
        with mock.patch.object(self.app.logger, 'warning'):
            result, messages = self.tick()
        self.assertEqual(result, counts(sent=1))
        self.assertEqual(self.digest_of(reader).summary_status, 'failed')
        self.assertNotIn('Posts by @amy.', messages[0].body)

    def test_a_link_an_address_or_a_control_character_drops_the_summary(self):
        cases = ('Posts by @amy, read https://spam.example now.',
                 'Posts by @amy, see HTTP://SPAM.EXAMPLE.',
                 'Posts by @amy, see www.spam.example.',
                 'Posts by @amy, write to spam@example.com.',
                 'Posts by @amy, see spam.example/login.',
                 'Posts by @amy, see Spam.Example.',
                 'Posts by @amy at login.evil.com now.',
                 'Posts by @amy, visit evil.io.',
                 'Posts by @amy.\x07',
                 'Posts by @amy.\x00')
        for index, text in enumerate(cases):
            with self.subTest(text):
                reader = self.add_reader(f'reader{index}')
                self.summary(text, [self.posts[0].id])
                result, messages = self.tick()
                self.assertEqual(result, counts(sent=1))
                self.assertEqual(self.digest_of(reader).summary_status,
                                 'dropped')
                self.assertNotIn(text, messages[0].body)
                self.assertNotIn(text, messages[0].html)
        self.assertEqual(
            metrics.week_metrics(WEEK)['summaries_dropped'], len(cases))

    def test_words_with_a_dot_in_them_that_are_not_addresses_are_kept(self):
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        for text in ('Posts by @amy about v2.5 in Washington D.C. today.',
                     'Posts by @amy, e.g. about U.S. news.',
                     'Posts by @amy... and more.',
                     'Posts by @amy. Then it ends.',
                     'Posts by @amy, about Mr. Smith.'):
            with self.subTest(text):
                self.assertTrue(service.summary_is_sound(text, [1], items))

    def test_the_names_of_code_and_text_files_are_kept(self):
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        for text in ('Posts by @amy about Node.js, Vue.js and Next.js.',
                     'Posts by @amy, read README.md first.',
                     'Posts by @amy about main.py, lib.rs and run.sh.',
                     'Posts by @amy about app.ts, Main.kt, a.go and x.rb.',
                     'Posts by @amy about index.html and style.css.'):
            with self.subTest(text):
                self.assertTrue(service.summary_is_sound(text, [1], items))

    def test_abbreviations_numbers_and_ellipses_stay_kept(self):
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        for text in ('Posts by @amy, i.e. about v1.2 of Ph.D. life.',
                     'Posts by @amy about U.S. and D.C. at 5 a.m.',
                     'Posts by @amy, Mr. Smith waits...so it goes.',
                     'Posts by @amy about a 3.5mm jack.'):
            with self.subTest(text):
                self.assertTrue(service.summary_is_sound(text, [1], items))

    def test_the_handle_of_an_author_with_a_dot_is_not_an_address(self):
        items = [service.Item(1, 1, 'amy.dev', 'text', 'url')]
        self.assertTrue(service.summary_is_sound(
            'Posts by @amy.dev about Node.js.', [1], items))
        self.assertTrue(service.summary_is_sound(
            'Posts by @amy.dev.', [1], items))

    def test_an_address_after_a_stray_dot_is_dropped(self):
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        for text in ('Posts by @amy, visit..evil.com.',
                     'Posts by @amy, visit. .evil.com.',
                     'Posts by @amy, see x...evil.com.'):
            with self.subTest(text):
                self.assertFalse(service.summary_is_sound(text, [1], items))

    def test_the_newer_top_level_domains_and_country_codes_are_dropped(self):
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        for ending in ('zip', 'click', 'work', 'link', 'top', 'xyz', 'info',
                       'site', 'online', 'shop', 'app', 'dev', 'io', 'co',
                       'ly', 'me', 'uk', 'de', 'it', 'IO'):
            text = f'Posts by @amy, visit evil.{ending} now.'
            with self.subTest(text):
                self.assertFalse(service.summary_is_sound(text, [1], items))

    def test_a_format_character_does_not_hide_a_link_or_a_name(self):
        self.add_user('carol')
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        self.assertFalse(service.summary_is_sound(
            'Posts by @amy and carol.', [1], items))
        for text in ('Posts by @amy, visit evil\u200b.com.',
                     'Posts by @amy, visit evil.\u200bzip.',
                     'Posts by @amy, visit evil\u200d.click.',
                     'Posts by @amy, visit evil\u2060.com.',
                     'Posts by @amy, visit evil\ufeff.com.',
                     'Posts by @amy, visit evil\u00ad.com.',
                     'Posts by @amy, see https\u200b://evil.example.',
                     'Posts by @amy, see ww\u200bw.evil.example.',
                     'Posts by @amy, write spam\u200b@example.com.',
                     'Posts by @amy and ca\u200brol.'):
            with self.subTest(text):
                self.assertFalse(service.summary_is_sound(text, [1], items))

    def test_a_format_character_that_hides_nothing_is_kept(self):
        items = [service.Item(1, 1, 'amy', 'text', 'url')]
        text = 'Posts by @amy about \U0001F469\u200d\U0001F4BB at work.'
        self.assertTrue(service.summary_is_sound(text, [1], items))

    def test_a_link_hidden_by_a_format_character_drops_the_summary(self):
        cases = ('Posts by @amy, visit evil\u200b.com now.',
                 'Posts by @amy, visit..evil.com now.',
                 'Posts by @amy, visit evil.zip now.')
        for index, text in enumerate(cases):
            with self.subTest(text):
                reader = self.add_reader(f'reader{index}')
                self.summary(text, [self.posts[0].id])
                result, messages = self.tick()
                self.assertEqual(result, counts(sent=1))
                self.assertEqual(self.digest_of(reader).summary_status,
                                 'dropped')
                self.assertNotIn(text, messages[0].body)
                self.assertNotIn(text, messages[0].html)
        self.assertEqual(
            metrics.week_metrics(WEEK)['summaries_dropped'], len(cases))

    def test_a_line_break_does_not_drop_a_summary(self):
        reader = self.add_reader()
        self.summary('Posts by @amy.\nAnd more.', [self.posts[0].id])
        self.tick()
        self.assertEqual(self.digest_of(reader).summary_status, 'ok')

    def test_the_days_cap_ends_the_summaries_and_the_digests_still_go(self):
        self.summary('Posts by @amy.', [self.posts[0].id])
        readers = [self.add_reader(f'reader{n}') for n in range(3)]
        with mock.patch.object(service, 'SUMMARY_DAILY_CAP', 2):
            result, messages = self.tick()
        self.assertEqual((result, len(messages)), (counts(sent=3), 3))
        self.assertEqual(self.generate_json.call_count, 2)
        self.assertEqual(
            [self.digest_of(reader).summary_status for reader in readers],
            ['ok', 'ok', 'unavailable'])
        self.assertEqual(usage.used('digest_gemini', 0, 'day'), 2)

    def test_three_gemini_errors_in_a_row_end_the_summaries_of_the_run(self):
        self.set_key()
        self.reply = gemini.GeminiError('timeout')
        readers = [self.add_reader(f'reader{n}') for n in range(5)]
        with mock.patch.object(self.app.logger, 'warning'):
            result, messages = self.tick()
            self.assertEqual((result, len(messages)), (counts(sent=5), 5))
            self.assertEqual(self.generate_json.call_count, 3)
            self.assertEqual(
                [self.digest_of(reader).summary_status for reader in readers],
                ['failed'] * 5)
            self.refresh_lists(MONDAY + timedelta(days=7))
            self.tick(MONDAY + timedelta(days=7))
        self.assertEqual(self.generate_json.call_count, 6)

    def test_an_answer_starts_the_count_of_errors_again(self):
        self.set_key()
        error = gemini.GeminiError('timeout')
        good = {'summary': 'Posts by @amy.', 'post_ids': [self.posts[0].id]}
        self.replies = [error, error, good, error, error, error]
        readers = [self.add_reader(f'reader{n}') for n in range(8)]
        with mock.patch.object(self.app.logger, 'warning'):
            result, _ = self.tick()
        self.assertEqual(result, counts(sent=8))
        self.assertEqual(self.generate_json.call_count, 6)
        self.assertEqual(
            [self.digest_of(reader).summary_status for reader in readers],
            ['failed', 'failed', 'ok'] + ['failed'] * 5)

    def test_only_outcomes_that_say_gemini_is_down_end_the_summaries(self):
        self.set_key()
        for outcome, calls in (('timeout', 3), ('http_error', 3),
                               ('bad_body', 3), ('bad_schema', 5)):
            with self.subTest(outcome):
                self.generate_json.reset_mock()
                self.reply = gemini.GeminiError(outcome)
                for n in range(5):
                    self.add_reader(f'{outcome}{n}')
                with mock.patch.object(self.app.logger, 'warning'):
                    result, _ = self.tick()
                self.assertEqual(result, counts(sent=5))
                self.assertEqual(self.generate_json.call_count, calls)

    def test_a_reply_of_the_wrong_shape_starts_the_count_again(self):
        self.set_key()
        down = gemini.GeminiError('timeout')
        self.replies = [down, down, gemini.GeminiError('bad_schema'), down,
                        down]
        self.reply = {'summary': 'Posts by @amy.',
                      'post_ids': [self.posts[0].id]}
        readers = [self.add_reader(f'reader{n}') for n in range(8)]
        with mock.patch.object(self.app.logger, 'warning'):
            result, _ = self.tick()
        self.assertEqual(result, counts(sent=8))
        self.assertEqual(self.generate_json.call_count, 8)
        self.assertEqual(
            [self.digest_of(reader).summary_status for reader in readers],
            ['failed'] * 5 + ['ok'] * 3)

    def hide(self, *post_ids):
        """What another request does while Gemini is working."""
        def hide_posts():
            db.session.execute(sa.update(Post).where(Post.id.in_(post_ids))
                               .values(hidden=True))
            db.session.commit()
        self.during_call = hide_posts

    def test_a_post_hidden_during_the_call_is_not_emailed(self):
        reader = self.add_reader()
        ids = [post.id for post in self.posts]
        self.summary('Posts by @amy and @bob.', ids[:2])
        self.hide(ids[1])
        result, messages = self.tick()
        self.assertEqual(result, counts(sent=1))
        for part in (messages[0].body, messages[0].html):
            self.assertNotIn('second post', part)
            self.assertNotIn('Posts by @amy and @bob.', part)
            self.assertIn('first post', part)
        digest = self.digest_of(reader)
        self.assertEqual(digest.summary_status, 'dropped')
        links = db.session.scalars(
            sa.select(DigestLink).where(DigestLink.digest_id == digest.id)
            .order_by(DigestLink.n)).all()
        self.assertEqual([link.post_id for link in links],
                         [ids[0]] + ids[2:5] + [None])

    def test_a_post_deleted_during_the_call_is_neither_failure_nor_email(self):
        reader = self.add_reader()
        target = self.posts[1].id
        self.summary('Posts by @amy.', [self.posts[0].id])

        def delete_post():
            db.session.execute(
                sa.delete(ForYouEntry).where(ForYouEntry.post_id == target))
            db.session.execute(sa.delete(Post).where(Post.id == target))
            db.session.commit()

        self.during_call = delete_post
        result, messages = self.tick()
        self.assertEqual(result, counts(sent=1))
        self.assertNotIn('second post', messages[0].body)
        self.assertIn('first post', messages[0].body)
        self.assertEqual(self.digest_of(reader).summary_status, 'dropped')

    def test_every_post_gone_during_the_call_means_no_email(self):
        reader = self.add_reader()
        self.summary('Posts by @amy.', [self.posts[0].id])
        self.hide(*[post.id for post in self.posts])
        result, messages = self.tick()
        self.assertEqual((result, messages), (counts(skipped=1), []))
        self.assertEqual(self.digest_of(reader).status, 'skipped')


class TrackingTest(DigestBase):
    def test_only_the_first_open_is_recorded(self):
        _, digest = self.send_one()
        first = MONDAY + timedelta(hours=1)
        self.assertTrue(tracking.record_open(digest.token, first))
        self.assertTrue(tracking.record_open(
            digest.token, MONDAY + timedelta(hours=2)))
        opens = db.session.scalars(sa.select(DigestOpen)).all()
        self.assertEqual([(row.digest_id, row.opened_at) for row in opens],
                         [(digest.id, first)])

    def test_an_unknown_token_is_not_an_open(self):
        self.send_one()
        self.assertFalse(tracking.record_open('no-such-token'))
        self.assertFalse(tracking.record_open(''))
        self.assertEqual(db.session.scalars(sa.select(DigestOpen)).all(), [])

    def test_every_click_is_recorded_and_returns_the_link(self):
        _, digest = self.send_one()
        token, post_id = digest.token, self.posts[0].id
        for n in (1, 1, 6):
            tracking.record_click(token, n, MONDAY + timedelta(days=1))
        self.assertEqual(
            tracking.record_click(token, 1, MONDAY + timedelta(days=2)),
            f'{BASE}/user/amy#post{post_id}')
        self.assertEqual(tracking.record_click(token, 6),
                         f'{BASE}/for-you')
        clicks = db.session.scalars(
            sa.select(DigestClick).order_by(DigestClick.id)).all()
        self.assertEqual([click.link_n for click in clicks],
                         [1, 1, 6, 1, 6])
        self.assertTrue(all(click.digest_id == digest.id for click in clicks))

    def test_a_click_counts_for_thirty_days_and_redirects_after(self):
        _, digest = self.send_one()
        sent = digest.sent_at
        for age, counted in ((timedelta(days=1), True),
                             (timedelta(days=30), True),
                             (timedelta(days=30, seconds=1), False),
                             (timedelta(days=400), False)):
            with self.subTest(age):
                url = tracking.record_click(digest.token, 2, sent + age)
                self.assertEqual(
                    url, f'{BASE}/user/bob#post{self.posts[1].id}')
                last = db.session.scalar(
                    sa.select(DigestClick).order_by(DigestClick.id.desc()))
                self.assertEqual((last.counted, last.at),
                                 (counted, sent + age))

    def test_an_unknown_token_or_link_is_not_a_click(self):
        _, digest = self.send_one()
        self.assertIsNone(tracking.record_click('no-such-token', 1))
        for n in (0, 7, -1, 10 ** 30):
            self.assertIsNone(tracking.record_click(digest.token, n))
        self.assertEqual(db.session.scalars(sa.select(DigestClick)).all(), [])

    def test_unsubscribing_stops_the_next_digest_and_never_expires(self):
        reader, digest = self.send_one()
        later = MONDAY + timedelta(days=400)
        self.assertTrue(tracking.unsubscribe(digest.token, later))
        self.assertFalse(reader.digest_enabled)
        self.assertEqual(digest.unsubscribed_at, later)
        self.assertTrue(tracking.unsubscribe(
            digest.token, later + timedelta(days=1)))
        self.assertEqual(digest.unsubscribed_at, later)
        self.assertEqual(self.tick(MONDAY + timedelta(days=7)),
                         (counts(), []))

    def test_an_unknown_token_unsubscribes_nobody(self):
        reader, _ = self.send_one()
        self.assertFalse(tracking.unsubscribe('no-such-token'))
        self.assertTrue(reader.digest_enabled)


class MetricsTest(DigestBase):
    def add_digest(self, reader, key=WEEK, **fields):
        digest = Digest(user_id=reader.id, week_key=key,
                        token=f'test-token-{reader.id}-{key}', **fields)
        db.session.add(digest)
        db.session.commit()
        return digest

    def add_open(self, digest):
        db.session.add(DigestOpen(digest_id=digest.id, opened_at=MONDAY))
        db.session.commit()

    def add_click(self, digest, counted=True):
        db.session.add(DigestClick(digest_id=digest.id, link_n=1, at=MONDAY,
                                   counted=counted))
        db.session.commit()

    def test_the_figures_of_a_week_and_only_that_week(self):
        readers = [self.add_user(f'reader{n}') for n in range(6)]
        first = self.add_digest(readers[0], status='sent',
                                summary_status='ok')
        second = self.add_digest(readers[1], status='sent',
                                 summary_status='dropped')
        self.add_digest(readers[2], status='sent', summary_status='failed',
                        unsubscribed_at=MONDAY)
        self.add_digest(readers[3], status='sent',
                        summary_status='unavailable')
        self.add_digest(readers[4], status='failed')
        self.add_digest(readers[5], status='skipped')
        self.add_open(first)
        self.add_click(first)
        self.add_click(first)
        self.add_open(second)
        self.add_click(second)
        self.add_click(second, counted=False)
        other = self.add_digest(readers[0], key='2026-W10', status='sent',
                                summary_status='dropped',
                                unsubscribed_at=MONDAY)
        self.add_open(other)
        self.add_click(other)
        self.assertEqual(metrics.week_metrics(WEEK), {
            'week': WEEK, 'sent': 4, 'failed': 1, 'skipped': 1, 'opened': 2,
            'clicked': 2, 'clicks': 3, 'unsubscribes': 1,
            'summaries_dropped': 1, 'summaries_failed': 1})

    def test_a_week_without_digests_is_all_zeros(self):
        self.assertEqual(metrics.week_metrics('2030-W01'), {
            'week': '2030-W01', 'sent': 0, 'failed': 0, 'skipped': 0,
            'opened': 0, 'clicked': 0, 'clicks': 0, 'unsubscribes': 0,
            'summaries_dropped': 0, 'summaries_failed': 0})


if __name__ == '__main__':
    unittest.main(verbosity=2)
