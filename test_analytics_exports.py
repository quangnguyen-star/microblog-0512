#!/usr/bin/env python
import csv
from datetime import date, datetime, timedelta, timezone
import io
import json
import re
import time
import unittest
from unittest import mock
from flask import render_template
from flask_babel import lazy_gettext
from flask_login import login_user
import sqlalchemy as sa
from app import create_app, db, mail, storage, usage
from app.analytics import AnalyticsError, dashboard, exports, ranges
from app.models import (
    AnalyticsExport, AuditLog, LedgerEntry, Notice, Post, RollupDay,
    RollupPostDay, StoredFile, User)
from app.moderation import utcnow
from app.payments import ledger
from config import Config

NOW = datetime(2026, 12, 8, 12, 0)
FIRST = '2026-12-01'
LAST = '2026-12-03'
DAY = 86400
TIME_TARGET = 'app.storage.time.time'
LINK = re.compile(r'https?://[^/\s]+(/creator/analytics/exports/\d+/download'
                  r'\?token=[\w.\-]+)')


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def add_user(name, **fields):
    user = User(username=name, email=name + '@example.com', **fields)
    user.set_password('cat')
    db.session.add(user)
    db.session.flush()
    return user


def add_day(user_id, day, **fields):
    db.session.add(RollupDay(creator_id=user_id, day=date.fromisoformat(day),
                             **fields))


def earn(user, when, cents, key):
    """Credit `user` with a tip of `cents` dated `when`: the earning and fee
    rows of the ledger, as a charge posts them. A Core update dates the rows,
    because the ORM refuses to edit a ledger row."""
    ledger.post_charge(key, user.id, cents)
    db.session.commit()
    db.session.execute(sa.update(LedgerEntry.__table__)
                       .where(LedgerEntry.group_key == key)
                       .values(created_at=when))
    db.session.commit()


def dashboard_figure(user, day):
    """What the dashboard shows `user` as earned on `day`: its own figure for
    a range of that one day, in the creator's zone."""
    return dashboard.creator_metrics(
        user, user.effective_timezone(),
        ranges.DateRange(ranges.CUSTOM, day, day))['earnings_cents']


def add_post(user, stamp):
    post = Post(body='hello', author=user, timestamp=stamp)
    db.session.add(post)
    db.session.flush()
    return post


def add_post_day(post, day, **fields):
    db.session.add(RollupPostDay(
        post_id=post.id, creator_id=post.user_id,
        day=date.fromisoformat(day), **fields))


def rows_of(csv_text):
    return list(csv.DictReader(io.StringIO(csv_text)))


def file_text(export_id):
    export = db.session.get(AnalyticsExport, export_id)
    return storage.get(export.file_id).data.decode('utf-8')


def count(model):
    return db.session.scalar(sa.select(sa.func.count()).select_from(model))


