#!/usr/bin/env python
from datetime import datetime, timedelta
import itertools
import json
import unittest
from unittest import mock
from flask_babel import lazy_gettext
import sqlalchemy as sa
from sqlalchemy import event
from app import create_app, db
from app.feed.tags import tag_name_of
from app.models import (
    AudioRoom, AudioRoomInterest, AudioRoomMember, AudioRoomToken, AuditLog,
    Notice, User, UserBlock, followers)
from app.moderation import utcnow
from app.rooms import RoomError, jobs, rules, service
from config import Config

NOW = datetime(2026, 3, 10, 12, 0, 0)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
ITEM_KEYS = {'id', 'title', 'tags', 'audience', 'status', 'starts_at',
             'started_at', 'ended_at', 'cancelled_at', 'end_reason', 'host',
             'counts', '_links'}
DETAIL_KEYS = ITEM_KEYS | {'members', 'hands', 'my_role', 'my_hand_raised',
                           'interested'}
UNKNOWN_IDS = (0, 2 ** 63)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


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

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email=f'{username}@example.com')
        db.session.add(user)
        db.session.commit()
        return user

    def follow(self, follower, followed):
        follower.follow(followed)
        db.session.commit()

    def block(self, blocker, blocked):
        db.session.add(UserBlock(blocker_id=blocker.id,
                                 blocked_id=blocked.id))
        db.session.commit()

    def add_room(self, status='live', starts_at=None, host=None,
                 audience='public', **values):
        host = host or self.host
        if status == 'live':
            values.setdefault('started_at', NOW)
            values.setdefault('last_staff_seen_at', NOW)
        room = AudioRoom(host_id=host.id, title='Rooftop talk',
                         audience=audience, status=status,
                         starts_at=starts_at or NOW, **values)
        db.session.add(room)
        db.session.flush()
        db.session.add(AudioRoomMember(room_id=room.id, user_id=host.id,
                                       role='host', joined_at=NOW))
        db.session.commit()
        return room

    def scheduled(self, **values):
        return self.add_room(status='scheduled', starts_at=NOW + HOUR,
                             **values)

    def member(self, room, user):
        return db.session.scalar(sa.select(AudioRoomMember).where(
            AudioRoomMember.room_id == room.id,
            AudioRoomMember.user_id == user.id))

    def notices(self, user, kind):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(Notice).where(
                Notice.user_id == user.id, Notice.kind == kind))

    def audits(self, action):
        return list(db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)
            .order_by(AuditLog.id)))

    def room_ids(self, viewer, status=None):
        return list(db.session.scalars(
            service.visible_rooms_query(viewer, status).with_only_columns(
                AudioRoom.id)))

    def refused(self, status, function, *args, **kwargs):
        """The RoomError a call raises, after checking its status."""
        with self.assertRaises(RoomError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def text(self, error):
        with self.app.test_request_context():
            return str(error.message)

    def crowd(self, count, prefix='fan'):
        """The ids of `count` new users, in order."""
        db.session.add_all([
            User(username=f'{prefix}-{n}', email=f'{prefix}-{n}@example.com')
            for n in range(count)])
        db.session.commit()
        return list(db.session.scalars(
            sa.select(User.id).where(User.username.like(f'{prefix}-%'))
            .order_by(User.id)))

    def fill(self, room, count, role='listener', prefix='guest'):
        """Add `count` active members with `role` straight to the table."""
        db.session.add_all([
            User(username=f'{prefix}-{n}', email=f'{prefix}-{n}@example.com')
            for n in range(count)])
        db.session.commit()
        ids = list(db.session.scalars(
            sa.select(User.id).where(User.username.like(f'{prefix}-%'))
            .order_by(User.id)))
        db.session.execute(sa.insert(AudioRoomMember), [
            {'room_id': room.id, 'user_id': user_id, 'role': role,
             'joined_at': NOW} for user_id in ids])
        db.session.commit()
        return ids


class Statements:
    """What the database was asked while the block ran: (statement, number of
    parameters of one row) for each statement."""
    def __init__(self):
        self.asked = []

    def __enter__(self):
        event.listen(db.engine, 'before_cursor_execute', self.record)
        return self

    def __exit__(self, *exc):
        event.remove(db.engine, 'before_cursor_execute', self.record)

    def record(self, connection, cursor, statement, parameters, context,
               executemany):
        row = parameters[0] if executemany and parameters else parameters
        self.asked.append((statement, len(row)))

    def most_parameters(self):
        return max(number for statement, number in self.asked)

    def inserts_into(self, table):
        return [statement for statement, number in self.asked
                if statement.lstrip().startswith(f'INSERT INTO {table}')]


class CreateTests(ServiceCase):
    def schedule(self, **overrides):
        values = {'title': 'Rooftop talk', 'tags': ['music'],
                  'starts_at': NOW + DAY, 'audience': 'public'}
        values.update(overrides)
        return service.schedule_room(self.host, values['title'],
                                     values['tags'], values['starts_at'],
                                     values['audience'], now=NOW)

    def test_a_scheduled_room_starts_with_its_host_on_stage(self):
        room = self.schedule(tags=['#Music', 'jazz', 'music'])
        self.assertEqual(room.status, 'scheduled')
        self.assertEqual(room.starts_at, NOW + DAY)
        self.assertEqual(json.loads(room.tags_json), ['music', 'jazz'])
        self.assertEqual(self.member(room, self.host).role, 'host')
        self.assertEqual(self.notices(self.bob, 'room_started'), 0)

    def test_the_limits_are_title_80_tags_3_and_14_days(self):
        self.schedule(title='x' * 80, tags=['aa', 'bb', 'cc'],
                      starts_at=NOW + 14 * DAY)
        refused = (
            {'title': 'x' * 81}, {'title': '   '}, {'title': None},
            {'title': 7}, {'tags': ['aa', 'bb', 'cc', 'dd']}, {'tags': 'aa'},
            {'tags': [1]}, {'tags': ['']}, {'tags': ['x' * 31]},
            {'starts_at': NOW + 14 * DAY + timedelta(seconds=1)},
            {'starts_at': NOW - 2 * MINUTE}, {'starts_at': 'soon'},
            {'starts_at': 5}, {'starts_at': None}, {'audience': 'friends'})
        for overrides in refused:
            self.refused(400, self.schedule, **overrides)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoom)), 1)

    def test_a_start_time_with_a_zone_is_turned_into_utc(self):
        room = self.schedule(starts_at='2026-03-11T14:00:00+02:00')
        self.assertEqual(room.starts_at, datetime(2026, 3, 11, 12, 0))
        room = self.schedule(starts_at='2026-03-11T14:00:00')
        self.assertEqual(room.starts_at, datetime(2026, 3, 11, 14, 0))

    def test_a_start_a_moment_ago_still_counts_as_now(self):
        room = self.schedule(starts_at=NOW - 30 * timedelta(seconds=1))
        self.assertEqual(room.status, 'scheduled')

    def test_start_now_opens_the_room_and_tells_the_followers_once(self):
        self.follow(self.bob, self.host)
        self.follow(self.carol, self.host)
        room = service.start_room_now(self.host, 'Rooftop talk', ['aa'],
                                      now=NOW)
        self.assertEqual(room.status, 'live')
        self.assertEqual(room.started_at, NOW)
        self.assertEqual(room.last_staff_seen_at, NOW)
        self.assertEqual(room.followers_notified_at, NOW)
        for follower in (self.bob, self.carol):
            self.assertEqual(self.notices(follower, 'room_started'), 1)
        self.assertEqual(self.notices(self.dave, 'room_started'), 0)
        self.assertEqual(self.notices(self.host, 'room_started'), 0)
        notice = db.session.scalar(sa.select(Notice).where(
            Notice.user_id == self.bob.id))
        data = json.loads(notice.data_json)
        self.assertEqual(data['room_id'], room.id)
        self.assertEqual(data['url'], '/live/%d' % room.id)
        self.assertIn('Rooftop talk', data['text'])
        self.assertEqual(service.notify_started(room, self.host, NOW), 0)
        self.assertEqual(self.notices(self.bob, 'room_started'), 1)
        self.assertEqual(len(self.audits('room_started')), 1)

    def test_a_follower_who_blocked_the_host_is_not_told(self):
        self.follow(self.bob, self.host)
        self.follow(self.carol, self.host)
        self.block(self.carol, self.host)
        service.start_room_now(self.host, 'Rooftop talk', [], now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_started'), 1)
        self.assertEqual(self.notices(self.carol, 'room_started'), 0)

    def test_a_bad_start_now_creates_nothing(self):
        self.refused(400, service.start_room_now, self.host, '', [], now=NOW)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoom)), 0)

    def test_a_title_with_a_control_character_is_a_400(self):
        for title in ('Roof\x00top', 'Rooftop\x00', '\x00', 'Roof\ntop',
                      'Roof\ttop', 'Roof\x1btop', 'Roof\x7ftop',
                      'Roof\x85top'):
            error = self.refused(400, self.schedule, title=title)
            self.assertIn('control', self.text(error))
            self.refused(400, service.start_room_now, self.host, title, [],
                         now=NOW)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoom)), 0)

    def test_a_title_with_a_lone_surrogate_is_a_400(self):
        for title in ('Roof\ud800top', '\udfff', 'Rooftop\udc00',
                      '\ud83d', 'Roof\ud800\ud800'):
            with self.assertRaises(UnicodeEncodeError):
                title.encode('utf-8')
            error = self.refused(400, self.schedule, title=title)
            self.assertIn('surrogate', self.text(error))
            self.refused(400, service.start_room_now, self.host, title, [],
                         now=NOW)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoom)), 0)

    def test_a_title_with_a_character_beyond_the_bmp_is_kept(self):
        room = self.schedule(title='Live \U00010400')
        self.assertEqual(room.title, 'Live \U00010400')

    def test_a_title_is_still_trimmed_of_the_space_around_it(self):
        room = self.schedule(title=' \t Rooftop talk\n ')
        self.assertEqual(room.title, 'Rooftop talk')

    def test_a_tag_with_a_nul_is_a_400(self):
        for tags in (['mu\x00sic'], ['music\x00'], ['\x00'], ['#\x00\x00'],
                     ['music', 'jazz\x00']):
            self.refused(400, self.schedule, tags=tags)
            self.refused(400, service.start_room_now, self.host,
                         'Rooftop talk', tags, now=NOW)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoom)), 0)

    def test_a_tag_is_a_valid_post_tag_in_its_stored_form(self):
        room = self.schedule(
            tags=['#Jazz', 'JAZZ', '  jazz ', 'Blues_2', '#éCLAIR'])
        self.assertEqual(json.loads(room.tags_json),
                         ['jazz', 'blues_2', 'éclair'])
        for name in ('#Jazz', 'Blues_2', '#éCLAIR', 'ab', 'x' * 30):
            self.assertEqual(service.clean_tags([name]),
                             [tag_name_of(name)], name)
        for name in ('a', '#a', 'x' * 31, '##music', 'a b', 'mu-sic', '#',
                     ' ', 'music!'):
            self.assertIsNone(tag_name_of(name), name)
            error = self.refused(400, service.clean_tags, [name])
            self.assertIn('2 to 30', self.text(error))

    def test_two_spellings_of_a_tag_count_once_against_the_limit(self):
        self.assertEqual(
            service.clean_tags(['aa', 'AA', '#aa', 'bb', '#BB', 'cc']),
            ['aa', 'bb', 'cc'])
        self.refused(400, service.clean_tags, ['aa', 'bb', 'cc', '#DD'])


