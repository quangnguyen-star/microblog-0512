#!/usr/bin/env python
from datetime import datetime, timedelta
import html
import json
import os
import re
import tempfile
import unittest
from unittest import mock
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask import url_for
from flask_migrate import upgrade, downgrade
import sqlalchemy as sa
from app import create_app, db
from app.events import EventError, effective_status, service
from app.models import (
    Event, EventRsvp, Notice, Post, User, event_cohost)
from app.moderation import rules, utcnow
from config import Config

MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations')
MODERATION_HEAD = 'b4e7c1d92f58'
EVENTS_HEAD = 'c2f6a9d83e15'
COUNTRIES = [('DE', 'Germany'), ('VN', 'Vietnam')]
GENERIC = 'You have a new notification.'
DROP = object()


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    POSTS_PER_PAGE = 10


class MigrationCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        uri = 'sqlite:///' + os.path.join(self.directory.name, 'migration.db')

        class MigrationConfig(TestConfig):
            SQLALCHEMY_DATABASE_URI = uri

        self.app = create_app(MigrationConfig)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.directory.cleanup()

    def migrate_to(self, revision):
        with self.app.app_context():
            db.engine.dispose()
            upgrade(directory=MIGRATIONS, revision=revision)

    def migrate_down_to(self, revision):
        with self.app.app_context():
            db.engine.dispose()
            downgrade(directory=MIGRATIONS, revision=revision)

    def inspect(self):
        with self.app.app_context():
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            tables = set(inspector.get_table_names())
            columns = {name: {c['name']: c
                              for c in inspector.get_columns(name)}
                       for name in tables}
            indexes = {name: {i['name']: i['column_names']
                              for i in inspector.get_indexes(name)}
                       for name in tables}
            uniques = {name: {u['name']: u['column_names']
                              for u in inspector.get_unique_constraints(name)}
                       for name in tables}
            keys = {name: inspector.get_foreign_keys(name)
                    for name in tables}
            primary = {name: inspector.get_pk_constraint(name)
                       ['constrained_columns'] for name in tables}
            return tables, columns, indexes, uniques, keys, primary

    def test_there_is_a_single_head_on_top_of_the_moderation_revision(self):
        config = AlembicConfig()
        config.set_main_option('script_location', MIGRATIONS)
        script = ScriptDirectory.from_config(config)
        self.assertEqual(script.get_heads(), [EVENTS_HEAD])
        self.assertEqual(script.get_revision(EVENTS_HEAD).down_revision,
                         MODERATION_HEAD)

    def test_upgrade_creates_the_tables_columns_and_indexes(self):
        self.migrate_to(MODERATION_HEAD)
        tables, columns, *_ = self.inspect()
        self.assertNotIn('event', tables)
        self.assertNotIn('event_id', columns['post'])
        self.migrate_to(EVENTS_HEAD)
        tables, columns, indexes, uniques, keys, primary = self.inspect()
        for name in ('event', 'event_cohost', 'event_rsvp'):
            self.assertIn(name, tables)
        self.assertEqual(
            set(columns['event']),
            {'id', 'creator_id', 'title', 'description', 'place', 'country',
             'starts_at', 'ends_at', 'end_explicit', 'capacity', 'status',
             'created_at', 'updated_at', 'cancelled_at'})
        self.assertEqual(
            set(columns['event_rsvp']),
            {'id', 'event_id', 'user_id', 'status', 'queued_at',
             'reminded_at', 'created_at', 'updated_at'})
        self.assertEqual(set(columns['event_cohost']),
                         {'event_id', 'user_id'})
        self.assertEqual(primary['event_cohost'], ['event_id', 'user_id'])
        self.assertTrue(columns['post']['event_id']['nullable'])
        self.assertEqual(columns['event']['title']['type'].length, 120)
        self.assertEqual(columns['event']['place']['type'].length, 200)
        self.assertEqual(columns['event']['country']['type'].length, 2)
        self.assertEqual(columns['event']['status']['type'].length, 16)
        self.assertEqual(columns['event_rsvp']['status']['type'].length, 10)
        self.assertEqual(indexes['event']['ix_event_creator_id'],
                         ['creator_id'])
        self.assertEqual(indexes['event']['ix_event_starts_at'],
                         ['starts_at'])
        self.assertEqual(indexes['event']['ix_event_status_starts_at'],
                         ['status', 'starts_at'])
        self.assertEqual(
            indexes['event_rsvp']['ix_event_rsvp_event_id_status'],
            ['event_id', 'status'])
        self.assertEqual(uniques['event_rsvp'],
                         {'uq_event_rsvp_event_id_user_id':
                          ['event_id', 'user_id']})
        post_keys = {key['name']: key for key in keys['post']}
        self.assertEqual(post_keys['fk_post_event_id_event']['referred_table'],
                         'event')
        self.assertEqual(
            post_keys['fk_post_event_id_event'].get('options', {}).get(
                'ondelete'), 'SET NULL')

    def test_the_migration_and_the_models_agree_on_the_columns(self):
        self.migrate_to(EVENTS_HEAD)
        _, columns, *_ = self.inspect()
        with self.app.app_context():
            for name in ('event', 'event_cohost', 'event_rsvp'):
                self.assertEqual(set(columns[name]),
                                 set(db.metadata.tables[name].columns.keys()),
                                 name)
            self.assertIn('event_id', db.metadata.tables['post'].columns)
        self.assertIn('event_id', columns['post'])

    def test_the_database_fills_in_the_event_defaults(self):
        self.migrate_to(EVENTS_HEAD)
        with self.app.app_context():
            db.session.execute(sa.text(
                'INSERT INTO "user" (id, username, email) '
                "VALUES (1, 'old', 'old@example.com')"))
            db.session.execute(sa.text(
                'INSERT INTO event (creator_id, title, place, starts_at, '
                'ends_at, created_at, updated_at) VALUES (1, :title, '
                ":place, '2030-01-01 10:00:00', '2030-01-01 13:00:00', "
                "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"),
                {'title': 'Meetup', 'place': 'Roof'})
            db.session.commit()
            status, explicit, capacity = db.session.execute(sa.text(
                'SELECT status, end_explicit, capacity FROM event')).one()
        self.assertEqual(status, 'draft')
        self.assertFalse(explicit)
        self.assertIsNone(capacity)

    def test_upgrade_keeps_existing_posts_without_an_event(self):
        self.migrate_to(MODERATION_HEAD)
        with self.app.app_context():
            db.session.execute(sa.text(
                'INSERT INTO "user" (id, username, email) '
                "VALUES (1, 'old', 'old@example.com')"))
            db.session.execute(sa.text(
                'INSERT INTO post (id, body, timestamp, user_id) '
                "VALUES (1, 'old post', '2026-01-01 00:00:00', 1)"))
            db.session.commit()
        self.migrate_to(EVENTS_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            body, event_id = db.session.execute(sa.text(
                'SELECT body, event_id FROM post WHERE id = 1')).one()
        self.assertEqual(body, 'old post')
        self.assertIsNone(event_id)

    def test_downgrade_drops_everything_it_added_and_keeps_rows(self):
        self.migrate_to(MODERATION_HEAD)
        with self.app.app_context():
            db.session.execute(sa.text(
                'INSERT INTO "user" (id, username, email) '
                "VALUES (1, 'old', 'old@example.com')"))
            db.session.execute(sa.text(
                'INSERT INTO post (id, body, timestamp, user_id) '
                "VALUES (1, 'old post', '2026-01-01 00:00:00', 1)"))
            db.session.commit()
        self.migrate_to(EVENTS_HEAD)
        self.migrate_down_to(MODERATION_HEAD)
        tables, columns, _, _, keys, _ = self.inspect()
        for name in ('event', 'event_cohost', 'event_rsvp'):
            self.assertNotIn(name, tables)
        self.assertNotIn('event_id', columns['post'])
        self.assertNotIn('fk_post_event_id_event',
                         [key['name'] for key in keys['post']])
        self.assertIn('moderation_status', columns['post'])
        with self.app.app_context():
            db.engine.dispose()
            body = db.session.scalar(sa.text('SELECT body FROM post'))
        self.assertEqual(body, 'old post')

    def test_upgrade_after_a_downgrade_works_again(self):
        self.migrate_to(EVENTS_HEAD)
        self.migrate_down_to(MODERATION_HEAD)
        self.migrate_to(EVENTS_HEAD)
        tables, *_ = self.inspect()
        self.assertIn('event_rsvp', tables)


class EventsCase(unittest.TestCase):
    """Services against in-memory SQLite, with the country list mocked."""

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        patcher = mock.patch('app.countries.get_countries',
                             return_value=COUNTRIES)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ('alice', 'bob', 'carol', 'dave', 'erin', 'frank'):
            user = User(username=name, email=f'{name}@example.com')
            db.session.add(user)
            setattr(self, name, user)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def fields(self, days=3, **overrides):
        start = utcnow() + timedelta(days=days)
        data = {
            'title': 'Rooftop meetup',
            'description': 'Bring snacks',
            'place': 'The roof',
            'country': 'DE',
            'date': start.strftime('%Y-%m-%d'),
            'start_time': '10:00',
        }
        for key, value in overrides.items():
            if value is DROP:
                data.pop(key, None)
            else:
                data[key] = value
        return data

    def make_event(self, creator=None, publish=True, days=3, **overrides):
        return service.create_event(
            creator or self.alice, self.fields(days, **overrides),
            publish=publish)

    def end_event(self, event, days_ago=1):
        event.starts_at = utcnow() - timedelta(days=days_ago, hours=3)
        event.ends_at = event.starts_at + timedelta(hours=3)
        db.session.commit()

    def refused(self, status, func, *args, **kwargs):
        with self.assertRaises(EventError) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def notices(self, kind, user=None):
        query = sa.select(Notice).where(Notice.kind == kind).order_by(
            Notice.id)
        if user is not None:
            query = query.where(Notice.user_id == user.id)
        return list(db.session.scalars(query))

    def notified(self, kind):
        """How many notices of a kind each user has, by username."""
        counts = {}
        for notice in self.notices(kind):
            counts[notice.user.username] = counts.get(
                notice.user.username, 0) + 1
        return counts

    def statuses(self, event):
        rows = db.session.execute(
            sa.select(User.username, EventRsvp.status)
            .join(EventRsvp, EventRsvp.user_id == User.id)
            .where(EventRsvp.event_id == event.id))
        return {name: status for name, status in rows}

    def event_count(self):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(Event))


