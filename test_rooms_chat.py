#!/usr/bin/env python
from datetime import datetime, timedelta
import itertools
import json
import unittest
from unittest import mock
from flask_babel import lazy_gettext
import requests
import sqlalchemy as sa
from app import create_app, db, usage
from app.models import (
    AudioRoom, AudioRoomChat, AudioRoomMember, AudioRoomRecap,
    AudioRoomSignal, AudioRoomToken, AuditLog, GeminiCall, Notice, Post,
    UsageCounter, User, UserBlock)
from app.moderation import utcnow
from app.rooms import RoomError, chat, recap, service, signal
from app.rooms import jobs as rooms_jobs
from config import Config

FAKE_KEY = 'test-gemini-key'
POST_TARGET = 'app.gemini.requests.post'
NOW = datetime(2026, 3, 10, 12, 0, 0)
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
UNKNOWN_IDS = (0, 2 ** 63)
ANSWER = {'summary': 'A talk about jazz and records.',
          'topics': ['jazz', 'records']}
CHAT = ('I love jazz', 'old records are best', 'the vinyl sounds warm')
BASE_URL = 'https://example.test'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'
    PUBLIC_BASE_URL = BASE_URL


class Upstream:
    """Stands in for the HTTP call to Gemini: answers with each of `answers`
    in turn (the last one again and again) and keeps the prompts it was
    given. An answer that is not a string is sent as JSON. `status` is the
    status of every call, or a list of the status of each call in turn (the
    last again and again); `error` is raised by every call instead of an
    answer. It notes whether a database transaction was open at each call."""

    def __init__(self, *answers, status=200, error=None):
        self.answers = list(answers) or [ANSWER]
        self.status = status
        self.error = error
        self.prompts = []
        self.transactions = []

    def __call__(self, url, **kwargs):
        self.prompts.append(kwargs['json']['contents'][0]['parts'][0]['text'])
        self.transactions.append(db.session.in_transaction())
        if self.error is not None:
            raise self.error
        answer = self.answers[min(len(self.prompts), len(self.answers)) - 1]
        text = answer if isinstance(answer, str) else json.dumps(answer)
        status = self.status
        if isinstance(status, list):
            status = status[min(len(self.prompts), len(status)) - 1]
        response = mock.Mock(status_code=status)
        response.json.return_value = {
            'candidates': [{'content': {'parts': [{'text': text}]}}]}
        return response


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.host = self.add_user('host')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        self.dave = self.add_user('dave')
        self.ticks = itertools.count()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email=f'{username}@example.com')
        db.session.add(user)
        db.session.commit()
        return user

    def add_room(self, status='live', host=None, audience='public'):
        host = host or self.host
        values = {}
        if status in ('live', 'ended'):
            values.update(started_at=NOW, last_staff_seen_at=NOW)
        room = AudioRoom(host_id=host.id, title='Rooftop talk',
                         audience=audience, status=status, starts_at=NOW,
                         **values)
        db.session.add(room)
        db.session.flush()
        db.session.add(AudioRoomMember(room_id=room.id, user_id=host.id,
                                       role='host', joined_at=NOW))
        db.session.commit()
        return room

    def live_room(self, *users, **values):
        room = self.add_room(**values)
        for user in users:
            service.join_room(user, room.id, now=NOW)
        return room

    def refused(self, status, function, *args, **kwargs):
        """The RoomError a call raises, after checking its status."""
        with self.assertRaises(RoomError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def text(self, error):
        with self.app.test_request_context():
            return str(error.message)

    def say(self, user, room, body, at=None):
        """A line posted by `user`, 6 seconds after the last one of the test
        unless `at` says when."""
        at = at or NOW + 6 * next(self.ticks) * SECOND
        return chat.post_line(user, room.id, body, now=at)

    def block(self, blocker, blocked):
        db.session.add(UserBlock(blocker_id=blocker.id,
                                 blocked_id=blocked.id))
        db.session.commit()

    def put_line(self, user, room, body, at):
        line = AudioRoomChat(room_id=room.id, user_id=user.id, body=body,
                             created_at=at)
        db.session.add(line)
        db.session.commit()
        return line

    def bodies(self, viewer, room, **options):
        return [line.body for line, author
                in chat.lines_of(viewer, room.id, **options)]

    def count(self, model, **filters):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model).where(
                *(getattr(model, name) == value
                  for name, value in filters.items())))


class PostLineTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.room = self.live_room(self.bob, self.carol)

    def test_a_member_posts_a_trimmed_line(self):
        line = chat.post_line(self.bob, self.room.id, '  hello there  ',
                              now=NOW)
        self.assertEqual(
            (line.room_id, line.user_id, line.body, line.created_at),
            (self.room.id, self.bob.id, 'hello there', NOW))
        self.assertEqual(self.bodies(self.carol, self.room), ['hello there'])

    def test_the_host_and_a_co_host_post_too(self):
        service.invite(self.host, self.room.id, self.carol.id, 'cohost')
        self.say(self.host, self.room, 'welcome')
        self.say(self.carol, self.room, 'hi all')
        self.assertEqual(self.bodies(self.bob, self.room),
                         ['welcome', 'hi all'])

    def test_280_characters_fit_and_281_do_not(self):
        chat.post_line(self.bob, self.room.id, 'x' * 280, now=NOW)
        error = self.refused(400, chat.post_line, self.carol, self.room.id,
                             'x' * 281, now=NOW)
        self.assertIn('280', self.text(error))
        self.assertEqual(self.count(AudioRoomChat), 1)

    def test_the_length_is_counted_after_trimming(self):
        chat.post_line(self.bob, self.room.id, ' ' + 'x' * 280 + ' ',
                       now=NOW)
        self.assertEqual(self.count(AudioRoomChat), 1)

    def test_a_line_that_is_not_text_is_a_400(self):
        for value in (None, '', '   ', 5, ['hi'], {'body': 'hi'},
                      'null\x00byte', 'new\nline', 'lone\ud800surrogate'):
            self.refused(400, chat.post_line, self.bob, self.room.id, value,
                         now=NOW)
        self.assertEqual(self.count(AudioRoomChat), 0)

    def test_a_refused_line_does_not_use_up_the_turn(self):
        self.refused(400, chat.post_line, self.bob, self.room.id, 'x' * 281,
                     now=NOW)
        chat.post_line(self.bob, self.room.id, 'fine', now=NOW + SECOND)

    def test_one_line_every_5_seconds_for_each_user(self):
        chat.post_line(self.bob, self.room.id, 'first', now=NOW)
        error = self.refused(429, chat.post_line, self.bob, self.room.id,
                             'second', now=NOW + 4 * SECOND)
        self.assertEqual(error.retry_after, 1)
        chat.post_line(self.bob, self.room.id, 'third', now=NOW + 5 * SECOND)
        self.assertEqual(self.bodies(self.carol, self.room),
                         ['first', 'third'])

    def test_the_retry_after_is_the_time_left(self):
        chat.post_line(self.bob, self.room.id, 'first', now=NOW)
        for later, left in ((0, 5), (1, 4), (2, 3), (4, 1)):
            error = self.refused(
                429, chat.post_line, self.bob, self.room.id, 'again',
                now=NOW + later * SECOND)
            self.assertEqual(error.retry_after, left)
        error = self.refused(
            429, chat.post_line, self.bob, self.room.id, 'again',
            now=NOW + timedelta(seconds=4.5))
        self.assertEqual(error.retry_after, 1)

    def test_another_user_has_their_own_turn(self):
        chat.post_line(self.bob, self.room.id, 'first', now=NOW)
        chat.post_line(self.carol, self.room.id, 'second', now=NOW)

    def test_the_turn_is_the_users_in_every_room(self):
        other = self.live_room(self.bob, host=self.dave)
        chat.post_line(self.bob, self.room.id, 'here', now=NOW)
        self.refused(429, chat.post_line, self.bob, other.id, 'there',
                     now=NOW + 3 * SECOND)
        chat.post_line(self.bob, other.id, 'there', now=NOW + 5 * SECOND)

    def test_deleting_a_line_does_not_give_the_turn_back(self):
        line = chat.post_line(self.bob, self.room.id, 'oops', now=NOW)
        chat.delete_line(self.host, self.room.id, line.id, now=NOW)
        self.refused(429, chat.post_line, self.bob, self.room.id, 'again',
                     now=NOW + SECOND)

    def test_a_room_that_is_not_live_is_a_409_that_names_its_state(self):
        scheduled = self.add_room(status='scheduled')
        error = self.refused(409, chat.post_line, self.host, scheduled.id,
                             'hello', now=NOW)
        self.assertIn('scheduled', self.text(error))
        cancelled = self.add_room(status='cancelled')
        self.refused(409, chat.post_line, self.host, cancelled.id, 'hello',
                     now=NOW)

    def test_chat_is_closed_once_the_room_ends(self):
        chat.post_line(self.bob, self.room.id, 'before', now=NOW)
        service.end_room(self.host, self.room.id, now=NOW + MINUTE)
        for user in (self.host, self.bob, self.dave):
            error = self.refused(409, chat.post_line, user, self.room.id,
                                 'after', now=NOW + 2 * MINUTE)
            self.assertIn('ended', self.text(error))
        self.assertEqual(self.bodies(self.carol, self.room), ['before'])

    def test_someone_who_is_not_in_the_room_gets_a_403(self):
        self.refused(403, chat.post_line, self.dave, self.room.id, 'hi',
                     now=NOW)
        service.join_room(self.dave, self.room.id, now=NOW)
        service.leave_room(self.dave, self.room.id, now=NOW)
        self.refused(403, chat.post_line, self.dave, self.room.id, 'hi',
                     now=NOW)

    def test_a_removed_member_gets_a_403(self):
        service.remove_member(self.host, self.room.id, self.bob.id, now=NOW)
        self.refused(403, chat.post_line, self.bob, self.room.id, 'hi',
                     now=NOW)

    def test_a_room_the_user_cannot_see_is_a_404(self):
        private = self.live_room(audience='followers')
        self.refused(404, chat.post_line, self.dave, private.id, 'hi',
                     now=NOW)

    def test_ids_that_cannot_match_a_row_are_a_404(self):
        for room_id in UNKNOWN_IDS:
            self.refused(404, chat.post_line, self.bob, room_id, 'hi',
                         now=NOW)
            self.refused(404, chat.lines_of, self.bob, room_id)
            self.refused(404, chat.delete_line, self.host, room_id, 1)

    def test_the_messages_stay_lazy_outside_a_request(self):
        error = self.refused(400, chat.post_line, self.bob, self.room.id,
                             'x' * 281, now=NOW)
        lazy = type(lazy_gettext('x'))
        self.assertIsInstance(error.message, lazy)
        chat.post_line(self.bob, self.room.id, 'first', now=NOW)
        error = self.refused(429, chat.post_line, self.bob, self.room.id,
                             'second', now=NOW)
        self.assertIsInstance(error.message, lazy)
        self.assertIn('5 seconds', self.text(error))


class ListLineTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.room = self.live_room(self.bob, self.carol)
        self.lines = [
            self.put_line(self.bob if number % 2 else self.carol, self.room,
                          f'line {number}', NOW + number * SECOND)
            for number in range(1, 8)]

    def test_the_last_lines_come_oldest_first(self):
        self.assertEqual(self.bodies(self.dave, self.room, limit=3),
                         ['line 5', 'line 6', 'line 7'])
        self.assertEqual(len(self.bodies(self.dave, self.room)), 7)

    def test_the_lines_after_an_id(self):
        since = self.lines[2].id
        self.assertEqual(self.bodies(self.dave, self.room, since=since),
                         ['line 4', 'line 5', 'line 6', 'line 7'])
        self.assertEqual(
            self.bodies(self.dave, self.room, since=since, limit=2),
            ['line 4', 'line 5'])
        self.assertEqual(
            self.bodies(self.dave, self.room, since=self.lines[-1].id), [])

    def test_the_limit_is_held_between_1_and_100(self):
        self.assertEqual(len(self.bodies(self.dave, self.room, limit=0)), 1)
        self.assertEqual(len(self.bodies(self.dave, self.room, limit=10 ** 6)),
                         7)

    def test_an_id_beyond_the_database_range_is_no_error(self):
        self.assertEqual(
            self.bodies(self.dave, self.room, since=2 ** 70), [])

    def test_each_line_comes_with_its_author(self):
        pairs = chat.lines_of(self.dave, self.room.id, limit=2)
        self.assertEqual([author.username for line, author in pairs],
                         ['carol', 'bob'])

    def test_a_deleted_line_is_not_listed(self):
        chat.delete_line(self.host, self.room.id, self.lines[3].id, now=NOW)
        self.assertNotIn('line 4', self.bodies(self.dave, self.room))

    def test_the_chat_stays_readable_after_the_room_ends(self):
        service.end_room(self.host, self.room.id, now=NOW + HOUR)
        self.assertEqual(len(self.bodies(self.dave, self.room)), 7)

    def test_a_room_the_user_cannot_see_is_a_404(self):
        private = self.live_room(audience='followers')
        self.refused(404, chat.lines_of, self.dave, private.id)
        self.assertEqual(self.bodies(self.host, private), [])

    def test_the_lines_of_a_user_in_a_block_with_the_reader_are_hidden(self):
        self.block(self.bob, self.carol)
        self.assertEqual(self.bodies(self.bob, self.room),
                         ['line 1', 'line 3', 'line 5', 'line 7'])
        self.assertEqual(self.bodies(self.carol, self.room),
                         ['line 2', 'line 4', 'line 6'])
        self.assertEqual(len(self.bodies(self.dave, self.room)), 7)
        self.assertEqual(len(self.bodies(self.host, self.room)), 7)

    def test_hidden_lines_do_not_use_up_the_limit_or_the_cursor(self):
        self.block(self.bob, self.carol)
        self.assertEqual(self.bodies(self.bob, self.room, limit=2),
                         ['line 5', 'line 7'])
        self.assertEqual(
            self.bodies(self.bob, self.room, since=self.lines[0].id,
                        limit=2), ['line 3', 'line 5'])

    def test_a_block_made_later_hides_the_lines_already_said(self):
        self.assertEqual(len(self.bodies(self.bob, self.room)), 7)
        self.block(self.carol, self.bob)
        self.assertEqual(self.bodies(self.bob, self.room),
                         ['line 1', 'line 3', 'line 5', 'line 7'])


class DeleteLineTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.room = self.live_room(self.bob, self.carol, self.dave)
        self.line = self.put_line(self.bob, self.room, 'rude', NOW)

    def audits(self):
        return list(db.session.scalars(sa.select(AuditLog).where(
            AuditLog.action == 'room_chat_deleted')))

    def test_the_host_deletes_a_line_and_it_is_audited(self):
        chat.delete_line(self.host, self.room.id, self.line.id, now=NOW)
        db.session.refresh(self.line)
        self.assertEqual(
            (self.line.deleted_at, self.line.deleted_by_id),
            (NOW, self.host.id))
        entries = self.audits()
        self.assertEqual(len(entries), 1)
        self.assertEqual(
            (entries[0].actor_id, entries[0].target_type,
             entries[0].target_id),
            (self.host.id, 'audioroom', self.room.id))
        self.assertEqual(json.loads(entries[0].detail_json),
                         {'line_id': self.line.id, 'user_id': self.bob.id})

    def test_a_co_host_deletes_a_line(self):
        service.invite(self.host, self.room.id, self.carol.id, 'cohost')
        chat.delete_line(self.carol, self.room.id, self.line.id, now=NOW)
        db.session.refresh(self.line)
        self.assertEqual(self.line.deleted_by_id, self.carol.id)

    def test_nobody_else_can(self):
        service.invite(self.host, self.room.id, self.carol.id, 'speaker')
        for user in (self.bob, self.carol, self.dave):
            self.refused(403, chat.delete_line, user, self.room.id,
                         self.line.id)
        db.session.refresh(self.line)
        self.assertIsNone(self.line.deleted_at)

    def test_a_second_delete_changes_nothing(self):
        chat.delete_line(self.host, self.room.id, self.line.id, now=NOW)
        chat.delete_line(self.host, self.room.id, self.line.id,
                         now=NOW + MINUTE)
        db.session.refresh(self.line)
        self.assertEqual(self.line.deleted_at, NOW)
        self.assertEqual(len(self.audits()), 1)

    def test_a_line_of_another_room_or_none_is_a_404(self):
        other = self.live_room(host=self.carol)
        theirs = self.put_line(self.dave, other, 'elsewhere', NOW)
        for line_id in (theirs.id, self.line.id + 1000, 0, 2 ** 63):
            self.refused(404, chat.delete_line, self.host, self.room.id,
                         line_id)
        db.session.refresh(theirs)
        self.assertIsNone(theirs.deleted_at)

    def test_a_room_the_user_cannot_see_is_a_404(self):
        private = self.live_room(audience='followers')
        line = self.put_line(self.host, private, 'secret', NOW)
        self.refused(404, chat.delete_line, self.dave, private.id, line.id)

    def test_the_host_can_still_delete_after_the_room_ends(self):
        service.end_room(self.host, self.room.id, now=NOW + MINUTE)
        chat.delete_line(self.host, self.room.id, self.line.id,
                         now=NOW + 2 * MINUTE)
        db.session.refresh(self.line)
        self.assertEqual(self.line.deleted_at, NOW + 2 * MINUTE)


class PurgeTests(ServiceCase):
    def test_lines_older_than_30_days_go(self):
        room = self.live_room(self.bob)
        old = self.put_line(self.bob, room, 'old', NOW - 30 * DAY - SECOND)
        edge = self.put_line(self.bob, room, 'edge', NOW - 30 * DAY)
        new = self.put_line(self.bob, room, 'new', NOW - DAY)
        self.assertEqual(chat.chat_purge_job(NOW),
                         {'deleted': 1, 'signals': 0})
        left = set(db.session.scalars(sa.select(AudioRoomChat.id)))
        self.assertEqual(left, {edge.id, new.id})
        self.assertNotIn(old.id, left)

    def test_it_removes_deleted_and_ended_room_lines_alike(self):
        room = self.live_room(self.bob)
        line = self.put_line(self.bob, room, 'old', NOW - 31 * DAY)
        chat.delete_line(self.host, room.id, line.id, now=NOW)
        service.end_room(self.host, room.id, now=NOW)
        self.assertEqual(chat.chat_purge_job(NOW)['deleted'], 1)
        self.assertEqual(self.count(AudioRoomChat), 0)

    def test_a_second_run_finds_nothing(self):
        room = self.live_room(self.bob)
        self.put_line(self.bob, room, 'old', NOW - 31 * DAY)
        self.assertEqual(chat.chat_purge_job(NOW)['deleted'], 1)
        self.assertEqual(chat.chat_purge_job(NOW),
                         {'deleted': 0, 'signals': 0})

    def test_it_works_in_batches(self):
        room = self.live_room(self.bob)
        for number in range(5):
            self.put_line(self.bob, room, f'old {number}',
                          NOW - 31 * DAY + number * SECOND)
        self.put_line(self.bob, room, 'new', NOW)
        with mock.patch.object(chat, 'PURGE_BATCH', 2):
            self.assertEqual(chat.chat_purge_job(NOW)['deleted'], 5)
        self.assertEqual(self.bodies(self.bob, room), ['new'])

    def test_it_also_clears_old_signals(self):
        room = self.live_room(self.bob)
        for at in (NOW - 2 * DAY, NOW - DAY - SECOND, NOW - DAY, NOW):
            db.session.add(AudioRoomSignal(
                room_id=room.id, from_user_id=self.bob.id, kind='offer',
                payload='{}', created_at=at))
        db.session.commit()
        self.assertEqual(chat.chat_purge_job(NOW),
                         {'deleted': 0, 'signals': 2})
        self.assertEqual(self.count(AudioRoomSignal), 2)

    def test_a_failing_chat_purge_does_not_stop_the_signal_purge(self):
        room = self.live_room(self.bob)
        db.session.add(AudioRoomSignal(
            room_id=room.id, from_user_id=self.bob.id, kind='offer',
            payload='{}', created_at=NOW - 2 * DAY))
        db.session.commit()
        with mock.patch.object(chat, 'purge_lines',
                               side_effect=RuntimeError('boom')):
            with self.assertLogs(self.app.logger, 'ERROR') as logs:
                with self.assertRaises(RuntimeError):
                    chat.chat_purge_job(NOW)
        self.assertEqual(self.count(AudioRoomSignal), 0)
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('boom', logs.output[0])

    def test_a_failing_signal_purge_does_not_stop_the_chat_purge(self):
        room = self.live_room(self.bob)
        self.put_line(self.bob, room, 'old', NOW - 31 * DAY)
        with mock.patch.object(signal, 'purge_signals',
                               side_effect=RuntimeError('boom')):
            with self.assertLogs(self.app.logger, 'ERROR'):
                with self.assertRaises(RuntimeError):
                    chat.chat_purge_job(NOW)
        self.assertEqual(self.count(AudioRoomChat), 0)

    def test_it_is_registered_under_its_name(self):
        from app import jobs
        self.assertIn('chat_purge', jobs.list_jobs())
        self.assertEqual(jobs.run_job('chat_purge', NOW),
                         {'deleted': 0, 'signals': 0})


class SignalTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.room = self.live_room(self.bob, self.carol)

    def token_of(self, user, room=None):
        return signal.poll(user, (room or self.room).id, 0, now=NOW)[1]

    def test_a_token_is_minted_once_for_a_user_and_a_room(self):
        token = self.token_of(self.bob)
        self.assertEqual(self.token_of(self.bob), token)
        self.assertTrue(0 < len(token) <= 64)
        self.assertEqual(self.count(AudioRoomToken), 1)

    def test_every_user_and_room_has_its_own_token(self):
        other = self.live_room(self.bob, self.carol, host=self.dave)
        tokens = {self.token_of(self.bob), self.token_of(self.carol),
                  self.token_of(self.host), self.token_of(self.bob, other),
                  self.token_of(self.carol, other)}
        self.assertEqual(len(tokens), 5)
        self.assertEqual(self.count(AudioRoomToken), 5)

    def test_the_token_is_stored_for_its_user_and_room(self):
        token = self.token_of(self.bob)
        row = db.session.scalar(sa.select(AudioRoomToken))
        self.assertEqual(
            (row.room_id, row.user_id, row.token, row.revoked_at),
            (self.room.id, self.bob.id, token, None))

    def test_a_presented_token_must_be_the_callers(self):
        token = self.token_of(self.bob)
        carols = self.token_of(self.carol)
        other = self.live_room(self.bob, host=self.dave)
        theirs = self.token_of(self.bob, other)
        payload = {'type': 'offer', 'sdp': 'v=0'}
        signal.send(self.bob, self.room.id, 'offer', payload,
                    presented=token, now=NOW)
        for wrong in (carols, theirs, 'nonsense', '', 5):
            self.refused(403, signal.send, self.bob, self.room.id, 'offer',
                         payload, presented=wrong, now=NOW)
            self.refused(403, signal.poll, self.bob, self.room.id, 0, wrong)

    def test_nothing_works_with_the_token_of_an_ended_room(self):
        token = self.token_of(self.bob)
        service.end_room(self.host, self.room.id, now=NOW + MINUTE)
        row = db.session.scalar(sa.select(AudioRoomToken).where(
            AudioRoomToken.user_id == self.bob.id))
        self.assertIsNotNone(row.revoked_at)
        for presented in (token, None):
            self.refused(403, signal.send, self.bob, self.room.id, 'offer',
                         {'sdp': 'x'}, presented=presented, now=NOW)
            self.refused(403, signal.poll, self.bob, self.room.id, 0,
                         presented)
        self.refused(403, signal.poll, self.dave, self.room.id, 0)

    def test_a_revoked_token_is_refused(self):
        self.token_of(self.bob)
        db.session.execute(
            sa.update(AudioRoomToken).values(revoked_at=NOW))
        db.session.commit()
        self.refused(403, signal.poll, self.bob, self.room.id, 0)

    def test_removing_a_user_revokes_their_token(self):
        self.token_of(self.bob)
        service.remove_member(self.host, self.room.id, self.bob.id, now=NOW)
        row = db.session.scalar(sa.select(AudioRoomToken).where(
            AudioRoomToken.user_id == self.bob.id))
        self.assertIsNotNone(row.revoked_at)
        self.refused(403, signal.poll, self.bob, self.room.id, 0)

    def test_only_a_member_of_a_live_room_can_signal(self):
        self.refused(403, signal.poll, self.dave, self.room.id, 0)
        scheduled = self.add_room(status='scheduled')
        error = self.refused(409, signal.poll, self.host, scheduled.id, 0)
        self.assertIn('scheduled', self.text(error))
        private = self.live_room(audience='followers')
        self.refused(404, signal.poll, self.dave, private.id, 0)
        self.assertEqual(self.count(AudioRoomToken), 0)

    def test_ids_that_cannot_match_a_row_are_a_404(self):
        for room_id in UNKNOWN_IDS:
            self.refused(404, signal.poll, self.bob, room_id, 0)
            self.refused(404, signal.send, self.bob, room_id, 'offer', {})

    def test_a_message_is_checked_before_it_is_stored(self):
        for kind, payload, to_user in (
                ('shout', {}, None), (None, {}, None), ('offer', None, None),
                ('offer', 'sdp', None), ('offer', ['x'], None),
                ('offer', {'sdp': 'x' * signal.PAYLOAD_MAX}, None),
                ('offer', {}, 'carol'), ('offer', {}, True),
                ('offer', {}, self.bob.id)):
            if to_user == 'carol':
                to_user = str(self.carol.id)
            self.refused(400, signal.send, self.bob, self.room.id, kind,
                         payload, to_user, now=NOW)
        self.assertEqual(self.count(AudioRoomSignal), 0)

    def test_a_message_to_someone_outside_the_room_is_a_404(self):
        self.refused(404, signal.send, self.bob, self.room.id, 'offer', {},
                     self.dave.id, now=NOW)
        self.refused(404, signal.send, self.bob, self.room.id, 'offer', {},
                     2 ** 40, now=NOW)

    def test_every_kind_is_relayed(self):
        for kind in signal.KINDS:
            signal.send(self.bob, self.room.id, kind, {'n': 1}, now=NOW)
        self.assertEqual(self.count(AudioRoomSignal), len(signal.KINDS))

    def test_a_message_to_one_member_reaches_only_them(self):
        payload = {'type': 'offer', 'sdp': 'v=0\r\né'}
        sent = signal.send(self.bob, self.room.id, 'offer', payload,
                           self.carol.id, now=NOW)
        messages, token = signal.poll(self.carol, self.room.id, 0, now=NOW)
        self.assertEqual([m.id for m in messages], [sent.id])
        self.assertEqual(
            (messages[0].from_user_id, messages[0].to_user_id,
             messages[0].kind, json.loads(messages[0].payload)),
            (self.bob.id, self.carol.id, 'offer', payload))
        for user in (self.bob, self.host):
            self.assertEqual(signal.poll(user, self.room.id, 0)[0], [])

    def test_a_message_to_everyone_reaches_all_but_the_sender(self):
        sent = signal.send(self.bob, self.room.id, 'candidate', {'c': 1},
                           now=NOW)
        for user in (self.carol, self.host):
            self.assertEqual(
                [m.id for m in signal.poll(user, self.room.id, 0)[0]],
                [sent.id])
        self.assertEqual(signal.poll(self.bob, self.room.id, 0)[0], [])

    def test_a_poll_returns_what_came_after_the_id_in_order(self):
        sent = [signal.send(self.bob, self.room.id, 'ice', {'n': n}, now=NOW)
                for n in range(4)]
        ids = [m.id for m in sent]
        self.assertEqual(
            [m.id for m in signal.poll(self.carol, self.room.id, 0)[0]], ids)
        self.assertEqual(
            [m.id for m in signal.poll(self.carol, self.room.id, ids[1])[0]],
            ids[2:])
        self.assertEqual(
            signal.poll(self.carol, self.room.id, ids[-1])[0], [])
        self.assertEqual(
            signal.poll(self.carol, self.room.id, 2 ** 70)[0], [])

    def test_a_poll_returns_a_limited_number(self):
        with mock.patch.object(signal, 'POLL_LIMIT', 3):
            for n in range(5):
                signal.send(self.bob, self.room.id, 'ice', {'n': n}, now=NOW)
            first = signal.poll(self.carol, self.room.id, 0)[0]
            self.assertEqual(len(first), 3)
            rest = signal.poll(self.carol, self.room.id, first[-1].id)[0]
            self.assertEqual(len(rest), 2)

    def test_a_user_who_left_cannot_signal(self):
        service.leave_room(self.bob, self.room.id, now=NOW)
        self.refused(403, signal.send, self.bob, self.room.id, 'offer', {})
        self.refused(403, signal.poll, self.bob, self.room.id, 0)
        self.refused(404, signal.send, self.carol, self.room.id, 'offer', {},
                     self.bob.id)

    def test_a_token_that_is_not_ascii_text_is_a_403(self):
        self.token_of(self.bob)
        for wrong in ('\ud800', 'caf\u00e9', '\u0442\u043e\u043a\u0435\u043d'):
            self.refused(403, signal.send, self.bob, self.room.id, 'offer',
                         {}, presented=wrong, now=NOW)
            self.refused(403, signal.poll, self.bob, self.room.id, 0, wrong)
        self.assertEqual(self.count(AudioRoomSignal), 0)

    def test_a_payload_with_nan_or_infinity_is_a_400(self):
        for value in (float('nan'), float('inf'), -float('inf')):
            for payload in ({'a': value}, {'a': [1, {'b': value}]}):
                self.refused(400, signal.send, self.bob, self.room.id,
                             'offer', payload, now=NOW)
        self.assertEqual(self.count(AudioRoomSignal), 0)

    def test_a_payload_nested_too_deeply_is_a_400(self):
        def nest(depth):
            value = {}
            for _ in range(depth - 1):
                value = {'a': value}
            return value

        signal.send(self.bob, self.room.id, 'offer',
                    nest(signal.PAYLOAD_DEPTH_MAX), now=NOW)
        signal.send(self.bob, self.room.id, 'offer',
                    {'a': [[[[[[[1]]]]]]]}, now=NOW)
        for payload in (nest(signal.PAYLOAD_DEPTH_MAX + 1),
                        {'a': [[[[[[[[1]]]]]]]]}, nest(5000)):
            self.refused(400, signal.send, self.bob, self.room.id, 'offer',
                         payload, now=NOW)
        self.assertEqual(self.count(AudioRoomSignal), 2)
        self.assertEqual(len(signal.poll(self.carol, self.room.id, 0)[0]), 2)

    def fill(self, room, count, at, sender=None):
        sender = sender or self.carol
        db.session.add_all([
            AudioRoomSignal(room_id=room.id, from_user_id=sender.id,
                            kind='ice', payload='{}', created_at=at)
            for _ in range(count)])
        db.session.commit()

    def test_one_user_sends_at_most_240_messages_a_minute(self):
        self.assertEqual(signal.RATE_LIMIT, 240)
        self.fill(self.room, signal.RATE_LIMIT - 1, NOW, self.bob)
        signal.send(self.bob, self.room.id, 'ice', {}, now=NOW)
        error = self.refused(429, signal.send, self.bob, self.room.id, 'ice',
                             {}, now=NOW)
        self.assertEqual(error.retry_after, 60)
        error = self.refused(429, signal.send, self.bob, self.room.id, 'ice',
                             {}, now=NOW + 30 * SECOND)
        self.assertEqual(error.retry_after, 30)
        self.assertEqual(self.count(AudioRoomSignal), 240)
        signal.send(self.bob, self.room.id, 'ice', {}, now=NOW + MINUTE)
        self.assertEqual(self.count(AudioRoomSignal), 241)

    def test_a_listener_joining_a_full_stage_is_not_stalled(self):
        """An answer for each of the 10 speakers and 10 candidates for each,
        all in the first minute: more than the 60 a minute that stalled it."""
        for number in range(10 + 10 * 10):
            kind = 'answer' if number < 10 else 'candidate'
            signal.send(self.bob, self.room.id, kind, {'n': number}, now=NOW)
        self.assertEqual(self.count(AudioRoomSignal), 110)

    def test_the_limit_is_the_users_own_and_reading_is_free(self):
        self.fill(self.room, signal.RATE_LIMIT, NOW, self.bob)
        signal.send(self.carol, self.room.id, 'ice', {}, now=NOW)
        signal.send(self.host, self.room.id, 'ice', {}, now=NOW)
        self.assertEqual(len(signal.poll(self.bob, self.room.id, 0)[0]), 2)
        self.assertEqual(len(signal.poll(self.carol, self.room.id, 0)[0]),
                         signal.POLL_LIMIT)
        self.assertEqual(self.count(AudioRoomSignal), signal.RATE_LIMIT + 2)

    def test_the_limit_covers_all_the_rooms_of_the_user(self):
        other = self.live_room(self.bob, host=self.dave)
        for room in (self.room, other):
            self.fill(room, signal.RATE_LIMIT // 2, NOW, self.bob)
        for room in (self.room, other):
            self.refused(429, signal.send, self.bob, room.id, 'ice', {},
                         now=NOW)

    def test_a_room_takes_at_most_2000_messages_in_10_minutes(self):
        self.assertEqual(signal.BACKLOG_MAX, 2000)
        self.assertEqual(signal.BACKLOG_WINDOW, 10 * MINUTE)
        self.fill(self.room, signal.BACKLOG_MAX - 1, NOW - 9 * MINUTE)
        signal.send(self.bob, self.room.id, 'ice', {}, now=NOW)
        error = self.refused(429, signal.send, self.bob, self.room.id, 'ice',
                             {}, now=NOW)
        self.assertEqual(error.retry_after, signal.BACKLOG_RETRY)
        self.assertEqual(self.text(error),
                         'This room is busy, try again in a minute.')
        self.assertEqual(self.count(AudioRoomSignal, room_id=self.room.id),
                         signal.BACKLOG_MAX)
        other = self.live_room(self.bob, host=self.dave)
        signal.send(self.bob, other.id, 'ice', {}, now=NOW)

    def test_a_busy_room_frees_up_as_the_window_moves_on(self):
        self.fill(self.room, signal.BACKLOG_MAX, NOW)
        self.refused(429, signal.send, self.bob, self.room.id, 'ice', {},
                     now=NOW + 9 * MINUTE)
        signal.send(self.bob, self.room.id, 'ice', {},
                    now=NOW + 10 * MINUTE + SECOND)

    def test_messages_older_than_10_minutes_do_not_fill_a_room(self):
        """Not those a day old that are still kept, delivered or not, and not
        those the purge is about to delete."""
        for age in (11 * MINUTE, 23 * HOUR, 2 * DAY):
            with self.subTest(age=age):
                self.fill(self.room, signal.BACKLOG_MAX, NOW - age)
                signal.send(self.bob, self.room.id, 'ice', {}, now=NOW)

    def test_a_late_joiner_reads_a_full_room_page_by_page(self):
        self.fill(self.room, 250, NOW)
        service.join_room(self.dave, self.room.id, now=NOW)
        seen = []
        last = 0
        while True:
            messages = signal.poll(self.dave, self.room.id, last)[0]
            if not messages:
                break
            self.assertLessEqual(len(messages), signal.POLL_LIMIT)
            seen.extend(message.id for message in messages)
            last = messages[-1].id
        self.assertEqual(len(seen), 250)

    def test_a_message_to_a_user_in_a_block_with_the_sender_is_a_404(self):
        self.block(self.bob, self.carol)
        self.refused(404, signal.send, self.bob, self.room.id, 'offer', {},
                     self.carol.id, now=NOW)
        self.refused(404, signal.send, self.carol, self.room.id, 'offer', {},
                     self.bob.id, now=NOW)
        self.assertEqual(self.count(AudioRoomSignal), 0)
        signal.send(self.bob, self.room.id, 'offer', {}, self.host.id, now=NOW)
        signal.send(self.carol, self.room.id, 'ice', {}, now=NOW)

    def test_a_message_never_reaches_a_user_the_sender_blocked(self):
        everyone = signal.send(self.bob, self.room.id, 'candidate', {'c': 1},
                               now=NOW)
        direct = signal.send(self.bob, self.room.id, 'offer', {},
                             self.carol.id, now=NOW)
        self.assertEqual(
            [m.id for m in signal.poll(self.carol, self.room.id, 0)[0]],
            [everyone.id, direct.id])
        self.block(self.bob, self.carol)
        self.assertEqual(signal.poll(self.carol, self.room.id, 0)[0], [])
        self.assertEqual(
            [m.id for m in signal.poll(self.host, self.room.id, 0)[0]],
            [everyone.id])

    def test_a_message_never_reaches_a_user_who_blocked_the_sender(self):
        sent = signal.send(self.bob, self.room.id, 'candidate', {'c': 1},
                           now=NOW)
        self.block(self.carol, self.bob)
        self.assertEqual(signal.poll(self.carol, self.room.id, 0)[0], [])
        self.assertEqual(
            [m.id for m in signal.poll(self.host, self.room.id, 0)[0]],
            [sent.id])

    def test_the_cursor_is_held_at_an_id_that_exists(self):
        self.assertEqual(signal.clamp_id(AudioRoomSignal, 5), 0)
        sent = signal.send(self.bob, self.room.id, 'ice', {}, now=NOW)
        self.assertEqual(signal.clamp_id(AudioRoomSignal, 0), 0)
        self.assertEqual(signal.clamp_id(AudioRoomSignal, sent.id), sent.id)
        self.assertEqual(signal.clamp_id(AudioRoomSignal, 2 ** 70), sent.id)
        self.assertEqual(signal.clamp_id(AudioRoomSignal, -3), 0)
        self.assertEqual(signal.clamp_id(AudioRoomChat, 7), 0)


class OverRoomSignalTests(ServiceCase):
    def add_signals(self, room, count, at=NOW):
        db.session.add_all([
            AudioRoomSignal(room_id=room.id, from_user_id=self.bob.id,
                            kind='ice', payload='{}', created_at=at)
            for _ in range(count)])
        db.session.commit()

    def rooms_with_signals(self):
        return set(db.session.scalars(
            sa.select(AudioRoomSignal.room_id).distinct()))

    def ended_rooms(self, count):
        rooms = []
        for _ in range(count):
            room = self.live_room(self.bob)
            self.add_signals(room, 3)
            service.end_room(self.host, room.id, now=NOW)
            rooms.append(room)
        return rooms

    def test_the_rooms_job_clears_the_signals_of_rooms_that_are_over(self):
        ended = self.live_room(self.bob)
        live = self.live_room(self.bob, host=self.dave)
        cancelled = self.add_room(status='cancelled')
        for room in (ended, live, cancelled):
            self.add_signals(room, 3)
        service.end_room(self.host, ended.id, now=NOW)
        self.assertEqual(
            rooms_jobs.rooms_tick(NOW),
            {'cancelled': 0, 'notified': 0, 'ended': 0, 'failed': 0})
        self.assertEqual(self.rooms_with_signals(), {live.id})
        self.assertEqual(self.count(AudioRoomSignal), 3)

    def test_a_second_run_finds_nothing_to_do(self):
        self.ended_rooms(1)
        rooms_jobs.rooms_tick(NOW)
        self.assertEqual(signal.over_room_ids(NOW), [])
        self.assertEqual(
            rooms_jobs.rooms_tick(NOW),
            {'cancelled': 0, 'notified': 0, 'ended': 0, 'failed': 0})

    def test_a_room_that_ends_in_the_same_run_is_cleared_in_it(self):
        room = self.live_room(self.bob)
        self.add_signals(room, 2)
        db.session.execute(sa.update(AudioRoom).values(
            last_staff_seen_at=NOW - HOUR))
        db.session.commit()
        self.assertEqual(rooms_jobs.rooms_tick(NOW)['ended'], 1)
        self.assertEqual(self.count(AudioRoomSignal), 0)

    def test_a_run_clears_a_limited_number_of_rooms(self):
        self.ended_rooms(3)
        with mock.patch.object(rooms_jobs, 'TICK_BATCH', 2):
            rooms_jobs.rooms_tick(NOW)
            self.assertEqual(len(self.rooms_with_signals()), 1)
            rooms_jobs.rooms_tick(NOW)
        self.assertEqual(self.count(AudioRoomSignal), 0)

    def test_a_room_is_cleared_in_batches(self):
        room = self.live_room(self.bob)
        self.add_signals(room, 8)
        with mock.patch.object(signal, 'PURGE_BATCH', 3):
            self.assertEqual(signal.purge_room(room.id), 8)
        self.assertEqual(self.count(AudioRoomSignal), 0)

    def test_a_room_that_fails_is_counted_and_the_others_go_on(self):
        first, second = self.ended_rooms(2)
        real = signal.purge_room

        def purge_room(room_id):
            if room_id == first.id:
                raise RuntimeError('boom')
            return real(room_id)

        with mock.patch.object(signal, 'purge_room', purge_room):
            with self.assertLogs(self.app.logger, 'ERROR') as logs:
                counts = rooms_jobs.rooms_tick(NOW)
        self.assertEqual(counts['failed'], 1)
        self.assertEqual(self.rooms_with_signals(), {first.id})
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('boom', logs.output[0])
        self.assertEqual(rooms_jobs.rooms_tick(NOW)['failed'], 0)
        self.assertEqual(self.count(AudioRoomSignal), 0)


class RecapCase(ServiceCase):
    def ended_room(self, lines=CHAT, host=None):
        """A live room with bob and carol in it, their lines said (three, by
        default: the fewest a recap is made from), ended."""
        room = self.live_room(self.bob, self.carol, host=host)
        users = itertools.cycle((self.bob, self.carol))
        for body in lines:
            self.say(next(users), room, body)
        service.end_room(host or self.host, room.id, now=NOW + HOUR)
        return room

    def run_job(self, upstream=None, now=NOW + HOUR, **options):
        """Run the job at `now`. A call takes no time on the wall clock
        unless the test gives a `wall` that says when the call ended."""
        upstream = upstream or Upstream()
        options.setdefault('wall', lambda: now)
        with mock.patch(POST_TARGET, upstream):
            counts = recap.room_recaps_job(now, **options)
        return counts, upstream

    def recap_of(self, room):
        return db.session.scalar(sa.select(AudioRoomRecap).where(
            AudioRoomRecap.room_id == room.id))

    def topics(self, row):
        return json.loads(row.topics_json)


class RecapJobTests(RecapCase):
    def test_an_ended_room_gets_one_recap(self):
        room = self.ended_room()
        counts, upstream = self.run_job()
        self.assertEqual(counts,
                         {'ready': 1, 'unavailable': 0, 'failed': 0})
        row = self.recap_of(room)
        self.assertEqual(row.status, 'ready')
        self.assertEqual(row.summary, ANSWER['summary'])
        self.assertEqual(self.topics(row), ANSWER['topics'])
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.generated_at, NOW + HOUR)
        self.assertIsNone(row.error)
        self.assertIsNone(row.post_id)
        self.assertEqual(len(upstream.prompts), 1)

    def test_a_rerun_makes_no_second_call(self):
        room = self.ended_room()
        self.run_job()
        counts, upstream = self.run_job(now=NOW + 2 * HOUR)
        self.assertEqual(counts,
                         {'ready': 0, 'unavailable': 0, 'failed': 0})
        self.assertEqual(upstream.prompts, [])
        self.assertEqual(self.count(AudioRoomRecap), 1)
        self.assertEqual(self.recap_of(room).summary, ANSWER['summary'])

    def test_the_prompt_holds_the_title_and_the_lines_but_no_name(self):
        self.ended_room()
        prompt = self.run_job()[1].prompts[0]
        self.assertIn('Title: Rooftop talk', prompt)
        self.assertIn('- I love jazz\n- old records are best\n'
                      '- the vinyl sounds warm', prompt)
        for name in ('bob', 'carol', 'host', 'dave'):
            self.assertNotIn(name, prompt.split('Title:')[1].lower())

    def test_the_prompt_holds_the_last_300_lines_that_were_not_deleted(self):
        room = self.live_room(self.bob)
        for number in range(305):
            self.put_line(self.bob, room, f'line-{number:03d}',
                          NOW + number * SECOND)
        gone = db.session.scalar(sa.select(AudioRoomChat).where(
            AudioRoomChat.body == 'line-304'))
        chat.delete_line(self.host, room.id, gone.id, now=NOW)
        service.end_room(self.host, room.id, now=NOW + HOUR)
        prompt = self.run_job()[1].prompts[0]
        lines = [line for line in prompt.splitlines()
                 if line.startswith('- line-')]
        self.assertEqual(len(lines), 300)
        self.assertEqual(lines[0], '- line-004')
        self.assertEqual(lines[-1], '- line-303')

    def test_a_room_with_fewer_than_3_lines_costs_no_call(self):
        self.assertEqual(recap.CHAT_LINES_MIN, 3)
        for lines in ((), CHAT[:1], CHAT[:2]):
            with self.subTest(lines=len(lines)):
                room = self.ended_room(lines)
                counts, upstream = self.run_job()
                self.assertEqual(
                    counts, {'ready': 0, 'unavailable': 1, 'failed': 0})
                self.assertEqual(upstream.prompts, [])
                row = self.recap_of(room)
                self.assertEqual(
                    (row.status, row.error, row.summary, self.topics(row)),
                    ('unavailable', 'few_lines', None, []))
        self.assertEqual(self.count(GeminiCall), 0)
        self.assertEqual(self.count(UsageCounter), 0)
        self.assertEqual(self.count(Notice, kind='room_recap_ready'), 0)

    def test_deleted_lines_do_not_count_towards_the_3(self):
        room = self.live_room(self.bob)
        lines = [self.put_line(self.bob, room, f'line {number}',
                               NOW + number * SECOND) for number in range(3)]
        chat.delete_line(self.host, room.id, lines[0].id, now=NOW)
        service.end_room(self.host, room.id, now=NOW + HOUR)
        self.assertEqual(self.run_job()[0]['unavailable'], 1)
        self.assertEqual(self.recap_of(room).error, 'few_lines')

    def test_3_lines_are_enough(self):
        room = self.ended_room(CHAT[:3])
        self.assertEqual(self.run_job()[0]['ready'], 1)
        self.assertEqual(self.recap_of(room).status, 'ready')

    def test_the_host_is_told_the_recap_is_ready(self):
        room = self.ended_room()
        self.run_job()
        notice = db.session.scalar(sa.select(Notice).where(
            Notice.user_id == self.host.id,
            Notice.kind == 'room_recap_ready'))
        data = json.loads(notice.data_json)
        self.assertEqual(data['room_id'], room.id)
        self.assertEqual(data['url'], '/live/%d' % room.id)
        self.assertIn('Rooftop talk', data['text'])
        self.run_job(now=NOW + 2 * HOUR)
        self.assertEqual(self.count(Notice, kind='room_recap_ready'), 1)

    def test_the_call_is_recorded_without_its_text(self):
        self.ended_room()
        self.run_job()
        rows = db.session.scalars(sa.select(GeminiCall)).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0].feature, rows[0].outcome, rows[0].user_id,
             rows[0].prompt_version),
            ('room_recap', 'ok', self.host.id, 'p2'))

    def test_rooms_that_are_not_over_get_nothing(self):
        self.add_room(status='live')
        self.add_room(status='scheduled')
        self.add_room(status='cancelled')
        counts, upstream = self.run_job()
        self.assertEqual(counts,
                         {'ready': 0, 'unavailable': 0, 'failed': 0})
        self.assertEqual(upstream.prompts, [])
        self.assertEqual(self.count(AudioRoomRecap), 0)

    def test_with_no_key_the_recap_is_unavailable(self):
        self.app.config['GEMINI_API_KEY'] = None
        room = self.ended_room()
        counts, upstream = self.run_job()
        self.assertEqual(counts,
                         {'ready': 0, 'unavailable': 1, 'failed': 0})
        self.assertEqual(upstream.prompts, [])
        row = self.recap_of(room)
        self.assertEqual((row.status, row.summary, self.topics(row)),
                         ('unavailable', None, []))
        self.assertEqual(self.count(GeminiCall), 0)
        self.assertEqual(self.count(Notice, kind='room_recap_ready'), 0)
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        self.assertEqual(self.run_job(now=NOW + 2 * HOUR)[1].prompts, [])
        self.assertEqual(self.recap_of(room).status, 'unavailable')

    def test_a_blank_key_is_no_key(self):
        self.app.config['GEMINI_API_KEY'] = '  '
        room = self.ended_room()
        self.run_job()
        self.assertEqual(self.recap_of(room).status, 'unavailable')

    def test_an_answer_of_the_wrong_shape_is_not_kept(self):
        long_summary = ' '.join(['word'] * 81)
        cases = (
            'not json at all',
            ['a', 'list'],
            {'summary': 'ok'},
            {'topics': ['a']},
            {'summary': 5, 'topics': []},
            {'summary': 'ok', 'topics': 'jazz'},
            {'summary': '', 'topics': []},
            {'summary': long_summary, 'topics': ['a']},
            {'summary': 'ok', 'topics': ['a', 'b', 'c', 'd', 'e', 'f']},
            {'summary': 'ok', 'topics': ['x' * 41]},
            {'summary': 'ok', 'topics': [5]},
            {'summary': 'ok', 'topics': ['']},
            {'summary': 'null\x00byte', 'topics': []},
        )
        for answer in cases:
            with self.subTest(answer=answer):
                room = self.ended_room()
                counts, upstream = self.run_job(Upstream(answer))
                row = self.recap_of(room)
                self.assertEqual(
                    (row.status, row.error, row.summary, self.topics(row)),
                    ('failed', 'bad_schema', None, []))
                self.assertEqual(counts['failed'], 1)
                self.assertEqual(len(upstream.prompts), 2)

    def test_a_repaired_answer_is_kept(self):
        room = self.ended_room()
        counts, upstream = self.run_job(Upstream('oops', ANSWER))
        self.assertEqual(counts['ready'], 1)
        self.assertEqual(len(upstream.prompts), 2)
        self.assertEqual(self.recap_of(room).summary, ANSWER['summary'])

    def test_a_repaired_answer_without_the_link_is_kept(self):
        room = self.ended_room()
        linked = {'summary': 'A fine talk.',
                  'topics': ['https://example.test/x']}
        counts, upstream = self.run_job(Upstream(linked, ANSWER))
        self.assertEqual(counts['ready'], 1)
        self.assertEqual(len(upstream.prompts), 2)
        self.assertEqual(self.recap_of(room).summary, ANSWER['summary'])

    def test_a_topic_that_points_elsewhere_fails_the_answer(self):
        cases = (
            {'summary': 'A fine talk.', 'topics': ['example.com']},
            {'summary': 'A fine talk.', 'topics': ['https://x.test']},
            {'summary': 'A fine talk.', 'topics': ['a@b']},
            {'summary': 'A fine talk.', 'topics': ['@someone']},
            {'summary': 'A fine talk.', 'topics': ['jazz', 'www.jazz.net']},
            {'summary': 'See www.example for more.',
             'topics': ['www.jazz.net']},
        )
        for answer in cases:
            with self.subTest(answer=answer):
                room = self.ended_room()
                answer = dict({'topics': []}, **answer)
                counts, upstream = self.run_job(Upstream(answer))
                row = self.recap_of(room)
                self.assertEqual(
                    (row.status, row.error, row.summary, self.topics(row)),
                    ('failed', 'bad_schema', None, []))
                self.assertEqual(len(upstream.prompts), 2)

    def test_a_summary_that_points_elsewhere_is_dropped_and_topics_kept(self):
        summaries = (
            'Details at https://example.com/page today.',
            'See HTTP://EXAMPLE.TEST for more.',
            'See www.example for more.',
            'Visit example.com after the show.',
            'Visit sub.example.co.uk after the show.',
            'Visit example\u200b.com after the show.',
            'Visit exam\u2060ple.org after the show.',
            'Write to someone@example.com about it.',
            'Thanks to @someone for the talk.',
            'Ask me @ the door.',
            'They compared ASP.NET with Last.fm.',
            'Amazon.com sells a lot of records.',
        )
        for summary in summaries:
            with self.subTest(summary=summary):
                room = self.ended_room()
                answer = {'summary': summary, 'topics': ['jazz', 'records']}
                counts, upstream = self.run_job(Upstream(answer))
                row = self.recap_of(room)
                self.assertEqual(
                    (row.status, row.error, row.summary, self.topics(row)),
                    ('ready', None, None, ['jazz', 'records']))
                self.assertEqual(
                    counts, {'ready': 1, 'unavailable': 0, 'failed': 0})
                self.assertEqual(len(upstream.prompts), 1)

    def test_a_recap_with_topics_and_no_summary_is_shown_and_told(self):
        room = self.ended_room()
        answer = {'summary': 'Visit Last.fm today.', 'topics': ['jazz']}
        self.run_job(Upstream(answer))
        self.assertEqual(self.count(Notice, kind='room_recap_ready'), 1)
        self.assertEqual(recap.get_recap(self.dave, room.id),
                         {'status': 'ready', 'summary': None,
                          'topics': ['jazz'], 'post_id': None,
                          'generated_at': NOW + HOUR})

    def test_a_link_summary_with_no_topics_is_ready_and_empty(self):
        room = self.ended_room()
        answer = {'summary': 'Visit Amazon.com today.', 'topics': []}
        counts, upstream = self.run_job(Upstream(answer))
        row = self.recap_of(room)
        self.assertEqual(
            (row.status, row.error, row.summary, self.topics(row)),
            ('ready', None, None, []))
        self.assertEqual(counts['ready'], 1)
        self.assertEqual(len(upstream.prompts), 1)
        self.assertEqual(self.count(Notice, kind='room_recap_ready'), 0)

    def test_validate_drops_only_a_summary_that_points_elsewhere(self):
        self.assertEqual(
            recap.validate({'summary': 'Visit Last.fm today.',
                            'topics': ['jazz']}), (None, ['jazz']))
        self.assertEqual(recap.validate(ANSWER),
                         (ANSWER['summary'], ANSWER['topics']))
        for answer in ({'summary': 'Fine.', 'topics': ['Amazon.com']},
                       {'summary': 'Visit Last.fm today.',
                        'topics': ['a@b']},
                       {'summary': '', 'topics': ['jazz']}):
            with self.subTest(answer=answer):
                with self.assertRaises(ValueError):
                    recap.validate(answer)

    def test_ordinary_text_with_dots_is_kept(self):
        answer = {'summary': 'They met at 5 p.m. and talked about e.g. '
                  'Node.js, README.md and the U.S. charts. It went well.',
                  'topics': ['jazz.', 'rock n roll']}
        room = self.ended_room()
        self.assertEqual(self.run_job(Upstream(answer))[0]['ready'], 1)
        self.assertEqual(self.recap_of(room).summary, answer['summary'])

    def test_the_limits_are_inclusive(self):
        answer = {'summary': ' '.join(['word'] * 80),
                  'topics': ['a', 'b', 'c', 'd', 'x' * 40]}
        room = self.ended_room()
        self.assertEqual(self.run_job(Upstream(answer))[0]['ready'], 1)
        row = self.recap_of(room)
        self.assertEqual(row.summary, answer['summary'])
        self.assertEqual(self.topics(row), answer['topics'])

    def test_whitespace_is_tidied_and_repeated_topics_dropped(self):
        answer = {'summary': ' two\n lines\t here ',
                  'topics': [' Jazz ', 'jazz', 'records  old']}
        room = self.ended_room()
        self.run_job(Upstream(answer))
        row = self.recap_of(room)
        self.assertEqual(row.summary, 'two lines here')
        self.assertEqual(self.topics(row), ['Jazz', 'records old'])