class BlockNoticeTests(ServiceCase):
    def test_a_user_the_host_blocked_is_not_told_the_room_started(self):
        for user in (self.bob, self.carol, self.dave):
            self.follow(user, self.host)
        self.block(self.host, self.bob)
        self.block(self.carol, self.host)
        service.start_room_now(self.host, 'Rooftop talk', [], now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_started'), 0)
        self.assertEqual(self.notices(self.carol, 'room_started'), 0)
        self.assertEqual(self.notices(self.dave, 'room_started'), 1)

    def test_nor_is_an_interested_user_in_a_block_with_the_host(self):
        room = self.scheduled()
        users = (self.bob, self.carol, self.dave)
        for user in users:
            service.add_interest(user, room.id, now=NOW)
        self.block(self.host, self.bob)
        self.block(self.carol, self.host)
        service.start_room(self.host, room.id, now=NOW)
        self.assertEqual([self.notices(user, 'room_started')
                          for user in users], [0, 0, 1])
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoomInterest).where(
                AudioRoomInterest.notified_at == NOW)), 3)


class NoticeAudienceTests(ServiceCase):
    """A notice names the title, the host and the page of a room, so it goes
    only to a user who can still see the room."""

    def followers_room(self, starts_at=NOW + HOUR):
        self.follow(self.bob, self.host)
        room = self.add_room(status='scheduled', starts_at=starts_at,
                             audience='followers')
        service.add_interest(self.bob, room.id, now=NOW)
        return room

    def unfollow(self, follower):
        follower.unfollow(self.host)
        db.session.commit()

    def test_interest_then_unfollow_then_start_sends_no_notice(self):
        room = self.followers_room()
        self.follow(self.carol, self.host)
        service.add_interest(self.carol, room.id, now=NOW)
        self.unfollow(self.bob)
        service.start_room(self.host, room.id, now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_started'), 0)
        self.assertEqual(self.notices(self.carol, 'room_started'), 1)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Notice).where(
                Notice.user_id == self.bob.id)), 0)

    def test_interest_then_unfollow_then_cancel_sends_no_notice(self):
        room = self.followers_room()
        self.follow(self.carol, self.host)
        service.add_interest(self.carol, room.id, now=NOW)
        self.unfollow(self.bob)
        service.cancel_room(self.host, room.id, now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_cancelled'), 0)
        self.assertEqual(self.notices(self.carol, 'room_cancelled'), 1)

    def test_interest_then_unfollow_then_the_job_cancels_sends_no_notice(self):
        room = self.followers_room(NOW - HOUR)
        self.unfollow(self.bob)
        self.assertEqual(jobs.rooms_tick(NOW), tick_counts(cancelled=1))
        self.assertEqual(self.notices(self.bob, 'room_cancelled'), 0)

    def test_the_interest_row_of_a_user_who_cannot_see_is_still_closed(self):
        room = self.followers_room()
        self.unfollow(self.bob)
        service.cancel_room(self.host, room.id, now=NOW)
        self.assertEqual(db.session.scalar(
            sa.select(AudioRoomInterest.notified_at).where(
                AudioRoomInterest.user_id == self.bob.id)), NOW)

    def test_a_user_in_a_block_with_the_host_gets_no_cancel_notice(self):
        for audience in ('public', 'followers'):
            room = self.scheduled(audience=audience)
            users = (self.bob, self.carol, self.dave)
            for user in users:
                self.follow(user, self.host)
                service.add_interest(user, room.id, now=NOW)
            self.block(self.host, self.bob)
            self.block(self.carol, self.host)
            service.cancel_room(self.host, room.id, now=NOW)
            self.assertEqual(
                [self.notices(user, 'room_cancelled') for user in users],
                [0, 0, 1], audience)
            db.session.execute(sa.delete(UserBlock))
            db.session.execute(sa.delete(Notice))
            db.session.commit()

    def test_a_follower_in_a_block_gets_no_notice_in_a_followers_room(self):
        room = self.followers_room()
        self.block(self.host, self.bob)
        service.start_room(self.host, room.id, now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_started'), 0)

    def test_an_interested_user_on_stage_is_told_though_not_a_follower(self):
        room = self.scheduled(audience='followers')
        for user in (self.bob, self.carol, self.dave):
            service.invite(self.host, room.id, user.id, 'speaker', now=NOW)
            service.add_interest(user, room.id, now=NOW)
        service.invite(self.host, room.id, self.dave.id, 'cohost', now=NOW)
        service.remove_member(self.host, room.id, self.carol.id, now=NOW)
        service.cancel_room(self.host, room.id, now=NOW)
        self.assertEqual([self.notices(user, 'room_cancelled')
                          for user in (self.bob, self.carol, self.dave)],
                         [1, 0, 1])

    def test_a_listener_in_a_public_room_is_told_whoever_they_follow(self):
        room = self.scheduled()
        service.add_interest(self.bob, room.id, now=NOW)
        service.cancel_room(self.host, room.id, now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_cancelled'), 1)

    def test_a_followers_room_tells_exactly_those_who_can_see_it(self):
        """Whom told_clause lets through is whom can_see lets in, for a
        followers-only room; for a public room it is everyone but a user in a
        block with the host."""
        self.follow(self.bob, self.host)
        self.follow(self.carol, self.host)
        users = {'follower': self.bob, 'blocked follower': self.carol,
                 'stranger': self.dave, 'speaker': self.add_user('erin'),
                 'removed': self.add_user('frank'),
                 'blocking speaker': self.add_user('gina')}
        room = self.scheduled(audience='followers')
        for name in ('speaker', 'removed', 'blocking speaker'):
            service.invite(self.host, room.id, users[name].id, 'speaker',
                           now=NOW)
        service.remove_member(self.host, room.id, users['removed'].id,
                              now=NOW)
        self.block(users['blocked follower'], self.host)
        self.block(self.host, users['blocking speaker'])
        db.session.add_all([
            AudioRoomInterest(room_id=room.id, user_id=user.id,
                              created_at=NOW) for user in users.values()])
        db.session.commit()
        sees = {name: service.can_see(user, room)
                for name, user in users.items()}
        self.assertEqual(sees, {
            'follower': True, 'blocked follower': False, 'stranger': False,
            'speaker': True, 'removed': False, 'blocking speaker': False})
        recipients = set(db.session.scalars(
            service.asked_to_be_told(room).where(service.told_clause(
                room, AudioRoomInterest.user_id))))
        self.assertEqual(
            recipients, {user.id for name, user in users.items()
                         if sees[name]})
        public = self.scheduled()
        db.session.add_all([
            AudioRoomInterest(room_id=public.id, user_id=user.id,
                              created_at=NOW) for user in users.values()])
        db.session.commit()
        recipients = set(db.session.scalars(
            service.asked_to_be_told(public).where(service.told_clause(
                public, AudioRoomInterest.user_id))))
        self.assertEqual(
            recipients, {user.id for name, user in users.items()
                         if name not in ('blocked follower',
                                         'blocking speaker')})


class ScaleTests(ServiceCase):
    CROWD = 1200

    def follow_all(self, ids):
        db.session.execute(sa.insert(followers), [
            {'follower_id': user_id, 'followed_id': self.host.id}
            for user_id in ids])
        db.session.commit()

    def interest_in(self, room, ids):
        db.session.add_all([
            AudioRoomInterest(room_id=room.id, user_id=user_id, created_at=NOW)
            for user_id in ids])
        db.session.commit()

    def told(self, kind):
        return dict(db.session.execute(
            sa.select(Notice.user_id, sa.func.count())
            .where(Notice.kind == kind).group_by(Notice.user_id)).all())

    def test_a_start_tells_a_crowd_without_a_statement_per_user(self):
        room = self.scheduled()
        ids = self.crowd(self.CROWD)
        self.follow_all(ids)
        self.interest_in(room, ids[100:300] + [self.bob.id, ids[0]])
        db.session.add_all([
            UserBlock(blocker_id=self.host.id, blocked_id=ids[0]),
            UserBlock(blocker_id=self.host.id, blocked_id=ids[1]),
            UserBlock(blocker_id=ids[2], blocked_id=self.host.id)])
        db.session.commit()
        with Statements() as statements:
            service.start_room(self.host, room.id, now=NOW)
        expected = (set(ids) - set(ids[:3])) | {self.bob.id}
        told = self.told('room_started')
        self.assertEqual(set(told), expected)
        self.assertEqual(set(told.values()), {1})
        self.assertEqual(len(statements.inserts_into('notice')), 1)
        self.assertLessEqual(statements.most_parameters(), 500)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoomInterest).where(
                AudioRoomInterest.notified_at.is_(None))), 0)
        self.assertEqual(service.notify_started(room, self.host, NOW), 0)
        self.assertEqual(self.told('room_started'), told)

    def test_start_now_tells_a_crowd_of_followers_once(self):
        ids = self.crowd(self.CROWD)
        self.follow_all(ids)
        with Statements() as statements:
            room = service.start_room_now(self.host, 'Rooftop talk', [],
                                          now=NOW)
        self.assertEqual(set(self.told('room_started')), set(ids))
        self.assertEqual(len(statements.inserts_into('notice')), 1)
        self.assertLessEqual(statements.most_parameters(), 500)
        self.assertEqual(service.notify_started(room, self.host, NOW), 0)

    def test_a_cancel_tells_a_crowd_of_interested_users_once(self):
        room = self.scheduled()
        ids = self.crowd(self.CROWD)
        self.interest_in(room, ids)
        with Statements() as statements:
            service.cancel_room(self.host, room.id, now=NOW)
        told = self.told('room_cancelled')
        self.assertEqual(set(told), set(ids))
        self.assertEqual(set(told.values()), {1})
        self.assertEqual(len(statements.inserts_into('notice')), 1)
        self.assertLessEqual(statements.most_parameters(), 500)

    def test_the_job_tells_a_crowd_when_it_cancels_a_late_room(self):
        room = self.add_room(status='scheduled', starts_at=NOW - HOUR)
        ids = self.crowd(self.CROWD)
        self.interest_in(room, ids)
        self.assertEqual(
            jobs.rooms_tick(NOW), tick_counts(cancelled=1, notified=len(ids)))
        self.assertEqual(jobs.rooms_tick(NOW), tick_counts())
        self.assertEqual(set(self.told('room_cancelled').values()), {1})
        self.assertEqual(len(self.told('room_cancelled')), len(ids))