def seed_figures(cora, dana):
    """Daily and per-post rollups of two creators: the figures of `cora` are
    the ones the exports must hold."""
    add_day(cora.id, '2026-12-01', post_views=10, likes=2)
    add_day(cora.id, '2026-12-03', followers_gained=4, link_clicks=1)
    add_day(cora.id, '2026-12-09', post_views=99)
    add_day(dana.id, '2026-12-01', post_views=1000)
    first = add_post(cora, datetime(2026, 11, 1, 10, 0))
    second = add_post(cora, datetime(2026, 11, 2, 8, 30))
    other = add_post(dana, datetime(2026, 11, 3, 9, 0))
    add_post_day(first, '2026-12-01', views=5, likes=1)
    add_post_day(first, '2026-12-02', views=3, tips=2)
    add_post_day(first, '2026-12-10', views=100)
    add_post_day(second, '2026-12-02', views=7, link_clicks=4)
    add_post_day(other, '2026-12-02', views=9)
    db.session.commit()


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.cora = add_user('cora', is_creator=True)
        self.dana = add_user('dana', is_creator=True)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def ask(self, kind='daily', fmt='csv', first=FIRST, last=LAST,
            user=None, now=NOW):
        return exports.request_export(
            user or self.cora, kind, fmt, first, last, now=now)

    def run_job(self, now=NOW):
        with mail.record_messages() as outbox:
            result = exports.exports_job(now)
        return result, outbox

    def refused(self, status, *args, **kwargs):
        with self.assertRaises(AnalyticsError) as caught:
            self.ask(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def state(self, export):
        db.session.expire_all()
        return db.session.get(AnalyticsExport, export.id)


class RequestTests(ServiceCase):
    def test_a_request_is_queued_and_audited(self):
        export = self.ask('posts', 'json')
        self.assertEqual(
            (export.creator_id, export.kind, export.format, export.status,
             export.range_start, export.range_end, export.file_id),
            (self.cora.id, 'posts', 'json', 'queued', date(2026, 12, 1),
             date(2026, 12, 3), None))
        entry = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'export_requested'))
        self.assertEqual((entry.actor_id, entry.target_id),
                         (self.cora.id, export.id))
        self.assertEqual(json.loads(entry.detail_json)['kind'], 'posts')

    def test_every_kind_and_format_is_taken(self):
        with mock.patch.object(exports.usage, 'reserve', return_value=True):
            made = {(kind, fmt): self.ask(kind, fmt)
                    for kind in exports.KINDS for fmt in exports.FORMATS}
        self.assertEqual(len(made), 4)
        for (kind, fmt), export in made.items():
            self.assertEqual((export.kind, export.format), (kind, fmt))

    def test_a_year_is_the_longest_range(self):
        self.assertEqual(
            self.ask(first='2025-12-09', last='2026-12-08').status, 'queued')
        self.refused(400, first='2025-12-08', last='2026-12-08')
        self.ask(first=FIRST, last=FIRST)

    def test_a_range_must_run_forwards(self):
        self.refused(400, first=LAST, last=FIRST)

    def test_a_field_that_is_not_valid_is_a_400(self):
        for fields in (
                {'kind': 'weekly'}, {'kind': None}, {'kind': ['daily']},
                {'fmt': 'xml'}, {'fmt': None}, {'first': '2026-1-1'},
                {'first': '20261201'}, {'first': '2026-13-01'},
                {'first': '2026-02-30'}, {'first': None}, {'first': 20261201},
                {'last': '03/12/2026'}, {'last': ''}, {'last': None},
                {'first': '2026-12-01T00:00:00'}):
            self.refused(400, **fields)
        self.assertEqual(count(AnalyticsExport), 0)

    def test_a_refused_request_does_not_use_up_one_of_the_three(self):
        for _ in range(5):
            self.refused(400, kind='weekly')
        self.assertEqual(usage.used(exports.LIMIT_SCOPE, self.cora.id, 'day'),
                         0)

    def test_a_day_in_the_future_or_before_2000_is_a_400(self):
        for fields in (
                {'first': '9999-12-31', 'last': '9999-12-31'},
                {'first': '9999-12-30', 'last': '9999-12-31'},
                {'last': '2026-12-09'},
                {'first': '2026-12-09', 'last': '2026-12-09'},
                {'first': '1999-12-31', 'last': '2000-01-02'},
                {'first': '0001-01-01', 'last': '0001-01-02'}):
            self.refused(400, **fields)
        self.assertEqual(count(AnalyticsExport), 0)
        self.assertEqual(
            usage.used(exports.LIMIT_SCOPE, self.cora.id, 'day'), 0)
        for _ in range(3):
            self.refused(400, first='9999-12-31', last='9999-12-31')
        self.assertEqual(self.ask(first='2000-01-01', last='2000-01-02')
                         .status, 'queued')
        self.assertEqual(self.ask(first='2026-12-08', last='2026-12-08')
                         .status, 'queued')
        self.assertEqual(
            usage.used(exports.LIMIT_SCOPE, self.cora.id, 'day'), 2)

    def test_today_is_the_day_of_the_creators_own_zone(self):
        self.cora.timezone = 'Pacific/Auckland'
        self.dana.timezone = 'America/Los_Angeles'
        db.session.commit()
        self.assertEqual(self.ask(last='2026-12-09').status, 'queued')
        self.refused(400, last='2026-12-10')
        self.assertEqual(self.ask(user=self.dana, last='2026-12-08').status,
                         'queued')
        self.refused(400, user=self.dana, last='2026-12-09')

    def test_the_fourth_request_of_a_utc_day_is_a_429(self):
        for _ in range(3):
            self.ask()
        error = self.refused(429)
        self.assertEqual(error.retry_after, 12 * 3600)
        self.assertEqual(count(AnalyticsExport), 3)

    def test_the_limit_is_per_creator_and_starts_again_the_next_day(self):
        for _ in range(3):
            self.ask()
        self.ask(user=self.dana)
        tomorrow = NOW + timedelta(days=1)
        with mock.patch('app.usage.utcnow', return_value=tomorrow):
            self.assertEqual(self.ask(now=tomorrow).status, 'queued')

    def test_the_seconds_to_the_next_day_are_whole_and_at_least_one(self):
        self.assertEqual(exports.seconds_to_next_day(
            datetime(2026, 12, 8, 23, 59, 59, 500000)), 1)
        self.assertEqual(exports.seconds_to_next_day(
            datetime(2026, 12, 8, 0, 0)), DAY)

    def test_a_message_stays_lazy_outside_a_request(self):
        for error in (self.refused(400, kind='weekly'),
                      self.refused(400, first=LAST, last=FIRST),
                      self.refused(400, first='9999-12-31',
                                   last='9999-12-31'),
                      self.refused(400, first='1999-12-31',
                                   last='2000-01-02')):
            self.assertNotIsInstance(error.message, str)
            self.assertIsInstance(error.message, type(lazy_gettext('x')))
        for _ in range(3):
            self.ask()
        self.assertNotIsInstance(self.refused(429).message, str)


