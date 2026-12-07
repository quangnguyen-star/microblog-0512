#!/usr/bin/env python
from datetime import date, datetime, timedelta
import html
import re
import unittest
from unittest import mock
from urllib.parse import urlencode
import jinja2
from markupsafe import escape
import sqlalchemy as sa
from app import create_app, db
from app.analytics import AnalyticsError, audience, dashboard, ranges
from app.models import (
    AnalyticsEvent, LedgerEntry, Post, RollupDay, RollupPostDay, User,
    followers)
from app.moderation import utcnow
from app.payments import ledger
from app.post_view import PostView
from config import Config

# A Tuesday at half past noon UTC.
NOW = datetime(2026, 12, 8, 12, 30)
TODAY = date(2026, 12, 8)
USERS = (('alice', {'is_creator': True}), ('bob', {}),
         ('carol', {'is_creator': True}), ('root', {'is_admin': True}))
PRESETS = ('7', '28', '90')
GEMINI_TARGET = 'app.gemini.requests.post'
FIVE_DAYS = timedelta(days=5)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = None


def at(day, hour=0, minute=0, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second)


def cell(page, testid):
    """The text of the element with `testid` on `page`."""
    found = re.search(r'data-testid="%s"[^>]*>(.*?)</' % re.escape(testid),
                      page, re.S)
    assert found, testid
    return html.unescape(found.group(1)).strip()


def field_value(page, field_id):
    """The value attribute of the input `field_id` on `page`, as written in
    the markup (so escaped)."""
    tag = re.search(r'<input[^>]*id="%s"[^>]*>' % re.escape(field_id), page)
    assert tag, field_id
    value = re.search(r' value="([^"]*)"', tag.group(0))
    assert value, field_id
    return value.group(1)