class CreateEventCase(EventsCase):
    def test_a_new_event_is_a_draft_by_default(self):
        event = service.create_event(
            self.alice, self.fields(title='  Rooftop meetup  '))
        self.assertIsNotNone(event.id)
        self.assertEqual(event.status, 'draft')
        self.assertEqual(event.title, 'Rooftop meetup')
        self.assertEqual(event.description, 'Bring snacks')
        self.assertEqual(event.place, 'The roof')
        self.assertEqual(event.country, 'DE')
        self.assertEqual(event.creator.id, self.alice.id)
        self.assertEqual(event.cohosts, [])
        self.assertIsNone(event.capacity)
        self.assertIsNone(event.cancelled_at)
        self.assertIsNotNone(event.created_at)
        self.assertIsNotNone(event.updated_at)

    def test_publish_creates_a_published_event(self):
        event = self.make_event(publish=True)
        self.assertEqual(event.status, 'published')

    def test_the_end_is_the_given_end_or_three_hours_after_the_start(self):
        plain = self.make_event()
        self.assertFalse(plain.end_explicit)
        self.assertEqual(plain.ends_at, plain.starts_at + timedelta(hours=3))
        explicit = self.make_event(end_time='12:30')
        self.assertTrue(explicit.end_explicit)
        self.assertEqual(explicit.ends_at,
                         explicit.starts_at.replace(hour=12, minute=30))
        self.assertEqual(explicit.starts_at.hour, 10)

    def test_the_end_can_cross_midnight_only_by_default(self):
        event = self.make_event(start_time='23:00')
        self.assertEqual(event.ends_at, event.starts_at + timedelta(hours=3))
        self.assertNotEqual(event.ends_at.date(), event.starts_at.date())

    def test_optional_fields_can_be_left_out(self):
        event = self.make_event(description=DROP, end_time='',
                                capacity='')
        self.assertIsNone(event.description)
        self.assertIsNone(event.capacity)
        self.assertFalse(event.end_explicit)
        blank = self.make_event(description='   ', capacity=None)
        self.assertIsNone(blank.description)

    def test_limits_are_inclusive(self):
        event = self.make_event(title='t' * 120, place='p' * 200,
                                description='d' * 2000, capacity='12')
        self.assertEqual(len(event.title), 120)
        self.assertEqual(len(event.place), 200)
        self.assertEqual(len(event.description), 2000)
        self.assertEqual(event.capacity, 12)

    def test_each_invalid_field_is_a_400_and_stores_nothing(self):
        cases = {
            'blank title': {'title': '   '},
            'missing title': {'title': DROP},
            'title that is not text': {'title': 5},
            'long title': {'title': 't' * 121},
            'long description': {'description': 'd' * 2001},
            'description that is not text': {'description': ['a']},
            'blank place': {'place': ''},
            'missing place': {'place': DROP},
            'long place': {'place': 'p' * 201},
            'missing date': {'date': DROP},
            'date that does not exist': {'date': '2030-02-30'},
            'date in the wrong shape': {'date': '03/12/2030'},
            'date without zeros': {'date': '2030-1-5'},
            'missing start time': {'start_time': DROP},
            'start time out of range': {'start_time': '25:00'},
            'start time without a zero': {'start_time': '9:00'},
            'end time out of range': {'end_time': '99:99'},
            'end equal to the start': {'end_time': '10:00'},
            'end before the start': {'end_time': '09:59'},
            'capacity zero': {'capacity': 0},
            'negative capacity': {'capacity': -3},
            'capacity text': {'capacity': 'many'},
            'capacity decimal': {'capacity': '1.5'},
            'capacity float': {'capacity': 2.0},
            'capacity bool': {'capacity': True},
            'capacity too large': {'capacity': 2 ** 31},
            'co-hosts as a string': {'cohosts': 'bob'},
            'unknown co-host': {'cohosts': ['bob', 'nobody']},
            'co-host that is not text': {'cohosts': [7]},
            'four co-hosts': {'cohosts': ['bob', 'carol', 'dave', 'erin']},
            'the creator as a co-host': {'cohosts': ['alice']},
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                error = self.refused(400, service.create_event, self.alice,
                                     self.fields(**overrides))
                with self.app.test_request_context():
                    self.assertTrue(str(error.message))
        self.assertEqual(self.event_count(), 0)

    def test_the_start_must_be_in_the_future(self):
        yesterday = utcnow() - timedelta(days=1)
        self.refused(400, service.create_event, self.alice,
                     self.fields(date=yesterday.strftime('%Y-%m-%d')))
        earlier_today = utcnow() - timedelta(minutes=2)
        self.refused(400, service.create_event, self.alice, self.fields(
            date=earlier_today.strftime('%Y-%m-%d'),
            start_time=earlier_today.strftime('%H:%M')))
        self.assertEqual(self.event_count(), 0)

    def test_country_is_required_and_checked_when_there_is_a_list(self):
        for value in (DROP, '', '  ', 'ZZ', 'DEU', 'D', '12'):
            with self.subTest(repr(value)):
                self.refused(400, service.create_event, self.alice,
                             self.fields(country=value))
        self.assertEqual(self.make_event(country='VN').country, 'VN')
        self.assertEqual(self.make_event(country='de').country, 'DE')

    def test_country_is_optional_and_checked_for_shape_without_a_list(self):
        with mock.patch('app.countries.get_countries', return_value=None):
            self.assertIsNone(self.make_event(country=DROP).country)
            self.assertIsNone(self.make_event(country='').country)
            self.assertIsNone(self.make_event(country=None).country)
            self.assertEqual(self.make_event(country='vn').country, 'VN')
            self.assertEqual(self.make_event(country='ZZ').country, 'ZZ')
            for value in ('VNM', 'V', '12', 'V1', 7):
                with self.subTest(repr(value)):
                    self.refused(400, service.create_event, self.alice,
                                 self.fields(country=value))

    def test_cohosts_are_stored_and_duplicates_collapse(self):
        event = self.make_event(cohosts=['bob', 'carol', 'bob', ' carol '])
        self.assertEqual(sorted(user.username for user in event.cohosts),
                         ['bob', 'carol'])
        three = self.make_event(cohosts=['bob', 'carol', 'dave'])
        self.assertEqual(len(three.cohosts), 3)
        self.assertTrue(service.is_host(self.bob, event))
        self.assertTrue(service.is_host(self.alice, event))
        self.assertFalse(service.is_host(self.dave, event))

    def test_unknown_keys_are_ignored(self):
        event = service.create_event(
            self.alice, self.fields(status='cancelled', creator_id=99))
        self.assertEqual(event.status, 'draft')
        self.assertEqual(event.creator_id, self.alice.id)


class UpdateEventCase(EventsCase):
    def test_keys_left_out_keep_their_value(self):
        event = self.make_event(end_time='12:00', capacity=4,
                                cohosts=['bob'])
        starts_at, ends_at = event.starts_at, event.ends_at
        service.update_event(self.alice, event, {'title': 'New title'})
        self.assertEqual(event.title, 'New title')
        self.assertEqual(event.place, 'The roof')
        self.assertEqual(event.description, 'Bring snacks')
        self.assertEqual(event.country, 'DE')
        self.assertEqual(event.starts_at, starts_at)
        self.assertEqual(event.ends_at, ends_at)
        self.assertTrue(event.end_explicit)
        self.assertEqual(event.capacity, 4)
        self.assertEqual([user.username for user in event.cohosts], ['bob'])

    def test_a_draft_and_a_published_event_can_be_changed(self):
        for publish in (False, True):
            event = self.make_event(publish=publish)
            service.update_event(self.alice, event, {'place': 'The cellar'})
            self.assertEqual(event.place, 'The cellar')

    def test_the_schedule_can_be_changed(self):
        event = self.make_event()
        new_day = (event.starts_at + timedelta(days=2)).strftime('%Y-%m-%d')
        service.update_event(self.alice, event, {
            'date': new_day, 'start_time': '14:15', 'end_time': '15:00'})
        self.assertEqual(event.starts_at.strftime('%Y-%m-%d %H:%M'),
                         new_day + ' 14:15')
        self.assertEqual(event.ends_at.strftime('%H:%M'), '15:00')
        self.assertTrue(event.end_explicit)
        service.update_event(self.alice, event, {'end_time': ''})
        self.assertFalse(event.end_explicit)
        self.assertEqual(event.ends_at, event.starts_at + timedelta(hours=3))

    def test_a_moved_start_with_a_kept_end_must_stay_before_it(self):
        event = self.make_event(end_time='12:00')
        self.refused(400, service.update_event, self.alice, event,
                     {'start_time': '12:30'})
        self.assertEqual(event.starts_at.hour, 10)

    def test_every_invalid_field_is_a_400_on_update_too(self):
        event = self.make_event(capacity=3)
        cases = [{'title': ''}, {'title': 'x' * 121}, {'place': ' '},
                 {'description': 'd' * 2001}, {'country': 'ZZ'},
                 {'country': ''}, {'date': 'tomorrow'},
                 {'start_time': '10-00'}, {'end_time': '09:00'},
                 {'capacity': 0}, {'capacity': 'x'},
                 {'cohosts': ['nobody']}, {'cohosts': ['alice']},
                 {'cohosts': ['bob', 'carol', 'dave', 'erin']}]
        for overrides in cases:
            with self.subTest(overrides):
                self.refused(400, service.update_event, self.alice, event,
                             overrides)
        self.assertEqual(event.title, 'Rooftop meetup')
        self.assertEqual(self.notices('event_updated'), [])

    def test_the_country_list_is_read_before_the_event_is_locked(self):
        event = self.make_event()
        order = []
        real_lock = service.lock_event

        def lock(locked):
            order.append('lock')
            return real_lock(locked)

        def countries_list():
            order.append('countries')
            return COUNTRIES

        with mock.patch.object(service, 'lock_event', side_effect=lock), \
                mock.patch('app.countries.get_countries',
                           side_effect=countries_list):
            service.update_event(self.alice, event, {'country': 'VN'})
            self.assertEqual(order, ['countries', 'lock'])
            del order[:]
            service.update_event(self.alice, event, {'title': 'No country'})
            self.assertEqual(order, ['lock'])
        self.assertEqual(event.country, 'VN')

    def test_a_country_that_is_not_on_the_list_is_still_a_400_on_update(self):
        event = self.make_event()
        self.refused(400, service.update_event, self.alice, event,
                     {'country': 'ZZ'})
        with mock.patch('app.countries.get_countries', return_value=None):
            self.refused(400, service.update_event, self.alice, event,
                         {'country': 'DEU'})
            service.update_event(self.alice, event, {'country': 'zz'})
        self.assertEqual(event.country, 'ZZ')

    def test_a_start_moved_into_the_past_is_a_400(self):
        event = self.make_event()
        yesterday = (utcnow() - timedelta(days=1)).strftime('%Y-%m-%d')
        self.refused(400, service.update_event, self.alice, event,
                     {'date': yesterday})

    def test_an_event_under_way_can_still_be_edited(self):
        event = self.make_event()
        event.starts_at = (utcnow() - timedelta(hours=1)).replace(
            second=0, microsecond=0)
        event.ends_at = event.starts_at + timedelta(hours=3)
        db.session.commit()
        self.assertEqual(effective_status(event), 'published')
        service.update_event(self.alice, event, {'title': 'Still going'})
        self.assertEqual(event.title, 'Still going')
        same_start = {'date': event.starts_at.strftime('%Y-%m-%d'),
                      'start_time': event.starts_at.strftime('%H:%M')}
        service.update_event(self.alice, event, same_start)
        self.assertEqual(event.ends_at, event.starts_at + timedelta(hours=3))
        earlier = utcnow() - timedelta(hours=2)
        self.refused(400, service.update_event, self.alice, event, {
            'date': earlier.strftime('%Y-%m-%d'),
            'start_time': earlier.strftime('%H:%M')})

    def test_only_hosts_can_edit(self):
        event = self.make_event(cohosts=['bob'])
        self.refused(403, service.update_event, self.carol, event,
                     {'title': 'Hijacked'})
        service.update_event(self.bob, event, {'title': 'By a co-host'})
        self.assertEqual(event.title, 'By a co-host')

    def test_the_403_comes_before_the_409_and_the_409_before_the_400(self):
        event = self.make_event()
        service.cancel_event(self.alice, event)
        self.refused(403, service.update_event, self.carol, event,
                     {'title': ''})
        self.refused(409, service.update_event, self.alice, event,
                     {'title': ''})
        fresh = self.make_event()
        self.refused(400, service.update_event, self.alice, fresh,
                     {'title': ''})

    def test_a_cohost_cannot_change_the_cohost_list(self):
        event = self.make_event(cohosts=['bob'])
        self.refused(403, service.update_event, self.bob, event,
                     {'cohosts': ['bob', 'carol']})
        self.refused(403, service.update_event, self.bob, event,
                     {'cohosts': []})
        self.refused(403, service.update_event, self.bob, event,
                     {'cohosts': 'nonsense', 'title': 'Sneaky'})
        self.assertEqual(event.title, 'Rooftop meetup')
        self.assertEqual([user.username for user in event.cohosts], ['bob'])
        service.update_event(self.bob, event, {'cohosts': ['bob'],
                                               'title': 'Same list'})
        self.assertEqual(event.title, 'Same list')

    def test_the_creator_can_change_the_cohost_list(self):
        event = self.make_event(cohosts=['bob'])
        service.update_event(self.alice, event, {'cohosts': ['carol', 'dave']})
        self.assertEqual(sorted(user.username for user in event.cohosts),
                         ['carol', 'dave'])
        service.update_event(self.alice, event, {'cohosts': []})
        self.assertEqual(event.cohosts, [])

    def test_only_a_draft_or_a_published_event_can_be_edited(self):
        cancelled = self.make_event()
        service.cancel_event(self.alice, cancelled)
        self.refused(409, service.update_event, self.alice, cancelled,
                     {'title': 'Too late'})
        ended = self.make_event()
        self.end_event(ended)
        self.refused(409, service.update_event, self.alice, ended,
                     {'title': 'Too late'})
        self.assertEqual(ended.title, 'Rooftop meetup')

    def test_capacity_cannot_go_below_the_people_going(self):
        event = self.make_event(capacity=3)
        for user in (self.bob, self.carol, self.dave):
            service.set_rsvp(user, event, 'going')
        self.refused(400, service.update_event, self.alice, event,
                     {'capacity': 2})
        self.assertEqual(event.capacity, 3)
        service.update_event(self.alice, event, {'capacity': 3})
        service.update_event(self.alice, event, {'capacity': 10})
        self.assertEqual(event.capacity, 10)

    def test_a_waitlisted_user_does_not_count_against_the_new_capacity(self):
        event = self.make_event(capacity=5)
        service.set_rsvp(self.bob, event, 'going')
        service.set_rsvp(self.carol, event, 'going')
        db.session.add(EventRsvp(event_id=event.id, user_id=self.dave.id,
                                 status='waitlist', queued_at=utcnow()))
        db.session.commit()
        service.update_event(self.alice, event, {'capacity': 2})
        self.assertEqual(event.capacity, 2)
        self.assertEqual(self.statuses(event)['dave'], 'waitlist')
        self.refused(400, service.update_event, self.alice, event,
                     {'capacity': 1})

    def test_a_higher_capacity_promotes_the_waitlist_in_order(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol, self.dave, self.erin):
            service.set_rsvp(user, event, 'going')
        service.update_event(self.alice, event, {'capacity': 3})
        self.assertEqual(self.statuses(event), {
            'bob': 'going', 'carol': 'going', 'dave': 'going',
            'erin': 'waitlist'})
        self.assertEqual(self.notified('event_waitlist_promoted'),
                         {'carol': 1, 'dave': 1})
        self.assertEqual(self.notified('event_updated'),
                         {'bob': 1, 'carol': 1, 'dave': 1, 'erin': 1})

    def test_clearing_the_capacity_promotes_everyone(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol, self.dave):
            service.set_rsvp(user, event, 'going')
        service.update_event(self.alice, event, {'capacity': ''})
        self.assertIsNone(event.capacity)
        self.assertEqual(set(self.statuses(event).values()), {'going'})
        self.assertEqual(self.notified('event_waitlist_promoted'),
                         {'carol': 1, 'dave': 1})

    def test_a_lower_capacity_with_room_promotes_nobody(self):
        event = self.make_event(capacity=5)
        service.set_rsvp(self.bob, event, 'going')
        service.update_event(self.alice, event, {'capacity': 2})
        self.assertEqual(self.notices('event_waitlist_promoted'), [])
        service.update_event(self.alice, event, {'capacity': 1})
        self.assertEqual(event.capacity, 1)


class UpdateNoticeCase(EventsCase):
    def responding_event(self):
        """alice hosts; she, bob, carol, dave and erin have answered, frank
        has not."""
        event = self.make_event(capacity=2)
        service.set_rsvp(self.alice, event, 'going')
        service.set_rsvp(self.bob, event, 'going')
        service.set_rsvp(self.carol, event, 'maybe')
        service.set_rsvp(self.dave, event, 'not_going')
        service.set_rsvp(self.erin, event, 'going')
        self.assertEqual(self.statuses(event)['erin'], 'waitlist')
        return event

    def test_every_responder_gets_exactly_one_notice(self):
        event = self.responding_event()
        service.update_event(self.alice, event, {'title': 'Renamed'})
        self.assertEqual(self.notified('event_updated'), {
            'alice': 1, 'bob': 1, 'carol': 1, 'dave': 1, 'erin': 1})

    def test_the_notice_carries_the_event_title_and_start(self):
        event = self.make_event()
        service.set_rsvp(self.bob, event, 'going')
        service.update_event(self.alice, event, {'title': 'Renamed'})
        notice, = self.notices('event_updated')
        self.assertEqual(notice.user_id, self.bob.id)
        self.assertIsNone(notice.post_id)
        self.assertEqual(json.loads(notice.data_json), {
            'event_id': event.id, 'title': 'Renamed',
            'starts_at': event.starts_at.isoformat()})
        self.assertIn('event_updated', rules.NOTICE_KINDS)

    def test_a_save_that_changes_nothing_sends_nothing(self):
        event = self.responding_event()
        same = {'title': event.title, 'description': event.description,
                'place': event.place, 'country': event.country,
                'date': event.starts_at.strftime('%Y-%m-%d'),
                'start_time': event.starts_at.strftime('%H:%M'),
                'end_time': '', 'capacity': '2', 'cohosts': []}
        service.update_event(self.alice, event, same)
        service.update_event(self.alice, event, {})
        service.update_event(self.alice, event, {'title': '  Rooftop meetup '})
        self.assertEqual(self.notices('event_updated'), [])

    def test_a_cohost_change_alone_sends_nothing(self):
        event = self.responding_event()
        service.update_event(self.alice, event, {'cohosts': ['frank']})
        self.assertEqual([user.username for user in event.cohosts], ['frank'])
        self.assertEqual(self.notices('event_updated'), [])

    def test_a_cohost_change_with_a_real_change_sends_one_notice(self):
        event = self.responding_event()
        service.update_event(self.alice, event, {
            'cohosts': ['frank'], 'place': 'The cellar'})
        self.assertEqual(self.notified('event_updated'), {
            'alice': 1, 'bob': 1, 'carol': 1, 'dave': 1, 'erin': 1})

    def test_each_kind_of_change_sends_one_notice_per_responder(self):
        event = self.make_event()
        service.set_rsvp(self.bob, event, 'going')
        next_day = (event.starts_at + timedelta(days=1)).strftime('%Y-%m-%d')
        changes = [
            {'title': 'Another title'},
            {'description': 'Another description'},
            {'description': ''},
            {'place': 'Another place'},
            {'country': 'VN'},
            {'date': next_day},
            {'start_time': '11:00'},
            {'end_time': '13:00'},
            {'end_time': ''},
            {'capacity': 5},
            {'capacity': ''},
        ]
        for count, change in enumerate(changes, start=1):
            with self.subTest(change):
                service.update_event(self.alice, event, change)
                self.assertEqual(len(self.notices('event_updated', self.bob)),
                                 count)

    def test_two_saves_send_two_notices(self):
        event = self.make_event()
        service.set_rsvp(self.bob, event, 'going')
        service.update_event(self.alice, event, {'title': 'One'})
        service.update_event(self.alice, event, {'title': 'One'})
        service.update_event(self.alice, event, {'title': 'Two'})
        self.assertEqual(len(self.notices('event_updated')), 2)

    def test_a_draft_has_nobody_to_tell(self):
        event = self.make_event(publish=False)
        service.update_event(self.alice, event, {'title': 'Renamed'})
        self.assertEqual(self.notices('event_updated'), [])

    def test_a_changed_start_clears_the_reminders(self):
        event = self.make_event()
        service.set_rsvp(self.bob, event, 'going')
        service.set_rsvp(self.carol, event, 'maybe')
        db.session.execute(sa.update(EventRsvp).values(
            reminded_at=utcnow()))
        db.session.commit()
        service.update_event(self.alice, event, {'title': 'Renamed'})
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.count()).select_from(
                EventRsvp).where(EventRsvp.reminded_at.is_not(None))), 2)
        service.update_event(self.alice, event, {'start_time': '16:00'})
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.count()).select_from(
                EventRsvp).where(EventRsvp.reminded_at.is_not(None))), 0)

    def test_a_refused_save_sends_nothing(self):
        event = self.responding_event()
        self.refused(400, service.update_event, self.alice, event,
                     {'title': 'Renamed', 'place': ''})
        self.refused(403, service.update_event, self.frank, event,
                     {'title': 'Renamed'})
        self.assertEqual(self.notices('event_updated'), [])
        self.assertEqual(event.title, 'Rooftop meetup')