class StateTests(ServiceCase):
    def test_a_scheduled_room_goes_live_and_ends(self):
        self.follow(self.bob, self.host)
        room = self.scheduled()
        service.add_interest(self.carol, room.id, now=NOW)
        service.start_room(self.host, room.id, now=NOW)
        db.session.refresh(room)
        self.assertEqual((room.status, room.started_at), ('live', NOW))
        self.assertEqual(self.notices(self.bob, 'room_started'), 1)
        self.assertEqual(self.notices(self.carol, 'room_started'), 1)
        bob_at = NOW + MINUTE
        service.join_room(self.bob, room.id, now=bob_at)
        service.end_room(self.host, room.id, now=NOW + HOUR)
        db.session.refresh(room)
        self.assertEqual(room.status, 'ended')
        self.assertEqual(room.ended_at, NOW + HOUR)
        self.assertEqual(room.end_reason, 'host')
        self.assertIsNone(self.member(room, self.bob).hand_raised_at)
        self.assertEqual(self.member(room, self.bob).left_at, NOW + HOUR)
        self.assertEqual(self.member(room, self.host).left_at, NOW + HOUR)
        ended = self.audits('room_ended')
        self.assertEqual([entry.actor_id for entry in ended], [self.host.id])
        self.assertEqual(ended[0].target_id, room.id)

    def test_a_scheduled_room_is_cancelled_and_the_interested_are_told(self):
        room = self.scheduled()
        service.add_interest(self.bob, room.id, now=NOW)
        service.add_interest(self.carol, room.id, now=NOW)
        service.cancel_room(self.host, room.id, now=NOW)
        db.session.refresh(room)
        self.assertEqual(room.status, 'cancelled')
        self.assertEqual(room.cancelled_at, NOW)
        for user in (self.bob, self.carol):
            self.assertEqual(self.notices(user, 'room_cancelled'), 1)
        self.assertEqual(self.notices(self.dave, 'room_cancelled'), 0)
        self.assertEqual(len(self.audits('room_cancelled')), 1)

    def test_an_illegal_move_is_a_409_naming_the_state(self):
        live = self.add_room()
        scheduled = self.scheduled()
        cases = ((service.cancel_room, live, 'live'),
                 (service.start_room, live, 'live'),
                 (service.end_room, scheduled, 'scheduled'))
        for function, room, state in cases:
            error = self.refused(409, function, self.host, room.id, now=NOW)
            self.assertIn(state, self.text(error))
        service.end_room(self.host, live.id, now=NOW)
        for function in (service.cancel_room, service.start_room,
                         service.end_room):
            error = self.refused(409, function, self.host, live.id, now=NOW)
            self.assertIn('ended', self.text(error))
        service.cancel_room(self.host, scheduled.id, now=NOW)
        for function in (service.cancel_room, service.start_room,
                         service.end_room):
            error = self.refused(409, function, self.host, scheduled.id,
                                 now=NOW)
            self.assertIn('cancelled', self.text(error))
        self.assertEqual(len(self.audits('room_ended')), 1)
        self.assertEqual(len(self.audits('room_cancelled')), 1)

    def test_only_the_host_starts_ends_and_cancels(self):
        live = self.add_room()
        scheduled = self.scheduled()
        service.join_room(self.bob, live.id, now=NOW)
        service.invite(self.host, live.id, self.bob.id, 'cohost', now=NOW)
        for function, room in ((service.end_room, live),
                               (service.cancel_room, scheduled),
                               (service.start_room, scheduled)):
            self.refused(403, function, self.bob, room.id, now=NOW)
        db.session.refresh(live)
        self.assertEqual(live.status, 'live')

    def test_the_transition_table_is_the_lifecycle(self):
        self.assertTrue(rules.can_move('scheduled', 'live'))
        self.assertTrue(rules.can_move('scheduled', 'cancelled'))
        self.assertTrue(rules.can_move('live', 'ended'))
        for status, target in (('scheduled', 'ended'), ('live', 'cancelled'),
                               ('live', 'live'), ('ended', 'live'),
                               ('cancelled', 'live'), ('ended', 'cancelled')):
            self.assertFalse(rules.can_move(status, target), (status, target))

    def test_an_ended_room_revokes_its_join_tokens(self):
        room = self.add_room()
        db.session.add(AudioRoomToken(room_id=room.id, user_id=self.bob.id,
                                      token='a' * 32))
        db.session.commit()
        service.end_room(self.host, room.id, now=NOW)
        token = db.session.scalar(sa.select(AudioRoomToken))
        self.assertEqual(token.revoked_at, NOW)


def tick_counts(**values):
    return dict({'cancelled': 0, 'notified': 0, 'ended': 0, 'failed': 0},
                **values)


class JobTests(ServiceCase):
    def interested(self, room, *users):
        for user in users:
            service.add_interest(user, room.id, now=NOW)

    def test_a_room_30_minutes_late_is_cancelled_once(self):
        room = self.add_room(status='scheduled',
                             starts_at=NOW - 30 * MINUTE)
        self.interested(room, self.bob, self.carol)
        self.assertEqual(
            jobs.rooms_tick(NOW),
            {'cancelled': 1, 'notified': 2, 'ended': 0, 'failed': 0})
        self.assertEqual(
            jobs.rooms_tick(NOW + MINUTE),
            {'cancelled': 0, 'notified': 0, 'ended': 0, 'failed': 0})
        db.session.refresh(room)
        self.assertEqual(room.status, 'cancelled')
        self.assertEqual(room.cancelled_at, NOW)
        self.assertEqual(room.end_reason, 'not_started')
        for user in (self.bob, self.carol):
            self.assertEqual(self.notices(user, 'room_cancelled'), 1)
        self.assertEqual(self.notices(self.dave, 'room_cancelled'), 0)
        cancelled = self.audits('room_cancelled')
        self.assertEqual(len(cancelled), 1)
        self.assertIsNone(cancelled[0].actor_id)

    def test_a_room_29_minutes_late_is_left_alone(self):
        room = self.add_room(status='scheduled',
                             starts_at=NOW - 29 * MINUTE)
        self.interested(room, self.bob)
        self.assertEqual(
            jobs.rooms_tick(NOW),
            {'cancelled': 0, 'notified': 0, 'ended': 0, 'failed': 0})
        db.session.refresh(room)
        self.assertEqual(room.status, 'scheduled')
        self.assertEqual(self.notices(self.bob, 'room_cancelled'), 0)

    def test_a_room_that_started_or_was_cancelled_is_not_cancelled_again(self):
        live = self.add_room(starts_at=NOW - HOUR)
        cancelled = self.add_room(status='cancelled',
                                  starts_at=NOW - HOUR)
        self.assertEqual(jobs.rooms_tick(NOW)['cancelled'], 0)
        db.session.refresh(live)
        db.session.refresh(cancelled)
        self.assertEqual((live.status, cancelled.status),
                         ('live', 'cancelled'))
        self.assertEqual(self.audits('room_cancelled'), [])

    def test_a_cancel_by_the_host_leaves_nothing_for_the_job(self):
        room = self.add_room(status='scheduled',
                             starts_at=NOW - 40 * MINUTE)
        self.interested(room, self.bob)
        service.cancel_room(self.host, room.id, now=NOW)
        self.assertEqual(jobs.rooms_tick(NOW)['cancelled'], 0)
        self.assertEqual(self.notices(self.bob, 'room_cancelled'), 1)

    def test_a_room_whose_staff_was_seen_5_minutes_ago_ends(self):
        room = self.add_room(last_staff_seen_at=NOW - 5 * MINUTE)
        self.add_room(last_staff_seen_at=NOW - 4 * MINUTE)
        self.assertEqual(
            jobs.rooms_tick(NOW),
            {'cancelled': 0, 'notified': 0, 'ended': 1, 'failed': 0})
        self.assertEqual(jobs.rooms_tick(NOW)['ended'], 0)
        db.session.refresh(room)
        self.assertEqual(room.status, 'ended')
        self.assertEqual(room.ended_at, NOW)
        self.assertEqual(room.end_reason, 'no_staff')
        ended = self.audits('room_ended')
        self.assertEqual(len(ended), 1)
        self.assertIsNone(ended[0].actor_id)
        statuses = sorted(db.session.scalars(sa.select(AudioRoom.status)))
        self.assertEqual(statuses, ['ended', 'live'])

    def test_a_room_with_no_staff_poll_counts_from_when_it_started(self):
        room = self.add_room(last_staff_seen_at=None,
                             started_at=NOW - 6 * MINUTE)
        self.assertEqual(jobs.rooms_tick(NOW)['ended'], 1)
        db.session.refresh(room)
        self.assertEqual(room.status, 'ended')

    def test_a_staff_poll_or_join_keeps_the_room_alive(self):
        room = self.add_room(last_staff_seen_at=NOW - 4 * MINUTE)
        service.visit_room(self.host, room.id, now=NOW)
        self.assertEqual(jobs.rooms_tick(NOW + 4 * MINUTE)['ended'], 0)
        service.join_room(self.bob, room.id, now=NOW + 4 * MINUTE)
        service.invite(self.host, room.id, self.bob.id, 'cohost',
                       now=NOW + 4 * MINUTE)
        service.join_room(self.bob, room.id, now=NOW + 4 * MINUTE)
        self.assertEqual(jobs.rooms_tick(NOW + 8 * MINUTE)['ended'], 0)
        service.visit_room(self.bob, room.id, now=NOW + 8 * MINUTE)
        self.assertEqual(jobs.rooms_tick(NOW + 12 * MINUTE)['ended'], 0)
        self.assertEqual(jobs.rooms_tick(NOW + 13 * MINUTE)['ended'], 1)

    def test_a_listener_poll_does_not_count_as_staff(self):
        room = self.add_room(last_staff_seen_at=NOW - 4 * MINUTE)
        service.join_room(self.bob, room.id, now=NOW)
        service.visit_room(self.bob, room.id, now=NOW)
        db.session.refresh(room)
        self.assertEqual(room.last_staff_seen_at, NOW - 4 * MINUTE)
        self.assertEqual(jobs.rooms_tick(NOW + MINUTE)['ended'], 1)

    def late_rooms(self, count):
        return [self.add_room(status='scheduled',
                              starts_at=NOW - 40 * MINUTE + n * MINUTE)
                for n in range(count)]

    def statuses(self, rooms):
        db.session.expire_all()
        return [room.status for room in rooms]

    def test_a_run_moves_at_most_a_batch_of_rooms_in_each_step(self):
        late = self.late_rooms(5)
        stale = [self.add_room(last_staff_seen_at=NOW - HOUR)
                 for _ in range(5)]
        with mock.patch.object(jobs, 'TICK_BATCH', 2):
            self.assertEqual(jobs.rooms_tick(NOW),
                             tick_counts(cancelled=2, ended=2))
            self.assertEqual(self.statuses(late),
                             ['cancelled'] * 2 + ['scheduled'] * 3)
            self.assertEqual(self.statuses(stale),
                             ['ended'] * 2 + ['live'] * 3)
            self.assertEqual(jobs.rooms_tick(NOW),
                             tick_counts(cancelled=2, ended=2))
            self.assertEqual(jobs.rooms_tick(NOW),
                             tick_counts(cancelled=1, ended=1))
            self.assertEqual(jobs.rooms_tick(NOW), tick_counts())
        self.assertEqual(set(self.statuses(late)), {'cancelled'})
        self.assertEqual(set(self.statuses(stale)), {'ended'})

    def test_the_leftovers_of_a_run_are_told_once_by_the_next(self):
        late = self.late_rooms(3)
        for room in late:
            self.interested(room, self.bob)
        with mock.patch.object(jobs, 'TICK_BATCH', 2):
            self.assertEqual(jobs.rooms_tick(NOW),
                             tick_counts(cancelled=2, notified=2))
            self.assertEqual(jobs.rooms_tick(NOW),
                             tick_counts(cancelled=1, notified=1))
            self.assertEqual(jobs.rooms_tick(NOW), tick_counts())
        self.assertEqual(self.notices(self.bob, 'room_cancelled'), 3)

    def test_a_room_that_fails_does_not_use_up_the_batch(self):
        late = self.late_rooms(4)
        original = service.cancel_if_late

        def failing(room_id, now):
            if room_id == late[0].id:
                raise ValueError('broken')
            return original(room_id, now)

        with mock.patch.object(jobs, 'TICK_BATCH', 2), \
                mock.patch.object(service, 'cancel_if_late', failing):
            self.assertEqual(jobs.rooms_tick(NOW),
                             tick_counts(cancelled=2, failed=1))
            self.assertEqual(self.statuses(late),
                             ['scheduled', 'cancelled', 'cancelled',
                              'scheduled'])
            self.assertEqual(jobs.rooms_tick(NOW),
                             tick_counts(cancelled=1, failed=1))
        self.assertEqual(self.statuses(late)[1:], ['cancelled'] * 3)

    def test_a_run_stops_starting_rooms_after_its_time_budget(self):
        late = self.late_rooms(5)
        stale = self.add_room(last_staff_seen_at=NOW - HOUR)
        seconds = itertools.count(0, 100)
        self.assertEqual(jobs.rooms_tick(NOW, clock=lambda: next(seconds)),
                         tick_counts(cancelled=1))
        self.assertEqual(self.statuses(late),
                         ['cancelled'] + ['scheduled'] * 4)
        self.assertEqual(self.statuses([stale]), ['live'])
        self.assertEqual(jobs.rooms_tick(NOW),
                         tick_counts(cancelled=4, ended=1))
        self.assertEqual(set(self.statuses(late)), {'cancelled'})
        self.assertEqual(self.statuses([stale]), ['ended'])

    def test_the_budget_is_240_seconds_and_a_run_that_is_over_it_does_nothing(
            self):
        self.assertEqual(rules.TICK_BUDGET_SECONDS, 240)
        self.late_rooms(1)
        self.add_room(last_staff_seen_at=NOW - HOUR)
        seconds = iter([0, 119, 239, 239])
        self.assertEqual(jobs.rooms_tick(NOW, clock=lambda: next(seconds)),
                         tick_counts(cancelled=1, ended=1))
        late = self.late_rooms(1)
        stale = self.add_room(last_staff_seen_at=NOW - HOUR)
        seconds = iter([0, 120, 240, 240])
        self.assertEqual(jobs.rooms_tick(NOW, clock=lambda: next(seconds)),
                         tick_counts())
        self.assertEqual(self.statuses(late), ['scheduled'])
        self.assertEqual(self.statuses([stale]), ['live'])

    def test_a_slow_first_step_cannot_starve_the_second(self):
        late = self.late_rooms(5)
        stale = [self.add_room(last_staff_seen_at=NOW - HOUR)
                 for _ in range(2)]
        seconds = iter([0, 100, 130, 130, 131, 132])
        self.assertEqual(jobs.rooms_tick(NOW, clock=lambda: next(seconds)),
                         tick_counts(cancelled=1, ended=2))
        self.assertEqual(self.statuses(late),
                         ['cancelled'] + ['scheduled'] * 4)
        self.assertEqual(set(self.statuses(stale)), {'ended'})

    def test_the_second_step_keeps_what_the_first_did_not_use(self):
        self.late_rooms(1)
        stale = self.add_room(last_staff_seen_at=NOW - HOUR)
        seconds = iter([0, 1, 239])
        self.assertEqual(jobs.rooms_tick(NOW, clock=lambda: next(seconds)),
                         tick_counts(cancelled=1, ended=1))
        self.assertEqual(self.statuses([stale]), ['ended'])

    def test_a_room_that_keeps_failing_is_tried_again_by_every_run(self):
        stuck = self.late_rooms(1)[0]
        tried = []

        def failing(room_id, now):
            tried.append(room_id)
            raise ValueError('broken')

        with mock.patch.object(service, 'cancel_if_late', failing):
            for _ in range(3):
                self.assertEqual(jobs.rooms_tick(NOW), tick_counts(failed=1))
        self.assertEqual(tried, [stuck.id] * 3)
        self.assertEqual(self.statuses([stuck]), ['scheduled'])
        self.assertEqual(jobs.rooms_tick(NOW), tick_counts(cancelled=1))

    def test_a_room_that_fails_is_counted_and_the_others_still_run(self):
        first = self.add_room(status='scheduled',
                              starts_at=NOW - 40 * MINUTE)
        second = self.add_room(status='scheduled',
                               starts_at=NOW - 40 * MINUTE)
        original = service.cancel_if_late

        def failing(room_id, now):
            if room_id == first.id:
                raise ValueError('broken')
            return original(room_id, now)

        with mock.patch.object(service, 'cancel_if_late', failing):
            counts = jobs.rooms_tick(NOW)
        self.assertEqual((counts['cancelled'], counts['failed']), (1, 1))
        db.session.refresh(first)
        db.session.refresh(second)
        self.assertEqual((first.status, second.status),
                         ('scheduled', 'cancelled'))