class Base(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.ids = {}
        self.serial = 0
        with self.app.app_context():
            db.create_all()
            for name, fields in USERS:
                user = User(username=name, email=name + '@example.com',
                            **fields)
                user.set_password('cat')
                db.session.add(user)
            db.session.commit()
            for user in db.session.scalars(sa.select(User)):
                self.ids[user.username] = user.id

    def user(self, name):
        return db.session.get(User, self.ids[name])

    def add_day(self, name, day, **fields):
        db.session.add(RollupDay(creator_id=self.ids[name], day=day,
                                 **fields))

    def add_post(self, name, body='a post', **fields):
        post = Post(body=body, user_id=self.ids[name], **fields)
        db.session.add(post)
        db.session.flush()
        return post.id

    def add_post_day(self, post_id, name, day, **fields):
        db.session.add(RollupPostDay(post_id=post_id, day=day,
                                     creator_id=self.ids[name], **fields))

    def add_earning(self, name, cents, moment):
        """A charge of `cents` that the creator earns: an `earning` row and
        the `fee` row that takes the platform's share off it."""
        account = ledger.user_account(self.ids[name])
        self.add_entry(account, ledger.EARNING, cents, moment)
        self.add_entry(account, ledger.FEE, -ledger.fee_for(cents), moment)

    def add_entry(self, account, kind, amount, moment):
        self.serial += 1
        db.session.add(LedgerEntry(
            group_key='test:%d' % self.serial, account=account, type=kind,
            amount_cents=amount, balance_after=0,
            idem_key='test:%d:%s' % (self.serial, kind), created_at=moment))

    def add_event(self, kind, name, moment, actor='bob'):
        db.session.add(AnalyticsEvent(
            kind=kind, creator_id=self.ids[name],
            actor_id=self.ids[actor], occurred_at=moment))

    def add_followers(self, name, number, country=None, age=FIVE_DAYS,
                      now=NOW):
        """`number` new users who follow `name`, from `country`, whose
        accounts are `age` old at `now`."""
        rows = []
        for _ in range(number):
            self.serial += 1
            user = User(username='follower%d' % self.serial,
                        email='follower%d@example.com' % self.serial,
                        country=country, created_at=now - age)
            db.session.add(user)
            db.session.flush()
            rows.append({'follower_id': user.id,
                         'followed_id': self.ids[name]})
        db.session.execute(followers.insert(), rows)


class ServiceCase(Base):
    def setUp(self):
        super().setUp()
        self.app_context = self.app.app_context()
        self.app_context.push()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()


class WebCase(Base):
    def setUp(self):
        super().setUp()
        self.tokens = {}
        with self.app.app_context():
            for user in db.session.scalars(sa.select(User)):
                self.tokens[user.username] = user.get_token()
            db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def api(self, url, user='alice'):
        headers = {}
        if user is not None:
            headers['Authorization'] = 'Bearer ' + self.tokens[user]
        return self.client.get(url, headers=headers)

    def today(self, name):
        with self.app.app_context():
            return ranges.today_of(self.user(name))


class RangeTests(ServiceCase):
    def test_the_presets_end_today_and_cover_their_days(self):
        for key in PRESETS:
            found = ranges.resolve(key, None, None, TODAY)
            self.assertEqual(found.key, key)
            self.assertEqual(found.end, TODAY)
            self.assertEqual(found.days, int(key))
            self.assertEqual(found.start,
                             TODAY - timedelta(days=int(key) - 1))

    def test_a_range_with_no_key_is_28_days(self):
        for key in (None, ''):
            found = ranges.resolve(key, None, None, TODAY)
            self.assertEqual((found.key, found.days), ('28', 28))

    def test_the_previous_range_has_the_same_length_and_just_precedes(self):
        for key in PRESETS:
            found = ranges.resolve(key, None, None, TODAY)
            before = found.previous()
            self.assertEqual(before.days, found.days)
            self.assertEqual(before.end, found.start - timedelta(days=1))
            self.assertEqual(before.start, found.previous_start)
        week = ranges.resolve('7', None, None, TODAY)
        self.assertEqual((week.previous_start, week.previous_end),
                         (date(2026, 11, 25), date(2026, 12, 1)))

    def test_a_custom_range_up_to_365_days_is_taken(self):
        found = ranges.resolve('custom', '2026-12-01', '2026-12-05', TODAY)
        self.assertEqual((found.key, found.days), ('custom', 5))
        self.assertEqual(found.previous_end, date(2026, 11, 30))
        self.assertEqual(found.previous_start, date(2026, 11, 26))
        longest = ranges.resolve('custom', '2025-12-09', '2026-12-08', TODAY)
        self.assertEqual(longest.days, 365)
        single = ranges.resolve('custom', '2026-12-08', '2026-12-08', TODAY)
        self.assertEqual(single.days, 1)

    def test_a_custom_range_over_365_days_is_refused(self):
        with self.assertRaises(AnalyticsError) as refused:
            ranges.resolve('custom', '2025-12-08', '2026-12-08', TODAY)
        self.assertEqual(refused.exception.status, 400)

    def test_a_custom_range_that_is_not_one_is_refused(self):
        bad = (
            (None, '2026-12-05'), ('2026-12-01', None), ('', ''),
            ('2026-12-05', '2026-12-01'), ('2026-12-01', '2026-12-09'),
            ('2026-13-01', '2026-12-05'), ('20261201', '2026-12-05'),
            ('2026-1-1', '2026-12-05'), ('yesterday', 'today'),
            ('２０２６-12-01', '2026-12-05'),
            ('1999-12-31', '2000-01-05'), ('2026-12-01', '2026-02-30'))
        for start, end in bad:
            with self.assertRaises(AnalyticsError,
                                   msg=(start, end)) as refused:
                ranges.resolve('custom', start, end, TODAY)
            self.assertEqual(refused.exception.status, 400)

    def test_another_key_is_refused(self):
        for key in ('30', 'week', '7 ', 'CUSTOM', '0', '-7', '007'):
            with self.assertRaises(AnalyticsError, msg=key) as refused:
                ranges.resolve(key, None, None, TODAY)
            self.assertEqual(refused.exception.status, 400)

    def test_from_and_to_are_not_read_for_a_preset(self):
        found = ranges.resolve('7', 'nonsense', 'nonsense', TODAY)
        self.assertEqual(found.days, 7)

    def test_the_refusal_is_not_turned_into_text_without_a_request(self):
        # the message is lazy: nothing here is a request, and nothing reads it
        with self.assertRaises(AnalyticsError) as refused:
            ranges.resolve('31', None, None, TODAY)
        self.assertEqual(refused.exception.status, 400)
        with self.app.test_request_context('/'):
            self.assertIn('28', str(refused.exception.message))

    def test_today_is_the_day_in_the_creators_zone(self):
        alice = self.user('alice')
        late = datetime(2026, 12, 8, 23, 30)
        self.assertEqual(ranges.today_of(alice, late), date(2026, 12, 8))
        alice.timezone = 'Asia/Tokyo'
        self.assertEqual(ranges.today_of(alice, late), date(2026, 12, 9))
        alice.timezone = 'America/Los_Angeles'
        self.assertEqual(ranges.today_of(alice, NOW), date(2026, 12, 8))
        self.assertEqual(ranges.today_of(alice, datetime(2026, 12, 8, 7, 59)),
                         date(2026, 12, 7))


class FigureTests(ServiceCase):
    def test_the_engagement_rate_is_over_views_rounded_half_up(self):
        self.assertEqual(dashboard.engagement_rate(7, 150), 4.67)
        self.assertEqual(dashboard.engagement_rate(1, 8), 12.5)
        self.assertEqual(dashboard.engagement_rate(1, 32), 3.13)
        self.assertEqual(dashboard.engagement_rate(1, 3), 33.33)
        self.assertEqual(dashboard.engagement_rate(0, 10), 0.0)

    def test_the_engagement_rate_without_views_is_none(self):
        self.assertIsNone(dashboard.engagement_rate(0, 0))
        self.assertIsNone(dashboard.engagement_rate(5, 0))

    def test_the_percent_change_rounds_half_up_to_a_tenth(self):
        self.assertEqual(dashboard.percent_change(15, 10), 50.0)
        self.assertEqual(dashboard.percent_change(5, 10), -50.0)
        self.assertEqual(dashboard.percent_change(1, 3), -66.7)
        self.assertEqual(dashboard.percent_change(2, 3), -33.3)
        self.assertEqual(dashboard.percent_change(4, 3), 33.3)
        self.assertEqual(dashboard.percent_change(10, 10), 0.0)

    def test_there_is_no_percent_change_from_nothing(self):
        self.assertIsNone(dashboard.percent_change(5, 0))
        self.assertIsNone(dashboard.percent_change(0, 0))
        self.assertIsNone(dashboard.percent_change(None, 5))
        self.assertIsNone(dashboard.percent_change(5, None))

    def test_a_metric_carries_both_values_and_the_change(self):
        self.assertEqual(dashboard.metric(3, 2), {
            'value': 3, 'previous': 2, 'change': 1,
            'change_percent': 50.0})
        self.assertEqual(dashboard.metric(0, 0), {
            'value': 0, 'previous': 0, 'change': 0, 'change_percent': None})
        self.assertEqual(dashboard.metric(None, 12.0), {
            'value': None, 'previous': 12.0, 'change': None,
            'change_percent': None})
        self.assertEqual(dashboard.metric(4.67, 12.0)['change'], -7.33)


class DashboardTests(ServiceCase):
    def seed_two_weeks(self):
        self.add_day('alice', date(2026, 12, 8), followers_gained=3,
                     post_views=100, likes=5)
        self.add_day('alice', date(2026, 12, 2), followers_lost=1,
                     post_views=50, likes=2)
        self.add_day('alice', date(2026, 12, 1), followers_gained=2,
                     followers_lost=4, post_views=80, likes=8, replies=2,
                     reposts=1)
        self.add_day('alice', date(2026, 11, 25), post_views=20, likes=1)
        self.add_day('alice', date(2026, 11, 24), followers_gained=50,
                     post_views=1000, likes=900)
        self.add_day('carol', date(2026, 12, 8), followers_gained=70,
                     post_views=999, likes=99)
        db.session.commit()

    def test_the_week_and_the_week_before_it(self):
        self.seed_two_weeks()
        metrics = dashboard.dashboard(
            self.user('alice'), '7', now=NOW)['metrics']
        self.assertEqual(metrics['followers_gained'], {
            'value': 3, 'previous': 2, 'change': 1, 'change_percent': 50.0})
        self.assertEqual(metrics['followers_lost'], {
            'value': 1, 'previous': 4, 'change': -3,
            'change_percent': -75.0})
        self.assertEqual(metrics['views'], {
            'value': 150, 'previous': 100, 'change': 50,
            'change_percent': 50.0})
        self.assertEqual(metrics['engagements'], {
            'value': 7, 'previous': 12, 'change': -5,
            'change_percent': -41.7})
        self.assertEqual(metrics['engagement_rate'], {
            'value': 4.67, 'previous': 12.0, 'change': -7.33,
            'change_percent': -61.1})

    def test_the_range_says_which_days_it_covers(self):
        found = dashboard.dashboard(self.user('alice'), '7', now=NOW)
        self.assertEqual(found['range'], {
            'key': '7', 'days': 7, 'start': '2026-12-02', 'end': '2026-12-08',
            'previous_start': '2026-11-25', 'previous_end': '2026-12-01'})

    def test_another_creators_days_are_not_counted(self):
        self.seed_two_weeks()
        metrics = dashboard.dashboard(
            self.user('carol'), '7', now=NOW)['metrics']
        self.assertEqual(metrics['views']['value'], 999)
        self.assertEqual(metrics['followers_gained']['value'], 70)
        self.assertEqual(metrics['views']['previous'], 0)

    def test_a_longer_preset_adds_more_days(self):
        self.seed_two_weeks()
        metrics = dashboard.dashboard(
            self.user('alice'), '28', now=NOW)['metrics']
        self.assertEqual(metrics['views']['value'], 100 + 50 + 80 + 20 + 1000)
        self.assertEqual(metrics['views']['previous'], 0)

    def test_a_custom_range_is_compared_with_the_days_before_it(self):
        self.seed_two_weeks()
        found = dashboard.dashboard(
            self.user('alice'), 'custom', '2026-12-01', '2026-12-02', NOW)
        self.assertEqual(found['range']['key'], 'custom')
        self.assertEqual(found['range']['previous_start'], '2026-11-29')
        views = found['metrics']['views']
        self.assertEqual((views['value'], views['previous']), (130, 0))
        self.assertIsNone(views['change_percent'])

    def test_a_range_that_is_not_one_is_a_400(self):
        with self.assertRaises(AnalyticsError) as refused:
            dashboard.dashboard(self.user('alice'), '31', now=NOW)
        self.assertEqual(refused.exception.status, 400)

    def test_the_rate_without_views_is_none_and_has_no_change(self):
        self.add_day('alice', date(2026, 12, 8), likes=4)
        self.add_day('alice', date(2026, 12, 1), post_views=10, likes=1)
        db.session.commit()
        rate = dashboard.dashboard(
            self.user('alice'), '7', now=NOW)['metrics']['engagement_rate']
        self.assertEqual(rate, {
            'value': None, 'previous': 10.0, 'change': None,
            'change_percent': None})

    def test_a_new_creator_has_zeros_and_nothing_else(self):
        found = dashboard.dashboard(self.user('alice'), None, now=NOW)
        self.assertEqual(found['range']['days'], 28)
        for name, figure in found['metrics'].items():
            if name == 'engagement_rate':
                self.assertIsNone(figure['value'])
            else:
                self.assertEqual(figure['value'], 0, name)
            self.assertIsNone(figure['change_percent'], name)
        self.assertEqual(found['top_posts'], [])
        self.assertIsNone(found['best_hour'])
        self.assertEqual(found['timezone'], 'UTC')

    def test_it_loads_with_the_gemini_key_unset(self):
        self.assertIsNone(self.app.config['GEMINI_API_KEY'])
        self.seed_two_weeks()
        with mock.patch(GEMINI_TARGET, side_effect=AssertionError):
            found = dashboard.dashboard(self.user('alice'), '7', now=NOW)
        self.assertEqual(found['metrics']['views']['value'], 150)


class EarningsTests(ServiceCase):
    def earnings(self, name='alice', key='7'):
        return dashboard.dashboard(
            self.user(name), key, now=NOW)['metrics']['earnings_cents']

    def test_earnings_are_the_net_earning_rows_of_the_ledger(self):
        self.add_earning('alice', 1000, at(date(2026, 12, 5), 10))
        self.add_earning('alice', 200, at(date(2026, 12, 2), 0, 0, 0))
        self.add_earning('alice', 300, at(date(2026, 12, 1), 23, 59, 59))
        self.add_earning('alice', 500, at(date(2026, 11, 30), 8))
        self.add_earning('alice', 700, at(date(2026, 11, 24), 23, 59, 59))
        db.session.commit()
        self.assertEqual(self.earnings(), {
            'value': 900 + 180, 'previous': 270 + 450, 'change': 360,
            'change_percent': 50.0})

    def test_the_rollup_column_is_not_read(self):
        self.add_day('alice', date(2026, 12, 5), earnings_cents=99999)
        self.add_earning('alice', 1000, at(date(2026, 12, 5), 10))
        db.session.commit()
        self.assertEqual(self.earnings()['value'], 900)

    def test_a_refund_a_top_up_and_other_accounts_are_not_earnings(self):
        account = ledger.user_account(self.ids['alice'])
        self.add_earning('alice', 1000, at(date(2026, 12, 5), 10))
        self.add_entry(account, ledger.REFUND, -450, at(date(2026, 12, 6)))
        self.add_entry(account, ledger.TOPUP, 5000, at(date(2026, 12, 6)))
        self.add_entry(account, ledger.PAYOUT, -300, at(date(2026, 12, 6)))
        self.add_entry(ledger.PLATFORM, ledger.FEE, 100,
                       at(date(2026, 12, 5), 10))
        self.add_earning('carol', 4000, at(date(2026, 12, 5), 10))
        db.session.commit()
        self.assertEqual(self.earnings()['value'], 900)
        self.assertEqual(self.earnings('carol')['value'], 3600)

    def test_the_days_are_cut_in_the_creators_zone(self):
        alice = self.user('alice')
        alice.timezone = 'Asia/Tokyo'
        # the 2nd of December in Tokyo starts at 15:00 UTC on the 1st
        self.add_earning('alice', 1000, at(date(2026, 12, 1), 15, 0, 0))
        self.add_earning('alice', 500, at(date(2026, 12, 1), 14, 59, 59))
        db.session.commit()
        figure = self.earnings()
        self.assertEqual((figure['value'], figure['previous']), (900, 450))

    def test_a_creator_who_earned_nothing_has_zero(self):
        self.assertEqual(self.earnings(), {
            'value': 0, 'previous': 0, 'change': 0, 'change_percent': None})


class TopPostTests(ServiceCase):
    def top(self, name='alice', key='7'):
        return dashboard.dashboard(self.user(name), key,
                                   now=NOW)['top_posts']

    def test_the_most_viewed_post_comes_first_with_its_previous_views(self):
        low = self.add_post('alice', 'low')
        high = self.add_post('alice', 'high')
        self.add_post_day(low, 'alice', date(2026, 12, 3), views=5, likes=9)
        self.add_post_day(low, 'alice', date(2026, 12, 4), views=5)
        self.add_post_day(high, 'alice', date(2026, 12, 6), views=30,
                          likes=2, replies=1, reposts=3, link_clicks=4,
                          tips=1)
        self.add_post_day(high, 'alice', date(2026, 11, 28), views=20)
        db.session.commit()
        items = self.top()
        self.assertEqual([item['post_id'] for item in items], [high, low])
        self.assertEqual(items[0]['rank'], 1)
        self.assertEqual(items[0]['body'], 'high')
        self.assertEqual(items[0]['views'], {
            'value': 30, 'previous': 20, 'change': 10,
            'change_percent': 50.0})
        self.assertEqual(
            [items[0][name] for name in (
                'likes', 'replies', 'reposts', 'link_clicks', 'tips')],
            [2, 1, 3, 4, 1])
        self.assertEqual(items[1]['views'], {
            'value': 10, 'previous': 0, 'change': 10,
            'change_percent': None})
        self.assertEqual(items[1]['likes'], 9)

    def test_equal_views_go_to_the_most_engagement_then_the_newest(self):
        first = self.add_post('alice', 'first')
        second = self.add_post('alice', 'second')
        third = self.add_post('alice', 'third')
        fourth = self.add_post('alice', 'fourth')
        day = date(2026, 12, 5)
        self.add_post_day(first, 'alice', day, views=10)
        self.add_post_day(second, 'alice', day, views=10)
        self.add_post_day(third, 'alice', day, views=10, likes=1)
        self.add_post_day(fourth, 'alice', day, views=10, reposts=1,
                          replies=1)
        db.session.commit()
        self.assertEqual([item['post_id'] for item in self.top()],
                         [fourth, third, second, first])

    def test_only_ten_are_listed(self):
        ids = []
        for number in range(12):
            ids.append(self.add_post('alice', 'post %d' % number))
            self.add_post_day(ids[-1], 'alice', date(2026, 12, 5),
                              views=10 * (number + 1))
        db.session.commit()
        items = self.top()
        self.assertEqual(len(items), 10)
        self.assertEqual([item['post_id'] for item in items],
                         list(reversed(ids[2:])))
        self.assertEqual([item['rank'] for item in items],
                         list(range(1, 11)))

    def test_hidden_foreign_and_out_of_range_posts_are_left_out(self):
        shown = self.add_post('alice', 'shown')
        hidden = self.add_post('alice', 'hidden', hidden=True)
        theirs = self.add_post('carol', 'theirs')
        old = self.add_post('alice', 'old')
        day = date(2026, 12, 5)
        self.add_post_day(shown, 'alice', day, views=1)
        self.add_post_day(hidden, 'alice', day, views=100)
        self.add_post_day(theirs, 'carol', day, views=100)
        self.add_post_day(old, 'alice', date(2026, 11, 20), views=100)
        db.session.commit()
        self.assertEqual([item['post_id'] for item in self.top()], [shown])

    def test_posts_moderation_hid_or_removed_are_left_out(self):
        shown = self.add_post('alice', 'shown')
        held = self.add_post('alice', 'held',
                             moderation_status='hidden_pending')
        removed = self.add_post('alice', 'removed',
                                moderation_status='removed')
        day = date(2026, 12, 5)
        self.add_post_day(shown, 'alice', day, views=1)
        self.add_post_day(held, 'alice', day, views=100)
        self.add_post_day(removed, 'alice', day, views=100)
        db.session.commit()
        self.assertEqual([item['post_id'] for item in self.top()], [shown])

    def test_the_text_comes_from_post_view_for_the_creator(self):
        post_id = self.add_post('alice', 'what the post says')
        self.add_post_day(post_id, 'alice', date(2026, 12, 5), views=3)
        db.session.commit()
        view = PostView(body='what post_view shows', gif_url=None,
                        locked=False, sponsored_by=None)
        with mock.patch('app.analytics.dashboard.post_view',
                        return_value=view) as shown:
            items = self.top()
        self.assertEqual([item['body'] for item in items],
                         ['what post_view shows'])
        post, viewer = shown.call_args.args[:2]
        self.assertEqual((post.id, viewer.id),
                         (post_id, self.ids['alice']))

    def test_no_posts_is_an_empty_list(self):
        self.assertEqual(self.top(), [])


class BestHourTests(ServiceCase):
    def best(self, name='alice'):
        return dashboard.best_hour(self.user(name), NOW)

    def test_there_is_none_without_events(self):
        self.assertIsNone(self.best())

    def test_the_slot_with_the_most_events_wins(self):
        for minute in (5, 15, 25):
            self.add_event('post_view', 'alice',
                           datetime(2026, 12, 7, 9, minute))
        for minute in (1, 2):
            self.add_event('like', 'alice',
                           datetime(2026, 12, 8, 11, minute))
        db.session.commit()
        self.assertEqual(self.best(), {
            'weekday': 0, 'hour': 9, 'events': 3, 'timezone': 'UTC',
            'days': 90})

    def test_the_same_slot_of_different_weeks_adds_up(self):
        self.add_event('post_view', 'alice', datetime(2026, 11, 30, 9, 0))
        self.add_event('post_view', 'alice', datetime(2026, 12, 7, 9, 30))
        self.add_event('link_click', 'alice', datetime(2026, 11, 26, 20, 0))
        self.add_event('link_click', 'alice', datetime(2026, 12, 3, 20, 0))
        self.add_event('like', 'alice', datetime(2026, 12, 3, 20, 5))
        db.session.commit()
        best = self.best()
        self.assertEqual((best['weekday'], best['hour'], best['events']),
                         (3, 20, 3))

    def test_a_tie_goes_to_the_earliest_weekday_then_the_earliest_hour(self):
        moments = [datetime(2026, 12, 3, 10), datetime(2026, 12, 7, 15),
                   datetime(2026, 12, 7, 9), datetime(2026, 12, 8, 3)]
        for moment in moments:
            self.add_event('post_view', 'alice', moment)
            self.add_event('post_view', 'alice',
                           moment + timedelta(minutes=7))
        db.session.commit()
        best = self.best()
        self.assertEqual((best['weekday'], best['hour'], best['events']),
                         (0, 9, 2))

    def test_the_answer_does_not_depend_on_the_order_of_the_events(self):
        moments = [datetime(2026, 12, 3, 10), datetime(2026, 12, 7, 15),
                   datetime(2026, 12, 7, 9)]
        for moment in reversed(moments):
            self.add_event('post_view', 'alice', moment)
        db.session.commit()
        first = self.best()
        db.session.execute(sa.delete(AnalyticsEvent))
        for moment in moments:
            self.add_event('post_view', 'alice', moment)
        db.session.commit()
        self.assertEqual(self.best(), first)
        self.assertEqual((first['weekday'], first['hour']), (0, 9))

    def test_only_views_likes_and_link_clicks_count(self):
        for kind in ('follow', 'unfollow', 'profile_visit', 'tip',
                     'subscriber_new', 'reply', 'repost'):
            self.add_event(kind, 'alice', datetime(2026, 12, 7, 9))
            self.add_event(kind, 'alice', datetime(2026, 12, 7, 9, 1))
        self.add_event('post_view', 'alice', datetime(2026, 12, 8, 11))
        db.session.commit()
        best = self.best()
        self.assertEqual((best['weekday'], best['hour'], best['events']),
                         (1, 11, 1))

    def test_only_the_last_90_days_count(self):
        self.add_event('post_view', 'alice', NOW - timedelta(days=91))
        self.add_event('post_view', 'alice', NOW - timedelta(days=91))
        self.add_event('post_view', 'alice', NOW + timedelta(hours=1))
        self.add_event('post_view', 'alice', NOW - timedelta(days=89))
        db.session.commit()
        self.assertEqual(self.best()['events'], 1)

    def test_another_creators_events_are_not_counted(self):
        self.add_event('post_view', 'carol', datetime(2026, 12, 7, 9))
        db.session.commit()
        self.assertIsNone(self.best())
        self.assertEqual(self.best('carol')['hour'], 9)

    def test_the_hour_is_on_the_clock_of_the_creators_zone(self):
        self.add_event('post_view', 'alice', datetime(2026, 12, 7, 23, 30))
        db.session.commit()
        best = self.best()
        self.assertEqual((best['weekday'], best['hour']), (0, 23))
        self.user('alice').timezone = 'Asia/Tokyo'
        best = self.best()
        self.assertEqual((best['weekday'], best['hour'], best['timezone']),
                         (1, 8, 'Asia/Tokyo'))

    def test_a_half_hour_zone_puts_the_hour_where_it_starts(self):
        self.add_event('post_view', 'alice', datetime(2026, 12, 8, 12, 10))
        db.session.commit()
        self.user('alice').timezone = 'Asia/Kolkata'
        best = self.best()
        self.assertEqual((best['weekday'], best['hour']), (1, 17))

    def test_a_change_of_summer_time_is_followed(self):
        # both are 10:00 on a Thursday in New York: 14:00 UTC in daylight
        # time, 15:00 UTC after the clocks went back on 1 November
        self.add_event('post_view', 'alice', datetime(2026, 10, 15, 14, 0))
        self.add_event('post_view', 'alice', datetime(2026, 11, 12, 15, 0))
        db.session.commit()
        self.user('alice').timezone = 'America/New_York'
        best = self.best()
        self.assertEqual((best['weekday'], best['hour'], best['events']),
                         (3, 10, 2))


class AudienceTests(ServiceCase):
    def test_a_group_of_ten_is_shown(self):
        self.assertEqual(audience.fold_small_groups({'US': 10, 'DE': 11}),
                         ({'US': 10, 'DE': 11}, 0))

    def test_small_groups_are_added_up_as_other(self):
        self.assertEqual(
            audience.fold_small_groups({'US': 30, 'DE': 5, 'FR': 5}),
            ({'US': 30}, 10))

    def test_other_under_ten_takes_the_smallest_group_that_remains(self):
        self.assertEqual(
            audience.fold_small_groups({'US': 50, 'GB': 12, 'FR': 3}),
            ({'US': 50}, 15))
        self.assertEqual(
            audience.fold_small_groups(
                {'US': 25, 'GB': 12, 'DE': 11, 'FR': 3, 'IT': 2}),
            ({'US': 25, 'GB': 12}, 16))
        self.assertEqual(
            audience.fold_small_groups({'US': 50, 'FR': 1}), ({}, 51))

    def test_a_tie_for_the_smallest_goes_to_the_lowest_key(self):
        self.assertEqual(
            audience.fold_small_groups({'B': 10, 'A': 10, 'X': 1}),
            ({'B': 10}, 11))

    def test_everyone_under_ten_is_other_and_nobody_else(self):
        self.assertEqual(audience.fold_small_groups({'US': 9, 'FR': 9}),
                         ({}, 18))
        self.assertEqual(audience.fold_small_groups({'US': 1}), ({}, 1))
        self.assertEqual(audience.fold_small_groups({}), ({}, 0))
        self.assertEqual(audience.fold_small_groups({'US': 0}), ({}, 0))

    def test_followers_by_country_largest_first_with_other_last(self):
        self.add_followers('alice', 12, 'DE')
        self.add_followers('alice', 15, 'us')
        self.add_followers('alice', 11, 'FR')
        self.add_followers('alice', 3, 'IT')
        db.session.commit()
        found = audience.audience(self.user('alice'), NOW)
        self.assertEqual(found['followers'], 41)
        self.assertEqual(found['countries'], [
            {'key': 'US', 'name': 'United States', 'followers': 15},
            {'key': 'DE', 'name': 'Germany', 'followers': 12},
            {'key': 'other', 'name': 'Other', 'followers': 14}])

    def test_a_follower_without_a_country_is_one_more_group(self):
        self.add_followers('alice', 12, None)
        self.add_followers('alice', 10, 'DE')
        db.session.commit()
        found = audience.audience(self.user('alice'), NOW)
        self.assertEqual(
            [(item['key'], item['name'], item['followers'])
             for item in found['countries']],
            [('unknown', 'No country', 12), ('DE', 'Germany', 10)])

    def test_one_follower_is_never_shown_alone(self):
        self.add_followers('alice', 20, 'DE')
        self.add_followers('alice', 1, 'FR')
        db.session.commit()
        found = audience.audience(self.user('alice'), NOW)
        self.assertEqual(found['countries'], [
            {'key': 'other', 'name': 'Other', 'followers': 21}])

    def test_followers_by_time_on_the_platform(self):
        for number, days in ((12, 5), (11, 60), (10, 200), (3, 400),
                             (2, 800)):
            self.add_followers('alice', number, 'DE',
                               age=timedelta(days=days))
        db.session.commit()
        found = audience.audience(self.user('alice'), NOW)
        self.assertEqual(
            [(item['key'], item['followers']) for item in found['ages']],
            [('under_30_days', 12), ('30_to_89_days', 11), ('other', 15)])

    def test_the_edges_of_the_age_groups(self):
        second = timedelta(seconds=1)
        for age in (timedelta(days=30) - second, timedelta(days=30),
                    timedelta(days=90), timedelta(days=365),
                    timedelta(days=730)):
            self.add_followers('alice', 10, 'DE', age=age)
        db.session.commit()
        found = audience.audience(self.user('alice'), NOW)
        self.assertEqual(
            [(item['key'], item['followers']) for item in found['ages']],
            [('under_30_days', 10), ('30_to_89_days', 10),
             ('90_to_364_days', 10), ('1_to_2_years', 10),
             ('over_2_years', 10)])

    def test_no_followers_is_an_empty_audience(self):
        self.assertEqual(audience.audience(self.user('alice'), NOW), {
            'followers': 0, 'countries': [], 'ages': []})

    def test_followers_of_another_creator_are_not_counted(self):
        self.add_followers('carol', 30, 'DE')
        db.session.commit()
        self.assertEqual(
            audience.audience(self.user('alice'), NOW)['followers'], 0)


class PlatformTests(ServiceCase):
    def test_the_platform_totals_add_up_every_creator(self):
        self.add_day('alice', date(2026, 12, 8), followers_gained=3,
                     post_views=100, likes=5)
        self.add_day('carol', date(2026, 12, 7), followers_gained=1,
                     followers_lost=2, post_views=100, likes=15)
        self.add_day('carol', date(2026, 12, 1), post_views=40, likes=4)
        self.add_earning('alice', 1000, at(date(2026, 12, 5), 10))
        self.add_earning('carol', 500, at(date(2026, 12, 6), 10))
        self.add_earning('carol', 500, at(date(2026, 12, 1), 10))
        self.add_entry(ledger.user_account(self.ids['bob']), ledger.TOPUP,
                       9000, at(date(2026, 12, 5)))
        self.add_entry(ledger.PLATFORM, ledger.FEE, 150,
                       at(date(2026, 12, 5)))
        db.session.commit()
        found = dashboard.platform_totals('7', now=NOW)
        self.assertEqual(found['timezone'], 'UTC')
        self.assertEqual(found['creators'], 2)
        metrics = found['metrics']
        self.assertEqual(metrics['followers_gained']['value'], 4)
        self.assertEqual(metrics['followers_lost']['value'], 2)
        self.assertEqual(metrics['views'], {
            'value': 200, 'previous': 40, 'change': 160,
            'change_percent': 400.0})
        self.assertEqual(metrics['engagement_rate']['value'], 10.0)
        self.assertEqual(metrics['earnings_cents'], {
            'value': 900 + 450, 'previous': 450, 'change': 900,
            'change_percent': 200.0})

    def test_the_platform_totals_say_nothing_about_a_creator(self):
        self.add_day('alice', date(2026, 12, 8), post_views=10)
        post = self.add_post('alice')
        self.add_post_day(post, 'alice', date(2026, 12, 8), views=10)
        self.add_followers('alice', 12, 'DE')
        db.session.commit()
        found = dashboard.platform_totals('7', now=NOW)
        self.assertEqual(sorted(found),
                         ['creators', 'metrics', 'range', 'timezone'])
        self.assertNotIn('alice', repr(found))

    def test_a_range_that_is_not_one_is_a_400(self):
        with self.assertRaises(AnalyticsError):
            dashboard.platform_totals('abc', now=NOW)


class ApiTests(WebCase):
    def seed(self):
        with self.app.app_context():
            day = ranges.today_of(self.user('alice'))
            self.add_day('alice', day, followers_gained=2, post_views=40,
                         likes=4)
            self.add_day('carol', day, post_views=500)
            self.add_followers('alice', 11, 'DE', age=timedelta(days=3),
                               now=utcnow())
            db.session.commit()

    def test_a_creator_gets_the_dashboard_and_the_audience(self):
        self.seed()
        response = self.api('/api/analytics?range=7')
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(sorted(data), [
            'audience', 'best_hour', 'metrics', 'range', 'timezone',
            'top_posts'])
        self.assertEqual(data['range']['days'], 7)
        self.assertEqual(data['metrics']['views']['value'], 40)
        self.assertEqual(data['metrics']['views']['previous'], 0)
        self.assertEqual(data['metrics']['engagement_rate']['value'], 10.0)
        self.assertEqual(data['audience']['followers'], 11)
        self.assertEqual(data['audience']['countries'][0]['key'], 'DE')
        self.assertEqual(data['audience']['ages'][0]['key'], 'under_30_days')

    def test_the_planned_path_answers_the_same(self):
        self.seed()
        self.assertEqual(self.api('/api/me/analytics?range=7').get_json(),
                         self.api('/api/analytics?range=7').get_json())

    def test_the_range_is_28_days_when_left_out(self):
        self.assertEqual(
            self.api('/api/analytics').get_json()['range']['days'], 28)

    def test_a_custom_range_is_read_from_from_and_to(self):
        day = self.today('alice')
        response = self.api('/api/analytics?range=custom&from=%s&to=%s' % (
            day - timedelta(days=9), day))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['range']['days'], 10)
        self.assertEqual(response.get_json()['range']['key'], 'custom')

    def test_a_range_that_is_not_one_is_a_json_400(self):
        day = self.today('alice')
        for query in ('range=31', 'range=custom', 'range=custom&from=x&to=y',
                      'range=custom&from=%s&to=%s' % (
                          day - timedelta(days=365), day),
                      'range=custom&from=%s&to=%s' % (
                          day, day + timedelta(days=1))):
            response = self.api('/api/analytics?' + query)
            self.assertEqual(response.status_code, 400, query)
            self.assertEqual(response.get_json()['error'], 'Bad Request')
            self.assertTrue(response.get_json()['message'], query)

    def test_a_user_who_is_not_a_creator_gets_403(self):
        for user in ('bob', 'root'):
            self.assertEqual(self.api('/api/analytics', user).status_code,
                             403, user)

    def test_a_request_without_a_token_gets_401(self):
        self.assertEqual(self.api('/api/analytics', None).status_code, 401)
        self.assertEqual(
            self.api('/api/admin/analytics', None).status_code, 401)

    def test_it_answers_without_a_gemini_key(self):
        self.seed()
        with mock.patch(GEMINI_TARGET, side_effect=AssertionError):
            response = self.api('/api/analytics?range=7')
        self.assertEqual(response.status_code, 200)

    def test_an_admin_gets_the_platform_totals_only(self):
        self.seed()
        response = self.api('/api/admin/analytics?range=7', 'root')
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(sorted(data),
                         ['creators', 'metrics', 'range', 'timezone'])
        self.assertEqual(data['creators'], 2)
        self.assertEqual(data['metrics']['views']['value'], 540)

    def test_the_platform_totals_are_for_admins_only(self):
        for user in ('alice', 'bob'):
            self.assertEqual(
                self.api('/api/admin/analytics', user).status_code, 403,
                user)

    def test_the_platform_totals_refuse_a_bad_range(self):
        response = self.api('/api/admin/analytics?range=3', 'root')
        self.assertEqual(response.status_code, 400)