class RecapRetryTests(RecapCase):
    START = NOW + HOUR

    def attempt(self, upstream, minutes):
        return self.run_job(upstream, now=self.START + minutes * MINUTE)

    def test_a_call_that_fails_leaves_the_room_pending(self):
        room = self.ended_room()
        counts, upstream = self.attempt(Upstream(status=500), 0)
        self.assertEqual(counts,
                         {'ready': 0, 'unavailable': 0, 'failed': 0})
        row = self.recap_of(room)
        self.assertEqual(
            (row.status, row.error, row.attempts, row.summary,
             row.generated_at),
            ('pending', 'http_error', 1, None, self.START))
        self.assertEqual(len(upstream.prompts), 1)
        self.assertEqual(self.count(Notice, kind='room_recap_ready'), 0)
        self.assertEqual(recap.get_recap(self.dave, room.id),
                         {'status': 'pending', 'summary': None,
                          'topics': [], 'post_id': None,
                          'generated_at': None})

    def test_it_is_tried_again_after_attempts_times_5_minutes(self):
        room = self.ended_room()
        self.attempt(Upstream(status=500), 0)
        for minutes in (1, 4):
            self.assertEqual(self.attempt(Upstream(), minutes)[1].prompts, [])
        upstream = self.attempt(Upstream(status=500), 5)[1]
        self.assertEqual(len(upstream.prompts), 1)
        row = self.recap_of(room)
        self.assertEqual((row.status, row.attempts), ('pending', 2))
        for minutes in (6, 14):
            self.assertEqual(self.attempt(Upstream(), minutes)[1].prompts, [])
        with self.assertLogs(self.app.logger, 'WARNING') as logs:
            counts, upstream = self.attempt(Upstream(status=500), 15)
        self.assertEqual(len(upstream.prompts), 1)
        self.assertEqual(counts,
                         {'ready': 0, 'unavailable': 0, 'failed': 1})
        row = self.recap_of(room)
        self.assertEqual((row.status, row.error, row.attempts),
                         ('failed', 'http_error', 3))
        self.assertTrue(any(
            f'gave up on room {room.id} after 3 attempts: http_error' in line
            for line in logs.output))
        for minutes in (16, 40, 600):
            self.assertEqual(self.attempt(Upstream(), minutes)[1].prompts, [])
        self.assertEqual(self.recap_of(room).status, 'failed')

    def test_the_wait_counts_from_the_end_of_the_call_not_the_run_start(self):
        room = self.ended_room()
        self.run_job(Upstream(status=500), now=self.START,
                     wall=lambda: self.START + 4 * MINUTE)
        row = self.recap_of(room)
        self.assertEqual((row.status, row.attempts, row.generated_at),
                         ('pending', 1, self.START + 4 * MINUTE))
        for minutes in (5, 8):
            self.assertEqual(self.attempt(Upstream(), minutes)[1].prompts, [])
        counts, upstream = self.run_job(
            Upstream(status=500), now=self.START + 9 * MINUTE,
            wall=lambda: self.START + 12 * MINUTE)
        self.assertEqual(len(upstream.prompts), 1)
        row = self.recap_of(room)
        self.assertEqual((row.status, row.attempts, row.generated_at),
                         ('pending', 2, self.START + 12 * MINUTE))
        for minutes in (13, 21):
            self.assertEqual(self.attempt(Upstream(), minutes)[1].prompts, [])
        counts, upstream = self.attempt(Upstream(), 22)
        self.assertEqual(len(upstream.prompts), 1)
        self.assertEqual(counts['ready'], 1)

    def test_a_retry_that_works_is_kept(self):
        room = self.ended_room()
        self.attempt(Upstream(error=requests.Timeout()), 0)
        self.assertEqual(self.recap_of(room).error, 'timeout')
        counts, upstream = self.attempt(Upstream(), 5)
        self.assertEqual(counts, {'ready': 1, 'unavailable': 0, 'failed': 0})
        row = self.recap_of(room)
        self.assertEqual(
            (row.status, row.summary, row.attempts, row.generated_at,
             row.error),
            ('ready', ANSWER['summary'], 2, self.START + 5 * MINUTE, None))
        self.assertEqual(self.count(Notice, kind='room_recap_ready'), 1)
        self.assertEqual(self.attempt(Upstream(), 30)[1].prompts, [])

    def test_a_call_that_ran_out_of_time_is_retried(self):
        room = self.ended_room()
        self.attempt(Upstream(error=requests.Timeout()), 0)
        row = self.recap_of(room)
        self.assertEqual((row.status, row.error, row.attempts),
                         ('pending', 'timeout', 1))

    def test_an_answer_that_cannot_be_read_is_retried(self):
        room = self.ended_room()
        self.attempt(Upstream('   '), 0)
        row = self.recap_of(room)
        self.assertEqual((row.status, row.error, row.attempts),
                         ('pending', 'bad_body', 1))
        self.assertEqual(self.attempt(Upstream(), 5)[0]['ready'], 1)

    def test_a_wrong_shape_after_the_repair_is_final_at_once(self):
        room = self.ended_room()
        counts, upstream = self.attempt(Upstream('nope'), 0)
        self.assertEqual(counts,
                         {'ready': 0, 'unavailable': 0, 'failed': 1})
        self.assertEqual(len(upstream.prompts), 2)
        row = self.recap_of(room)
        self.assertEqual((row.status, row.error, row.attempts),
                         ('failed', 'bad_schema', 1))
        self.assertEqual(self.attempt(Upstream(), 30)[1].prompts, [])

    def test_a_run_that_died_is_retried_like_a_failed_call(self):
        room = self.ended_room()
        recap_id, attempt = recap.take(room.id, self.START)
        self.assertEqual((recap_id, attempt),
                         (self.recap_of(room).id, 1))
        self.assertEqual(self.attempt(Upstream(), 4)[1].prompts, [])
        counts, upstream = self.attempt(Upstream(), 5)
        self.assertEqual(counts, {'ready': 1, 'unavailable': 0, 'failed': 0})
        self.assertEqual(self.recap_of(room).attempts, 2)

    def test_a_third_attempt_that_never_ended_is_failed_by_a_later_run(self):
        room = self.ended_room()
        row = recap.ensure_recap(room.id, self.START)
        row.attempts = recap.MAX_ATTEMPTS
        row.generated_at = self.START
        db.session.commit()
        for minutes in (5, 14):
            counts, upstream = self.attempt(Upstream(), minutes)
            self.assertEqual(counts['failed'], 0)
            self.assertEqual(upstream.prompts, [])
            self.assertEqual(self.recap_of(room).status, 'pending')
        with self.assertLogs(self.app.logger, 'WARNING'):
            counts, upstream = self.attempt(Upstream(), 15)
        self.assertEqual(counts['failed'], 1)
        self.assertEqual(upstream.prompts, [])
        row = self.recap_of(room)
        self.assertEqual((row.status, row.error), ('failed', 'interrupted'))
        self.assertEqual(self.attempt(Upstream(), 60)[0]['failed'], 0)

    def test_an_attempt_is_taken_by_one_run_only(self):
        room = self.ended_room()
        first = recap.take(room.id, self.START)
        self.assertIsNotNone(first)
        self.assertIsNone(recap.take(room.id, self.START))
        self.assertIsNone(recap.take(room.id, self.START + 4 * MINUTE))
        second = recap.take(room.id, self.START + 5 * MINUTE)
        self.assertEqual(second[1], 2)
        self.assertIsNone(recap.take(room.id, self.START + 5 * MINUTE))

    def test_a_row_another_run_took_after_it_was_read_is_not_taken(self):
        room = self.ended_room()
        recap_id = recap.take(room.id, self.START)[0]
        stale = mock.Mock(id=recap_id, attempts=0, status='pending',
                          generated_at=None)
        with mock.patch.object(recap, 'ensure_recap', return_value=stale):
            self.assertIsNone(recap.take(room.id, self.START))
        self.assertEqual(self.recap_of(room).attempts, 1)

    def test_a_call_is_made_with_no_transaction_open(self):
        self.ended_room()
        upstream = self.run_job()[1]
        self.assertEqual(upstream.transactions, [False])

    def test_the_repair_call_has_no_transaction_open_either(self):
        self.ended_room()
        upstream = self.run_job(Upstream('oops', ANSWER))[1]
        self.assertEqual(upstream.transactions, [False, False])