class MembershipTests(ServiceCase):
    def test_a_listener_joins_and_leaves(self):
        room = self.add_room()
        member = service.join_room(self.bob, room.id, now=NOW)
        self.assertEqual(member.role, 'listener')
        service.join_room(self.bob, room.id, now=NOW + MINUTE)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoomMember).where(
                AudioRoomMember.user_id == self.bob.id)), 1)
        service.leave_room(self.bob, room.id, now=NOW + MINUTE)
        self.assertEqual(self.member(room, self.bob).left_at, NOW + MINUTE)
        self.assertIsNone(service.leave_room(self.bob, room.id))
        self.assertEqual(service.count_role(room, 'listener'), 0)
        service.join_room(self.bob, room.id, now=NOW + 2 * MINUTE)
        self.assertEqual(service.count_role(room, 'listener'), 1)
        self.assertIsNone(self.member(room, self.bob).left_at)

    def test_only_a_live_room_can_be_joined(self):
        for status in ('scheduled', 'ended', 'cancelled'):
            room = self.add_room(status=status)
            error = self.refused(409, service.join_room, self.bob, room.id,
                                 now=NOW)
            self.assertIn(status, self.text(error))
        self.assertIsNone(db.session.scalar(sa.select(AudioRoomMember).where(
            AudioRoomMember.user_id == self.bob.id)))

    def test_the_host_joins_as_the_host_and_refreshes_presence(self):
        room = self.add_room(last_staff_seen_at=NOW - 3 * MINUTE)
        service.leave_room(self.host, room.id, now=NOW)
        self.assertEqual(self.member(room, self.host).role, 'host')
        member = service.join_room(self.host, room.id, now=NOW + MINUTE)
        self.assertEqual(member.role, 'host')
        db.session.refresh(room)
        self.assertEqual(room.last_staff_seen_at, NOW + MINUTE)

    def test_the_501st_listener_sees_room_is_full(self):
        room = self.add_room()
        ids = self.fill(room, rules.LISTENERS_MAX)
        error = self.refused(409, service.join_room, self.bob, room.id,
                             now=NOW)
        self.assertEqual(self.text(error), 'Room is full')
        self.assertIsNone(self.member(room, self.bob))
        service.join_room(self.host, room.id, now=NOW)
        service.leave_room(db.session.get(User, ids[0]), room.id, now=NOW)
        service.join_room(self.bob, room.id, now=NOW)
        self.assertEqual(service.count_role(room, 'listener'), 500)

    def test_the_stage_does_not_count_as_listeners(self):
        room = self.add_room()
        self.fill(room, 10, role='speaker', prefix='speaker')
        self.fill(room, rules.LISTENERS_MAX - 1, prefix='listener')
        service.join_room(self.bob, room.id, now=NOW)
        self.refused(409, service.join_room, self.carol, room.id, now=NOW)

    def test_a_removed_user_gets_a_403_on_rejoin(self):
        room = self.add_room()
        service.join_room(self.bob, room.id, now=NOW)
        service.remove_member(self.host, room.id, self.bob.id, now=NOW)
        self.refused(403, service.join_room, self.bob, room.id, now=NOW)
        member = self.member(room, self.bob)
        self.assertEqual((member.removed_at, member.left_at), (NOW, NOW))
        self.assertEqual(service.count_role(room, 'listener'), 0)
        self.assertEqual(self.notices(self.bob, 'room_removed'), 1)
        service.remove_member(self.host, room.id, self.bob.id, now=NOW)
        removed = self.audits('room_member_removed')
        self.assertEqual(len(removed), 1)
        self.assertEqual(json.loads(removed[0].detail_json),
                         {'user_id': self.bob.id, 'role': 'listener'})
        self.assertEqual(self.notices(self.bob, 'room_removed'), 1)

    def test_removing_ends_the_users_join_token_and_stage_place(self):
        room = self.add_room()
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        db.session.add(AudioRoomToken(room_id=room.id, user_id=self.bob.id,
                                      token='b' * 32))
        db.session.commit()
        service.remove_member(self.host, room.id, self.bob.id, now=NOW)
        self.assertEqual(db.session.scalar(
            sa.select(AudioRoomToken.revoked_at)), NOW)
        self.assertEqual(service.count_role(room, 'speaker'), 0)
        removed = self.audits('room_member_removed')
        self.assertEqual(json.loads(removed[0].detail_json)['role'],
                         'speaker')

    def test_only_staff_remove_and_only_the_host_removes_a_cohost(self):
        room = self.add_room()
        for user in (self.bob, self.carol, self.dave):
            service.join_room(user, room.id, now=NOW)
        service.invite(self.host, room.id, self.bob.id, 'cohost', now=NOW)
        self.refused(403, service.remove_member, self.carol, room.id,
                     self.dave.id, now=NOW)
        self.refused(403, service.remove_member, self.bob, room.id,
                     self.host.id, now=NOW)
        self.refused(403, service.remove_member, self.host, room.id,
                     self.host.id, now=NOW)
        self.refused(404, service.remove_member, self.bob, room.id,
                     self.host.id + 1000, now=NOW)
        service.remove_member(self.bob, room.id, self.dave.id, now=NOW)
        service.invite(self.host, room.id, self.carol.id, 'cohost', now=NOW)
        self.refused(403, service.remove_member, self.bob, room.id,
                     self.carol.id, now=NOW)
        service.remove_member(self.host, room.id, self.carol.id, now=NOW)

    def test_a_user_who_left_can_still_be_removed(self):
        room = self.add_room()
        service.join_room(self.bob, room.id, now=NOW)
        service.leave_room(self.bob, room.id, now=NOW)
        service.remove_member(self.host, room.id, self.bob.id, now=NOW)
        self.refused(403, service.join_room, self.bob, room.id, now=NOW)

    def test_a_speaker_who_leaves_goes_back_to_listener(self):
        room = self.add_room()
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        service.leave_room(self.bob, room.id, now=NOW)
        self.assertEqual(self.member(room, self.bob).role, 'listener')
        self.assertEqual(service.count_role(room, 'speaker'), 0)
        changed = self.audits('room_role_changed')
        self.assertEqual(len(changed), 2)
        self.assertEqual(json.loads(changed[1].detail_json)['reason'], 'left')

    def test_a_non_member_cannot_act_in_the_room(self):
        room = self.add_room()
        self.refused(403, service.raise_hand, self.bob, room.id, now=NOW)
        self.refused(403, service.lower_hand, self.bob, room.id)
        self.refused(403, service.invite, self.bob, room.id, self.carol.id,
                     'speaker', now=NOW)