class StatusCase(EventsCase):
    def test_a_published_event_ends_by_the_clock(self):
        event = self.make_event()
        self.assertEqual(effective_status(event), 'published')
        self.assertEqual(effective_status(event, event.ends_at -
                                          timedelta(seconds=1)), 'published')
        self.assertEqual(effective_status(event, event.ends_at), 'ended')
        self.assertEqual(effective_status(
            event, event.ends_at + timedelta(days=9)), 'ended')

    def test_a_draft_or_a_cancelled_event_never_ends_by_the_clock(self):
        draft = self.make_event(publish=False)
        cancelled = self.make_event()
        service.cancel_event(self.alice, cancelled)
        later = draft.ends_at + timedelta(days=30)
        self.assertEqual(effective_status(draft, later), 'draft')
        self.assertEqual(effective_status(cancelled, later), 'cancelled')
        stored = self.make_event()
        stored.status = 'ended'
        self.assertEqual(effective_status(stored), 'ended')

    def test_an_event_that_ended_by_the_clock_refuses_rsvp_edit_and_cancel(
            self):
        event = self.make_event(capacity=2, cohosts=['bob'])
        service.set_rsvp(self.carol, event, 'going')
        self.end_event(event)
        self.assertEqual(event.status, 'published')
        self.assertEqual(effective_status(event), 'ended')
        self.refused(409, service.set_rsvp, self.dave, event, 'going')
        self.refused(409, service.set_rsvp, self.carol, event, 'not_going')
        self.refused(409, service.update_event, self.alice, event,
                     {'title': 'Late'})
        self.refused(409, service.cancel_event, self.alice, event)
        self.assertEqual(self.statuses(event), {'carol': 'going'})
        self.assertEqual(event.status, 'published')
        self.assertEqual(self.notices('event_cancelled'), [])
        self.assertEqual(self.notices('event_updated'), [])

    def test_a_draft_and_a_cancelled_event_refuse_rsvp(self):
        draft = self.make_event(publish=False)
        self.refused(409, service.set_rsvp, self.bob, draft, 'going')
        cancelled = self.make_event()
        service.cancel_event(self.alice, cancelled)
        self.refused(409, service.set_rsvp, self.bob, cancelled, 'maybe')

    def test_publishing_turns_a_draft_into_a_published_event(self):
        event = self.make_event(publish=False, cohosts=['bob'])
        self.refused(403, service.publish_event, self.carol, event)
        self.assertEqual(event.status, 'draft')
        service.publish_event(self.bob, event)
        self.assertEqual(event.status, 'published')
        self.refused(409, service.publish_event, self.alice, event)

    def test_a_draft_whose_start_has_passed_cannot_be_published(self):
        event = self.make_event(publish=False)
        event.starts_at = utcnow() - timedelta(hours=1)
        event.ends_at = event.starts_at + timedelta(hours=3)
        db.session.commit()
        self.refused(400, service.publish_event, self.alice, event)
        db.session.expire_all()
        self.assertEqual(event.status, 'draft')
        event.starts_at = utcnow()
        db.session.commit()
        self.refused(400, service.publish_event, self.alice, event)
        self.assertEqual(event.status, 'draft')

    def test_the_stale_start_check_comes_after_the_403_and_the_409(self):
        draft = self.make_event(publish=False)
        draft.starts_at = utcnow() - timedelta(hours=1)
        draft.ends_at = draft.starts_at + timedelta(hours=3)
        db.session.commit()
        self.refused(403, service.publish_event, self.carol, draft)
        published = self.make_event()
        published.starts_at = utcnow() - timedelta(hours=1)
        published.ends_at = published.starts_at + timedelta(hours=3)
        db.session.commit()
        self.refused(409, service.publish_event, self.alice, published)

    def test_a_stale_start_can_be_edited_and_then_published(self):
        event = self.make_event(publish=False)
        event.starts_at = utcnow() - timedelta(hours=1)
        event.ends_at = event.starts_at + timedelta(hours=3)
        db.session.commit()
        self.refused(400, service.publish_event, self.alice, event)
        later = utcnow() + timedelta(days=2)
        service.update_event(self.alice, event, {
            'date': later.strftime('%Y-%m-%d'), 'start_time': '10:00'})
        service.publish_event(self.alice, event)
        self.assertEqual(event.status, 'published')

    def test_a_draft_with_a_future_start_is_published(self):
        event = self.make_event(publish=False)
        service.publish_event(self.alice, event)
        db.session.expire_all()
        self.assertEqual(event.status, 'published')

    def test_a_stale_object_cannot_publish_twice(self):
        event = self.make_event(publish=False)
        self.assertEqual(event.status, 'draft')
        db.session.execute(
            sa.update(Event).where(Event.id == event.id)
            .values(status='published')
            .execution_options(synchronize_session=False))
        self.assertEqual(event.status, 'draft')
        self.refused(409, service.publish_event, self.alice, event)

    def test_a_cancelled_event_cannot_be_published(self):
        cancelled = self.make_event()
        service.cancel_event(self.alice, cancelled)
        self.refused(409, service.publish_event, self.alice, cancelled)