class RecapQuotaTests(RecapCase):
    def test_the_caps_are_20_for_a_host_and_500_for_all(self):
        self.assertEqual(
            (recap.HOST_CALLS_PER_DAY, recap.CALLS_PER_DAY), (20, 500))

    def test_a_call_is_counted_for_its_host_and_for_all(self):
        self.ended_room()
        self.run_job()
        self.assertEqual(usage.used('room_recap', self.host.id, 'day'), 1)
        self.assertEqual(usage.used('room_recap', 0, 'day'), 1)

    def test_a_host_has_a_cap_of_calls_a_day(self):
        with mock.patch.object(recap, 'HOST_CALLS_PER_DAY', 2):
            rooms = [self.ended_room() for _ in range(3)]
            other = self.ended_room(host=self.dave)
            counts, upstream = self.run_job()
        self.assertEqual(counts, {'ready': 3, 'unavailable': 1, 'failed': 0})
        self.assertEqual(len(upstream.prompts), 3)
        row = self.recap_of(rooms[2])
        self.assertEqual((row.status, row.error, row.summary),
                         ('unavailable', 'quota', None))
        self.assertEqual(self.recap_of(other).status, 'ready')
        self.assertEqual(self.count(Notice, kind='room_recap_ready',
                                    user_id=self.host.id), 2)

    def test_all_hosts_share_a_cap_of_calls_a_day(self):
        erin = self.add_user('erin')
        with mock.patch.object(recap, 'CALLS_PER_DAY', 2):
            rooms = [self.ended_room(host=host)
                     for host in (self.host, self.dave, erin)]
            counts, upstream = self.run_job()
        self.assertEqual(counts, {'ready': 2, 'unavailable': 1, 'failed': 0})
        self.assertEqual(len(upstream.prompts), 2)
        self.assertEqual(self.recap_of(rooms[2]).error, 'quota')

    def test_a_spent_global_cap_takes_nothing_from_the_hosts_day(self):
        with mock.patch.object(recap, 'CALLS_PER_DAY', 1):
            self.ended_room()
            second = self.ended_room()
            counts, upstream = self.run_job()
        self.assertEqual(counts, {'ready': 1, 'unavailable': 1, 'failed': 0})
        self.assertEqual(len(upstream.prompts), 1)
        self.assertEqual(self.recap_of(second).error, 'quota')
        self.assertEqual(usage.used('room_recap', 0, 'day'), 1)
        self.assertEqual(usage.used('room_recap', self.host.id, 'day'), 1)

    def test_a_retry_reserves_a_call_again(self):
        room = self.ended_room()
        with mock.patch.object(recap, 'HOST_CALLS_PER_DAY', 1):
            self.run_job(Upstream(status=500), now=NOW + HOUR)
            self.assertEqual(self.recap_of(room).status, 'pending')
            counts, upstream = self.run_job(now=NOW + HOUR + 5 * MINUTE)
        self.assertEqual(upstream.prompts, [])
        self.assertEqual(counts['unavailable'], 1)
        row = self.recap_of(room)
        self.assertEqual((row.status, row.error, row.attempts),
                         ('unavailable', 'quota', 2))

    def test_a_room_that_makes_no_call_reserves_nothing(self):
        self.app.config['GEMINI_API_KEY'] = None
        self.ended_room()
        self.run_job()
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        self.ended_room(CHAT[:2])
        self.run_job()
        self.assertEqual(self.count(UsageCounter), 0)