class BuildTests(ServiceCase):
    def build(self, kind, fmt):
        export = self.ask(kind, fmt)
        result, _ = self.run_job()
        self.assertEqual(result['built'], 1)
        return file_text(export.id)

    def test_the_daily_csv_has_a_row_for_every_day(self):
        seed_figures(self.cora, self.dana)
        earn(self.cora, datetime(2026, 12, 1, 10, 0), 1000, 'tip:1')
        rows = rows_of(self.build('daily', 'csv'))
        self.assertEqual([row['day'] for row in rows],
                         ['2026-12-01', '2026-12-02', '2026-12-03'])
        self.assertEqual(list(rows[0]), list(exports.DAILY_COLUMNS))
        self.assertEqual(rows[0]['post_views'], '10')
        self.assertEqual(rows[0]['likes'], '2')
        self.assertEqual(rows[0]['earnings_cents'], '900')
        self.assertEqual(set(rows[1].values()) - {'2026-12-02'}, {'0'})
        self.assertEqual(rows[2]['followers_gained'], '4')
        self.assertEqual(rows[2]['link_clicks'], '1')

    def test_the_daily_json_holds_the_same_rows(self):
        seed_figures(self.cora, self.dana)
        earn(self.cora, datetime(2026, 12, 1, 10, 0), 1000, 'tip:1')
        data = json.loads(self.build('daily', 'json'))
        self.assertEqual((data['kind'], data['from'], data['to']),
                         ('daily', FIRST, LAST))
        self.assertEqual([row['day'] for row in data['rows']],
                         ['2026-12-01', '2026-12-02', '2026-12-03'])
        self.assertEqual(data['rows'][0]['post_views'], 10)
        self.assertEqual(data['rows'][0]['earnings_cents'], 900)
        self.assertEqual(data['rows'][1]['post_views'], 0)

    def test_earnings_are_the_ledger_net_of_fees_not_the_rollup(self):
        add_day(self.cora.id, '2026-12-01', earnings_cents=500)
        add_day(self.cora.id, '2026-12-02', earnings_cents=700)
        earn(self.cora, datetime(2026, 12, 1, 10, 0), 1000, 'tip:1')
        earn(self.cora, datetime(2026, 12, 1, 23, 59), 250, 'sub:1')
        earn(self.cora, datetime(2026, 12, 3, 0, 0), 2000, 'tip:2')
        earn(self.cora, datetime(2026, 12, 4, 0, 0), 4000, 'tip:3')
        earn(self.cora, datetime(2026, 11, 30, 23, 59), 8000, 'tip:4')
        earn(self.dana, datetime(2026, 12, 1, 10, 0), 5000, 'tip:5')
        db.session.commit()
        for fmt in ('csv', 'json'):
            export = self.ask('daily', fmt)
            self.run_job()
            text = file_text(export.id)
            rows = (rows_of(text) if fmt == 'csv'
                    else json.loads(text)['rows'])
            self.assertEqual([int(row['earnings_cents']) for row in rows],
                             [900 + 225, 0, 1800])

    def test_the_export_earns_what_the_dashboard_shows_for_each_day(self):
        self.cora.timezone = 'Asia/Tokyo'
        db.session.commit()
        earn(self.cora, datetime(2026, 12, 1, 14, 59), 1000, 'tip:1')
        earn(self.cora, datetime(2026, 12, 1, 15, 0), 3000, 'tip:2')
        earn(self.cora, datetime(2026, 12, 2, 14, 59), 500, 'sub:1')
        earn(self.cora, datetime(2026, 12, 2, 15, 0), 700, 'sub:2')
        earn(self.dana, datetime(2026, 12, 2, 10, 0), 9000, 'tip:3')
        export = self.ask('daily', 'csv')
        self.run_job()
        rows = rows_of(file_text(export.id))
        self.assertEqual([int(row['earnings_cents']) for row in rows],
                         [900, 2700 + 450, 630])
        for row in rows:
            self.assertEqual(
                int(row['earnings_cents']),
                dashboard_figure(self.cora, date.fromisoformat(row['day'])),
                row['day'])

    def test_the_posts_csv_sums_each_post_over_the_range(self):
        seed_figures(self.cora, self.dana)
        rows = rows_of(self.build('posts', 'csv'))
        self.assertEqual(list(rows[0]), list(exports.POST_COLUMNS))
        self.assertEqual(
            [(row['posted_at'], row['views'], row['likes'], row['link_clicks'],
              row['tips']) for row in rows],
            [('2026-11-01T10:00:00Z', '8', '1', '0', '2'),
             ('2026-11-02T08:30:00Z', '7', '0', '4', '0')])

    def test_the_posts_json_leaves_out_other_creators_and_other_days(self):
        seed_figures(self.cora, self.dana)
        data = json.loads(self.build('posts', 'json'))
        self.assertEqual(data['kind'], 'posts')
        self.assertEqual([row['views'] for row in data['rows']], [8, 7])
        self.assertEqual(
            {row['post_id'] for row in data['rows']},
            set(db.session.scalars(sa.select(Post.id).where(
                Post.user_id == self.cora.id))))
        self.assertNotIn('hello', json.dumps(data))

    def test_a_post_that_is_hidden_or_moderated_is_not_in_the_posts_file(self):
        seed_figures(self.cora, self.dana)
        first, second = db.session.scalars(sa.select(Post).where(
            Post.user_id == self.cora.id).order_by(Post.timestamp))
        first.hidden = True
        db.session.commit()
        rows = rows_of(self.build('posts', 'csv'))
        self.assertEqual([row['post_id'] for row in rows], [str(second.id)])

        def listed():
            db.session.commit()
            return [row['post_id'] for row in exports.post_rows(
                self.cora, date(2026, 12, 1), date(2026, 12, 3))]

        first.hidden = False
        self.assertEqual(listed(), [first.id, second.id])
        for status in ('hidden_pending', 'removed'):
            second.moderation_status = status
            self.assertEqual(listed(), [first.id], status)
        for status in ('visible', 'restored'):
            second.moderation_status = status
            self.assertEqual(listed(), [first.id, second.id], status)

    def test_a_range_with_no_activity_still_makes_a_file(self):
        self.assertEqual(rows_of(self.build('posts', 'csv')), [])
        export = self.ask('posts', 'csv')
        self.run_job()
        self.assertEqual(file_text(export.id).strip(),
                         ','.join(exports.POST_COLUMNS))

    def test_the_file_is_kept_in_storage_for_its_creator(self):
        seed_figures(self.cora, self.dana)
        export = self.ask('daily', 'csv')
        self.run_job()
        export = self.state(export)
        stored = storage.get(export.file_id)
        self.assertEqual(
            (stored.kind, stored.owner_id, stored.content_type,
             stored.filename),
            ('export', self.cora.id, 'text/csv',
             'daily-2026-12-01-2026-12-03.csv'))
        second = self.ask('posts', 'json')
        self.run_job()
        self.assertEqual(
            storage.get(self.state(second).file_id).content_type,
            'application/json')