class RsvpCase(EventsCase):
    def test_the_three_answers_are_stored(self):
        event = self.make_event()
        for user, answer in ((self.bob, 'going'), (self.carol, 'maybe'),
                             (self.dave, 'not_going')):
            rsvp = service.set_rsvp(user, event, answer)
            self.assertEqual(rsvp.status, answer)
            self.assertEqual(rsvp.user_id, user.id)
            self.assertEqual(rsvp.event_id, event.id)
            self.assertIsNone(rsvp.queued_at)
        self.assertEqual(service.rsvp_counts(event), {
            'going': 1, 'maybe': 1, 'not_going': 1, 'waitlist': 0})

    def test_an_answer_can_be_changed(self):
        event = self.make_event()
        service.set_rsvp(self.bob, event, 'going')
        service.set_rsvp(self.bob, event, 'maybe')
        service.set_rsvp(self.bob, event, 'not_going')
        service.set_rsvp(self.bob, event, 'going')
        self.assertEqual(service.rsvp_counts(event)['going'], 1)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(EventRsvp)), 1)
        self.assertEqual(service.get_rsvp(self.bob, event).status, 'going')

    def test_other_answers_and_other_values_are_refused(self):
        event = self.make_event()
        for value in ('waitlist', 'attending', '', None, 5):
            with self.subTest(repr(value)):
                self.refused(400, service.set_rsvp, self.bob, event, value)
        self.assertIsNone(service.get_rsvp(self.bob, event))

    def test_the_409_comes_before_the_400(self):
        draft = self.make_event(publish=False)
        self.refused(409, service.set_rsvp, self.bob, draft, 'nonsense')

    def test_hosts_can_answer_too(self):
        event = self.make_event(cohosts=['bob'])
        self.assertEqual(
            service.set_rsvp(self.alice, event, 'going').status, 'going')
        self.assertEqual(
            service.set_rsvp(self.bob, event, 'maybe').status, 'maybe')

    def test_without_a_capacity_everyone_who_asks_is_going(self):
        event = self.make_event()
        for user in (self.bob, self.carol, self.dave, self.erin, self.frank):
            self.assertEqual(
                service.set_rsvp(user, event, 'going').status, 'going')
        self.assertEqual(service.rsvp_counts(event)['waitlist'], 0)

    def test_the_going_count_never_passes_the_capacity(self):
        event = self.make_event(capacity=2)
        for user in (self.bob, self.carol, self.dave, self.erin):
            service.set_rsvp(user, event, 'going')
            self.assertLessEqual(service.rsvp_counts(event)['going'], 2)
        self.assertEqual(self.statuses(event), {
            'bob': 'going', 'carol': 'going', 'dave': 'waitlist',
            'erin': 'waitlist'})
        self.assertEqual(service.rsvp_counts(event), {
            'going': 2, 'maybe': 0, 'not_going': 0, 'waitlist': 2})
        self.assertEqual(self.notices('event_waitlist_promoted'), [])

    def test_the_claim_itself_refuses_a_full_event(self):
        event = self.make_event(capacity=1)
        service.set_rsvp(self.bob, event, 'going')
        waiting = EventRsvp(event_id=event.id, user_id=self.carol.id,
                            status='waitlist', queued_at=utcnow())
        db.session.add(waiting)
        db.session.commit()
        self.assertFalse(service.claim_place(event, waiting.id, utcnow()))
        db.session.expire_all()
        self.assertEqual(waiting.status, 'waitlist')
        self.assertEqual(service.rsvp_counts(event)['going'], 1)

    def test_the_claim_changes_a_row_only_once(self):
        event = self.make_event(capacity=5)
        waiting = EventRsvp(event_id=event.id, user_id=self.carol.id,
                            status='waitlist', queued_at=utcnow())
        db.session.add(waiting)
        db.session.commit()
        self.assertTrue(service.claim_place(event, waiting.id, utcnow()))
        self.assertFalse(service.claim_place(event, waiting.id, utcnow()))
        db.session.commit()
        self.assertEqual(service.rsvp_counts(event)['going'], 1)

    def test_the_waitlist_is_first_in_first_out(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol, self.dave, self.erin):
            service.set_rsvp(user, event, 'going')
        self.assertIsNone(service.waitlist_position(event, self.bob))
        self.assertEqual(service.waitlist_position(event, self.carol), 1)
        self.assertEqual(service.waitlist_position(event, self.dave), 2)
        self.assertEqual(service.waitlist_position(event, self.erin), 3)
        service.set_rsvp(self.bob, event, 'not_going')
        self.assertEqual(self.statuses(event), {
            'bob': 'not_going', 'carol': 'going', 'dave': 'waitlist',
            'erin': 'waitlist'})
        self.assertEqual(service.waitlist_position(event, self.dave), 1)
        self.assertEqual(service.waitlist_position(event, self.erin), 2)
        service.set_rsvp(self.carol, event, 'maybe')
        self.assertEqual(self.statuses(event)['dave'], 'going')
        self.assertEqual(service.waitlist_position(event, self.erin), 1)

    def test_a_promotion_sends_one_notice_to_the_user_promoted(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol, self.dave):
            service.set_rsvp(user, event, 'going')
        service.set_rsvp(self.bob, event, 'maybe')
        notice, = self.notices('event_waitlist_promoted')
        self.assertEqual(notice.user_id, self.carol.id)
        self.assertEqual(json.loads(notice.data_json), {
            'event_id': event.id, 'title': 'Rooftop meetup',
            'starts_at': event.starts_at.isoformat()})
        self.assertIn('event_waitlist_promoted', rules.NOTICE_KINDS)

    def test_a_direct_place_sends_no_notice(self):
        event = self.make_event(capacity=3)
        service.set_rsvp(self.bob, event, 'going')
        self.assertEqual(self.notices('event_waitlist_promoted'), [])

    def test_a_new_going_waits_behind_anyone_already_waiting(self):
        event = self.make_event(capacity=1)
        service.set_rsvp(self.bob, event, 'going')
        service.set_rsvp(self.carol, event, 'going')
        event.capacity = 5
        db.session.commit()
        self.assertEqual(self.statuses(event)['carol'], 'waitlist')
        service.set_rsvp(self.dave, event, 'going')
        self.assertIsNotNone(service.get_rsvp(self.dave, event).queued_at)
        self.assertEqual(self.statuses(event), {
            'bob': 'going', 'carol': 'going', 'dave': 'going'})
        promoted = self.notices('event_waitlist_promoted')
        self.assertEqual([n.user_id for n in promoted],
                         [self.carol.id, self.dave.id])

    def test_a_late_locker_is_stamped_after_everyone_already_waiting(self):
        event = self.make_event(capacity=1)
        service.set_rsvp(self.bob, event, 'going')
        start = utcnow()
        ticks = iter(start + timedelta(seconds=n) for n in range(1, 100))
        real_lock = service.lock_event

        def lock_after_a_rival(locked):
            """Carol, who asked later, gets the event row first."""
            db.session.add(EventRsvp(
                event_id=locked.id, user_id=self.carol.id, status='waitlist',
                queued_at=next(ticks)))
            db.session.commit()
            return real_lock(locked)

        with mock.patch.object(service, 'utcnow', side_effect=ticks), \
                mock.patch.object(service, 'lock_event',
                                  side_effect=lock_after_a_rival):
            service.set_rsvp(self.dave, event, 'going')
        carol = service.get_rsvp(self.carol, event)
        dave = service.get_rsvp(self.dave, event)
        self.assertGreater(dave.queued_at, carol.queued_at)
        self.assertEqual(service.waitlist_position(event, self.carol), 1)
        self.assertEqual(service.waitlist_position(event, self.dave), 2)

    def test_every_joiner_is_stamped_no_earlier_than_those_queued(self):
        event = self.make_event(capacity=1)
        service.set_rsvp(self.bob, event, 'going')
        start = utcnow()
        ticks = iter(start + timedelta(seconds=n) for n in range(1, 100))
        with mock.patch.object(service, 'utcnow', side_effect=ticks):
            for user in (self.carol, self.dave, self.erin, self.frank):
                service.set_rsvp(user, event, 'going')
        stamps = [service.get_rsvp(user, event).queued_at
                  for user in (self.carol, self.dave, self.erin, self.frank)]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(set(stamps)), 4)
        self.assertEqual(
            [service.waitlist_position(event, user)
             for user in (self.carol, self.dave, self.erin, self.frank)],
            [1, 2, 3, 4])

    def test_going_again_keeps_the_place(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol, self.dave):
            service.set_rsvp(user, event, 'going')
        queued = {user: service.get_rsvp(user, event).queued_at
                  for user in (self.carol, self.dave)}
        service.set_rsvp(self.carol, event, 'going')
        service.set_rsvp(self.bob, event, 'going')
        self.assertEqual(service.get_rsvp(self.carol, event).queued_at,
                         queued[self.carol])
        self.assertEqual(service.waitlist_position(event, self.carol), 1)
        self.assertEqual(service.waitlist_position(event, self.dave), 2)
        self.assertEqual(self.statuses(event)['bob'], 'going')

    def test_leaving_the_queue_clears_the_place(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol, self.dave, self.erin):
            service.set_rsvp(user, event, 'going')
        waiting = service.get_rsvp(self.carol, event)
        self.assertIsNotNone(waiting.queued_at)
        service.set_rsvp(self.carol, event, 'maybe')
        rsvp = service.get_rsvp(self.carol, event)
        self.assertEqual(rsvp.status, 'maybe')
        self.assertIsNone(rsvp.queued_at)
        self.assertIsNone(service.waitlist_position(event, self.carol))
        self.assertEqual(service.waitlist_position(event, self.dave), 1)
        service.set_rsvp(self.dave, event, 'not_going')
        rsvp = service.get_rsvp(self.dave, event)
        self.assertEqual(rsvp.status, 'not_going')
        self.assertIsNone(rsvp.queued_at)
        self.assertEqual(service.waitlist_position(event, self.erin), 1)
        service.set_rsvp(self.carol, event, 'going')
        self.assertEqual(service.waitlist_position(event, self.carol), 2)

    def test_the_waitlist_position_is_none_unless_waiting(self):
        event = self.make_event(capacity=1)
        service.set_rsvp(self.bob, event, 'going')
        service.set_rsvp(self.carol, event, 'maybe')
        self.assertIsNone(service.waitlist_position(event, self.bob))
        self.assertIsNone(service.waitlist_position(event, self.carol))
        self.assertIsNone(service.waitlist_position(event, self.dave))

    def test_promoting_twice_promotes_nobody_the_second_time(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol, self.dave, self.erin):
            service.set_rsvp(user, event, 'going')
        event.capacity = 3
        db.session.commit()
        self.assertEqual(service.promote_waitlist(event), 2)
        self.assertEqual(len(self.notices('event_waitlist_promoted')), 2)
        self.assertEqual(service.promote_waitlist(event), 0)
        self.assertEqual(service.promote_waitlist(event), 0)
        self.assertEqual(len(self.notices('event_waitlist_promoted')), 2)
        self.assertEqual(self.statuses(event), {
            'bob': 'going', 'carol': 'going', 'dave': 'going',
            'erin': 'waitlist'})
        self.assertEqual(self.notified('event_waitlist_promoted'),
                         {'carol': 1, 'dave': 1})

    def test_promoting_with_nobody_waiting_does_nothing(self):
        event = self.make_event(capacity=2)
        service.set_rsvp(self.bob, event, 'going')
        self.assertEqual(service.promote_waitlist(event), 0)

    def test_nothing_is_promoted_on_an_event_that_has_ended(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol):
            service.set_rsvp(user, event, 'going')
        event.capacity = 5
        db.session.commit()
        self.assertEqual(service.promote_waitlist(event, now=event.ends_at), 0)
        self.assertEqual(self.statuses(event)['carol'], 'waitlist')
        self.assertEqual(self.notices('event_waitlist_promoted'), [])
        self.assertEqual(service.promote_waitlist(event), 1)

    def test_nothing_is_promoted_on_a_cancelled_event(self):
        event = self.make_event(capacity=1)
        for user in (self.bob, self.carol):
            service.set_rsvp(user, event, 'going')
        service.cancel_event(self.alice, event)
        event.capacity = 5
        db.session.commit()
        self.assertEqual(service.promote_waitlist(event), 0)
        self.assertEqual(self.statuses(event)['carol'], 'waitlist')