class RoleTests(ServiceCase):
    def test_the_11th_speaker_invite_is_a_409(self):
        room = self.add_room()
        guests = [self.add_user(f'guest-{n}') for n in range(11)]
        for guest in guests[:10]:
            service.invite(self.host, room.id, guest.id, 'speaker', now=NOW)
        self.assertEqual(service.count_role(room, 'speaker'), 10)
        error = self.refused(409, service.invite, self.host, room.id,
                             guests[10].id, 'speaker', now=NOW)
        self.assertIn('10', self.text(error))
        service.invite(self.host, room.id, guests[0].id, 'speaker', now=NOW)
        self.assertIsNone(self.member(room, guests[10]))
        service.move_to_listener(self.host, room.id, guests[0].id)
        service.invite(self.host, room.id, guests[10].id, 'speaker', now=NOW)
        self.assertEqual(service.count_role(room, 'speaker'), 10)

    def test_a_room_has_at_most_two_cohosts_and_only_the_host_appoints(self):
        room = self.add_room()
        guests = [self.add_user(f'guest-{n}') for n in range(4)]
        for guest in guests[:2]:
            service.invite(self.host, room.id, guest.id, 'cohost', now=NOW)
        self.refused(409, service.invite, self.host, room.id, guests[2].id,
                     'cohost', now=NOW)
        self.refused(403, service.invite, guests[0], room.id, guests[2].id,
                     'cohost', now=NOW)
        self.refused(403, service.invite, guests[0], room.id, guests[1].id,
                     'speaker', now=NOW)
        service.invite(guests[0], room.id, guests[3].id, 'speaker', now=NOW)
        self.assertEqual(self.member(room, guests[3]).role, 'speaker')
        service.invite(self.host, room.id, guests[1].id, 'speaker', now=NOW)
        self.assertEqual(service.count_role(room, 'cohost'), 1)

    def test_an_invite_changes_the_role_notifies_and_is_audited(self):
        room = self.add_room()
        service.join_room(self.bob, room.id, now=NOW)
        service.raise_hand(self.bob, room.id, now=NOW)
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        member = self.member(room, self.bob)
        self.assertEqual(member.role, 'speaker')
        self.assertIsNone(member.hand_raised_at)
        self.assertEqual(self.notices(self.bob, 'room_invite'), 1)
        changed = self.audits('room_role_changed')
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0].actor_id, self.host.id)
        self.assertEqual(json.loads(changed[0].detail_json), {
            'user_id': self.bob.id, 'from_role': 'listener',
            'to_role': 'speaker'})
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        self.assertEqual(len(self.audits('room_role_changed')), 1)
        self.assertEqual(self.notices(self.bob, 'room_invite'), 1)
        service.invite(self.host, room.id, self.bob.id, 'cohost', now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_invite'), 1)
        self.assertEqual(len(self.audits('room_role_changed')), 2)

    def test_an_invite_needs_a_known_role_and_user_and_an_open_room(self):
        room = self.add_room()
        self.refused(400, service.invite, self.host, room.id, self.bob.id,
                     'listener', now=NOW)
        self.refused(400, service.invite, self.host, room.id, self.bob.id,
                     None, now=NOW)
        for user_id in (self.bob.id + 1000, 0, 2 ** 63, 'bob', None):
            self.refused(404, service.invite, self.host, room.id, user_id,
                         'speaker', now=NOW)
        self.refused(409, service.invite, self.host, room.id, self.host.id,
                     'speaker', now=NOW)
        service.end_room(self.host, room.id, now=NOW)
        error = self.refused(409, service.invite, self.host, room.id,
                             self.bob.id, 'speaker', now=NOW)
        self.assertIn('ended', self.text(error))

    def test_a_removed_user_cannot_be_invited(self):
        room = self.add_room()
        service.join_room(self.bob, room.id, now=NOW)
        service.remove_member(self.host, room.id, self.bob.id, now=NOW)
        self.refused(409, service.invite, self.host, room.id, self.bob.id,
                     'speaker', now=NOW)

    def test_a_user_in_a_block_with_anyone_on_stage_is_a_409(self):
        room = self.add_room()
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        self.block(self.carol, self.bob)
        self.block(self.bob, self.dave)
        erin = self.add_user('erin')
        for user in (self.carol, self.dave):
            service.join_room(user, room.id, now=NOW)
            self.refused(409, service.invite, self.host, room.id, user.id,
                         'speaker', now=NOW)
            self.assertEqual(self.member(room, user).role, 'listener')
        service.invite(self.host, room.id, erin.id, 'speaker', now=NOW)
        frank = self.add_user('frank')
        self.block(frank, self.host)
        self.refused(409, service.invite, self.host, room.id, frank.id,
                     'cohost', now=NOW)

    def test_a_block_with_a_listener_does_not_matter(self):
        room = self.add_room()
        service.join_room(self.bob, room.id, now=NOW)
        self.block(self.carol, self.bob)
        service.invite(self.host, room.id, self.carol.id, 'speaker', now=NOW)

    def test_an_invite_can_be_made_before_the_room_starts(self):
        room = self.scheduled()
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        self.assertEqual(self.member(room, self.bob).role, 'speaker')
        service.start_room(self.host, room.id, now=NOW)
        member = service.join_room(self.bob, room.id, now=NOW)
        self.assertEqual(member.role, 'speaker')

    def test_raising_and_lowering_a_hand(self):
        room = self.add_room()
        service.join_room(self.bob, room.id, now=NOW)
        service.join_room(self.carol, room.id, now=NOW)
        service.raise_hand(self.bob, room.id, now=NOW)
        service.raise_hand(self.bob, room.id, now=NOW + MINUTE)
        self.assertEqual(self.member(room, self.bob).hand_raised_at, NOW)
        self.assertEqual(service.counts_for([room.id])[room.id]['hands'], 1)
        self.refused(403, service.lower_hand, self.carol, room.id,
                     self.bob.id)
        service.lower_hand(self.host, room.id, self.bob.id)
        self.assertIsNone(self.member(room, self.bob).hand_raised_at)
        service.raise_hand(self.bob, room.id, now=NOW)
        service.lower_hand(self.bob, room.id)
        self.assertIsNone(self.member(room, self.bob).hand_raised_at)
        service.lower_hand(self.bob, room.id)
        self.refused(404, service.lower_hand, self.host, room.id,
                     self.dave.id)

    def test_a_cohost_lowers_a_hand_and_a_speaker_cannot_raise_one(self):
        room = self.add_room()
        for user in (self.bob, self.carol):
            service.join_room(user, room.id, now=NOW)
        service.invite(self.host, room.id, self.bob.id, 'cohost', now=NOW)
        service.raise_hand(self.carol, room.id, now=NOW)
        service.lower_hand(self.bob, room.id, self.carol.id)
        self.assertIsNone(self.member(room, self.carol).hand_raised_at)
        self.refused(409, service.raise_hand, self.bob, room.id, now=NOW)
        self.refused(409, service.raise_hand, self.host, room.id, now=NOW)

    def test_a_hand_cannot_be_raised_or_lowered_after_the_room_ended(self):
        room = self.add_room()
        service.join_room(self.bob, room.id, now=NOW)
        service.join_room(self.carol, room.id, now=NOW)
        service.invite(self.host, room.id, self.carol.id, 'cohost', now=NOW)
        service.raise_hand(self.bob, room.id, now=NOW)
        service.end_room(self.host, room.id, now=NOW)
        calls = ((service.raise_hand, self.bob, ()),
                 (service.lower_hand, self.bob, ()),
                 (service.raise_hand, self.dave, ()),
                 (service.lower_hand, self.host, (self.bob.id,)),
                 (service.lower_hand, self.carol, (self.bob.id,)))
        for function, user, extra in calls:
            error = self.refused(409, function, user, room.id, *extra)
            self.assertIn('ended', self.text(error))
            self.assertNotIn('Join', self.text(error))

    def test_a_hand_cannot_be_raised_or_lowered_in_a_cancelled_room(self):
        room = self.scheduled()
        service.cancel_room(self.host, room.id, now=NOW)
        for function, user, extra in (
                (service.raise_hand, self.bob, ()),
                (service.lower_hand, self.bob, ()),
                (service.lower_hand, self.host, (self.bob.id,))):
            error = self.refused(409, function, user, room.id, *extra)
            self.assertIn('cancelled', self.text(error))

    def test_a_hand_in_a_room_that_is_not_started_names_the_state(self):
        room = self.scheduled()
        error = self.refused(409, service.raise_hand, self.host, room.id)
        self.assertIn('scheduled', self.text(error))

    def test_mute_and_unmute_a_speaker_with_an_audit_row_each(self):
        room = self.add_room()
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        service.set_muted(self.host, room.id, self.bob.id, True)
        service.set_muted(self.host, room.id, self.bob.id, True)
        self.assertTrue(self.member(room, self.bob).muted)
        self.assertEqual(len(self.audits('room_muted')), 1)
        service.set_muted(self.host, room.id, self.bob.id, False)
        service.set_muted(self.host, room.id, self.bob.id, False)
        self.assertFalse(self.member(room, self.bob).muted)
        self.assertEqual(len(self.audits('room_unmuted')), 1)
        muted = self.audits('room_muted')[0]
        self.assertEqual(muted.actor_id, self.host.id)
        self.assertEqual(json.loads(muted.detail_json),
                         {'user_id': self.bob.id})

    def test_who_can_be_muted_and_by_whom(self):
        room = self.add_room()
        for user in (self.bob, self.carol, self.dave):
            service.join_room(user, room.id, now=NOW)
        service.invite(self.host, room.id, self.bob.id, 'cohost', now=NOW)
        service.invite(self.host, room.id, self.carol.id, 'speaker', now=NOW)
        self.refused(409, service.set_muted, self.host, room.id,
                     self.dave.id, True)
        self.refused(403, service.set_muted, self.bob, room.id,
                     self.host.id, True)
        self.refused(403, service.set_muted, self.host, room.id,
                     self.host.id, True)
        self.refused(403, service.set_muted, self.carol, room.id,
                     self.bob.id, True)
        self.refused(404, service.set_muted, self.host, room.id,
                     self.host.id + 1000, True)
        service.set_muted(self.bob, room.id, self.carol.id, True)
        service.set_muted(self.host, room.id, self.bob.id, True)
        self.assertEqual(len(self.audits('room_muted')), 2)

    def test_a_speaker_moves_back_to_listener(self):
        room = self.add_room()
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        service.set_muted(self.host, room.id, self.bob.id, True)
        service.move_to_listener(self.host, room.id, self.bob.id)
        member = self.member(room, self.bob)
        self.assertEqual(member.role, 'listener')
        self.assertFalse(member.muted)
        changed = self.audits('room_role_changed')
        self.assertEqual(len(changed), 2)
        self.assertEqual(json.loads(changed[1].detail_json)['to_role'],
                         'listener')
        self.refused(409, service.move_to_listener, self.host, room.id,
                     self.bob.id)
        self.refused(403, service.move_to_listener, self.host, room.id,
                     self.host.id)
        service.invite(self.host, room.id, self.carol.id, 'cohost', now=NOW)
        self.refused(403, service.move_to_listener, self.bob, room.id,
                     self.carol.id)

    def test_a_cohost_moves_a_speaker_but_only_the_host_moves_a_cohost(self):
        room = self.add_room()
        service.invite(self.host, room.id, self.bob.id, 'cohost', now=NOW)
        service.invite(self.host, room.id, self.carol.id, 'speaker', now=NOW)
        service.move_to_listener(self.bob, room.id, self.carol.id)
        self.refused(403, service.move_to_listener, self.bob, room.id,
                     self.bob.id)
        service.move_to_listener(self.host, room.id, self.bob.id)
        self.refused(403, service.invite, self.bob, room.id, self.dave.id,
                     'speaker', now=NOW)

    def test_a_listener_cannot_use_staff_controls(self):
        room = self.add_room()
        service.join_room(self.bob, room.id, now=NOW)
        service.invite(self.host, room.id, self.carol.id, 'speaker', now=NOW)
        self.refused(403, service.set_muted, self.bob, room.id,
                     self.carol.id, True)
        self.refused(403, service.move_to_listener, self.bob, room.id,
                     self.carol.id)
        self.refused(403, service.remove_member, self.bob, room.id,
                     self.carol.id, now=NOW)
        self.assertEqual(self.audits('room_muted'), [])
        self.assertEqual(self.audits('room_member_removed'), [])


class VisibilityTests(ServiceCase):
    def test_a_followers_room_is_a_404_to_everyone_else(self):
        self.follow(self.bob, self.host)
        room = self.add_room(audience='followers')
        public = self.add_room()
        for user in (self.bob, self.host):
            self.assertEqual(service.get_room_for(user, room.id).id, room.id)
            self.assertIn(room.id, self.room_ids(user))
        for call in (service.get_room_for, service.visit_room,
                     service.join_room, service.add_interest,
                     service.remove_interest, service.leave_room,
                     service.raise_hand):
            error = self.refused(404, call, self.carol, room.id)
            self.assertIn('does not exist', self.text(error))
        self.assertEqual(self.room_ids(self.carol), [public.id])
        self.assertEqual(self.member(room, self.carol), None)
        service.join_room(self.bob, room.id, now=NOW)

    def test_a_user_put_on_stage_in_a_followers_room_can_see_it(self):
        room = self.add_room(audience='followers')
        service.invite(self.host, room.id, self.carol.id, 'speaker', now=NOW)
        self.assertEqual(service.get_room_for(self.carol, room.id).id,
                         room.id)
        service.remove_member(self.host, room.id, self.carol.id, now=NOW)
        self.refused(404, service.get_room_for, self.carol, room.id)

    def test_unfollowing_hides_a_followers_room_again(self):
        self.follow(self.bob, self.host)
        room = self.add_room(audience='followers')
        self.bob.unfollow(self.host)
        db.session.commit()
        self.refused(404, service.get_room_for, self.bob, room.id)

    def test_a_follower_who_joined_and_unfollowed_loses_the_room(self):
        self.follow(self.bob, self.host)
        room = self.add_room(audience='followers')
        service.join_room(self.bob, room.id, now=NOW)
        self.assertIn(room.id, self.room_ids(self.bob))
        self.bob.unfollow(self.host)
        db.session.commit()
        self.assertEqual(self.member(room, self.bob).role, 'listener')
        for call in (service.get_room_for, service.visit_room,
                     service.join_room, service.add_interest):
            self.refused(404, call, self.bob, room.id)
        self.assertNotIn(room.id, self.room_ids(self.bob))
        self.assertEqual(self.room_ids(self.bob), [])
        self.assertEqual(service.leave_room(self.bob, room.id, now=NOW).role,
                         'listener')
        self.assertEqual(service.count_role(room, 'listener'), 0)

    def test_a_speaker_who_left_or_was_moved_back_loses_the_room(self):
        room = self.add_room(audience='followers')
        for user in (self.bob, self.carol, self.dave):
            service.invite(self.host, room.id, user.id, 'speaker', now=NOW)
        service.invite(self.host, room.id, self.dave.id, 'cohost', now=NOW)
        for user in (self.bob, self.carol, self.dave):
            self.assertIn(room.id, self.room_ids(user))
        service.leave_room(self.bob, room.id, now=NOW)
        service.move_to_listener(self.host, room.id, self.carol.id)
        service.move_to_listener(self.host, room.id, self.dave.id)
        for user in (self.bob, self.carol, self.dave):
            self.assertEqual(self.member(room, user).role, 'listener')
            for call in (service.get_room_for, service.join_room):
                self.refused(404, call, user, room.id)
            self.assertEqual(self.room_ids(user), [])

    def test_a_listener_who_unfollowed_can_still_leave(self):
        self.follow(self.bob, self.host)
        room = self.add_room(audience='followers')
        service.join_room(self.bob, room.id, now=NOW)
        self.bob.unfollow(self.host)
        db.session.commit()
        self.assertEqual(service.count_role(room, 'listener'), 1)
        member = service.leave_room(self.bob, room.id, now=NOW + MINUTE)
        self.assertEqual(member.left_at, NOW + MINUTE)
        self.assertEqual(service.count_role(room, 'listener'), 0)
        self.assertIsNone(service.leave_room(self.bob, room.id))
        self.refused(404, service.get_room_for, self.bob, room.id)

    def test_a_listener_in_a_block_with_the_host_can_still_leave(self):
        for user in (self.bob, self.carol):
            self.follow(user, self.host)
        room = self.add_room(audience='followers')
        for user in (self.bob, self.carol):
            service.join_room(user, room.id, now=NOW)
        self.block(self.host, self.bob)
        self.block(self.carol, self.host)
        for user in (self.bob, self.carol):
            self.refused(404, service.get_room_for, user, room.id)
            self.assertIsNotNone(service.leave_room(user, room.id, now=NOW))
            self.assertIsNone(service.leave_room(user, room.id))
        self.assertEqual(service.count_role(room, 'listener'), 0)

    def test_a_speaker_who_is_not_a_follower_can_leave_the_stage(self):
        room = self.add_room(audience='followers')
        service.invite(self.host, room.id, self.bob.id, 'cohost', now=NOW)
        service.invite(self.host, room.id, self.carol.id, 'speaker', now=NOW)
        for user in (self.bob, self.carol):
            member = service.leave_room(user, room.id, now=NOW + MINUTE)
            self.assertEqual((member.role, member.left_at),
                             ('listener', NOW + MINUTE))
            self.refused(404, service.get_room_for, user, room.id)
        self.assertEqual(service.count_role(room, 'cohost'), 0)
        self.assertEqual(service.count_role(room, 'speaker'), 0)
        self.assertEqual(
            [entry.actor_id for entry in self.audits('room_role_changed')
             if json.loads(entry.detail_json).get('reason') == 'left'],
            [self.bob.id, self.carol.id])

    def test_leaving_still_tells_a_stranger_nothing(self):
        room = self.add_room(audience='followers')
        for user in (self.carol, self.bob):
            error = self.refused(404, service.leave_room, user, room.id)
            self.assertIn('does not exist', self.text(error))
        self.assertIsNone(self.member(room, self.carol))
        self.assertIsNone(service.visible_room(self.carol, room.id))
        self.assertIsNone(service.visible_room(self.carol, 2 ** 63))
        self.assertEqual(service.visible_room(self.host, room.id).id, room.id)

    def test_a_speaker_or_cohost_who_is_not_a_follower_keeps_the_room(self):
        room = self.add_room(audience='followers')
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        service.invite(self.host, room.id, self.carol.id, 'cohost', now=NOW)
        for user in (self.bob, self.carol):
            self.assertEqual(service.get_room_for(user, room.id).id, room.id)
            self.assertEqual(self.room_ids(user), [room.id])
        service.end_room(self.host, room.id, now=NOW)
        self.assertEqual(service.get_room_for(self.bob, room.id).id, room.id)

    def test_a_user_in_a_block_with_the_host_gets_a_404_on_a_followers_room(
            self):
        for user in (self.bob, self.carol, self.dave):
            self.follow(user, self.host)
        self.block(self.host, self.bob)
        self.block(self.carol, self.host)
        room = self.add_room(audience='followers')
        public = self.add_room()
        for user in (self.bob, self.carol):
            for call in (service.get_room_for, service.join_room):
                self.refused(404, call, user, room.id)
            self.assertEqual(self.room_ids(user), [public.id])
            self.assertEqual(service.get_room_for(user, public.id).id,
                             public.id)
        self.assertEqual(service.get_room_for(self.dave, room.id).id, room.id)
        self.assertEqual(sorted(self.room_ids(self.dave)),
                         sorted([room.id, public.id]))
        self.assertEqual(service.get_room_for(self.host, room.id).id, room.id)

    def test_a_speaker_the_host_blocks_loses_a_followers_room(self):
        room = self.add_room(audience='followers')
        service.invite(self.host, room.id, self.bob.id, 'speaker', now=NOW)
        self.block(self.host, self.bob)
        self.refused(404, service.get_room_for, self.bob, room.id)
        self.assertEqual(self.room_ids(self.bob), [])

    def test_the_list_has_live_rooms_first_then_scheduled_by_start(self):
        later = self.add_room(status='scheduled', starts_at=NOW + 2 * HOUR)
        sooner = self.add_room(status='scheduled', starts_at=NOW + HOUR)
        live = self.add_room()
        ended = self.add_room(status='ended', starts_at=NOW - HOUR)
        cancelled = self.add_room(status='cancelled', starts_at=NOW - DAY)
        self.assertEqual(self.room_ids(self.bob),
                         [live.id, sooner.id, later.id])
        self.assertEqual(self.room_ids(self.bob, 'ended'), [ended.id])
        self.assertEqual(self.room_ids(self.bob, 'cancelled'),
                         [cancelled.id])
        self.assertEqual(self.room_ids(self.bob, 'scheduled'),
                         [sooner.id, later.id])

    def test_an_ended_room_can_still_be_read(self):
        room = self.add_room(status='ended')
        self.assertEqual(service.get_room_for(self.bob, room.id).id, room.id)


class InterestTests(ServiceCase):
    def test_interest_is_added_and_removed_idempotently(self):
        room = self.scheduled()
        self.assertTrue(service.add_interest(self.bob, room.id, now=NOW))
        self.assertTrue(service.add_interest(self.bob, room.id, now=NOW))
        self.assertTrue(service.is_interested(self.bob, room))
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AudioRoomInterest)), 1)
        self.assertFalse(service.remove_interest(self.bob, room.id))
        self.assertFalse(service.remove_interest(self.bob, room.id))
        self.assertFalse(service.is_interested(self.bob, room))

    def test_only_a_scheduled_room_takes_interest(self):
        for status in ('live', 'ended', 'cancelled'):
            room = self.add_room(status=status)
            error = self.refused(409, service.add_interest, self.bob,
                                 room.id, now=NOW)
            self.assertIn(status, self.text(error))

    def test_a_user_who_removed_their_interest_is_not_told(self):
        room = self.scheduled()
        service.add_interest(self.bob, room.id, now=NOW)
        service.add_interest(self.carol, room.id, now=NOW)
        service.remove_interest(self.bob, room.id)
        service.cancel_room(self.host, room.id, now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_cancelled'), 0)
        self.assertEqual(self.notices(self.carol, 'room_cancelled'), 1)

    def test_a_follower_who_is_interested_is_told_once_at_the_start(self):
        self.follow(self.bob, self.host)
        room = self.scheduled()
        service.add_interest(self.bob, room.id, now=NOW)
        service.start_room(self.host, room.id, now=NOW)
        self.assertEqual(self.notices(self.bob, 'room_started'), 1)


class GuardTests(ServiceCase):
    def test_an_id_beyond_the_database_range_is_a_404(self):
        for room_id in UNKNOWN_IDS + (-1, 999999, True, None, '1'):
            for call in (service.get_room_for, service.visit_room,
                         service.join_room, service.leave_room,
                         service.end_room, service.cancel_room,
                         service.start_room, service.add_interest,
                         service.remove_interest, service.raise_hand,
                         service.lower_hand):
                self.refused(404, call, self.bob, room_id)
            self.refused(404, service.invite, self.host, room_id,
                         self.bob.id, 'speaker')
            self.refused(404, service.set_muted, self.host, room_id,
                         self.bob.id, True)
            self.refused(404, service.move_to_listener, self.host, room_id,
                         self.bob.id)
            self.refused(404, service.remove_member, self.host, room_id,
                         self.bob.id)

    def test_messages_are_lazy_and_read_only_inside_a_request(self):
        room = self.scheduled()
        error = self.refused(409, service.end_room, self.host, room.id,
                             now=NOW)
        self.assertIsInstance(error.message,
                              type(lazy_gettext('This room is live.')))
        self.assertEqual(
            self.text(error),
            'This room is scheduled, so it cannot be ended.')

    def test_the_new_refusals_are_lazy_too(self):
        for call in (lambda: service.clean_tags(['\x00']),
                     lambda: service.clean_title('a\x00'),
                     lambda: service.clean_title('a\ud800'),
                     lambda: service.clean_tags(['a'])):
            error = self.refused(400, call)
            self.assertIsInstance(error.message,
                                  type(lazy_gettext('This room is live.')))
        room = self.add_room(status='ended')
        error = self.refused(409, service.raise_hand, self.bob, room.id)
        self.assertEqual(self.text(error), 'This room is ended.')

    def test_the_audit_trail_has_each_staff_action(self):
        self.follow(self.bob, self.host)
        room = service.start_room_now(self.host, 'Rooftop talk', [], now=NOW)
        service.invite(self.host, room.id, self.carol.id, 'speaker', now=NOW)
        service.set_muted(self.host, room.id, self.carol.id, True)
        service.remove_member(self.host, room.id, self.carol.id, now=NOW)
        service.end_room(self.host, room.id, now=NOW)
        kinds = {entry.action for entry in db.session.scalars(
            sa.select(AuditLog))}
        self.assertEqual(kinds, {'room_started', 'room_role_changed',
                                 'room_muted', 'room_member_removed',
                                 'room_ended'})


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

    def follow(self, follower, followed):
        with self.app.app_context():
            db.session.get(User, self.ids[follower]).follow(
                db.session.get(User, self.ids[followed]))
            db.session.commit()

    def block(self, blocker, blocked):
        with self.app.app_context():
            db.session.add(UserBlock(blocker_id=self.ids[blocker],
                                     blocked_id=self.ids[blocked]))
            db.session.commit()

    def count(self, model, **filters):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model).where(
                    *(getattr(model, name) == value
                      for name, value in filters.items())))

    def send(self, method, url, user=None, **kwargs):
        headers = {}
        if user is not None:
            headers['Authorization'] = f'Bearer {self.tokens[user]}'
        return getattr(self.client, method)(url, headers=headers, **kwargs)

    def start(self, user='host', **body):
        data = {'title': 'Rooftop talk', 'start_now': True}
        data.update(body)
        response = self.send('post', '/api/audio-rooms', user, json=data)
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    def schedule(self, user='host', **body):
        data = {'title': 'Rooftop talk',
                'starts_at': (utcnow() + 2 * DAY).isoformat()}
        data.update(body)
        response = self.send('post', '/api/audio-rooms', user, json=data)
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    def act(self, room, action, user, status=200, **body):
        response = self.send(
            'post', f'/api/audio-rooms/{room["id"]}/{action}', user,
            json=body or None)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def get(self, room, user, status=200):
        response = self.send('get', f'/api/audio-rooms/{room["id"]}', user)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def roles(self, room, user='host'):
        return {entry['user']['username']: entry['role']
                for entry in self.get(room, user)['members']}