class JobTests(ServiceCase):
    def test_an_export_goes_from_queued_to_ready(self):
        export = self.ask()
        self.assertEqual(self.run_job()[0]['built'], 1)
        export = self.state(export)
        self.assertEqual(export.status, 'ready')
        self.assertEqual(export.started_at, NOW)
        self.assertEqual(export.ready_at, NOW)
        self.assertEqual(export.expires_at, NOW + timedelta(days=7))
        self.assertIsNotNone(export.file_id)

    def test_the_result_counts_everything_the_run_did(self):
        self.ask()
        self.assertEqual(
            self.run_job()[0],
            {'built': 1, 'failed': 0, 'skipped': 0, 'expired': 0,
             'requeued': 0, 'emailed': 1, 'email_failed': 0})
        self.assertEqual(
            self.run_job()[0],
            {'built': 0, 'failed': 0, 'skipped': 0, 'expired': 0,
             'requeued': 0, 'emailed': 0, 'email_failed': 0})

    def test_a_rerun_builds_nothing_twice(self):
        self.ask()
        self.run_job()
        self.run_job()
        self.assertEqual(count(StoredFile), 1)

    def test_an_aware_clock_is_taken_as_utc(self):
        export = self.ask()
        self.run_job(NOW.replace(tzinfo=timezone.utc))
        self.assertEqual(self.state(export).ready_at, NOW)

    def test_a_ready_export_emails_its_creator_once(self):
        self.ask()
        _, outbox = self.run_job()
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0].recipients, ['cora@example.com'])
        self.assertEqual(outbox[0].subject, exports.EMAIL_SUBJECT)
        for _ in range(3):
            self.assertEqual(self.run_job()[1], [])

    def test_a_run_that_is_repeated_at_once_sends_one_email(self):
        self.ask()
        with mail.record_messages() as outbox:
            exports.exports_job(NOW)
            exports.exports_job(NOW)
            exports.email_ready(NOW)
        self.assertEqual(len(outbox), 1)

    def test_an_email_that_was_never_sent_goes_out_on_the_next_run(self):
        export = self.ask()
        self.run_job()
        db.session.execute(sa.update(AnalyticsExport).values(emailed_at=None))
        db.session.commit()
        self.assertEqual(len(self.run_job()[1]), 1)
        self.assertEqual(self.state(export).emailed_at, NOW)

    def test_the_email_carries_a_link_signed_for_the_creator(self):
        export = self.ask()
        _, outbox = self.run_job()
        for body in (outbox[0].body, outbox[0].html):
            link = LINK.search(body)
            self.assertIsNotNone(link)
        path, query = link.group(1).split('?token=')
        self.assertEqual(path, '/creator/analytics/exports/%d/download'
                         % export.id)
        file_id = self.state(export).file_id
        self.assertEqual(storage.read_token(query, self.cora.id),
                         (file_id, self.cora.id))
        self.assertIsNone(storage.read_token(query, self.dana.id))
        self.assertIn('24 hours', outbox[0].body)

    def failing_send(self):
        return mock.patch.object(exports, 'send_email',
                                 side_effect=OSError('mail is down'))

    def test_a_send_that_failed_goes_out_on_the_next_run_once(self):
        export = self.ask()
        with self.failing_send():
            result, _ = self.run_job()
        self.assertEqual((result['emailed'], result['email_failed']), (0, 1))
        self.assertEqual(self.state(export).status, 'ready')
        self.assertIsNone(self.state(export).emailed_at)
        later = NOW + timedelta(minutes=1)
        result, outbox = self.run_job(later)
        self.assertEqual((result['emailed'], result['email_failed']), (1, 0))
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0].recipients, ['cora@example.com'])
        self.assertEqual(self.state(export).emailed_at, later)
        with mail.record_messages() as again:
            exports.exports_job(later)
            exports.exports_job(NOW + timedelta(minutes=2))
            exports.email_ready(later)
        self.assertEqual(again, [])

    def test_a_failed_send_keeps_the_export_and_its_notice(self):
        export = self.ask()
        with self.failing_send():
            self.run_job()
        export = self.state(export)
        self.assertEqual(export.status, 'ready')
        self.assertIsNotNone(exports.download_token(export, NOW))
        notice = db.session.scalar(sa.select(Notice).where(
            Notice.kind == 'export_ready'))
        self.assertEqual(notice.user_id, self.cora.id)
        self.assertEqual(count(StoredFile), 1)

    def test_an_address_that_always_fails_is_given_up_after_an_hour(self):
        export = self.ask()
        hour = timedelta(hours=1)
        with self.failing_send() as send:
            for step in (timedelta(0), timedelta(minutes=30), hour):
                result, _ = self.run_job(NOW + step)
                self.assertEqual(result['email_failed'], 1, step)
            self.assertEqual(send.call_count, 3)
            for step in (hour + timedelta(seconds=1), timedelta(hours=5),
                         timedelta(days=3)):
                result, _ = self.run_job(NOW + step)
                self.assertEqual(
                    (result['emailed'], result['email_failed']), (0, 0), step)
            self.assertEqual(send.call_count, 3)
        export = self.state(export)
        self.assertEqual(export.status, 'ready')
        self.assertIsNone(export.emailed_at)
        self.assertIsNotNone(export.file_id)
        _, outbox = self.run_job(NOW + hour + timedelta(minutes=1))
        self.assertEqual(outbox, [])

    def test_a_notice_and_an_audit_entry_say_it_is_ready(self):
        export = self.ask()
        self.run_job()
        notice = db.session.scalar(sa.select(Notice).where(
            Notice.kind == 'export_ready'))
        self.assertEqual(notice.user_id, self.cora.id)
        data = json.loads(notice.data_json)
        self.assertEqual((data['url'], data['export_id']),
                         ('/creator/analytics', export.id))
        self.assertTrue(data['text'])
        entry = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'export_ready'))
        self.assertEqual((entry.actor_id, entry.target_id),
                         (None, export.id))

    def test_a_failure_marks_it_failed_and_says_so(self):
        export = self.ask()
        with mock.patch.object(
                exports, 'build_file',
                side_effect=ValueError('private detail')):
            result, outbox = self.run_job()
        self.assertEqual((result['built'], result['failed']), (0, 1))
        self.assertEqual(outbox, [])
        export = self.state(export)
        self.assertEqual((export.status, export.error, export.file_id),
                         ('failed', 'ValueError', None))
        self.assertEqual(count(StoredFile), 0)
        notice = db.session.scalar(sa.select(Notice).where(
            Notice.kind == 'export_failed'))
        self.assertEqual(notice.user_id, self.cora.id)
        self.assertNotIn('private detail', notice.data_json)
        entry = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'export_failed'))
        self.assertNotIn('private detail', entry.detail_json)
        self.assertEqual(self.run_job()[0]['built'], 0)

    def test_one_failure_does_not_stop_the_others(self):
        first = self.ask()
        second = self.ask(user=self.dana)
        real = exports.build_file

        def build(export):
            if export.id == first.id:
                raise RuntimeError('boom')
            return real(export)

        with mock.patch.object(exports, 'build_file', side_effect=build):
            result, _ = self.run_job()
        self.assertEqual((result['built'], result['failed']), (1, 1))
        self.assertEqual(self.state(first).status, 'failed')
        self.assertEqual(self.state(second).status, 'ready')

    def test_an_export_that_another_runner_took_is_skipped(self):
        export = self.ask()
        db.session.execute(sa.update(AnalyticsExport).values(
            status='running', started_at=NOW))
        db.session.commit()
        self.assertEqual(exports.run_export(export.id, NOW), 'skipped')

    def test_a_ready_export_expires_after_seven_days_with_its_file(self):
        export = self.ask()
        self.run_job()
        self.assertEqual(
            self.run_job(NOW + timedelta(days=7, seconds=-1))[0]['expired'],
            0)
        self.assertEqual(count(StoredFile), 1)
        result, outbox = self.run_job(NOW + timedelta(days=7))
        self.assertEqual(result['expired'], 1)
        self.assertEqual(outbox, [])
        export = self.state(export)
        self.assertEqual((export.status, export.file_id),
                         ('expired', None))
        self.assertEqual(count(StoredFile), 0)
        self.assertEqual(self.run_job(NOW + timedelta(days=8))[0]['expired'],
                         0)

    def test_an_export_nobody_emailed_before_it_expired_is_not_emailed(self):
        export = self.ask()
        self.assertEqual(exports.run_export(export.id, NOW), 'built')
        _, outbox = self.run_job(NOW + timedelta(days=9))
        self.assertEqual(outbox, [])
        self.assertEqual(self.state(export).status, 'expired')

    def test_a_run_that_never_finished_is_queued_again(self):
        export = self.ask()
        db.session.execute(sa.update(AnalyticsExport).values(
            status='running', started_at=NOW - timedelta(minutes=14)))
        db.session.commit()
        result, _ = self.run_job()
        self.assertEqual((result['requeued'], result['built']), (0, 0))
        self.assertEqual(self.state(export).status, 'running')
        db.session.execute(sa.update(AnalyticsExport).values(
            started_at=NOW - timedelta(minutes=16)))
        db.session.commit()
        result, _ = self.run_job()
        self.assertEqual((result['requeued'], result['built']), (1, 1))
        self.assertEqual(self.state(export).status, 'ready')

    def test_a_run_takes_the_oldest_queued_exports_first(self):
        total = exports.BATCH + 2
        ids = []
        with mock.patch.object(exports.usage, 'reserve', return_value=True):
            for _ in range(total):
                ids.append(self.ask().id)
        self.assertEqual(self.run_job()[0]['built'], exports.BATCH)
        db.session.expire_all()
        self.assertEqual(
            [db.session.get(AnalyticsExport, i).status for i in ids[-2:]],
            ['queued', 'queued'])
        self.assertEqual(self.run_job()[0]['built'], 2)