class CancelDeleteCase(EventsCase):
    def test_cancel_marks_the_event_and_tells_every_responder_once(self):
        event = self.make_event(capacity=1, cohosts=['frank'])
        service.set_rsvp(self.alice, event, 'going')
        service.set_rsvp(self.bob, event, 'going')
        service.set_rsvp(self.carol, event, 'maybe')
        service.set_rsvp(self.dave, event, 'not_going')
        service.cancel_event(self.alice, event)
        self.assertEqual(event.status, 'cancelled')
        self.assertIsNotNone(event.cancelled_at)
        self.assertEqual(self.notified('event_cancelled'), {
            'alice': 1, 'bob': 1, 'carol': 1, 'dave': 1})
        notice = self.notices('event_cancelled', self.bob)[0]
        self.assertEqual(json.loads(notice.data_json), {
            'event_id': event.id, 'title': 'Rooftop meetup',
            'starts_at': event.starts_at.isoformat()})

    def test_cancelling_twice_is_a_409_and_sends_nothing_more(self):
        event = self.make_event()
        service.set_rsvp(self.bob, event, 'going')
        service.set_rsvp(self.carol, event, 'maybe')
        service.cancel_event(self.alice, event)
        cancelled_at = event.cancelled_at
        self.refused(409, service.cancel_event, self.alice, event)
        self.assertEqual(self.notified('event_cancelled'),
                         {'bob': 1, 'carol': 1})
        self.assertEqual(event.cancelled_at, cancelled_at)

    def test_a_stale_object_cannot_cancel_twice(self):
        event = self.make_event()
        service.set_rsvp(self.bob, event, 'going')
        self.assertEqual(event.status, 'published')
        db.session.execute(
            sa.update(Event).where(Event.id == event.id)
            .values(status='cancelled')
            .execution_options(synchronize_session=False))
        self.assertEqual(event.status, 'published')
        self.refused(409, service.cancel_event, self.alice, event)
        self.assertEqual(self.notices('event_cancelled'), [])

    def test_the_conditional_update_refuses_a_stale_writer_on_its_own(self):
        event = self.make_event()
        service.set_rsvp(self.bob, event, 'going')
        self.assertEqual(event.status, 'published')
        db.session.execute(
            sa.update(Event).where(Event.id == event.id)
            .values(status='cancelled')
            .execution_options(synchronize_session=False))
        with mock.patch.object(service, 'lock_event') as lock:
            self.refused(409, service.cancel_event, self.alice, event)
        lock.assert_called_once()
        db.session.expire_all()
        self.assertEqual(event.status, 'published')
        self.assertIsNone(event.cancelled_at)
        self.assertEqual(self.notices('event_cancelled'), [])

    def test_only_the_creator_can_cancel_or_delete(self):
        event = self.make_event(cohosts=['bob'])
        service.set_rsvp(self.carol, event, 'going')
        for actor in (self.bob, self.carol, self.frank):
            self.refused(403, service.cancel_event, actor, event)
        self.assertEqual(event.status, 'published')
        self.assertEqual(self.notices('event_cancelled'), [])
        service.cancel_event(self.alice, event)
        for actor in (self.bob, self.carol, self.frank):
            self.refused(403, service.delete_event, actor, event)
        self.assertEqual(self.event_count(), 1)

    def test_only_a_published_event_that_has_not_ended_can_be_cancelled(self):
        draft = self.make_event(publish=False)
        self.refused(409, service.cancel_event, self.alice, draft)
        self.assertEqual(draft.status, 'draft')

    def test_a_cancelled_event_takes_no_more_changes(self):
        event = self.make_event()
        service.cancel_event(self.alice, event)
        self.refused(409, service.update_event, self.alice, event,
                     {'title': 'Back again'})
        self.refused(409, service.set_rsvp, self.bob, event, 'going')

    def test_a_draft_can_be_deleted(self):
        event = self.make_event(publish=False, cohosts=['bob'])
        event_id = event.id
        service.delete_event(self.alice, event)
        self.assertIsNone(db.session.get(Event, event_id))
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(event_cohost)), 0)

    def test_a_cancelled_event_can_be_deleted_with_its_rows(self):
        event = self.make_event(cohosts=['bob', 'carol'], capacity=1)
        event_id = event.id
        for user in (self.dave, self.erin, self.frank):
            service.set_rsvp(user, event, 'going')
        service.cancel_event(self.alice, event)
        service.delete_event(self.alice, event)
        self.assertIsNone(db.session.get(Event, event_id))
        for table in (EventRsvp, event_cohost):
            self.assertEqual(db.session.scalar(
                sa.select(sa.func.count()).select_from(table)), 0)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(User)), 6)

    def test_a_published_event_cannot_be_deleted(self):
        event = self.make_event()
        self.refused(409, service.delete_event, self.alice, event)
        self.assertEqual(self.event_count(), 1)
        self.end_event(event)
        self.refused(409, service.delete_event, self.alice, event)

    def test_deleting_clears_the_event_of_the_posts_that_link_it(self):
        event = self.make_event(publish=False)
        other = self.make_event(publish=False)
        linked = Post(body='about the event', author=self.alice, event=event)
        elsewhere = Post(body='about another event', author=self.bob,
                         event=other)
        unlinked = Post(body='about nothing', author=self.carol)
        db.session.add_all([linked, elsewhere, unlinked])
        db.session.commit()
        self.assertEqual(linked.event.id, event.id)
        linked_id, elsewhere_id = linked.id, elsewhere.id
        other_id = other.id
        service.delete_event(self.alice, event)
        self.assertIsNone(db.session.get(Post, linked_id).event_id)
        self.assertIsNone(db.session.get(Post, linked_id).event)
        self.assertEqual(db.session.get(Post, elsewhere_id).event_id,
                         other_id)
        self.assertEqual(db.session.get(Post, linked_id).body,
                         'about the event')