class PageTests(WebCase):
    def seed(self):
        with self.app.app_context():
            day = ranges.today_of(self.user('alice'))
            before = day - timedelta(days=8)
            self.add_day('alice', day, followers_gained=3, followers_lost=1,
                         post_views=150, likes=6)
            self.add_day('alice', before, followers_gained=2,
                         post_views=100, likes=10)
            self.top_id = self.add_post('alice', '<b>Hello</b> world')
            self.add_post_day(self.top_id, 'alice', day, views=150, likes=6)
            self.add_post_day(self.top_id, 'alice', before, views=100)
            self.add_earning('alice', 1000, datetime.combine(
                day, datetime.min.time()) + timedelta(hours=1))
            for number, country in ((12, 'DE'), (4, 'FR'), (6, 'IT')):
                self.add_followers('alice', number, country,
                                   age=timedelta(days=3), now=utcnow())
            db.session.commit()

    def get(self, query='', user='alice'):
        return self.sign_in(user).get('/creator/analytics' + query)

    def test_the_page_shows_the_figures_against_the_previous_range(self):
        self.seed()
        response = self.get('?range=7')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertEqual(cell(page, 'figure-views-value'), '150')
        self.assertEqual(cell(page, 'figure-views-previous'), '100')
        self.assertEqual(cell(page, 'figure-views-change'), '+50 (+50.0%)')
        self.assertEqual(cell(page, 'figure-followers_gained-value'), '3')
        self.assertEqual(cell(page, 'figure-followers_lost-value'), '1')
        self.assertEqual(cell(page, 'figure-engagement_rate-value'), '4.00%')
        self.assertEqual(cell(page, 'figure-earnings_cents-value'), '$9.00')
        self.assertEqual(cell(page, 'figure-earnings_cents-previous'),
                         '$0.00')
        for testid in ('range-7', 'range-28', 'range-90',
                       'range-custom-form', 'analytics-range-summary'):
            self.assertIn('data-testid="%s"' % testid, page)

    def test_the_rate_reads_n_a_when_there_are_no_views(self):
        response = self.get('?range=7')
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(cell(page, 'figure-engagement_rate-value'), 'n/a')
        self.assertEqual(cell(page, 'figure-engagement_rate-change'), 'n/a')
        self.assertEqual(cell(page, 'figure-views-value'), '0')

    def test_the_top_posts_are_keyed_to_the_record_and_escaped(self):
        self.seed()
        page = self.get('?range=7').get_data(as_text=True)
        testid = 'top-post-%d' % self.top_id
        self.assertEqual(cell(page, testid + '-views'), '150')
        self.assertEqual(cell(page, testid + '-previous'), '100')
        self.assertEqual(cell(page, testid + '-likes'), '6')
        self.assertIn('&lt;b&gt;Hello&lt;/b&gt; world', page)
        self.assertNotIn('<b>Hello</b>', page)
        self.assertNotIn('data-testid="top-posts-empty"', page)

    def test_the_audience_shows_other_for_the_small_groups(self):
        self.seed()
        page = self.get('?range=7').get_data(as_text=True)
        self.assertEqual(cell(page, 'audience-total'), '22 followers')
        self.assertEqual(cell(page, 'audience-country-DE-followers'), '12')
        self.assertEqual(cell(page, 'audience-country-other-followers'), '10')
        self.assertNotIn('audience-country-FR', page)
        self.assertNotIn('audience-country-IT', page)
        self.assertEqual(
            cell(page, 'audience-age-under_30_days-followers'), '22')

    def test_a_new_creator_sees_the_empty_states(self):
        page = self.get('?range=7', 'carol').get_data(as_text=True)
        self.assertIn('data-testid="top-posts-empty"', page)
        self.assertIn('data-testid="best-hour-empty"', page)
        self.assertIn('data-testid="audience-empty"', page)
        self.assertEqual(cell(page, 'figure-views-value'), '0')

    def test_the_best_hour_is_shown_when_there_are_events(self):
        with self.app.app_context():
            self.add_event('post_view', 'alice',
                           utcnow() - timedelta(days=1))
            db.session.commit()
        page = self.get().get_data(as_text=True)
        self.assertIn('(UTC)', cell(page, 'best-hour'))
        self.assertNotIn('best-hour-empty', page)

    def test_the_range_links_and_the_custom_form_pick_the_range(self):
        for days in (7, 28, 90):
            page = self.get('?range=%d' % days).get_data(as_text=True)
            self.assertIn('(%d days)' % days,
                          cell(page, 'analytics-range-summary'))
        day = self.today('alice')
        page = self.get('?range=custom&from=%s&to=%s' % (
            day - timedelta(days=4), day)).get_data(as_text=True)
        self.assertIn('(5 days)', cell(page, 'analytics-range-summary'))
        self.assertIn('value="%s"' % (day - timedelta(days=4)), page)

    def test_a_range_that_is_not_one_is_a_400_with_the_default_range(self):
        for query in ('?range=31', '?range=custom',
                      '?range=custom&from=a&to=b'):
            response = self.get(query)
            self.assertEqual(response.status_code, 400, query)
            page = response.get_data(as_text=True)
            self.assertTrue(cell(page, 'analytics-error'), query)
            self.assertIn('(28 days)', cell(page, 'analytics-range-summary'))

    def test_a_refused_custom_range_keeps_the_dates_typed(self):
        day = self.today('alice')
        first, last = day - timedelta(days=4), day + timedelta(days=1)
        response = self.get('?' + urlencode({
            'range': 'custom', 'from': first.isoformat(),
            'to': last.isoformat()}))
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn('future', cell(page, 'analytics-error'))
        self.assertEqual(field_value(page, 'range-from'), first.isoformat())
        self.assertEqual(field_value(page, 'range-to'), last.isoformat())
        self.assertIn('(28 days)', cell(page, 'analytics-range-summary'))

    def test_what_was_typed_in_a_refused_range_is_escaped(self):
        typed = '"><script>alert(1)</script>'
        response = self.get('?' + urlencode({
            'range': 'custom', 'from': typed, 'to': typed}))
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertTrue(cell(page, 'analytics-error'))
        self.assertEqual(field_value(page, 'range-from'), str(escape(typed)))
        self.assertEqual(field_value(page, 'range-to'), str(escape(typed)))
        self.assertNotIn(typed, page)

    def test_the_custom_fields_are_empty_unless_the_range_is_custom(self):
        page = self.get('?range=7').get_data(as_text=True)
        self.assertEqual(field_value(page, 'range-from'), '')
        self.assertEqual(field_value(page, 'range-to'), '')

    def test_it_loads_with_the_gemini_key_unset(self):
        self.seed()
        with mock.patch(GEMINI_TARGET, side_effect=AssertionError):
            response = self.get()
        self.assertEqual(response.status_code, 200)

    def test_the_fragments_of_the_other_cards_are_not_needed(self):
        page = self.get().get_data(as_text=True)
        self.assertNotIn('TemplateNotFound', page)
        self.assertIn('data-testid="analytics-figures"', page)

    def test_the_fragments_of_the_other_cards_are_included(self):
        fragments = jinja2.DictLoader({
            'creator_analytics/_insights.html':
                '<p data-testid="fragment-insights">insights over '
                '{{ data.range.days }} days</p>',
            'creator_analytics/_exports.html':
                '<p data-testid="fragment-exports">exports for '
                '{{ audience.followers }} followers</p>'})
        self.app.jinja_env.loader = jinja2.ChoiceLoader(
            [fragments, self.app.jinja_env.loader])
        self.seed()
        page = self.get('?range=7').get_data(as_text=True)
        self.assertEqual(cell(page, 'fragment-insights'),
                         'insights over 7 days')
        self.assertEqual(cell(page, 'fragment-exports'),
                         'exports for 22 followers')
        self.assertIn('data-testid="analytics-figures"', page)

    def test_every_table_has_a_name_and_a_header_row(self):
        self.seed()
        page = self.get('?range=7').get_data(as_text=True)
        for testid in ('analytics-figures', 'top-posts',
                       'audience-countries', 'audience-ages'):
            found = re.search(
                r'<table[^>]*data-testid="%s"[^>]*>.*?</table>' % testid,
                page, re.S)
            self.assertTrue(found, testid)
            table = found.group(0)
            self.assertRegex(table.split('>', 1)[0], r'aria-label="[^"]+"')
            self.assertIn('<thead>', table, testid)
            self.assertIn('<th scope="col">', table, testid)

    def test_a_visitor_is_sent_to_sign_in(self):
        response = self.client.get('/creator/analytics')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_a_user_who_is_not_a_creator_gets_403(self):
        for user in ('bob', 'root'):
            self.assertEqual(self.get(user=user).status_code, 403, user)

    def test_the_navigation_links_to_the_page(self):
        page = self.sign_in('alice').get('/explore').get_data(as_text=True)
        self.assertIn('href="/creator/analytics"', page)


if __name__ == '__main__':
    unittest.main(verbosity=2)