class FakeUser:
    def __init__(self, id):
        self.id = id


class DownloadRuleTests(ServiceCase):
    def ready(self):
        export = self.ask()
        self.run_job()
        return self.state(export)

    def token(self, export, user=None):
        return storage.signed_token(
            export.file_id, (user or self.cora).id, exports.LINK_SECONDS)

    def test_the_owner_opens_it_with_a_good_token(self):
        export = self.ready()
        stored = exports.open_download(
            self.cora, export.id, self.token(export), now=NOW)
        self.assertEqual(stored.id, export.file_id)

    def test_every_refusal_is_none(self):
        export = self.ready()
        good = self.token(export)
        other = self.ask(user=self.dana)
        self.run_job()
        other = self.state(other)
        cases = {
            'no token': (self.cora, export.id, None),
            'empty token': (self.cora, export.id, ''),
            'bad signature': (self.cora, export.id, good[:-2] + 'xx'),
            'garbage': (self.cora, export.id, 'nonsense'),
            'another user': (self.dana, export.id, good),
            'a token of another user': (
                self.dana, export.id, self.token(export, self.dana)),
            'another export': (self.cora, other.id, good),
            'no such export': (self.cora, export.id + 100, good),
            'oversize id': (self.cora, 2 ** 63, good),
            'zero id': (self.cora, 0, good),
            'a visitor': (FakeUser(None), export.id, good),
        }
        for name, (user, export_id, token) in cases.items():
            self.assertIsNone(
                exports.open_download(user, export_id, token, now=NOW), name)

    def test_the_token_of_another_file_of_the_creator_is_refused(self):
        export = self.ready()
        other = self.ask()
        self.run_job()
        other = self.state(other)
        self.assertIsNone(exports.open_download(
            self.cora, export.id, self.token(other), now=NOW))

    def test_an_export_that_is_not_ready_cannot_be_opened(self):
        export = self.ready()
        token = self.token(export)
        for status in ('queued', 'running', 'failed', 'expired'):
            db.session.execute(sa.update(AnalyticsExport).values(
                status=status))
            db.session.commit()
            self.assertIsNone(exports.open_download(
                self.cora, export.id, token, now=NOW), status)

    def test_an_expired_export_cannot_be_opened_with_a_live_token(self):
        export = self.ready()
        self.assertIsNone(exports.open_download(
            self.cora, export.id, self.token(export),
            now=NOW + timedelta(days=7)))

    def test_a_link_is_dead_after_a_day(self):
        export = self.ready()
        with mock.patch(TIME_TARGET, return_value=1_800_000_000):
            token = self.token(export)
        with mock.patch(TIME_TARGET, return_value=1_800_000_000 + DAY - 5):
            self.assertIsNotNone(exports.open_download(
                self.cora, export.id, token, now=NOW))
        with mock.patch(TIME_TARGET, return_value=1_800_000_000 + DAY + 5):
            self.assertIsNone(exports.open_download(
                self.cora, export.id, token, now=NOW))

    def test_a_fresh_token_is_made_for_a_ready_export_only(self):
        export = self.ready()
        queued = self.ask()
        by_id = {item.id: token for item, token in
                 exports.list_exports(self.cora, NOW)}
        self.assertIsNotNone(by_id[export.id])
        self.assertIsNone(by_id[queued.id])
        self.assertEqual(
            storage.read_token(by_id[export.id], self.cora.id),
            (export.file_id, self.cora.id))
        later = {item.id: token for item, token in exports.list_exports(
            self.cora, NOW + timedelta(days=7))}
        self.assertIsNone(later[export.id])

    def test_a_list_holds_only_the_creators_own_newest_first(self):
        mine = [self.ask().id, self.ask().id]
        self.ask(user=self.dana)
        listed = [item.id for item, _ in exports.list_exports(self.cora)]
        self.assertEqual(listed, mine[::-1])


class ApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        self.ids = {}
        self.tokens = {}
        with self.app.app_context():
            db.create_all()
            for name, fields in (
                    ('cora', {'is_creator': True}),
                    ('dana', {'is_creator': True}), ('fan', {}),
                    ('root', {'is_admin': True})):
                user = add_user(name, **fields)
                self.ids[name] = user.id
            db.session.commit()
            seed_figures(db.session.get(User, self.ids['cora']),
                         db.session.get(User, self.ids['dana']))
            for name, user_id in self.ids.items():
                self.tokens[name] = db.session.get(User, user_id).get_token()
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def send(self, method, url, user='cora', **kwargs):
        headers = dict(kwargs.pop('headers', {}))
        if user is not None:
            headers['Authorization'] = 'Bearer ' + self.tokens[user]
        return getattr(self.client, method)(url, headers=headers, **kwargs)

    def ask(self, user='cora', **fields):
        body = {'kind': 'daily', 'format': 'csv', 'from': FIRST, 'to': LAST,
                **fields}
        return self.send('post', '/api/me/exports', user, json=body)

    def run_job(self, now=None):
        with self.app.app_context():
            with mail.record_messages() as outbox:
                result = exports.exports_job(now)
            return result, outbox

    def ready_export(self, user='cora', **fields):
        """Ask for an export, let the job build it, and return its JSON from
        the list with its download link."""
        made = self.ask(user, **fields).get_json()
        self.run_job()
        listed = self.send('get', '/api/me/exports', user).get_json()['items']
        return next(item for item in listed if item['id'] == made['id'])