class ReadsCase(EventsCase):
    def titled(self, query):
        return [event.title for event in db.session.scalars(query)]

    def test_get_event_for_hides_drafts_from_everyone_but_hosts(self):
        draft = self.make_event(publish=False, cohosts=['bob'])
        published = self.make_event()
        cancelled = self.make_event()
        service.cancel_event(self.alice, cancelled)
        ended = self.make_event()
        self.end_event(ended)
        self.assertEqual(service.get_event_for(self.alice, draft.id).id,
                         draft.id)
        self.assertEqual(service.get_event_for(self.bob, draft.id).id,
                         draft.id)
        error = self.refused(404, service.get_event_for, self.carol, draft.id)
        with self.app.test_request_context():
            self.assertTrue(str(error.message))
        for event in (published, cancelled, ended):
            self.assertEqual(service.get_event_for(self.carol, event.id).id,
                             event.id)
        self.refused(404, service.get_event_for, self.alice, 9999)

    def test_is_host(self):
        event = self.make_event(cohosts=['bob'])
        self.assertTrue(service.is_host(self.alice, event))
        self.assertTrue(service.is_host(self.bob, event))
        self.assertFalse(service.is_host(self.carol, event))
        self.assertFalse(service.is_host(None, event))

    def test_rsvp_counts_has_all_four_keys_when_empty(self):
        event = self.make_event()
        self.assertEqual(service.rsvp_counts(event), {
            'going': 0, 'maybe': 0, 'not_going': 0, 'waitlist': 0})
        self.assertIsNone(service.get_rsvp(self.bob, event))

    def test_going_users_come_in_the_order_they_first_answered(self):
        event = self.make_event()
        base = utcnow() - timedelta(days=1)
        for number, user in enumerate((self.erin, self.bob, self.dave,
                                       self.carol)):
            service.set_rsvp(user, event, 'going')
            service.get_rsvp(user, event).created_at = base + timedelta(
                minutes=number)
        service.set_rsvp(self.frank, event, 'maybe')
        db.session.commit()
        self.assertEqual(
            [user.username for user in service.going_users(event)],
            ['erin', 'bob', 'dave', 'carol'])

    def test_the_list_puts_upcoming_events_first_then_the_ended_ones(self):
        later = self.make_event(title='Later', days=5)
        self.make_event(title='Soon', days=2)
        self.make_event(title='A draft', publish=False, days=1)
        cancelled = self.make_event(title='Cancelled', days=1)
        service.cancel_event(self.alice, cancelled)
        recent = self.make_event(title='Recent', days=1)
        self.end_event(recent, days_ago=2)
        old = self.make_event(title='Old', days=1)
        self.end_event(old, days_ago=10)
        stored = self.make_event(title='Stored', days=1)
        self.end_event(stored, days_ago=3)
        stored.status = 'ended'
        db.session.commit()
        self.assertEqual(
            self.titled(service.visible_events_query(self.bob)),
            ['Soon', 'Later', 'Recent', 'Stored', 'Old'])
        self.assertEqual(
            self.titled(service.visible_events_query(
                self.bob, now=later.ends_at + timedelta(days=1))),
            ['Later', 'Soon', 'Recent', 'Stored', 'Old'])

    def test_the_list_pages_with_db_paginate(self):
        for number in range(5):
            self.make_event(title=f'Event {number}', days=2 + number)
        query = service.visible_events_query(self.bob)
        first = db.paginate(query, page=1, per_page=2, error_out=False)
        last = db.paginate(query, page=3, per_page=2, error_out=False)
        self.assertEqual(first.total, 5)
        self.assertEqual([event.title for event in first.items],
                         ['Event 0', 'Event 1'])
        self.assertEqual([event.title for event in last.items], ['Event 4'])

    def test_the_list_can_be_narrowed_to_a_country(self):
        self.make_event(title='In Germany', country='DE')
        self.make_event(title='In Vietnam', country='VN', days=4)
        self.assertEqual(
            self.titled(service.visible_events_query(self.bob, country='VN')),
            ['In Vietnam'])
        self.assertEqual(
            self.titled(service.visible_events_query(self.bob, country='de')),
            ['In Germany'])
        self.assertEqual(
            self.titled(service.visible_events_query(self.bob, country='')),
            ['In Germany', 'In Vietnam'])
        self.assertEqual(
            self.titled(service.visible_events_query(self.bob, country='FR')),
            [])

    def test_the_list_can_be_narrowed_to_the_events_the_viewer_is_going_to(
            self):
        going = self.make_event(title='Going', days=2)
        waiting = self.make_event(title='Waiting', days=3, capacity=1)
        maybe = self.make_event(title='Maybe', days=4)
        self.make_event(title='No answer', days=5)
        service.set_rsvp(self.bob, going, 'going')
        service.set_rsvp(self.carol, waiting, 'going')
        service.set_rsvp(self.bob, waiting, 'going')
        service.set_rsvp(self.bob, maybe, 'maybe')
        self.assertEqual(
            self.titled(service.visible_events_query(self.bob, going=True)),
            ['Going'])
        self.assertEqual(
            self.titled(service.visible_events_query(self.carol, going=True)),
            ['Waiting'])
        self.assertEqual(
            self.titled(service.visible_events_query(self.dave, going=True)),
            [])
        self.assertEqual(
            len(self.titled(service.visible_events_query(self.bob))), 4)

    def test_my_drafts_are_the_drafts_the_user_hosts_soonest_first(self):
        later = self.make_event(title='Later', publish=False, days=6,
                                cohosts=['bob'])
        sooner = self.make_event(title='Sooner', publish=False, days=2)
        self.make_event(title='Published', days=1)
        self.make_event(title='Carol draft', creator=self.carol,
                        publish=False, days=1)
        cancelled = self.make_event(title='Cancelled', days=1)
        service.cancel_event(self.alice, cancelled)
        self.assertEqual([event.id for event in service.my_drafts(self.alice)],
                         [sooner.id, later.id])
        self.assertEqual([event.id for event in service.my_drafts(self.bob)],
                         [later.id])
        self.assertEqual([event.title for event in service.my_drafts(
            self.carol)], ['Carol draft'])
        self.assertEqual(service.my_drafts(self.dave), [])

    def test_linkable_events_are_the_ones_hosted_or_going_to(self):
        self.make_event(title='Mine', creator=self.bob, days=4)
        going = self.make_event(title='Going', days=2)
        self.make_event(title='Cohosted', creator=self.carol, days=1,
                        cohosts=['bob'])
        maybe = self.make_event(title='Maybe', days=1)
        waiting = self.make_event(title='Waiting', days=1, capacity=1)
        self.make_event(title='Draft', creator=self.bob, publish=False,
                        days=1)
        cancelled = self.make_event(title='Cancelled', creator=self.bob,
                                    days=1)
        service.cancel_event(self.bob, cancelled)
        ended = self.make_event(title='Ended', creator=self.bob, days=1)
        self.end_event(ended)
        self.make_event(title='Not mine', creator=self.carol, days=1)
        service.set_rsvp(self.bob, going, 'going')
        service.set_rsvp(self.bob, maybe, 'maybe')
        service.set_rsvp(self.carol, waiting, 'going')
        service.set_rsvp(self.bob, waiting, 'going')
        self.assertEqual(
            [event.title for event in service.linkable_events(self.bob)],
            ['Cohosted', 'Going', 'Mine'])
        later = utcnow() + timedelta(days=3, hours=10)
        self.assertEqual(
            [event.title for event in service.linkable_events(
                self.bob, now=later)], ['Mine'])
        self.assertEqual(service.linkable_events(self.frank), [])

    def test_a_post_can_link_an_event(self):
        event = self.make_event()
        post = Post(body='see you there', author=self.bob, event=event)
        db.session.add(post)
        db.session.commit()
        self.assertEqual(post.event_id, event.id)
        self.assertEqual(post.event.title, 'Rooftop meetup')