class RecapNameTests(RecapCase):
    def kept(self, answer, **options):
        room = self.ended_room(**options)
        self.run_job(Upstream(answer))
        row = self.recap_of(room)
        self.assertEqual(row.status, 'ready')
        return row.summary, self.topics(row)

    def test_a_handle_names_a_user_whoever_it_is(self):
        self.assertTrue(recap.names_a_user('Thanks to @someone.', []))
        self.assertFalse(recap.names_a_user('Thanks to someone.', []))

    def test_a_summary_with_the_username_of_a_member_is_dropped(self):
        for name in ('bob', 'Bob', 'BOB', 'carol', 'host'):
            with self.subTest(name=name):
                answer = {'summary': f'Then {name} spoke about jazz.',
                          'topics': ['jazz']}
                self.assertEqual(self.kept(answer), (None, ['jazz']))

    def test_a_user_who_left_the_room_is_a_user_of_it(self):
        room = self.live_room(self.bob, self.carol)
        service.join_room(self.dave, room.id, now=NOW)
        self.say(self.bob, room, 'hello there')
        self.say(self.carol, room, 'good evening')
        self.say(self.dave, room, 'hello')
        service.leave_room(self.dave, room.id, now=NOW)
        service.end_room(self.host, room.id, now=NOW + HOUR)
        self.run_job(Upstream({'summary': 'Dave said hello.',
                               'topics': []}))
        self.assertIsNone(self.recap_of(room).summary)

    def test_a_name_is_matched_as_a_whole_word_only(self):
        answer = {'summary': 'The carolina records and the hostile crowd.',
                  'topics': ['bobsled']}
        self.assertEqual(self.kept(answer),
                         (answer['summary'], ['bobsled']))

    def test_the_name_of_someone_who_was_not_there_is_no_reason(self):
        self.add_user('erin')
        answer = {'summary': 'Erin would have liked it.',
                  'topics': ['erin']}
        self.assertEqual(self.kept(answer), (answer['summary'], ['erin']))

    def test_a_topic_that_names_a_user_is_dropped_alone(self):
        answer = {'summary': ANSWER['summary'],
                  'topics': ['jazz', 'bob fans', 'x carol', 'records']}
        self.assertEqual(self.kept(answer),
                         (ANSWER['summary'], ['jazz', 'records']))

    def test_the_host_is_told_only_when_there_is_something_to_show(self):
        room = self.ended_room()
        self.run_job(Upstream({'summary': 'Bob spoke.', 'topics': ['bob']}))
        row = self.recap_of(room)
        self.assertEqual((row.status, row.summary, self.topics(row)),
                         ('ready', None, []))
        self.assertEqual(self.count(Notice, kind='room_recap_ready'), 0)


class RecapRunTests(RecapCase):
    def test_a_room_is_taken_by_one_run_only(self):
        room = self.ended_room()
        first = recap.take(room.id, NOW)
        self.assertEqual(first, (self.recap_of(room).id, 1))
        self.assertIsNone(recap.take(room.id, NOW))
        self.assertEqual(self.count(AudioRoomRecap), 1)

    def test_a_room_whose_recap_was_taken_is_not_taken_by_the_job(self):
        room = self.ended_room()
        recap.take(room.id, NOW)
        counts, upstream = self.run_job(now=NOW + MINUTE)
        self.assertEqual(upstream.prompts, [])
        self.assertEqual(counts['failed'], 0)
        self.assertEqual(self.recap_of(room).status, 'pending')

    def test_a_row_nobody_took_is_written(self):
        room = self.ended_room()
        recap.ensure_recap(room.id, NOW - DAY)
        db.session.commit()
        counts, upstream = self.run_job()
        self.assertEqual(counts['ready'], 1)
        self.assertEqual(self.recap_of(room).status, 'ready')

    def test_a_room_that_raises_is_counted_and_the_others_go_on(self):
        first = self.ended_room()
        second = self.ended_room()
        real = recap.chat_lines

        def chat_lines(room_id):
            if room_id == first.id:
                raise RuntimeError('boom')
            return real(room_id)

        with mock.patch.object(recap, 'chat_lines', chat_lines):
            with self.assertLogs(self.app.logger, 'ERROR') as logs:
                counts, upstream = self.run_job()
        self.assertEqual(counts, {'ready': 1, 'unavailable': 0, 'failed': 1})
        self.assertEqual(self.recap_of(second).status, 'ready')
        self.assertEqual(self.recap_of(first).status, 'pending')
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('boom', logs.output[0])
        counts, upstream = self.run_job(now=NOW + HOUR + 5 * MINUTE)
        self.assertEqual(counts['ready'], 1)
        self.assertEqual(self.recap_of(first).status, 'ready')

    def test_a_run_takes_a_limited_number_of_rooms(self):
        rooms = [self.ended_room() for _ in range(3)]
        with mock.patch.object(recap, 'RECAP_BATCH', 2):
            self.assertEqual(self.run_job()[0]['ready'], 2)
            self.assertEqual(self.run_job()[0]['ready'], 1)
            self.assertEqual(self.run_job()[0]['ready'], 0)
        self.assertEqual(
            [self.recap_of(room).status for room in rooms], ['ready'] * 3)

    def test_a_run_stops_when_its_time_is_up(self):
        room = self.ended_room()
        clock = itertools.chain([0], itertools.repeat(10 ** 6))
        counts, upstream = self.run_job(clock=lambda: next(clock))
        self.assertEqual(counts['ready'], 0)
        self.assertEqual(upstream.prompts, [])
        self.assertIsNone(self.recap_of(room))
        self.assertEqual(self.run_job()[0]['ready'], 1)

    def test_it_is_registered_under_its_name(self):
        from app import jobs
        self.assertIn('room_recaps', jobs.list_jobs())
        self.ended_room()
        with mock.patch(POST_TARGET, Upstream()):
            self.assertEqual(jobs.run_job('room_recaps', NOW + HOUR),
                             {'ready': 1, 'unavailable': 0, 'failed': 0})


class RecapViewTests(RecapCase):
    def test_a_room_the_job_has_not_reached_is_pending(self):
        room = self.ended_room()
        self.assertEqual(recap.get_recap(self.dave, room.id),
                         {'status': 'pending', 'summary': None,
                          'topics': [], 'post_id': None,
                          'generated_at': None})

    def test_a_written_recap_is_shown(self):
        room = self.ended_room()
        self.run_job()
        view = recap.get_recap(self.dave, room.id)
        self.assertEqual(
            (view['status'], view['summary'], view['topics']),
            ('ready', ANSWER['summary'], ANSWER['topics']))

    def test_only_an_ended_room_has_one(self):
        live = self.live_room()
        error = self.refused(409, recap.get_recap, self.dave, live.id)
        self.assertIn('live', self.text(error))

    def test_a_room_the_user_cannot_see_is_a_404(self):
        private = self.live_room(audience='followers')
        service.end_room(self.host, private.id, now=NOW)
        self.refused(404, recap.get_recap, self.dave, private.id)
        for room_id in UNKNOWN_IDS:
            self.refused(404, recap.get_recap, self.dave, room_id)


