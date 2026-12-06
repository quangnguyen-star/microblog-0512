#!/usr/bin/env python
from datetime import datetime, timedelta
import itertools
import json
import unittest
from unittest import mock
from flask_babel import lazy_gettext
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    AudioRoom, AudioRoomChat, AudioRoomMember, AudioRoomRecap,
    AudioRoomSignal, AudioRoomToken, AuditLog, GeminiCall, Notice, Post,
    User)
from app.moderation import utcnow
from app.rooms import RoomError, chat, recap, service, signal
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
    given. An answer that is not a string is sent as JSON."""

    def __init__(self, *answers, status=200):
        self.answers = list(answers) or [ANSWER]
        self.status = status
        self.prompts = []

    def __call__(self, url, **kwargs):
        self.prompts.append(kwargs['json']['contents'][0]['parts'][0]['text'])
        answer = self.answers[min(len(self.prompts), len(self.answers)) - 1]
        text = answer if isinstance(answer, str) else json.dumps(answer)
        response = mock.Mock(status_code=self.status)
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


class RecapCase(ServiceCase):
    def ended_room(self, lines=(), host=None):
        """A live room with bob and carol in it, their lines said, ended."""
        room = self.live_room(self.bob, self.carol, host=host)
        users = itertools.cycle((self.bob, self.carol))
        for body in lines:
            self.say(next(users), room, body)
        service.end_room(host or self.host, room.id, now=NOW + HOUR)
        return room

    def run_job(self, upstream=None, now=NOW + HOUR, **options):
        upstream = upstream or Upstream()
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
        room = self.ended_room(['I love jazz', 'old records are best'])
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
        room = self.ended_room(['I love jazz'])
        self.run_job()
        counts, upstream = self.run_job(now=NOW + 2 * HOUR)
        self.assertEqual(counts,
                         {'ready': 0, 'unavailable': 0, 'failed': 0})
        self.assertEqual(upstream.prompts, [])
        self.assertEqual(self.count(AudioRoomRecap), 1)
        self.assertEqual(self.recap_of(room).summary, ANSWER['summary'])

    def test_the_prompt_holds_the_title_and_the_lines_but_no_name(self):
        self.ended_room(['I love jazz', 'old records are best'])
        prompt = self.run_job()[1].prompts[0]
        self.assertIn('Title: Rooftop talk', prompt)
        self.assertIn('- I love jazz\n- old records are best', prompt)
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

    def test_a_room_with_no_chat_is_still_a_room_with_a_title(self):
        room = self.ended_room()
        counts, upstream = self.run_job()
        self.assertEqual(counts['ready'], 1)
        self.assertEqual(len(upstream.prompts), 1)
        self.assertEqual(self.recap_of(room).status, 'ready')

    def test_the_host_is_told_the_recap_is_ready(self):
        room = self.ended_room(['I love jazz'])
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
        self.ended_room(['I love jazz'])
        self.run_job()
        rows = db.session.scalars(sa.select(GeminiCall)).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0].feature, rows[0].outcome, rows[0].user_id,
             rows[0].prompt_version),
            ('room_recap', 'ok', self.host.id, 'p1'))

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
        room = self.ended_room(['I love jazz'])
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

    def test_a_failed_call_is_not_tried_again(self):
        room = self.ended_room(['I love jazz'])
        counts, upstream = self.run_job(Upstream(status=500))
        self.assertEqual(counts,
                         {'ready': 0, 'unavailable': 0, 'failed': 1})
        row = self.recap_of(room)
        self.assertEqual((row.status, row.error, row.summary),
                         ('failed', 'http_error', None))
        self.assertEqual(self.run_job(now=NOW + 2 * HOUR)[1].prompts, [])
        self.assertEqual(self.recap_of(room).status, 'failed')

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


class RecapNameTests(RecapCase):
    def kept(self, answer, **options):
        room = self.ended_room(['I love jazz'], **options)
        self.run_job(Upstream(answer))
        row = self.recap_of(room)
        self.assertEqual(row.status, 'ready')
        return row.summary, self.topics(row)

    def test_a_summary_with_a_handle_is_dropped_and_the_topics_stay(self):
        answer = {'summary': 'Thanks to @someone for the talk.',
                  'topics': ['jazz']}
        self.assertEqual(self.kept(answer), (None, ['jazz']))

    def test_a_summary_with_the_username_of_a_member_is_dropped(self):
        for name in ('bob', 'Bob', 'BOB', 'carol', 'host'):
            with self.subTest(name=name):
                answer = {'summary': f'Then {name} spoke about jazz.',
                          'topics': ['jazz']}
                self.assertEqual(self.kept(answer), (None, ['jazz']))

    def test_a_user_who_left_the_room_is_a_user_of_it(self):
        room = self.live_room(self.bob, self.carol)
        service.join_room(self.dave, room.id, now=NOW)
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
                  'topics': ['jazz', 'bob fans', '@x', 'records']}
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
        self.assertIsNotNone(first)
        self.assertIsNone(recap.take(room.id, NOW))
        self.assertEqual(self.count(AudioRoomRecap), 1)

    def test_a_room_whose_recap_was_taken_is_not_taken_by_the_job(self):
        room = self.ended_room()
        recap.take(room.id, NOW)
        counts, upstream = self.run_job(now=NOW + MINUTE)
        self.assertEqual(upstream.prompts, [])
        self.assertEqual(counts['failed'], 0)
        self.assertEqual(self.recap_of(room).status, 'pending')

    def test_a_run_that_died_is_marked_failed_by_the_next(self):
        room = self.ended_room()
        recap.take(room.id, NOW)
        counts, upstream = self.run_job(now=NOW + 5 * MINUTE)
        self.assertEqual(counts['failed'], 0)
        counts, upstream = self.run_job(now=NOW + 11 * MINUTE)
        self.assertEqual(counts['failed'], 1)
        self.assertEqual(upstream.prompts, [])
        row = self.recap_of(room)
        self.assertEqual((row.status, row.error),
                         ('failed', 'interrupted'))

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
        real = recap.prompt_for

        def prompt_for(room):
            if room.id == first.id:
                raise RuntimeError('boom')
            return real(room)

        with mock.patch.object(recap, 'prompt_for', prompt_for):
            with self.assertLogs(self.app.logger, 'ERROR') as logs:
                counts, upstream = self.run_job()
        self.assertEqual(counts, {'ready': 1, 'unavailable': 0, 'failed': 1})
        self.assertEqual(self.recap_of(second).status, 'ready')
        self.assertEqual(self.recap_of(first).status, 'pending')
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('boom', logs.output[0])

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
        self.room = self.ended_room(['I love jazz'])
        self.url = f'{BASE_URL}/live/{self.room.id}'

    def post(self, text=None, user=None, room=None, base_url=BASE_URL):
        return recap.post_recap(user or self.host, (room or self.room).id,
                                base_url, text, now=NOW + 2 * HOUR)

    def test_the_host_posts_their_own_text_with_the_page_address(self):
        post = self.post('What a night of jazz')
        self.assertEqual(post.body, f'What a night of jazz {self.url}')
        self.assertEqual(post.user_id, self.host.id)
        self.assertEqual(self.recap_of(self.room).post_id, post.id)

    def test_the_address_is_on_the_base_url_whatever_its_ending(self):
        self.assertEqual(
            self.post('Recap', base_url='http://localhost:5000/').body,
            f'Recap http://localhost:5000/live/{self.room.id}')

    def test_without_a_text_the_lead_of_the_summary_is_used(self):
        self.run_job()
        self.assertEqual(self.post().body,
                         f'A talk about jazz and records. {self.url}')

    def test_without_a_recap_the_title_is_used(self):
        self.assertEqual(self.post().body, f'Recap: Rooftop talk {self.url}')

    def test_with_no_key_the_host_can_still_post(self):
        self.app.config['GEMINI_API_KEY'] = None
        self.run_job()
        self.assertEqual(self.recap_of(self.room).status, 'unavailable')
        self.assertEqual(self.post('By hand').body, f'By hand {self.url}')

    def test_a_post_made_before_the_job_runs_keeps_its_link(self):
        post = self.post('Early')
        self.assertEqual(self.recap_of(self.room).status, 'pending')
        counts, upstream = self.run_job()
        self.assertEqual(counts['ready'], 1)
        row = self.recap_of(self.room)
        self.assertEqual((row.status, row.post_id), ('ready', post.id))

    def test_a_post_is_at_most_140_characters(self):
        budget = 140 - len(self.url) - 1
        self.assertEqual(len(self.post('x' * budget).body), 140)
        other = self.ended_room()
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


class RecapApiTests(ApiCase):
    def finish(self, *joiners):
        room_id = self.start(*joiners)
        self.act(room_id, 'end', 'host')
        return room_id

    def post(self, room_id, user='host', status=201, **body):
        response = self.send(
            'post', f'/api/audio-rooms/{room_id}/recap-post', user,
            json=body or None)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def test_the_host_posts_a_recap_with_the_page_address(self):
        room_id = self.finish('bob')
        answer = self.post(room_id, text='A night of jazz')
        body = f'A night of jazz {BASE_URL}/live/{room_id}'
        self.assertEqual(answer['body'], body)
        with self.app.app_context():
            post = db.session.get(Post, answer['post_id'])
            self.assertEqual(
                (post.body, post.user_id), (body, self.ids['host']))

    def test_without_a_body_the_text_is_made_for_the_host(self):
        room_id = self.finish()
        answer = self.post(room_id)
        self.assertEqual(
            answer['body'], f'Recap: Rooftop talk {BASE_URL}/live/{room_id}')

    def test_the_address_falls_back_to_the_request(self):
        self.app.config['PUBLIC_BASE_URL'] = ''
        room_id = self.finish()
        answer = self.post(room_id, text='Hi')
        self.assertEqual(answer['body'],
                         f'Hi http://localhost/live/{room_id}')

    def test_who_may_post_and_how_often(self):
        room_id = self.finish('bob')
        self.post(room_id, 'bob', 403, text='Hi')
        self.post(room_id, 'dave', 403, text='Hi')
        self.post(room_id, text='x' * 140, status=400)
        self.post(room_id, text='First')
        self.post(room_id, text='Second', status=409)
        live = self.start()
        self.post(live, text='Hi', status=409)
        self.assertEqual(self.count(Post), 1)

    def test_a_body_that_is_not_an_object_is_a_400(self):
        room_id = self.finish()
        response = self.send(
            'post', f'/api/audio-rooms/{room_id}/recap-post', 'host',
            json=['text'])
        self.assertEqual(response.status_code, 400)

    def test_the_recap_is_read(self):
        room_id = self.finish()
        url = f'/api/audio-rooms/{room_id}/recap'
        self.assertEqual(
            self.send('get', url, 'dave').get_json(),
            {'status': 'pending', 'summary': None, 'topics': [],
             'post_id': None, 'generated_at': None})
        with self.app.app_context():
            with mock.patch(POST_TARGET, Upstream()):
                recap.room_recaps_job(utcnow())
        view = self.send('get', url, 'dave').get_json()
        self.assertEqual(
            (view['status'], view['summary'], view['topics']),
            ('ready', ANSWER['summary'], ANSWER['topics']))
        self.assertTrue(view['generated_at'].endswith('+00:00'))
        live = self.start()
        self.assertEqual(self.send(
            'get', f'/api/audio-rooms/{live}/recap', 'dave').status_code,
            409)


if __name__ == '__main__':
    unittest.main(verbosity=2)