class NoticeKindsCase(unittest.TestCase):
    def test_the_event_kinds_are_added_and_nothing_is_removed(self):
        for kind in ('post_removed', 'post_restored', 'appeal_upheld',
                     'user_warned', 'posting_blocked', 'posting_unblocked',
                     'report_actioned', 'report_dismissed', 'report_overdue',
                     'event_reminder', 'event_cancelled', 'event_updated',
                     'event_waitlist_promoted'):
            self.assertIn(kind, rules.NOTICE_KINDS)
        self.assertEqual(len(set(rules.NOTICE_KINDS)),
                         len(rules.NOTICE_KINDS))


def notice_ids(page_html):
    return [int(n) for n in
            re.findall(r'data-testid="notice-(\d+)"', page_html)]


def notice_text(page_html, notice_id):
    """The visible text of one notice row, tags removed, spaces collapsed."""
    match = re.search(
        r'<li[^>]*data-testid="notice-%d"[^>]*>(.*?)</li>' % notice_id,
        page_html, re.DOTALL)
    assert match, f'notice {notice_id} is not on the page'
    text = html.unescape(re.sub(r'<[^>]+>', ' ', match.group(1)))
    return ' '.join(text.split())


class EventNoticeTextCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            alice = User(username='alice', email='alice@example.com')
            alice.set_password('cat')
            bob = User(username='bob', email='bob@example.com')
            bob.set_password('cat')
            db.session.add_all([alice, bob])
            db.session.commit()
            start = datetime(2026, 12, 7, 9, 5)
            event = Event(creator=bob, title='Rooftop meetup', place='Roof',
                          starts_at=start, ends_at=start + timedelta(hours=3),
                          status='published')
            db.session.add(event)
            db.session.commit()
            self.alice = alice.id
            self.event = event.id
        self.client = self.app.test_client()
        response = self.client.post('/auth/login', data={
            'username': 'alice', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def seed(self, kind, **data):
        return self.seed_raw(kind, json.dumps(data))

    def seed_raw(self, kind, data_json):
        with self.app.app_context():
            notice = Notice(user_id=self.alice, kind=kind,
                            data_json=data_json)
            db.session.add(notice)
            db.session.commit()
            return notice.id

    def seed_event_notice(self, kind, **overrides):
        data = {'event_id': self.event, 'title': 'Rooftop meetup',
                'starts_at': datetime(2026, 12, 7, 9, 5).isoformat()}
        data.update(overrides)
        return self.seed(kind, **data)

    def get_inbox(self):
        response = self.client.get('/inbox')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def link(self, notice_id):
        return 'data-testid="notice-event-link-%d"' % notice_id

    def assert_generic(self, cases):
        page = self.get_inbox()
        self.assertEqual(sorted(notice_ids(page)), sorted(cases.values()))
        for name, notice_id in cases.items():
            with self.subTest(name):
                self.assertIn(GENERIC, notice_text(page, notice_id))
                self.assertNotIn('View event', notice_text(page, notice_id))
                self.assertNotIn(self.link(notice_id), page)

    def test_the_four_sentences_and_the_link(self):
        cases = [
            ('event_reminder',
             'Reminder: Rooftop meetup starts at 2026-12-07 09:05 UTC.'),
            ('event_cancelled', 'Rooftop meetup was cancelled.'),
            ('event_updated', 'Rooftop meetup was updated.'),
            ('event_waitlist_promoted',
             'You are now going to Rooftop meetup.'),
        ]
        ids = {kind: self.seed_event_notice(kind) for kind, _ in cases}
        page = self.get_inbox()
        for kind, sentence in cases:
            with self.subTest(kind):
                text = notice_text(page, ids[kind])
                self.assertIn(sentence, text)
                self.assertNotIn(GENERIC, text)
                self.assertIn('View event', text)
                self.assertIn(
                    'href="/events/%d" %s' % (self.event,
                                              self.link(ids[kind])), page)

    def test_the_link_follows_the_sentence(self):
        notice_id = self.seed_event_notice('event_updated')
        text = notice_text(self.get_inbox(), notice_id)
        self.assertLess(text.index('was updated.'), text.index('View event'))

    def test_a_reminder_start_with_a_zone_is_shown_in_utc(self):
        notice_id = self.seed_event_notice(
            'event_reminder', starts_at='2026-12-07T10:05:00+01:00')
        self.assertIn('starts at 2026-12-07 09:05 UTC.',
                      notice_text(self.get_inbox(), notice_id))

    def test_a_title_is_escaped(self):
        notice_id = self.seed_event_notice('event_updated',
                                           title='<b>loud</b> party')
        page = self.get_inbox()
        self.assertIn('&lt;b&gt;loud&lt;/b&gt; party was updated.', page)
        self.assertNotIn('<b>loud</b>', page)
        self.assertIn('<b>loud</b> party was updated.',
                      notice_text(page, notice_id))

    def test_a_title_with_a_percent_sign_is_shown_as_written(self):
        notice_id = self.seed_event_notice('event_cancelled',
                                           title='100% %(title)s fun')
        self.assertIn('100% %(title)s fun was cancelled.',
                      notice_text(self.get_inbox(), notice_id))

    def test_no_link_when_the_event_no_longer_exists(self):
        gone = self.seed_event_notice('event_cancelled', event_id=9999)
        kept = self.seed_event_notice('event_cancelled')
        page = self.get_inbox()
        self.assertIn('Rooftop meetup was cancelled.',
                      notice_text(page, gone))
        self.assertNotIn('View event', notice_text(page, gone))
        self.assertNotIn(self.link(gone), page)
        self.assertIn(self.link(kept), page)

    def test_a_missing_or_unreadable_key_gives_the_generic_sentence(self):
        cases = {
            'no data': self.seed_raw('event_updated', '{}'),
            'not json': self.seed_raw('event_updated', 'not json'),
            'a list': self.seed_raw('event_cancelled', '[1, 2]'),
            'null': self.seed_raw('event_cancelled', 'null'),
            'no title': self.seed('event_updated', event_id=self.event),
            'blank title': self.seed_event_notice('event_updated', title=' '),
            'title not text': self.seed_event_notice('event_updated',
                                                     title=7),
            'reminder without a start': self.seed(
                'event_reminder', event_id=self.event, title='Rooftop meetup'),
            'reminder with a bad start': self.seed_event_notice(
                'event_reminder', starts_at='soon'),
            'reminder with a start that is not text': self.seed_event_notice(
                'event_reminder', starts_at=5),
        }
        self.assert_generic(cases)

    def test_a_missing_event_id_or_start_gives_the_generic_sentence(self):
        cases = {
            'cancelled without a start': self.seed(
                'event_cancelled', event_id=self.event,
                title='Rooftop meetup'),
            'no event id': self.seed(
                'event_updated', title='Rooftop meetup',
                starts_at=datetime(2026, 12, 7, 9, 5).isoformat()),
            'event id as text': self.seed_event_notice(
                'event_updated', event_id='1'),
            'event id as a flag': self.seed_event_notice(
                'event_updated', event_id=True),
            'event id null': self.seed_event_notice(
                'event_updated', event_id=None),
            'event id as a list': self.seed_event_notice(
                'event_updated', event_id=[1]),
        }
        self.assert_generic(cases)

    def test_the_existing_sentences_and_ids_are_unchanged(self):
        notice_id = self.seed('post_restored')
        page = self.get_inbox()
        self.assertIn('data-testid="notice-new-%d"' % notice_id, page)
        self.assertIn('Your post was restored after your appeal.',
                      notice_text(page, notice_id))
        self.assertNotIn('View event', page)

    def test_a_page_looks_the_events_up_in_one_query(self):
        for number in range(6):
            kind = ('event_reminder', 'event_cancelled', 'event_updated',
                    'event_waitlist_promoted')[number % 4]
            self.seed_event_notice(kind)
        self.seed('post_restored')
        statements = []

        def record(conn, cursor, statement, *rest):
            statements.append(statement)

        with self.app.app_context():
            sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            page = self.get_inbox()
        finally:
            with self.app.app_context():
                sa.event.remove(db.engine, 'before_cursor_execute', record)
        self.assertEqual(page.count('View event'), 6)
        reads = [s for s in statements
                 if re.search(r'FROM event(\s|$)', s)]
        self.assertEqual(len(reads), 1, reads)

    def test_a_page_without_event_notices_does_not_look_events_up(self):
        self.seed('post_restored')
        self.seed_event_notice('event_updated', title=' ')
        statements = []

        def record(conn, cursor, statement, *rest):
            statements.append(statement)

        with self.app.app_context():
            sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            self.get_inbox()
        finally:
            with self.app.app_context():
                sa.event.remove(db.engine, 'before_cursor_execute', record)
        self.assertEqual(
            [s for s in statements if re.search(r'FROM event(\s|$)', s)], [])

    def test_the_stub_pages_exist_and_answer_501(self):
        with self.app.test_request_context():
            self.assertEqual(url_for('main.events'), '/events')
            self.assertEqual(url_for('main.event_page', event_id=7),
                             '/events/7')
            self.assertEqual(url_for('main.event_edit', event_id=7),
                             '/events/7/edit')
        for url in ('/events', '/events/7', '/events/7/edit'):
            self.assertEqual(self.client.get(url).status_code, 501, url)
        self.assertEqual(self.client.post('/events/7/edit').status_code, 501)

    def test_the_stub_pages_need_a_signed_in_user(self):
        anonymous = self.app.test_client()
        for url in ('/events', '/events/7', '/events/7/edit'):
            response = anonymous.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn('/auth/login', response.headers['Location'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