class PostRecapTests(RecapCase):
    def setUp(self):
        super().setUp()
        self.room = self.ended_room()
        self.run_job()
        self.url = f'{BASE_URL}/live/{self.room.id}'

    def post(self, text=None, user=None, room=None, base_url=BASE_URL):
        return recap.post_recap(user or self.host, (room or self.room).id,
                                base_url, text)

    def test_the_host_posts_their_own_text_with_the_page_address(self):
        post = self.post('What a night of jazz')
        self.assertEqual(post.body, f'What a night of jazz {self.url}')
        self.assertEqual(post.user_id, self.host.id)
        self.assertEqual(self.recap_of(self.room).post_id, post.id)

    def test_the_address_is_on_the_base_url_whatever_its_ending(self):
        self.assertEqual(
            self.post('Recap', base_url='http://localhost:5000/').body,
            f'Recap http://localhost:5000/live/{self.room.id}')

    def test_without_a_text_the_title_is_used_not_the_summary(self):
        self.assertEqual(self.recap_of(self.room).status, 'ready')
        self.assertTrue(self.recap_of(self.room).summary)
        self.assertEqual(self.post().body, f'Recap: Rooftop talk {self.url}')

    def test_the_text_is_never_made_from_the_chat(self):
        other = self.ended_room(['buy my pills at pills.example', 'ok', 'hi'])
        self.run_job()
        body = self.post(room=other).body
        self.assertEqual(
            body, f'Recap: Rooftop talk {BASE_URL}/live/{other.id}')
        self.assertNotIn('pills', body)

    def test_a_long_title_falls_back_to_the_title_alone(self):
        room = self.ended_room()
        room.title = 'T' * 80
        db.session.commit()
        self.run_job()
        suffix = '/live/%d' % room.id
        base = 'https://' + 'a' * (56 - len('https://') - len(suffix))
        url = base + suffix
        self.assertEqual(len(url), 56)
        self.assertEqual(self.post(room=room, base_url=base).body,
                         '%s %s' % ('T' * 80, url))

    def test_a_room_for_followers_only_has_no_text_made_for_it(self):
        private = self.live_room(audience='followers')
        service.end_room(self.host, private.id, now=NOW + HOUR)
        self.run_job()
        self.refused(400, self.post, None, room=private)
        self.assertEqual(self.count(Post), 0)
        url = f'{BASE_URL}/live/{private.id}'
        self.assertEqual(self.post('Come and hear', room=private).body,
                         f'Come and hear {url}')

    def test_a_recap_that_is_not_settled_is_a_409(self):
        waiting = self.ended_room()
        error = self.refused(409, self.post, 'Hi', room=waiting)
        self.assertIn('not settled', self.text(error))
        self.assertEqual(self.count(AudioRoomRecap, room_id=waiting.id), 0)
        recap.ensure_recap(waiting.id, NOW)
        db.session.commit()
        self.assertEqual(self.recap_of(waiting).status, 'pending')
        self.refused(409, self.post, 'Hi', room=waiting)
        self.assertEqual(self.count(Post), 0)
        self.run_job()
        self.assertEqual(self.post('Hi', room=waiting).user_id, self.host.id)

    def test_a_recap_that_is_waiting_for_a_retry_is_a_409(self):
        waiting = self.ended_room()
        self.run_job(Upstream(status=500))
        self.assertEqual(self.recap_of(waiting).status, 'pending')
        self.refused(409, self.post, 'Hi', room=waiting)

    def test_a_failed_recap_can_be_posted_about(self):
        failed = self.ended_room()
        self.run_job(Upstream('nope'))
        self.assertEqual(self.recap_of(failed).status, 'failed')
        self.assertEqual(self.post('By hand', room=failed).user_id,
                         self.host.id)

    def test_with_no_key_the_host_can_still_post(self):
        self.app.config['GEMINI_API_KEY'] = None
        other = self.ended_room()
        self.run_job()
        self.assertEqual(self.recap_of(other).status, 'unavailable')
        self.assertEqual(
            self.post('By hand', room=other).body,
            f'By hand {BASE_URL}/live/{other.id}')

    def test_a_room_with_no_summary_can_be_posted_about(self):
        other = self.ended_room(CHAT[:1])
        self.run_job()
        self.assertEqual(self.recap_of(other).error, 'few_lines')
        self.assertEqual(
            self.post(room=other).body,
            f'Recap: Rooftop talk {BASE_URL}/live/{other.id}')

    def test_a_post_is_at_most_140_characters(self):
        budget = 140 - len(self.url) - 1
        self.assertEqual(len(self.post('x' * budget).body), 140)
        other = self.ended_room()
        self.run_job()
        url = f'{BASE_URL}/live/{other.id}'
        error = self.refused(400, self.post, 'x' * (140 - len(url)),
                             room=other)
        self.assertIn(str(140 - len(url) - 1), self.text(error))
        self.assertLessEqual(len(self.post('y', room=other).body), 140)

    def test_a_text_that_is_not_text_is_a_400(self):
        for text in ('', '   ', 5, ['x'], 'null\x00byte'):
            self.refused(400, self.post, text)
        self.assertEqual(self.count(Post), 0)

    def test_an_address_too_long_for_any_text_is_a_400(self):
        base = 'https://' + 'a' * 130 + '.test'
        self.refused(400, self.post, None, base_url=base)
        self.refused(400, self.post, 'x', base_url=base)

    def test_a_room_is_posted_about_once(self):
        self.post('First')
        self.refused(409, self.post, 'Second')
        self.assertEqual(self.count(Post), 1)

    def test_only_the_host_can(self):
        for user in (self.bob, self.carol):
            self.refused(403, self.post, 'Hi', user)
        self.assertEqual(self.count(Post), 0)

    def test_a_room_that_is_not_over_is_a_409(self):
        live = self.live_room()
        error = self.refused(409, self.post, 'Hi', room=live)
        self.assertIn('live', self.text(error))
        cancelled = self.add_room(status='cancelled')
        self.refused(409, self.post, 'Hi', room=cancelled)

    def test_a_user_who_cannot_post_gets_a_403(self):
        self.host.posting_blocked_until = utcnow() + DAY
        db.session.commit()
        self.refused(403, self.post, 'Hi')
        self.assertEqual(self.count(Post), 0)

    def test_a_room_the_user_cannot_see_is_a_404(self):
        private = self.live_room(audience='followers')
        service.end_room(self.host, private.id, now=NOW)
        self.refused(404, self.post, 'Hi', self.dave, private)
        for room_id in UNKNOWN_IDS:
            self.refused(404, recap.post_recap, self.host, room_id,
                         BASE_URL, 'Hi')


class ApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        self.ids = {}
        self.tokens = {}
        with self.app.app_context():
            db.create_all()
        for name in ('host', 'bob', 'carol', 'dave'):
            self.add_user(name)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def add_user(self, name):
        with self.app.app_context():
            user = User(username=name, email=f'{name}@example.com')
            db.session.add(user)
            db.session.commit()
            self.ids[name] = user.id
            self.tokens[name] = user.get_token()
            db.session.commit()

    def send(self, method, url, user=None, headers=None, **kwargs):
        headers = dict(headers or {})
        if user is not None:
            headers['Authorization'] = f'Bearer {self.tokens[user]}'
        return getattr(self.client, method)(url, headers=headers, **kwargs)

    def start(self, *joiners):
        response = self.send('post', '/api/audio-rooms', 'host', json={
            'title': 'Rooftop talk', 'start_now': True})
        self.assertEqual(response.status_code, 201, response.get_json())
        room_id = response.get_json()['id']
        for name in joiners:
            self.act(room_id, 'join', name)
        return room_id

    def act(self, room_id, action, user, status=200, **body):
        response = self.send(
            'post', f'/api/audio-rooms/{room_id}/{action}', user,
            json=body or None)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def say(self, room_id, user, body, status=201):
        response = self.send('post', f'/api/audio-rooms/{room_id}/chat',
                             user, json={'body': body})
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def count(self, model, **filters):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model).where(
                    *(getattr(model, name) == value
                      for name, value in filters.items())))


class ChatApiTests(ApiCase):
    def test_every_route_wants_a_token(self):
        for method, url in (
                ('get', '/api/audio-rooms/1/chat'),
                ('post', '/api/audio-rooms/1/chat'),
                ('delete', '/api/audio-rooms/1/chat/1'),
                ('get', '/api/audio-rooms/1/signal'),
                ('post', '/api/audio-rooms/1/signal'),
                ('get', '/api/audio-rooms/1/recap'),
                ('post', '/api/audio-rooms/1/recap-post')):
            self.assertEqual(self.send(method, url).status_code, 401, url)

    def test_a_member_posts_and_everyone_reads(self):
        room_id = self.start('bob')
        line = self.say(room_id, 'bob', '  hello  ')
        self.assertEqual(set(line), {'id', 'user', 'body', 'created_at'})
        self.assertEqual(line['user'], {'id': self.ids['bob'],
                                        'username': 'bob'})
        self.assertEqual(line['body'], 'hello')
        self.assertTrue(line['created_at'].endswith('+00:00'))
        listed = self.send('get', f'/api/audio-rooms/{room_id}/chat',
                           'host').get_json()
        self.assertEqual(listed, {'items': [line], 'last_id': line['id']})

    def test_the_chat_is_read_by_id(self):
        room_id = self.start('bob', 'carol')
        first = self.say(room_id, 'bob', 'one')
        second = self.say(room_id, 'carol', 'two')
        url = f'/api/audio-rooms/{room_id}/chat'
        after = self.send('get', url + f'?since={first["id"]}',
                          'host').get_json()
        self.assertEqual(after['items'], [second])
        self.assertEqual(after['last_id'], second['id'])
        empty = self.send('get', url + f'?since={second["id"]}',
                          'host').get_json()
        self.assertEqual(empty, {'items': [], 'last_id': second['id']})
        limited = self.send('get', url + '?limit=1', 'host').get_json()
        self.assertEqual(limited['items'], [second])

    def test_last_id_is_never_a_number_no_line_had(self):
        room_id = self.start('bob')
        url = f'/api/audio-rooms/{room_id}/chat?since=' + '9' * 19
        self.assertEqual(self.send('get', url, 'host').get_json(),
                         {'items': [], 'last_id': 0})
        line = self.say(room_id, 'bob', 'hi')
        self.assertEqual(self.send('get', url, 'host').get_json(),
                         {'items': [], 'last_id': line['id']})

    def test_a_since_or_limit_that_is_not_a_number_is_a_400(self):
        room_id = self.start()
        for query in ('since=abc', 'since=-1', 'since=1.5', 'since=',
                      'limit=x', 'since=' + '9' * 20):
            response = self.send(
                'get', f'/api/audio-rooms/{room_id}/chat?{query}', 'host')
            self.assertEqual(response.status_code, 400, query)

    def test_a_line_over_280_characters_is_a_400(self):
        room_id = self.start('bob')
        response = self.send('post', f'/api/audio-rooms/{room_id}/chat',
                             'bob', json={'body': 'x' * 281})
        self.assertEqual(response.status_code, 400)
        self.assertIn('280', response.get_json()['message'])
        self.say(room_id, 'bob', 'x' * 280)

    def test_a_body_that_is_not_an_object_is_a_400(self):
        room_id = self.start('bob')
        url = f'/api/audio-rooms/{room_id}/chat'
        for kwargs in ({}, {'json': ['hi']}, {'json': {'text': 'hi'}},
                       {'data': '[' * 5000,
                        'content_type': 'application/json'}):
            self.assertEqual(
                self.send('post', url, 'bob', **kwargs).status_code, 400)

    def test_the_second_line_within_5_seconds_is_a_429_with_retry_after(self):
        room_id = self.start('bob')
        self.say(room_id, 'bob', 'first')
        response = self.send('post', f'/api/audio-rooms/{room_id}/chat',
                             'bob', json={'body': 'second'})
        self.assertEqual(response.status_code, 429)
        self.assertIn(int(response.headers['Retry-After']), range(1, 6))
        self.assertEqual(response.get_json()['error'], 'Too Many Requests')
        self.assertEqual(self.count(AudioRoomChat), 1)

    def test_who_may_post_and_when(self):
        room_id = self.start()
        self.say(room_id, 'dave', 'hi', 403)
        self.act(room_id, 'join', 'bob')
        self.say(room_id, 'bob', 'hi')
        self.act(room_id, 'end', 'host')
        self.say(room_id, 'carol', 'hi', 409)
        self.say(room_id, 'bob', 'again', 409)

    def test_staff_delete_a_line(self):
        room_id = self.start('bob', 'carol')
        line = self.say(room_id, 'bob', 'rude')
        url = f'/api/audio-rooms/{room_id}/chat/{line["id"]}'
        self.assertEqual(self.send('delete', url, 'carol').status_code, 403)
        response = self.send('delete', url, 'host')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'id': line['id'], 'deleted': True})
        self.assertEqual(self.send('delete', url, 'host').status_code, 200)
        listed = self.send('get', f'/api/audio-rooms/{room_id}/chat',
                           'carol').get_json()
        self.assertEqual(listed['items'], [])
        self.assertEqual(self.send(
            'delete', f'/api/audio-rooms/{room_id}/chat/{line["id"] + 9}',
            'host').status_code, 404)

    def test_ids_that_cannot_match_a_row_are_a_404(self):
        room_id = self.start('bob')
        for big in (0, 2 ** 63):
            for method, url, kwargs in (
                    ('get', f'/api/audio-rooms/{big}/chat', {}),
                    ('post', f'/api/audio-rooms/{big}/chat',
                     {'json': {'body': 'hi'}}),
                    ('delete', f'/api/audio-rooms/{big}/chat/1', {}),
                    ('delete', f'/api/audio-rooms/{room_id}/chat/{big}', {}),
                    ('get', f'/api/audio-rooms/{big}/signal', {}),
                    ('post', f'/api/audio-rooms/{big}/signal',
                     {'json': {'kind': 'offer', 'payload': {}}}),
                    ('get', f'/api/audio-rooms/{big}/recap', {}),
                    ('post', f'/api/audio-rooms/{big}/recap-post', {})):
                response = self.send(method, url, 'host', **kwargs)
                self.assertEqual(response.status_code, 404, (method, url))