class ApiTests(ApiCase):
    def test_every_route_wants_a_token(self):
        for method, url in (
                ('get', '/api/audio-rooms'), ('post', '/api/audio-rooms'),
                ('get', '/api/audio-rooms/1'),
                ('post', '/api/audio-rooms/1/join'),
                ('post', '/api/audio-rooms/1/interest'),
                ('delete', '/api/audio-rooms/1/interest'),
                ('delete', '/api/audio-rooms/1/hand')):
            self.assertEqual(self.send(method, url).status_code, 401, url)

    def test_start_now_answers_the_live_room(self):
        self.follow('bob', 'host')
        room = self.start(tags=['music'], audience='followers')
        self.assertEqual(set(room), DETAIL_KEYS)
        self.assertEqual(room['status'], 'live')
        self.assertEqual(room['tags'], ['music'])
        self.assertEqual(room['audience'], 'followers')
        self.assertEqual(room['host'], {'id': self.ids['host'],
                                        'username': 'host'})
        self.assertEqual(room['my_role'], 'host')
        self.assertEqual(room['counts'], {'cohosts': 0, 'speakers': 0,
                                          'listeners': 0, 'hands': 0})
        self.assertEqual(
            room['members'],
            [{'user': {'id': self.ids['host'], 'username': 'host'},
              'role': 'host', 'muted': False, 'hand_raised': False}])
        self.assertEqual(room['_links']['self'],
                         '/api/audio-rooms/%d' % room['id'])
        self.assertTrue(room['started_at'].endswith('+00:00'))
        self.assertEqual(self.count(Notice, user_id=self.ids['bob'],
                                    kind='room_started'), 1)

    def test_schedule_answers_the_scheduled_room(self):
        room = self.schedule(tags=['aa', 'bb'])
        self.assertEqual(room['status'], 'scheduled')
        self.assertIsNone(room['started_at'])
        self.assertEqual(room['tags'], ['aa', 'bb'])
        self.assertEqual(self.count(Notice, kind='room_started'), 0)

    def test_create_refuses_a_bad_body(self):
        soon = (utcnow() + DAY).isoformat()
        bodies = [
            {'json': ['x']}, {'json': 'x'}, {},
            {'data': 'null', 'content_type': 'application/json'},
            {'json': {'title': 'x'}},
            {'json': {'title': 'x', 'start_now': False}},
            {'json': {'title': 'x', 'start_now': 'yes'}},
            {'json': {'title': 'x', 'start_now': True, 'starts_at': soon}},
            {'json': {'start_now': True}},
            {'json': {'title': 'x' * 81, 'start_now': True}},
            {'json': {'title': 'x', 'start_now': True,
                      'tags': ['aa', 'bb', 'cc', 'dd']}},
            {'json': {'title': 'x', 'start_now': True,
                      'audience': 'friends'}},
            {'json': {'title': 'x', 'starts_at': 'soon'}},
            {'json': {'title': 'x',
                      'starts_at': (utcnow() + 15 * DAY).isoformat()}},
            {'json': {'title': 'x',
                      'starts_at': (utcnow() - DAY).isoformat()}}]
        for body in bodies:
            response = self.send('post', '/api/audio-rooms', 'host', **body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json()['error'], 'Bad Request')
            self.assertTrue(response.get_json()['message'], body)
        self.assertEqual(self.count(AudioRoom), 0)
        self.assertEqual(self.count(Notice), 0)

    def test_the_list_hides_a_followers_room_from_everyone_else(self):
        self.follow('bob', 'host')
        public = self.start()
        followers = self.start(audience='followers')
        later = self.schedule()
        for user, expected in (
                ('host', [public['id'], followers['id'], later['id']]),
                ('bob', [public['id'], followers['id'], later['id']]),
                ('carol', [public['id'], later['id']])):
            response = self.send('get', '/api/audio-rooms', user)
            self.assertEqual(response.status_code, 200)
            items = response.get_json()['items']
            self.assertEqual(sorted(item['id'] for item in items),
                             sorted(expected), user)
            self.assertEqual(items[0]['status'], 'live')
            self.assertEqual(items[-1]['id'], later['id'])
            for item in items:
                self.assertEqual(set(item), ITEM_KEYS)
        meta = self.send('get', '/api/audio-rooms?per_page=1',
                         'host').get_json()
        self.assertEqual(meta['_meta']['total_items'], 3)
        self.assertEqual(len(meta['items']), 1)
        self.assertIn('page=2', meta['_links']['next'])
        self.assertEqual(self.send(
            'get', '/api/audio-rooms?status=scheduled',
            'host').get_json()['_meta']['total_items'], 1)
        self.assertEqual(self.send(
            'get', '/api/audio-rooms?status=bogus', 'host').status_code, 400)

    def test_a_followers_room_is_a_404_on_get_join_and_interest(self):
        self.follow('bob', 'host')
        room = self.start(audience='followers')
        scheduled = self.schedule(audience='followers')
        self.get(room, 'carol', 404)
        self.act(room, 'join', 'carol', 404)
        self.act(scheduled, 'interest', 'carol', 404)
        self.act(room, 'hand', 'carol', 404)
        self.act(room, 'invite', 'carol', 404, user_id=self.ids['dave'],
                 role='speaker')
        self.get(room, 'bob')
        self.assertEqual(self.act(room, 'join', 'bob')['my_role'], 'listener')
        self.assertEqual(self.act(scheduled, 'interest', 'bob'),
                         {'interested': True})

    def test_a_follower_who_joined_and_unfollowed_gets_a_404(self):
        self.follow('bob', 'host')
        room = self.start(audience='followers')
        self.act(room, 'join', 'bob')
        self.assertEqual(self.send('get', '/api/audio-rooms',
                                   'bob').get_json()['_meta']['total_items'],
                         1)
        with self.app.app_context():
            db.session.get(User, self.ids['bob']).unfollow(
                db.session.get(User, self.ids['host']))
            db.session.commit()
        self.get(room, 'bob', 404)
        self.act(room, 'join', 'bob', 404)
        self.act(room, 'hand', 'bob', 404)
        listing = self.send('get', '/api/audio-rooms', 'bob').get_json()
        self.assertEqual(listing['items'], [])
        self.assertEqual(listing['_meta']['total_items'], 0)
        self.assertEqual(self.get(room, 'host')['counts']['listeners'], 1)

    def unfollow(self, follower, followed):
        with self.app.app_context():
            db.session.get(User, self.ids[follower]).unfollow(
                db.session.get(User, self.ids[followed]))
            db.session.commit()

    def test_a_listener_who_unfollowed_can_leave_with_a_200(self):
        self.follow('bob', 'host')
        room = self.start(audience='followers')
        self.act(room, 'join', 'bob')
        self.assertEqual(self.get(room, 'host')['counts']['listeners'], 1)
        self.unfollow('bob', 'host')
        self.get(room, 'bob', 404)
        self.assertEqual(self.act(room, 'leave', 'bob'),
                         {'id': room['id'], 'left': True})
        self.assertEqual(self.act(room, 'leave', 'bob'),
                         {'id': room['id'], 'left': True})
        self.assertEqual(self.get(room, 'host')['counts']['listeners'], 0)
        self.assertNotIn('bob', self.roles(room))
        self.get(room, 'bob', 404)

    def test_a_speaker_who_is_not_a_follower_can_leave_with_a_200(self):
        room = self.start(audience='followers')
        self.act(room, 'invite', 'host', user_id=self.ids['bob'],
                 role='cohost')
        self.act(room, 'invite', 'host', user_id=self.ids['carol'],
                 role='speaker')
        self.assertEqual(self.get(room, 'host')['counts']['cohosts'], 1)
        for name in ('bob', 'carol'):
            self.assertEqual(self.get(room, name)['my_role'],
                             'cohost' if name == 'bob' else 'speaker')
            answer = self.act(room, 'leave', name)
            self.assertEqual(answer, {'id': room['id'], 'left': True})
            self.get(room, name, 404)
        counts = self.get(room, 'host')['counts']
        self.assertEqual((counts['cohosts'], counts['speakers']), (0, 0))
        self.assertEqual(self.roles(room), {'host': 'host'})

    def test_a_listener_in_a_block_with_the_host_can_leave(self):
        self.follow('bob', 'host')
        self.follow('carol', 'host')
        room = self.start(audience='followers')
        self.act(room, 'join', 'bob')
        self.act(room, 'join', 'carol')
        self.block('host', 'bob')
        self.block('carol', 'host')
        for name in ('bob', 'carol'):
            self.get(room, name, 404)
            self.assertEqual(self.act(room, 'leave', name),
                             {'id': room['id'], 'left': True})
        self.assertEqual(self.get(room, 'host')['counts']['listeners'], 0)

    def test_leaving_answers_the_detail_when_the_room_can_still_be_seen(self):
        self.follow('bob', 'host')
        room = self.start(audience='followers')
        self.act(room, 'join', 'bob')
        answer = self.act(room, 'leave', 'bob')
        self.assertEqual(set(answer), DETAIL_KEYS)
        self.assertIsNone(answer['my_role'])
        self.assertEqual(set(self.act(room, 'leave', 'bob')), DETAIL_KEYS)
        public = self.start()
        self.act(public, 'join', 'carol')
        self.assertEqual(set(self.act(public, 'leave', 'carol')),
                         DETAIL_KEYS)

    def test_leaving_still_gives_a_stranger_a_404(self):
        room = self.start(audience='followers')
        self.act(room, 'leave', 'carol', 404)
        self.assertEqual(self.send(
            'post', '/api/audio-rooms/%d/leave' % (2 ** 63 - 1),
            'carol').status_code, 404)
        self.assertEqual(self.send(
            'post', '/api/audio-rooms/%d/leave' % (2 ** 63),
            'carol').status_code, 404)
        self.assertEqual(self.count(AudioRoomMember, room_id=room['id']), 1)

    def test_a_followers_room_is_a_404_to_a_follower_in_a_block(self):
        self.follow('bob', 'host')
        self.follow('carol', 'host')
        room = self.start(audience='followers')
        self.block('host', 'bob')
        self.block('carol', 'host')
        for name in ('bob', 'carol'):
            self.get(room, name, 404)
            self.act(room, 'join', name, 404)
            self.assertEqual(self.send(
                'get', '/api/audio-rooms', name).get_json()['items'], [])

    def test_a_title_or_tag_with_a_nul_or_lone_surrogate_is_a_400(self):
        for body in ({'title': 'Roof\u0000top'}, {'title': 'Roof\ntop'},
                     {'title': 'Roof\ud800top'}, {'title': '\udfff'},
                     {'tags': ['mu\u0000sic']}, {'tags': ['\u0000']},
                     {'tags': ['a']}, {'tags': ['#x' * 16]}):
            for when in ({'start_now': True},
                         {'starts_at': (utcnow() + DAY).isoformat()}):
                response = self.send('post', '/api/audio-rooms', 'host',
                                     json=dict({'title': 'x'}, **when, **body))
                self.assertEqual(response.status_code, 400, (body, when))
        self.assertEqual(self.count(AudioRoom), 0)

    def test_tags_are_answered_in_their_stored_form(self):
        room = self.start(tags=['#Jazz', 'JAZZ', 'Blues'])
        self.assertEqual(room['tags'], ['jazz', 'blues'])

    def test_a_hand_in_a_finished_room_is_a_409_naming_the_state(self):
        room = self.start()
        self.act(room, 'join', 'bob')
        self.act(room, 'end', 'host')
        for method in ('post', 'delete'):
            response = self.send(
                method, f'/api/audio-rooms/{room["id"]}/hand', 'bob')
            self.assertEqual(response.status_code, 409)
            self.assertIn('ended', response.get_json()['message'])
        scheduled = self.schedule()
        self.act(scheduled, 'cancel', 'host')
        for method in ('post', 'delete'):
            response = self.send(
                method, f'/api/audio-rooms/{scheduled["id"]}/hand', 'carol')
            self.assertEqual(response.status_code, 409)
            self.assertIn('cancelled', response.get_json()['message'])

    def test_the_whole_flow_through_the_endpoints(self):
        room = self.start()
        for name in ('bob', 'carol', 'dave'):
            self.act(room, 'join', name)
        state = self.act(room, 'hand', 'bob')
        self.assertEqual(state['my_hand_raised'], True)
        self.assertEqual(
            [entry['user']['username'] for entry in state['hands']],
            ['bob'])
        self.assertEqual(state['counts']['hands'], 1)
        self.assertEqual(state['counts']['listeners'], 3)
        state = self.act(room, 'invite', 'host', user_id=self.ids['bob'],
                         role='speaker')
        self.assertEqual(state['hands'], [])
        self.assertEqual(self.roles(room), {
            'host': 'host', 'bob': 'speaker', 'carol': 'listener',
            'dave': 'listener'})
        state = self.act(room, 'mute', 'host', user_id=self.ids['bob'])
        self.assertEqual(
            [entry['muted'] for entry in state['members']
             if entry['user']['username'] == 'bob'], [True])
        state = self.act(room, 'unmute', 'host', user_id=self.ids['bob'])
        self.assertFalse(any(entry['muted'] for entry in state['members']))
        self.act(room, 'hand', 'carol')
        response = self.send(
            'delete', f'/api/audio-rooms/{room["id"]}/hand'
            f'?user_id={self.ids["carol"]}', 'host')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['hands'], [])
        self.act(room, 'hand', 'carol')
        response = self.send('delete', f'/api/audio-rooms/{room["id"]}/hand',
                             'carol')
        self.assertEqual(response.get_json()['my_hand_raised'], False)
        self.act(room, 'move-to-listener', 'host', user_id=self.ids['bob'])
        self.assertEqual(self.roles(room)['bob'], 'listener')
        self.act(room, 'remove', 'host', user_id=self.ids['dave'])
        self.assertNotIn('dave', self.roles(room))
        self.act(room, 'join', 'dave', 403)
        self.act(room, 'leave', 'carol')
        self.assertNotIn('carol', self.roles(room))
        state = self.act(room, 'end', 'host')
        self.assertEqual(state['status'], 'ended')
        self.assertEqual(state['members'], [])
        self.act(room, 'join', 'bob', 409)
        self.assertEqual(self.audit_actions(), sorted([
            'room_started', 'room_role_changed', 'room_muted',
            'room_unmuted', 'room_member_removed', 'room_ended']))

    def audit_actions(self):
        with self.app.app_context():
            return sorted(set(db.session.scalars(
                sa.select(AuditLog.action))))

    def test_an_illegal_move_names_the_state(self):
        live = self.start()
        scheduled = self.schedule()
        for room, action, state in ((live, 'cancel', 'live'),
                                    (live, 'start', 'live'),
                                    (scheduled, 'end', 'scheduled')):
            body = self.act(room, action, 'host', 409)
            self.assertEqual(body['error'], 'Conflict')
            self.assertIn(state, body['message'])
        self.act(live, 'end', 'host')
        self.assertIn('ended', self.act(live, 'end', 'host', 409)['message'])
        self.act(scheduled, 'cancel', 'host')
        self.assertIn('cancelled',
                      self.act(scheduled, 'start', 'host', 409)['message'])
        self.act(live, 'cancel', 'bob', 403)

    def test_start_moves_a_scheduled_room_live(self):
        self.follow('carol', 'host')
        room = self.schedule()
        self.act(room, 'start', 'bob', 403)
        state = self.act(room, 'start', 'host')
        self.assertEqual(state['status'], 'live')
        self.assertEqual(self.count(Notice, user_id=self.ids['carol'],
                                    kind='room_started'), 1)

    def test_the_11th_speaker_and_the_3rd_cohost_are_a_409(self):
        room = self.start()
        names = [f'guest-{n}' for n in range(11)]
        for name in names:
            self.add_user(name)
        for name in names[:10]:
            self.act(room, 'invite', 'host', user_id=self.ids[name],
                     role='speaker')
        body = self.act(room, 'invite', 'host', 409,
                        user_id=self.ids[names[10]], role='speaker')
        self.assertEqual(body['error'], 'Conflict')
        self.assertEqual(sum(1 for role in self.roles(room).values()
                             if role == 'speaker'), 10)
        for name in names[:2]:
            self.act(room, 'invite', 'host', user_id=self.ids[name],
                     role='cohost')
        self.act(room, 'invite', 'host', 409, user_id=self.ids[names[2]],
                 role='cohost')

    def test_a_removed_user_gets_a_403_on_rejoin(self):
        room = self.start()
        self.act(room, 'join', 'bob')
        self.act(room, 'remove', 'host', user_id=self.ids['bob'])
        body = self.act(room, 'join', 'bob', 403)
        self.assertEqual(body['error'], 'Forbidden')
        self.assertEqual(self.get(room, 'bob')['my_role'], None)

    def test_inviting_a_user_in_a_block_with_the_stage_is_a_409(self):
        room = self.start()
        self.block('carol', 'host')
        self.act(room, 'join', 'carol')
        self.act(room, 'invite', 'host', 409, user_id=self.ids['carol'],
                 role='speaker')
        self.act(room, 'invite', 'host', user_id=self.ids['bob'],
                 role='speaker')
        self.block('bob', 'dave')
        self.act(room, 'invite', 'host', 409, user_id=self.ids['dave'],
                 role='speaker')

    def test_the_501st_listener_sees_room_is_full(self):
        room = self.start()
        with self.app.app_context():
            db.session.add_all([
                User(username=f'listener-{n}',
                     email=f'listener-{n}@example.com') for n in range(500)])
            db.session.commit()
            db.session.execute(sa.insert(AudioRoomMember), [
                {'room_id': room['id'], 'user_id': user_id,
                 'role': 'listener', 'joined_at': utcnow()}
                for user_id in db.session.scalars(
                    sa.select(User.id).where(
                        User.username.like('listener-%')))])
            db.session.commit()
        body = self.act(room, 'join', 'bob', 409)
        self.assertEqual(body['message'], 'Room is full')

    def test_staff_polls_keep_the_room_alive(self):
        room = self.start()
        with self.app.app_context():
            stale = utcnow() - 4 * MINUTE
            db.session.execute(sa.update(AudioRoom).values(
                last_staff_seen_at=stale))
            db.session.commit()
        self.get(room, 'bob')
        with self.app.app_context():
            self.assertEqual(
                db.session.scalar(sa.select(AudioRoom.last_staff_seen_at)),
                stale)
        self.get(room, 'host')
        with self.app.app_context():
            seen = db.session.scalar(sa.select(AudioRoom.last_staff_seen_at))
            self.assertGreater(seen, stale + 3 * MINUTE)

    def test_interest_can_be_added_and_removed(self):
        room = self.schedule()
        self.assertEqual(self.act(room, 'interest', 'bob'),
                         {'interested': True})
        self.assertTrue(self.get(room, 'bob')['interested'])
        self.assertFalse(self.get(room, 'carol')['interested'])
        response = self.send(
            'delete', f'/api/audio-rooms/{room["id"]}/interest', 'bob')
        self.assertEqual(response.get_json(), {'interested': False})
        self.assertFalse(self.get(room, 'bob')['interested'])
        live = self.start()
        body = self.act(live, 'interest', 'bob', 409)
        self.assertIn('live', body['message'])

    def test_a_late_room_is_cancelled_by_the_job_and_the_api_shows_it(self):
        room = self.schedule()
        self.act(room, 'interest', 'bob')
        with self.app.app_context():
            db.session.execute(sa.update(AudioRoom).values(
                starts_at=utcnow() - 31 * MINUTE))
            db.session.commit()
            counts = jobs.rooms_tick()
        self.assertEqual(counts['cancelled'], 1)
        self.assertEqual(self.get(room, 'bob')['status'], 'cancelled')
        self.assertEqual(self.count(Notice, user_id=self.ids['bob'],
                                    kind='room_cancelled'), 1)

    def test_an_id_that_cannot_match_is_a_404(self):
        targets = (('get', ''), ('post', '/join'), ('post', '/leave'),
                   ('post', '/start'), ('post', '/end'), ('post', '/cancel'),
                   ('post', '/hand'), ('delete', '/hand'),
                   ('post', '/interest'), ('delete', '/interest'),
                   ('post', '/invite'), ('post', '/mute'),
                   ('post', '/unmute'), ('post', '/move-to-listener'),
                   ('post', '/remove'))
        body = {'user_id': self.ids['bob'], 'role': 'speaker'}
        for room_id in UNKNOWN_IDS + (999999,):
            for method, suffix in targets:
                response = self.send(
                    method, f'/api/audio-rooms/{room_id}{suffix}', 'host',
                    json=body if method == 'post' else None)
                self.assertEqual(response.status_code, 404,
                                 (method, room_id, suffix))

    def test_the_host_lowers_a_hand_by_query_or_by_body(self):
        room = self.start()
        for name in ('bob', 'carol'):
            self.act(room, 'join', name)
            self.act(room, 'hand', name)
        url = f'/api/audio-rooms/{room["id"]}/hand'
        response = self.send('delete', url, 'host',
                             query_string={'user_id': self.ids['bob']})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([entry['user']['username']
                          for entry in response.get_json()['hands']],
                         ['carol'])
        response = self.send('delete', url, 'host',
                             json={'user_id': self.ids['carol']})
        self.assertEqual(response.get_json()['hands'], [])
        self.act(room, 'hand', 'bob')
        response = self.send('delete', url, 'bob')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()['my_hand_raised'])

    def test_a_staff_action_refuses_a_bad_user_id(self):
        room = self.start()
        for body in ({}, {'user_id': 'bob'}, {'user_id': True},
                     {'user_id': 1.5}, {'user_id': None}):
            for action in ('invite', 'mute', 'unmute', 'move-to-listener',
                           'remove'):
                response = self.send(
                    'post', f'/api/audio-rooms/{room["id"]}/{action}',
                    'host', json=dict(body, role='speaker'))
                self.assertEqual(response.status_code, 400, (action, body))
        url = f'/api/audio-rooms/{room["id"]}/hand'
        for value in ('abc', '1.5', '', '-', '\u00b2', '--5', '+5', ' 5',
                      '5 ', '5\n', '\u0663', '1e3', '0x5', '1' * 20,
                      '9' * 4301):
            response = self.send('delete', url, 'host',
                                 query_string={'user_id': value})
            self.assertEqual(response.status_code, 400, value[:20])
        for value in ('-5', '0', '007', '9' * 19):
            response = self.send('delete', url, 'host',
                                 query_string={'user_id': value})
            self.assertEqual(response.status_code, 404, value)
        for body in ({'user_id': 'abc'}, {'user_id': '\u00b2'},
                     {'user_id': True}, {'user_id': 1.5}):
            response = self.send('delete', url, 'host', json=body)
            self.assertEqual(response.status_code, 400, body)
        response = self.send('post', f'/api/audio-rooms/{room["id"]}/invite',
                             'host', json=['x'])
        self.assertEqual(response.status_code, 400)
        self.act(room, 'invite', 'host', 400, user_id=self.ids['bob'],
                 role='listener')
        self.act(room, 'invite', 'host', 404, user_id=999999, role='speaker')


if __name__ == '__main__':
    unittest.main(verbosity=2)