class ApiTests(ApiCase):
    def test_every_endpoint_needs_a_token(self):
        for method, url in (('post', '/api/me/exports'),
                            ('get', '/api/me/exports'),
                            ('get', '/api/me/exports/1/download')):
            response = self.send(method, url, None)
            self.assertEqual(response.status_code, 401, url)

    def test_asking_and_listing_are_for_creators(self):
        for user in ('fan', 'root'):
            self.assertEqual(self.ask(user).status_code, 403, user)
            self.assertEqual(
                self.send('get', '/api/me/exports', user).status_code, 403)

    def test_a_request_is_a_201_with_a_queued_export(self):
        response = self.ask(kind='posts', format='json')
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(
            {key: body[key] for key in ('kind', 'format', 'from', 'to',
                                        'status', 'download_url')},
            {'kind': 'posts', 'format': 'json', 'from': FIRST, 'to': LAST,
             'status': 'queued', 'download_url': None})
        self.assertIsNone(body['ready_at'])
        self.assertTrue(body['created_at'].endswith('+00:00'))

    def test_the_fourth_request_of_a_day_is_a_429_with_retry_after(self):
        for _ in range(3):
            self.assertEqual(self.ask().status_code, 201)
        response = self.ask()
        self.assertEqual(response.status_code, 429)
        self.assertGreaterEqual(int(response.headers['Retry-After']), 1)
        self.assertLessEqual(int(response.headers['Retry-After']), DAY)
        self.assertEqual(self.ask('dana').status_code, 201)

    def test_a_bad_request_is_a_400(self):
        for body in (
                {'kind': 'weekly'}, {'format': 'xml'}, {'from': 'soon'},
                {'to': '2025-12-01'}, {'from': '2025-01-01'},
                {'to': 20261203}):
            self.assertEqual(self.ask(**body).status_code, 400, body)
        for data in ('[]', 'nonsense', '"x"'):
            response = self.send('post', '/api/me/exports',
                                 data=data, content_type='application/json')
            self.assertEqual(response.status_code, 400, data)

    def test_the_list_shows_ready_exports_with_a_fresh_link(self):
        earlier = self.ask().get_json()
        ready = self.ready_export(kind='posts', format='json')
        listed = self.send('get', '/api/me/exports').get_json()['items']
        self.assertEqual([item['id'] for item in listed],
                         [ready['id'], earlier['id']])
        self.assertEqual(listed[0]['status'], 'ready')
        self.assertIsNotNone(listed[0]['ready_at'])
        self.assertTrue(listed[0]['download_url'].startswith(
            '/api/me/exports/%d/download?token=' % ready['id']))
        self.assertEqual(listed[1]['status'], 'ready')

    def test_the_list_holds_only_ones_own_exports(self):
        self.ask('cora')
        self.assertEqual(
            self.send('get', '/api/me/exports', 'dana').get_json(),
            {'items': []})

    def test_the_owner_downloads_the_file_with_the_link(self):
        ready = self.ready_export(kind='posts', format='csv')
        response = self.send('get', ready['download_url'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertIn('attachment', response.headers['Content-Disposition'])
        self.assertIn('posts-2026-12-01-2026-12-03.csv',
                      response.headers['Content-Disposition'])
        self.assertEqual(response.headers['Cache-Control'],
                         'private, no-store')
        rows = rows_of(response.get_data(as_text=True))
        self.assertEqual([row['views'] for row in rows], ['8', '7'])

    def test_a_json_file_downloads_as_json(self):
        ready = self.ready_export(format='json')
        response = self.send('get', ready['download_url'])
        self.assertEqual(response.mimetype, 'application/json')
        self.assertEqual(response.get_json()['kind'], 'daily')

    def test_a_wrong_user_and_an_admin_get_a_404(self):
        ready = self.ready_export()
        for user in ('dana', 'fan', 'root'):
            response = self.send('get', ready['download_url'], user)
            self.assertEqual(response.status_code, 404, user)
            self.assertEqual(response.get_json(), {'error': 'Not Found'})

    def test_an_admin_cannot_open_an_export_without_the_link_either(self):
        ready = self.ready_export()
        url = '/api/me/exports/%d/download' % ready['id']
        self.assertEqual(self.send('get', url, 'root').status_code, 404)
        self.assertEqual(self.send('get', url, 'cora').status_code, 404)

    def test_a_bad_signature_and_a_missing_token_get_a_404(self):
        ready = self.ready_export()
        url = ready['download_url']
        for broken in (url[:-3] + 'abc', url.split('?')[0],
                       url.split('?')[0] + '?token=', url + 'x.y'):
            self.assertEqual(self.send('get', broken).status_code, 404,
                             broken)

    def test_the_link_of_another_export_gets_a_404(self):
        first = self.ready_export()
        second = self.ready_export()
        url = '/api/me/exports/%d/download?%s' % (
            second['id'], first['download_url'].split('?')[1])
        self.assertEqual(self.send('get', url).status_code, 404)

    def test_a_link_is_dead_after_24_hours(self):
        ready = self.ready_export()
        self.assertEqual(
            self.send('get', ready['download_url']).status_code, 200)
        later = time.time() + DAY + 60
        with mock.patch(TIME_TARGET, return_value=later):
            response = self.send('get', ready['download_url'])
        self.assertEqual(response.status_code, 404)
        fresh = self.send('get', '/api/me/exports').get_json()['items'][0]
        self.assertEqual(
            self.send('get', fresh['download_url']).status_code, 200)

    def test_an_expired_export_has_no_link_and_a_dead_one(self):
        ready = self.ready_export()
        self.run_job(utcnow() + timedelta(days=8))
        self.assertEqual(
            self.send('get', ready['download_url']).status_code, 404)
        listed = self.send('get', '/api/me/exports').get_json()['items']
        self.assertEqual((listed[0]['status'], listed[0]['download_url']),
                         ('expired', None))

    def test_an_id_no_row_can_have_is_a_404(self):
        for export_id in (0, 2 ** 63, 2 ** 70, 99999):
            response = self.send(
                'get', '/api/me/exports/%d/download?token=x' % export_id)
            self.assertEqual(response.status_code, 404, export_id)

    def test_the_wrong_method_is_a_405(self):
        ready = self.ready_export()
        self.assertEqual(
            self.send('post', ready['download_url']).status_code, 405)
        self.assertEqual(self.send('put', '/api/me/exports').status_code,
                         405)


class WebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            self.ids = {}
            for name, fields in (
                    ('cora', {'is_creator': True}),
                    ('dana', {'is_creator': True}), ('fan', {}),
                    ('root', {'is_admin': True})):
                self.ids[name] = add_user(name, **fields).id
            db.session.commit()
            seed_figures(db.session.get(User, self.ids['cora']),
                         db.session.get(User, self.ids['dana']))
        self.client = self.sign_in('cora')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def sign_in(self, name):
        client = self.app.test_client()
        response = client.post('/auth/login', data={
            'username': name, 'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def post_export(self, client=None, **fields):
        data = {'kind': 'daily', 'format': 'csv', 'from': FIRST, 'to': LAST,
                **fields}
        return (client or self.client).post(
            '/creator/analytics/exports', data=data)

    def flashed(self, client=None):
        with (client or self.client).session_transaction() as session:
            return list(session.get('_flashes', []))

    def exports(self):
        with self.app.app_context():
            return list(db.session.scalars(sa.select(AnalyticsExport.id)))

    def build(self):
        with self.app.app_context():
            with mail.record_messages() as outbox:
                exports.exports_job()
            return outbox

    def link_of(self, export_id):
        with self.app.app_context():
            export = db.session.get(AnalyticsExport, export_id)
            token = exports.download_token(export)
            return '/creator/analytics/exports/%d/download?token=%s' % (
                export_id, token)

    def fragment(self, user='cora'):
        with self.app.test_request_context('/'):
            login_user(db.session.get(User, self.ids[user]))
            return render_template('creator_analytics/_exports.html')


class WebTests(WebCase):
    def test_a_request_queues_an_export_and_goes_back(self):
        response = self.post_export(kind='posts', format='json')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/creator/analytics', response.headers['Location'])
        with self.app.app_context():
            export = db.session.scalar(sa.select(AnalyticsExport))
            self.assertEqual((export.kind, export.format, export.status),
                             ('posts', 'json', 'queued'))
        self.assertEqual(self.flashed()[0][0], 'message')

    def test_a_request_without_a_csrf_token_makes_no_export(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.post_export()
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn('The form has expired. Reload the page and try again.',
                      html)
        self.assertNotIn('Location', response.headers)
        self.assertEqual(self.exports(), [])
        self.assertEqual(self.flashed(), [])
        with self.app.app_context():
            self.assertEqual(usage.used(
                exports.LIMIT_SCOPE, self.ids['cora'], 'day'), 0)
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.post_export()
        self.assertEqual(len(self.exports()), 1)

    def test_a_request_that_is_refused_says_why(self):
        self.post_export(kind='weekly')
        self.assertEqual(self.exports(), [])
        self.assertEqual(self.flashed()[0][0], 'danger')

    def test_the_fourth_request_of_a_day_is_refused(self):
        for _ in range(4):
            self.post_export()
        self.assertEqual(len(self.exports()), 3)
        self.assertEqual(self.flashed()[-1][0], 'danger')

    def test_a_visitor_and_a_reader_cannot_ask(self):
        response = self.post_export(self.app.test_client())
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.assertEqual(self.post_export(self.sign_in('fan')).status_code,
                         403)
        self.assertEqual(self.exports(), [])

    def test_the_fragment_starts_with_an_empty_state_and_the_form(self):
        html = self.fragment()
        for testid in ('exports', 'export-form', 'export-kind',
                       'export-format', 'export-from', 'export-to',
                       'export-submit', 'export-empty'):
            self.assertIn('data-testid="%s"' % testid, html)
        self.assertNotIn('export-list', html)
        self.assertIn('3 requests left today', html)
        self.assertRegex(html, r'name="from" value="\d{4}-\d{2}-\d{2}"')

    def test_the_fragment_lists_an_export_and_its_download_link(self):
        self.post_export()
        html = self.fragment()
        self.assertIn('Waiting to be built', html)
        self.assertNotIn('export-download-', html)
        self.assertIn('2 requests left today', html)
        self.build()
        export_id = self.exports()[0]
        html = self.fragment()
        self.assertIn('data-testid="export-%d"' % export_id, html)
        self.assertIn('data-testid="export-download-%d"' % export_id, html)
        self.assertIn('/creator/analytics/exports/%d/download?token='
                      % export_id, html)
        self.assertNotIn('export-empty', html)

    def test_the_form_is_closed_when_no_request_is_left(self):
        for _ in range(3):
            self.post_export()
        html = self.fragment()
        self.assertIn('0 requests left today', html)
        self.assertRegex(html, r'data-testid="export-submit"\s*disabled')

    def test_the_fragment_shows_only_the_signed_in_creators_exports(self):
        self.post_export()
        self.assertIn('export-empty', self.fragment('dana'))

    def test_the_owner_downloads_the_file(self):
        self.post_export(kind='posts')
        self.build()
        link = self.link_of(self.exports()[0])
        response = self.client.get(link)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertEqual(
            [row['views'] for row in rows_of(response.get_data(as_text=True))],
            ['8', '7'])

    def test_a_visitor_a_wrong_user_and_an_admin_cannot_download(self):
        self.post_export()
        self.build()
        link = self.link_of(self.exports()[0])
        visitor = self.app.test_client().get(link)
        self.assertEqual(visitor.status_code, 302)
        self.assertIn('/auth/login', visitor.headers['Location'])
        for name in ('dana', 'fan', 'root'):
            self.assertEqual(
                self.sign_in(name).get(link).status_code, 404, name)

    def test_the_link_in_the_email_opens_the_file(self):
        self.post_export()
        outbox = self.build()
        self.assertEqual(len(outbox), 1)
        link = LINK.search(outbox[0].body).group(1)
        response = self.client.get(link)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row['day'] for row in rows_of(response.get_data(as_text=True))],
            ['2026-12-01', '2026-12-02', '2026-12-03'])
        self.assertEqual(
            self.sign_in('root').get(link).status_code, 404)

    def test_an_oversize_id_is_a_404(self):
        for export_id in (0, 2 ** 63):
            self.assertEqual(self.client.get(
                '/creator/analytics/exports/%d/download?token=x' % export_id
            ).status_code, 404)


if __name__ == '__main__':
    unittest.main(verbosity=2)
