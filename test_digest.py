#!/usr/bin/env python
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db, gemini, holidays, mail
from app.digest import jobs, metrics, service, tracking
from app.digest.jobs import SendDay, digest_tick
from app.feed import ranking
from app.models import (
    Digest, DigestClick, DigestLink, DigestOpen, ForYouEntry, Post, User,
    UserBlock, UserMute)
from config import Config

# A Monday, in ISO week 2026-W11.
MONDAY = datetime(2026, 3, 9, 12, 0, 0)
WEEK = '2026-W11'
BASE = 'https://microblog.example'
ZEROS = {'sent': 0, 'failed': 0, 'skipped': 0, 'deferred': 0,
         'interrupted': 0}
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
        self.prompts = []
        self.open_transactions = []
        self.generate_json = self.patch(gemini, 'generate_json',
                                        autospec=True,
                                        side_effect=self.ask_gemini)
        # rank_for_user is the ranking card's and is not in
        # app/feed/ranking.py yet, so there is nothing to autospec.
        self.rank_for_user = self.patch(ranking, 'rank_for_user',
                                        create=True, return_value=[])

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

    def set_list(self, reader, posts):
        db.session.add_all([
            ForYouEntry(user_id=reader.id, rank=rank, post_id=post.id,
                        score=1.0, factor='popular')
            for rank, post in enumerate(posts, 1)])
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
        it when it is an exception."""
        self.prompts.append((prompt, kwargs))
        self.open_transactions.append(db.session.in_transaction())
        db.session.commit()
        if isinstance(self.reply, BaseException):
            raise self.reply
        return validate(self.reply)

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

    def test_a_sunday_holiday_takes_the_week_of_the_monday_it_moved_to(self):
        self.add_reader(digest_day=7)
        self.holiday_on.side_effect = lambda day, country: (
            'Holiday' if day == date(2026, 3, 8) else None)
        self.assertEqual(self.tick(datetime(2026, 3, 8, 12, 0)),
                         (counts(), []))
        result, _ = self.tick(MONDAY)
        self.assertEqual(result, counts(sent=1))
        self.assertEqual(self.all_digests()[0].week_key, WEEK)
        self.assertEqual(self.tick(datetime(2026, 3, 15, 12, 0)),
                         (counts(), []))
        result, _ = self.tick(datetime(2026, 3, 22, 12, 0))
        self.assertEqual(result, counts(sent=1))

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
            result, messages = self.tick()
        self.assertEqual(result, counts(sent=1, failed=1))
        self.assertEqual([message.recipients[0] for message in messages],
                         ['reader1@example.com'])
        self.assertEqual(
            (self.digest_of(first).status, self.digest_of(first).error),
            ('failed', 'ValueError'))
        self.assertEqual(self.digest_of(second).status, 'sent')

    def test_an_error_outside_the_digest_does_not_stop_the_batch(self):
        self.add_reader('reader0')
        self.add_reader('reader1')
        with mock.patch.object(jobs, 'send_digest',
                               side_effect=[RuntimeError('x'), 'sent']):
            with self.assertLogs(self.app.logger, 'WARNING'):
                result, _ = self.tick()
        self.assertEqual(result, counts(sent=1, failed=1))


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


class ContentTest(DigestBase):
    def test_the_posts_are_the_top_five_of_the_stored_list_in_rank_order(self):
        reader = self.add_reader(posts=list(reversed(self.posts)))
        content = service.build_digest(reader, MONDAY)
        self.assertEqual([post.id for post in content.posts],
                         [post.id for post in reversed(self.posts[1:])])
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
        self.assertEqual([post.id for post in content.posts], wanted)
        content = service.build_digest(admin, MONDAY)
        self.assertEqual([post.id for post in content.posts], wanted)

    def test_an_empty_list_is_replaced_by_a_fresh_ranking(self):
        reader = self.add_reader(posts=[])
        ranked = self.posts[1:6]
        self.rank_for_user.return_value = [
            SimpleNamespace(post=post) for post in ranked]
        content = service.build_digest(reader, MONDAY)
        self.assertEqual(content.posts, ranked)
        args, kwargs = self.rank_for_user.call_args
        self.assertIs(args[0], reader)
        self.assertEqual(args[1], MONDAY)
        self.assertEqual(kwargs, {'limit': 5})

    def test_a_list_with_nothing_the_reader_may_see_is_ranked_afresh(self):
        hidden = self.add_post(self.amy, 'hidden post', hidden=True)
        reader = self.add_reader(posts=[hidden])
        self.rank_for_user.return_value = [
            SimpleNamespace(post=self.posts[0])]
        content = service.build_digest(reader, MONDAY)
        self.assertEqual(content.posts, [self.posts[0]])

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
                       {'summary': 'Hi', 'post_ids': [True]}):
            with self.subTest(answer):
                with self.assertRaises(ValueError):
                    service.validate_summary(answer)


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