class SignalApiTests(ApiCase):
    def poll(self, room_id, user, since=0, status=200, **kwargs):
        response = self.send(
            'get', f'/api/audio-rooms/{room_id}/signal?since={since}', user,
            **kwargs)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def relay(self, room_id, user, status=201, **body):
        headers = body.pop('headers', None)
        response = self.send(
            'post', f'/api/audio-rooms/{room_id}/signal', user,
            headers=headers, json=body)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def test_a_member_gets_a_token_that_is_theirs_alone(self):
        room_id = self.start('bob', 'carol')
        bob = self.poll(room_id, 'bob')
        self.assertEqual(self.poll(room_id, 'bob')['token'], bob['token'])
        self.assertNotEqual(self.poll(room_id, 'carol')['token'],
                            bob['token'])
        self.assertEqual(bob['items'], [])
        self.assertEqual(bob['last_id'], 0)

    def test_an_offer_reaches_the_member_it_is_for(self):
        room_id = self.start('bob', 'carol')
        token = self.poll(room_id, 'bob')['token']
        sent = self.relay(
            room_id, 'bob', kind='offer',
            payload={'type': 'offer', 'sdp': 'v=0'},
            to_user_id=self.ids['carol'],
            headers={'X-Room-Token': token})
        self.assertEqual(
            set(sent), {'id', 'from_user_id', 'to_user_id', 'kind',
                        'payload', 'created_at'})
        got = self.poll(room_id, 'carol')
        self.assertEqual(got['items'], [sent])
        self.assertEqual(got['last_id'], sent['id'])
        self.assertEqual(self.poll(room_id, 'carol', sent['id'])['items'], [])
        self.assertEqual(self.poll(room_id, 'bob')['items'], [])
        self.assertEqual(self.poll(room_id, 'host')['items'], [])

    def test_the_token_can_travel_in_the_body(self):
        room_id = self.start('bob')
        token = self.poll(room_id, 'bob')['token']
        self.relay(room_id, 'bob', kind='candidate', payload={'c': 1},
                   token=token)
        wrong = 'not-a-join-token'
        self.relay(room_id, 'bob', status=403, kind='candidate',
                   payload={'c': 1}, token=wrong)

    def test_a_token_that_is_not_the_callers_is_a_403(self):
        room_id = self.start('bob', 'carol')
        carols = self.poll(room_id, 'carol')['token']
        self.relay(room_id, 'bob', status=403, kind='answer', payload={},
                   headers={'X-Room-Token': carols})
        self.poll(room_id, 'bob', status=403,
                  headers={'X-Room-Token': carols})

    def test_nothing_works_once_the_room_has_ended(self):
        room_id = self.start('bob', 'carol')
        token = self.poll(room_id, 'bob')['token']
        self.act(room_id, 'end', 'host')
        header = {'X-Room-Token': token}
        self.relay(room_id, 'bob', status=403, kind='offer', payload={},
                   headers=header)
        self.poll(room_id, 'bob', status=403, headers=header)
        self.poll(room_id, 'bob', status=403)
        self.poll(room_id, 'host', status=403)

    def test_who_may_signal(self):
        room_id = self.start('bob')
        self.poll(room_id, 'dave', status=403)
        self.relay(room_id, 'dave', status=403, kind='offer', payload={})
        scheduled = self.send('post', '/api/audio-rooms', 'host', json={
            'title': 'Later', 'starts_at': (utcnow() + DAY).isoformat()}
            ).get_json()['id']
        self.poll(scheduled, 'host', status=409)

    def test_a_message_that_is_not_valid_is_a_400(self):
        room_id = self.start('bob', 'carol')
        for body in ({'kind': 'shout', 'payload': {}},
                     {'payload': {}},
                     {'kind': 'offer'},
                     {'kind': 'offer', 'payload': 'sdp'},
                     {'kind': 'offer', 'payload': {}, 'to_user_id': 'x'},
                     {'kind': 'offer', 'payload': {},
                      'to_user_id': self.ids['bob']}):
            self.relay(room_id, 'bob', status=400, **body)
        self.relay(room_id, 'bob', status=404, kind='offer', payload={},
                   to_user_id=self.ids['dave'])
        response = self.send('post', f'/api/audio-rooms/{room_id}/signal',
                             'bob', json=['offer'])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.count(AudioRoomSignal), 0)

    def test_a_since_that_is_not_a_number_is_a_400(self):
        room_id = self.start('bob')
        for since in ('abc', '-1', '1.5', '', '9' * 20):
            self.poll(room_id, 'bob', since=since, status=400)

    def test_last_id_is_never_a_number_no_message_had(self):
        room_id = self.start('bob', 'carol')
        self.assertEqual(self.poll(room_id, 'carol', '9' * 19)['last_id'], 0)
        sent = self.relay(room_id, 'bob', kind='ice', payload={})
        self.assertEqual(
            self.poll(room_id, 'carol', '9' * 19)['last_id'], sent['id'])

    def test_a_token_that_is_not_ascii_text_is_a_403_and_no_error(self):
        room_id = self.start('bob')
        url = f'/api/audio-rooms/{room_id}/signal'
        for token in ('\\ud800', '\\u00e9', '\\u0442'):
            response = self.send(
                'post', url, 'bob', content_type='application/json',
                data='{"kind": "offer", "payload": {}, "token": "%s"}' % token)
            self.assertEqual(response.status_code, 403, token)
        response = self.send('get', url, 'bob',
                             headers={'X-Room-Token': '\u00e9'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.count(AudioRoomSignal), 0)

    def test_a_payload_with_nan_is_a_400_and_the_room_still_works(self):
        room_id = self.start('bob', 'carol')
        url = f'/api/audio-rooms/{room_id}/signal'
        for literal in ('NaN', 'Infinity', '-Infinity'):
            response = self.send(
                'post', url, 'bob', content_type='application/json',
                data='{"kind": "offer", "payload": {"a": [%s]}}' % literal)
            self.assertEqual(response.status_code, 400, literal)
        self.assertEqual(self.count(AudioRoomSignal), 0)
        self.relay(room_id, 'bob', kind='offer', payload={'a': [1.5]})
        self.assertEqual(len(self.poll(room_id, 'carol')['items']), 1)

    def test_a_flood_is_a_429_with_retry_after(self):
        room_id = self.start('bob', 'carol')
        with mock.patch.object(signal, 'RATE_LIMIT', 2):
            self.relay(room_id, 'bob', kind='ice', payload={})
            self.relay(room_id, 'bob', kind='ice', payload={})
            response = self.send(
                'post', f'/api/audio-rooms/{room_id}/signal', 'bob',
                json={'kind': 'ice', 'payload': {}})
            self.assertEqual(response.status_code, 429)
            self.assertIn(int(response.headers['Retry-After']), range(1, 61))
            self.assertEqual(response.get_json()['error'],
                             'Too Many Requests')
            self.relay(room_id, 'carol', kind='ice', payload={})
        self.assertEqual(self.count(AudioRoomSignal), 3)

    def test_a_message_to_a_user_in_a_block_is_a_404(self):
        room_id = self.start('bob', 'carol')
        with self.app.app_context():
            db.session.add(UserBlock(blocker_id=self.ids['carol'],
                                     blocked_id=self.ids['bob']))
            db.session.commit()
        self.relay(room_id, 'bob', status=404, kind='offer', payload={},
                   to_user_id=self.ids['carol'])
        self.relay(room_id, 'carol', status=404, kind='offer', payload={},
                   to_user_id=self.ids['bob'])


class RecapApiTests(ApiCase):
    def finish(self, *joiners):
        room_id = self.start(*joiners)
        self.act(room_id, 'end', 'host')
        return room_id

    def settle(self):
        """Run the recap job, as it runs every minute, with a Gemini that
        answers."""
        with self.app.app_context():
            with mock.patch(POST_TARGET, Upstream()):
                recap.room_recaps_job(utcnow())

    def finish_settled(self, *joiners):
        room_id = self.finish(*joiners)
        self.settle()
        return room_id

    def post(self, room_id, user='host', status=201, **body):
        response = self.send(
            'post', f'/api/audio-rooms/{room_id}/recap-post', user,
            json=body or None)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def test_the_host_posts_a_recap_with_the_page_address(self):
        room_id = self.finish_settled('bob')
        answer = self.post(room_id, text='A night of jazz')
        body = f'A night of jazz {BASE_URL}/live/{room_id}'
        self.assertEqual(answer['body'], body)
        with self.app.app_context():
            post = db.session.get(Post, answer['post_id'])
            self.assertEqual(
                (post.body, post.user_id), (body, self.ids['host']))

    def test_without_a_body_the_text_is_made_for_the_host(self):
        room_id = self.finish_settled()
        answer = self.post(room_id)
        self.assertEqual(
            answer['body'], f'Recap: Rooftop talk {BASE_URL}/live/{room_id}')

    def test_the_address_falls_back_to_the_request(self):
        self.app.config['PUBLIC_BASE_URL'] = ''
        room_id = self.finish_settled()
        answer = self.post(room_id, text='Hi')
        self.assertEqual(answer['body'],
                         f'Hi http://localhost/live/{room_id}')

    def test_who_may_post_and_how_often(self):
        room_id = self.finish_settled('bob')
        self.post(room_id, 'bob', 403, text='Hi')
        self.post(room_id, 'dave', 403, text='Hi')
        self.post(room_id, text='x' * 140, status=400)
        self.post(room_id, text='First')
        self.post(room_id, text='Second', status=409)
        live = self.start()
        self.post(live, text='Hi', status=409)
        self.assertEqual(self.count(Post), 1)

    def test_a_recap_that_is_not_settled_is_a_409(self):
        room_id = self.finish()
        self.post(room_id, text='Hi', status=409)
        self.assertEqual(self.count(Post), 0)
        self.settle()
        self.post(room_id, text='Hi')

    def test_a_body_that_is_not_an_object_is_a_400(self):
        room_id = self.finish()
        response = self.send(
            'post', f'/api/audio-rooms/{room_id}/recap-post', 'host',
            json=['text'])
        self.assertEqual(response.status_code, 400)

    def test_the_recap_is_read(self):
        room_id = self.start('bob', 'carol', 'dave')
        for name in ('bob', 'carol', 'dave'):
            self.say(room_id, name, f'{name} loves jazz')
        self.act(room_id, 'end', 'host')
        url = f'/api/audio-rooms/{room_id}/recap'
        self.assertEqual(
            self.send('get', url, 'dave').get_json(),
            {'status': 'pending', 'summary': None, 'topics': [],
             'post_id': None, 'generated_at': None})
        self.settle()
        view = self.send('get', url, 'dave').get_json()
        self.assertEqual(
            (view['status'], view['summary'], view['topics']),
            ('ready', ANSWER['summary'], ANSWER['topics']))
        self.assertTrue(view['generated_at'].endswith('+00:00'))
        live = self.start()
        self.assertEqual(self.send(
            'get', f'/api/audio-rooms/{live}/recap', 'dave').status_code,
            409)

    def test_a_room_with_little_chat_has_an_unavailable_recap(self):
        room_id = self.finish_settled('bob')
        view = self.send(
            'get', f'/api/audio-rooms/{room_id}/recap', 'dave').get_json()
        self.assertEqual(
            (view['status'], view['summary'], view['topics']),
            ('unavailable', None, []))


if __name__ == '__main__':
    unittest.main(verbosity=2)
