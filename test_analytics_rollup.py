#!/usr/bin/env python
from datetime import date, datetime, timedelta
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db, jobs
from app.analytics import events, hooks, jobs as analytics_jobs, rollup
from app.analytics.links import nth_url, post_urls
from app.feed.likes import like_post
from app.models import (
    AnalyticsEvent, Post, RollupDay, RollupDirty, RollupPostDay, User)
from app.moderation import utcnow
from config import Config

NOW = datetime(2026, 12, 8, 12, 30)
DAY_ONE = datetime(2026, 12, 5, 9, 0)
DAY_TWO = datetime(2026, 12, 6, 9, 0)
NOTHING = {'changed': 0, 'unchanged': 0, 'frozen': 0, 'skipped': 0}
BODY = 'read https://example.com/first and (https://example.org/second).'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    POSTS_PER_PAGE = 100


def rows_of(model):
    columns = model.__table__.columns
    return [tuple(row) for row in db.session.execute(
        sa.select(*columns).order_by(*columns))]


class LinkTests(unittest.TestCase):
    def test_the_urls_come_in_order_without_the_end_of_the_sentence(self):
        self.assertEqual(post_urls(BODY), [
            'https://example.com/first', 'https://example.org/second'])
        self.assertEqual(post_urls('go to http://example.com/a?b=1, now.'),
                         ['http://example.com/a?b=1'])

    def test_only_http_and_https_urls_with_a_host_count(self):
        body = 'javascript:alert(1) ftp://example.com/x https:// ' \
               'data:text/html,hi https://example.com'
        self.assertEqual(post_urls(body), ['https://example.com'])
        self.assertEqual(post_urls(None), [])
        self.assertEqual(post_urls('no link here'), [])

    def test_the_n_th_url_counts_from_one(self):
        self.assertEqual(nth_url(BODY, 1), 'https://example.com/first')
        self.assertEqual(nth_url(BODY, 2), 'https://example.org/second')
        for n in (0, -1, 3, 2 ** 70):
            self.assertIsNone(nth_url(BODY, n))


class ModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.bob = self.add_user('bob')
        self.alice = self.add_user('alice')
        self.carol = self.add_user('carol')
        db.session.commit()
        self.first = self.add_post(self.bob, 'first post')
        self.second = self.add_post(self.bob, 'second post')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, **fields):
        user = User(username=username, email=username + '@example.com',
                    **fields)
        user.set_password('cat')
        db.session.add(user)
        return user

    def add_post(self, author, body):
        post = Post(body=body, author=author)
        db.session.add(post)
        db.session.commit()
        return post

    def record(self, kind, at, post=None, actor=None, creator=None):
        stored = events.record_event(
            kind, (creator or self.bob).id,
            post_id=post.id if post else None,
            actor_id=actor.id if actor else None, occurred_at=at)
        db.session.commit()
        return stored

    def kinds(self):
        return sorted(db.session.scalars(sa.select(AnalyticsEvent.kind)))

    def day(self, day, creator=None):
        return db.session.get(RollupDay, ((creator or self.bob).id, day))

    def post_day(self, post, day):
        return db.session.get(RollupPostDay, (post.id, day))

    def dirty(self):
        return [(row.creator_id, row.day) for row in
                db.session.scalars(sa.select(RollupDirty))]

    def mark(self, day, creator=None):
        events.mark_dirty([((creator or self.bob).id, day)], NOW)
        db.session.commit()


class RecordEventTests(ModelCase):
    def test_a_post_view_is_recorded_once_per_viewer_post_and_hour(self):
        at = datetime(2026, 12, 6, 12, 10)
        self.assertIsNotNone(
            self.record('post_view', at, self.first, self.alice))
        self.assertIsNone(self.record(
            'post_view', at + timedelta(minutes=40), self.first, self.alice))
        self.assertEqual(self.kinds(), ['post_view'])
        self.record('post_view', at + timedelta(minutes=55), self.first,
                    self.alice)
        self.record('post_view', at, self.first, self.carol)
        self.record('post_view', at, self.second, self.alice)
        self.assertEqual(self.kinds(), ['post_view'] * 3)
        self.record('post_view', at + timedelta(hours=1), self.first,
                    self.alice)
        self.assertEqual(self.kinds(), ['post_view'] * 4)

    def test_a_profile_visit_is_recorded_once_per_viewer_profile_and_hour(
            self):
        at = datetime(2026, 12, 6, 12, 10)
        self.record('profile_visit', at, actor=self.alice)
        self.record('profile_visit', at + timedelta(minutes=30),
                    actor=self.alice)
        self.record('profile_visit', at, actor=self.carol)
        self.record('profile_visit', at, actor=self.alice,
                    creator=self.carol)
        self.record('profile_visit', at + timedelta(hours=1),
                    actor=self.alice)
        self.assertEqual(self.kinds(), ['profile_visit'] * 4)

    def test_a_like_is_recorded_once_per_actor_and_post(self):
        self.record('like', DAY_ONE, self.first, self.alice)
        self.record('like', DAY_TWO, self.first, self.alice)
        self.record('like', DAY_TWO, self.second, self.alice)
        self.record('like', DAY_TWO, self.first, self.carol)
        self.assertEqual(self.kinds(), ['like'] * 3)

    def test_the_other_kinds_are_recorded_every_time(self):
        for kind in ('link_click', 'follow', 'unfollow', 'tip',
                     'subscriber_new'):
            self.record(kind, DAY_ONE, self.first, self.alice)
            self.record(kind, DAY_ONE, self.first, self.alice)
        self.assertEqual(self.kinds(), sorted(
            ['link_click', 'follow', 'unfollow', 'tip',
             'subscriber_new'] * 2))

    def test_the_owner_looking_at_their_own_account_is_not_an_audience(self):
        for kind in ('post_view', 'profile_visit', 'link_click', 'like'):
            self.assertIsNone(self.record(kind, DAY_ONE, self.first,
                                          self.bob))
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.dirty(), [])

    def test_replies_and_reposts_are_accepted_and_count_nothing(self):
        for kind in ('reply', 'repost'):
            self.assertIsNone(self.record(kind, DAY_ONE, self.first,
                                          self.alice))
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.dirty(), [])

    def test_an_unknown_kind_or_creator_is_refused_or_ignored(self):
        with self.assertRaises(ValueError):
            events.record_event('purchase', self.bob.id)
        self.assertIsNone(events.record_event('follow', 99999))
        self.assertEqual(self.kinds(), [])

    def test_the_default_time_is_now_and_an_aware_time_is_read_as_utc(self):
        stored = self.record('follow', None, actor=self.alice)
        self.assertLess(abs(utcnow() - stored.occurred_at),
                        timedelta(minutes=1))
        aware = datetime(2026, 12, 6, 12, 0,
                         tzinfo=datetime.now().astimezone().tzinfo)
        stored = self.record('follow', aware, actor=self.carol)
        self.assertIsNone(stored.occurred_at.tzinfo)

    def test_a_duplicate_leaves_the_caller_s_transaction_alone(self):
        self.record('like', DAY_ONE, self.first, self.alice)
        self.carol.about_me = 'still pending'
        self.assertIsNone(events.record_event(
            'like', self.bob.id, post_id=self.first.id,
            actor_id=self.alice.id, occurred_at=DAY_ONE))
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.carol.about_me, 'still pending')

    def test_a_lost_race_is_a_no_op_after_a_clean_rollback(self):
        self.record('like', DAY_ONE, self.first, self.alice)
        self.carol.about_me = 'still pending'
        with mock.patch('app.analytics.events.known_keys',
                        return_value=set()):
            stored = events.record_event(
                'like', self.bob.id, post_id=self.first.id,
                actor_id=self.alice.id, occurred_at=DAY_ONE)
        self.assertIsNone(stored)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.carol.about_me, 'still pending')
        self.assertEqual(self.kinds(), ['like'])

    def test_a_lost_race_in_a_batch_keeps_the_others(self):
        self.record('like', DAY_ONE, self.first, self.alice)
        batch = [('like', self.bob.id, self.first.id, self.alice.id, DAY_ONE),
                 ('like', self.bob.id, self.second.id, self.alice.id,
                  DAY_ONE)]
        with mock.patch('app.analytics.events.known_keys',
                        return_value=set()):
            stored = events.record_events(batch)
        db.session.commit()
        self.assertEqual([event.post_id for event in stored],
                         [self.second.id])
        self.assertEqual(self.kinds(), ['like', 'like'])

    def test_a_batch_costs_the_same_queries_for_one_post_or_many(self):
        posts = [self.add_post(self.bob, 'post %d' % n) for n in range(12)]

        def statements(items):
            seen = []

            def record(conn, cursor, statement, *rest):
                seen.append(statement)

            sa.event.listen(db.engine, 'before_cursor_execute', record)
            try:
                events.record_events(items)
            finally:
                sa.event.remove(db.engine, 'before_cursor_execute', record)
            return len(seen)

        one = statements([('post_view', self.bob.id, posts[0].id,
                           self.alice.id, DAY_ONE)])
        many = statements([('post_view', self.bob.id, post.id, self.carol.id,
                            DAY_ONE) for post in posts])
        self.assertEqual(one, many)
        self.assertEqual(len(self.kinds()), 13)

    def test_an_event_marks_its_day_in_the_creators_zone(self):
        self.bob.timezone = 'Asia/Tokyo'
        db.session.commit()
        self.record('follow', datetime(2026, 12, 6, 14, 30),
                    actor=self.alice)
        self.record('follow', datetime(2026, 12, 6, 15, 30),
                    actor=self.carol)
        self.assertEqual(sorted(self.dirty()), [
            (self.bob.id, date(2026, 12, 6)),
            (self.bob.id, date(2026, 12, 7))])

    def test_a_creator_without_a_zone_gets_the_zone_of_their_country(self):
        self.bob.country = 'JP'
        db.session.commit()
        self.record('follow', datetime(2026, 12, 6, 15, 30),
                    actor=self.alice)
        self.assertEqual(self.dirty(), [(self.bob.id, date(2026, 12, 7))])

    def test_the_marker_is_marked_again_by_a_second_event_of_the_day(self):
        self.record('follow', DAY_ONE, actor=self.alice)
        first = db.session.scalar(sa.select(RollupDirty.marked_at))
        self.record('follow', DAY_ONE, actor=self.carol)
        self.assertEqual(self.dirty(), [(self.bob.id, DAY_ONE.date())])
        self.assertGreater(db.session.scalar(sa.select(
            RollupDirty.marked_at)), first)

    def test_a_like_is_recorded_with_the_like_and_in_its_transaction(self):
        like_post(self.alice, self.first)
        self.assertEqual(self.kinds(), ['like'])
        event = db.session.scalar(sa.select(AnalyticsEvent))
        self.assertEqual((event.creator_id, event.post_id, event.actor_id),
                         (self.bob.id, self.first.id, self.alice.id))
        like_post(self.alice, self.first)
        self.assertEqual(self.kinds(), ['like'])

    def test_a_refused_like_records_nothing(self):
        from app.feed import FeedError
        with self.assertRaises(FeedError):
            like_post(self.bob, self.first)
        self.assertEqual(self.kinds(), [])


class RollupTests(ModelCase):
    def run_rollup(self, now=NOW):
        return rollup.rollup_job(now)

    def fill(self):
        self.record('post_view', DAY_ONE, self.first, self.alice)
        self.record('post_view', DAY_ONE, self.first, self.carol)
        self.record('post_view', DAY_ONE, self.second, self.alice)
        self.record('profile_visit', DAY_ONE, actor=self.alice)
        self.record('follow', DAY_ONE, actor=self.alice)
        self.record('like', DAY_ONE, self.first, self.alice)
        self.record('link_click', DAY_ONE, self.first, self.carol)
        self.record('tip', DAY_ONE, self.second, self.alice)
        self.record('subscriber_new', DAY_ONE, actor=self.carol)
        self.record('post_view', DAY_TWO, self.first, self.alice)
        self.record('unfollow', DAY_TWO, actor=self.alice)

    def test_the_totals_equal_the_raw_events_of_their_days(self):
        self.fill()
        self.assertEqual(self.run_rollup(), {
            'changed': 2, 'unchanged': 0, 'frozen': 0, 'skipped': 0})
        one = self.day(DAY_ONE.date())
        self.assertEqual(
            (one.post_views, one.profile_visits, one.followers_gained,
             one.followers_lost, one.likes, one.replies, one.reposts,
             one.link_clicks, one.tips, one.new_subscribers,
             one.earnings_cents), (3, 1, 1, 0, 1, 0, 0, 1, 1, 1, 0))
        two = self.day(DAY_TWO.date())
        self.assertEqual((two.post_views, two.followers_lost, two.likes),
                         (1, 1, 0))
        raw = sa.select(sa.func.count()).select_from(AnalyticsEvent).where(
            AnalyticsEvent.occurred_at >= datetime(2026, 12, 5),
            AnalyticsEvent.occurred_at < datetime(2026, 12, 6))
        counted = (one.post_views + one.profile_visits + one.followers_gained
                   + one.followers_lost + one.likes + one.link_clicks
                   + one.tips + one.new_subscribers)
        self.assertEqual(db.session.scalar(raw), counted)
        self.assertEqual(self.dirty(), [])

    def test_each_post_has_its_own_totals(self):
        self.fill()
        self.run_rollup()
        first = self.post_day(self.first, DAY_ONE.date())
        self.assertEqual((first.creator_id, first.views, first.likes,
                          first.link_clicks, first.tips, first.replies,
                          first.reposts), (self.bob.id, 2, 1, 1, 0, 0, 0))
        second = self.post_day(self.second, DAY_ONE.date())
        self.assertEqual((second.views, second.likes, second.tips), (1, 0, 1))
        self.assertEqual(
            self.post_day(self.first, DAY_TWO.date()).views, 1)
        self.assertIsNone(self.post_day(self.second, DAY_TWO.date()))

    def test_running_it_again_changes_nothing(self):
        self.fill()
        self.run_rollup()
        before = (rows_of(RollupDay), rows_of(RollupPostDay))
        self.assertEqual(self.run_rollup(NOW + timedelta(hours=1)), NOTHING)
        self.assertEqual((rows_of(RollupDay), rows_of(RollupPostDay)), before)

    def test_a_day_marked_again_with_nothing_new_comes_out_the_same(self):
        self.fill()
        self.run_rollup()
        before = (rows_of(RollupDay), rows_of(RollupPostDay))
        self.mark(DAY_ONE.date())
        self.assertEqual(self.run_rollup(NOW + timedelta(hours=1)), {
            'changed': 0, 'unchanged': 1, 'frozen': 0, 'skipped': 0})
        self.assertEqual((rows_of(RollupDay), rows_of(RollupPostDay)), before)
        self.assertEqual(self.dirty(), [])

    def test_a_late_event_updates_its_day_and_only_its_day(self):
        self.fill()
        self.run_rollup()
        two = self.day(DAY_TWO.date()).computed_at
        self.record('like', DAY_ONE + timedelta(hours=3), self.first,
                    self.carol)
        self.assertEqual(self.dirty(), [(self.bob.id, DAY_ONE.date())])
        later = NOW + timedelta(hours=1)
        self.assertEqual(self.run_rollup(later), {
            'changed': 1, 'unchanged': 0, 'frozen': 0, 'skipped': 0})
        one = self.day(DAY_ONE.date())
        self.assertEqual((one.likes, one.computed_at), (2, later))
        self.assertEqual(self.post_day(self.first, DAY_ONE.date()).likes, 2)
        self.assertEqual(self.day(DAY_TWO.date()).computed_at, two)

    def test_a_total_is_recomputed_and_never_incremented(self):
        self.fill()
        self.run_rollup()
        self.assertEqual(self.day(DAY_ONE.date()).post_views, 3)
        db.session.execute(sa.delete(AnalyticsEvent).where(
            AnalyticsEvent.kind == 'post_view',
            AnalyticsEvent.actor_id == self.carol.id))
        db.session.commit()
        self.mark(DAY_ONE.date())
        self.run_rollup(NOW + timedelta(hours=1))
        self.assertEqual(self.day(DAY_ONE.date()).post_views, 2)
        self.assertEqual(self.post_day(self.first, DAY_ONE.date()).views, 1)
        db.session.execute(sa.delete(AnalyticsEvent).where(
            AnalyticsEvent.post_id == self.second.id))
        db.session.commit()
        self.mark(DAY_ONE.date())
        self.run_rollup(NOW + timedelta(hours=2))
        self.assertIsNone(self.post_day(self.second, DAY_ONE.date()))

    def test_a_day_is_cut_in_the_creators_zone(self):
        self.bob.timezone = 'Asia/Tokyo'
        db.session.commit()
        self.record('post_view', datetime(2026, 12, 6, 14, 30), self.first,
                    self.alice)
        self.record('post_view', datetime(2026, 12, 6, 15, 30), self.first,
                    self.carol)
        self.record('post_view', datetime(2026, 12, 6, 16, 30), self.first,
                    self.alice)
        self.run_rollup()
        self.assertEqual(self.day(date(2026, 12, 6)).post_views, 1)
        self.assertEqual(self.day(date(2026, 12, 7)).post_views, 2)

    def test_a_creator_s_days_do_not_mix_with_another_creator_s(self):
        other = self.add_post(self.carol, 'carol post')
        self.record('post_view', DAY_ONE, self.first, self.alice)
        self.record('post_view', DAY_ONE, other, self.alice, self.carol)
        self.record('post_view', DAY_ONE, other, self.bob, self.carol)
        self.run_rollup()
        self.assertEqual(self.day(DAY_ONE.date()).post_views, 1)
        self.assertEqual(self.day(DAY_ONE.date(), self.carol).post_views, 2)

    def test_a_day_with_no_events_makes_no_row(self):
        self.mark(DAY_ONE.date())
        self.assertEqual(self.run_rollup(), {
            'changed': 0, 'unchanged': 1, 'frozen': 0, 'skipped': 0})
        self.assertIsNone(self.day(DAY_ONE.date()))
        self.assertEqual(self.dirty(), [])

    def test_a_day_outside_the_raw_window_is_frozen(self):
        cutoff = NOW - timedelta(days=90)
        inside, outside = cutoff.date() + timedelta(days=1), cutoff.date()
        for day in (inside, outside):
            at = datetime.combine(day, datetime.min.time()) \
                + timedelta(hours=9)
            self.record('post_view', at, self.first, self.alice)
            db.session.add(RollupDay(creator_id=self.bob.id, day=day,
                                     post_views=7, computed_at=NOW))
        db.session.commit()
        self.assertEqual(self.run_rollup(), {
            'changed': 1, 'unchanged': 0, 'frozen': 1, 'skipped': 0})
        self.assertEqual(self.day(inside).post_views, 1)
        self.assertEqual(self.day(outside).post_views, 7)
        self.assertEqual(self.dirty(), [])

    def test_an_event_that_arrives_during_the_run_keeps_its_day_dirty(self):
        self.fill()
        original = rollup.store_day
        late = []

        def store_day(*args):
            changed = original(*args)
            if not late:
                late.append(events.record_event(
                    'like', self.bob.id, post_id=self.first.id,
                    actor_id=self.carol.id, occurred_at=DAY_ONE))
            return changed

        with mock.patch('app.analytics.rollup.store_day', store_day):
            self.run_rollup()
        self.assertEqual(len(self.dirty()), 1)
        self.assertEqual(self.run_rollup(NOW + timedelta(hours=1)), {
            'changed': 1, 'unchanged': 0, 'frozen': 0, 'skipped': 0})
        self.assertEqual(self.day(DAY_ONE.date()).likes, 2)
        self.assertEqual(self.dirty(), [])

    def test_a_run_takes_the_oldest_marks_first_and_leaves_the_rest(self):
        self.fill()
        with mock.patch('app.analytics.rollup.BATCH', 1):
            self.assertEqual(self.run_rollup(), {
                'changed': 1, 'unchanged': 0, 'frozen': 0, 'skipped': 0})
            self.assertEqual(len(self.dirty()), 1)
            self.assertEqual(self.run_rollup(), {
                'changed': 1, 'unchanged': 0, 'frozen': 0, 'skipped': 0})
        self.assertEqual(self.dirty(), [])

    def test_the_platform_runs_the_job_by_its_name(self):
        self.fill()
        result = jobs.run_job('analytics_rollup', NOW)
        self.assertEqual(result['changed'], 2)
        self.assertEqual(jobs.run_job('analytics_purge', NOW),
                         {'deleted': 0})


class PurgeTests(ModelCase):
    def test_raw_events_older_than_90_days_go_and_the_rollups_stay(self):
        old = NOW - timedelta(days=100)
        self.record('post_view', old, self.first, self.alice)
        self.record('follow', old, actor=self.alice)
        self.record('post_view', NOW - timedelta(days=10), self.first,
                    self.alice)
        rollup.rollup_job(old + timedelta(days=1))
        rollup.rollup_job(NOW)
        before = (rows_of(RollupDay), rows_of(RollupPostDay))
        self.assertEqual(len(before[0]), 2)
        self.assertEqual(analytics_jobs.purge_job(NOW), {'deleted': 2})
        self.assertEqual(self.kinds(), ['post_view'])
        self.assertEqual((rows_of(RollupDay), rows_of(RollupPostDay)), before)
        self.assertEqual(analytics_jobs.purge_job(NOW), {'deleted': 0})

    def test_an_event_exactly_90_days_old_is_kept(self):
        self.record('follow', NOW - timedelta(days=90), actor=self.alice)
        self.record('follow', NOW - timedelta(days=90, seconds=1),
                    actor=self.carol)
        self.assertEqual(analytics_jobs.purge_job(NOW), {'deleted': 1})
        self.assertEqual(db.session.scalar(sa.select(
            AnalyticsEvent.actor_id)), self.alice.id)

    def test_a_long_backlog_is_worked_off_over_several_runs(self):
        old = NOW - timedelta(days=200)
        for n in range(6):
            self.record('follow', old + timedelta(minutes=n),
                        actor=self.alice)
        with mock.patch('app.analytics.jobs.PURGE_CHUNK', 2), \
                mock.patch('app.analytics.jobs.PURGE_LIMIT', 4):
            self.assertEqual(analytics_jobs.purge_job(NOW), {'deleted': 4})
            self.assertEqual(analytics_jobs.purge_job(NOW), {'deleted': 2})
        self.assertEqual(self.kinds(), [])


class WebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            for name, flags in (('bob', {}), ('alice', {}),
                                ('root', {'is_admin': True})):
                user = User(username=name, email=name + '@example.com',
                            **flags)
                user.set_password('cat')
                db.session.add(user)
            db.session.commit()
            self.bob_id = self.user_id('bob')
            self.alice_id = self.user_id('alice')
        self.client = self.sign_in('alice')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    @staticmethod
    def user_id(username):
        return db.session.scalar(
            sa.select(User.id).where(User.username == username))

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def add_post(self, body, user_id=None, **fields):
        with self.app.app_context():
            post = Post(body=body, user_id=user_id or self.bob_id, **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def stored(self, kind):
        with self.app.app_context():
            return sorted(tuple(row) for row in db.session.execute(
                sa.select(AnalyticsEvent.post_id, AnalyticsEvent.creator_id,
                          AnalyticsEvent.actor_id)
                .where(AnalyticsEvent.kind == kind)))


class RenderHookTests(WebCase):
    def test_a_listing_records_each_post_the_viewer_reads(self):
        first = self.add_post('first post')
        second = self.add_post('second post')
        self.add_post('my own post', user_id=self.alice_id)
        self.assertEqual(self.client.get('/explore').status_code, 200)
        self.assertEqual(self.stored('post_view'), [
            (first, self.bob_id, self.alice_id),
            (second, self.bob_id, self.alice_id)])

    def test_a_refresh_within_the_hour_is_not_another_view(self):
        self.add_post('first post')
        self.client.get('/explore')
        self.client.get('/explore')
        self.assertEqual(len(self.stored('post_view')), 1)

    def test_the_listing_marks_the_day_dirty_once_per_creator(self):
        for n in range(3):
            self.add_post('post %d' % n)
        self.client.get('/explore')
        with self.app.app_context():
            self.assertEqual(len(db.session.scalars(
                sa.select(RollupDirty)).all()), 1)

    def test_a_listing_costs_the_same_queries_for_one_post_or_many(self):
        def analytics_statements():
            seen = []

            def record(conn, cursor, statement, *rest):
                if 'analytics_event' in statement \
                        or 'rollup_dirty' in statement:
                    seen.append(statement)

            with self.app.app_context():
                engine = db.engine
            sa.event.listen(engine, 'before_cursor_execute', record)
            try:
                self.client.get('/explore')
            finally:
                sa.event.remove(engine, 'before_cursor_execute', record)
            return len(seen)

        self.add_post('first post')
        one = analytics_statements()
        for n in range(8):
            self.add_post('post %d' % n)
        self.assertEqual(analytics_statements(), one)
        self.assertEqual(len(self.stored('post_view')), 9)

    def test_a_locked_post_is_not_a_view(self):
        self.add_post('the secret body')
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            self.client.get('/explore')
        self.assertEqual(self.stored('post_view'), [])

    def test_a_hidden_post_read_by_an_admin_is_not_a_view(self):
        post_id = self.add_post('hidden post', hidden=True)
        root = self.sign_in('root')
        self.assertEqual(root.get('/post/%d' % post_id).status_code, 200)
        self.assertEqual(self.stored('post_view'), [])

    def test_a_post_page_is_a_view(self):
        post_id = self.add_post('a post')
        self.client.get('/post/%d' % post_id)
        self.assertEqual(self.stored('post_view'),
                         [(post_id, self.bob_id, self.alice_id)])

    def test_a_head_request_and_an_error_page_are_not_views(self):
        post_id = self.add_post('a post')
        self.client.head('/explore')
        self.assertEqual(self.client.get('/post/%d' % (post_id + 50))
                         .status_code, 404)
        self.assertEqual(self.stored('post_view'), [])

    def test_a_failure_to_store_never_fails_the_page(self):
        self.add_post('a post')
        with mock.patch('app.analytics.events.record_events',
                        side_effect=RuntimeError('boom')):
            response = self.client.get('/explore')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stored('post_view'), [])
        self.assertEqual(self.client.get('/explore').status_code, 200)
        self.assertEqual(len(self.stored('post_view')), 1)


class ProfileHookTests(WebCase):
    def test_opening_a_profile_is_a_visit_once_per_hour(self):
        self.client.get('/user/bob')
        self.client.get('/user/bob')
        self.assertEqual(self.stored('profile_visit'),
                         [(None, self.bob_id, self.alice_id)])

    def test_opening_your_own_profile_is_not_a_visit(self):
        self.client.get('/user/alice')
        self.assertEqual(self.stored('profile_visit'), [])

    def test_an_unknown_profile_is_not_a_visit(self):
        self.assertEqual(self.client.get('/user/nobody').status_code, 404)
        self.assertEqual(self.stored('profile_visit'), [])

    def test_the_posts_on_a_profile_are_views(self):
        post_id = self.add_post('first post')
        self.client.get('/user/bob')
        self.assertEqual(self.stored('post_view'),
                         [(post_id, self.bob_id, self.alice_id)])


class LikeHookTests(WebCase):
    def test_liking_a_post_records_one_like(self):
        post_id = self.add_post('a post')
        for _ in range(2):
            response = self.client.post('/post/%d/like' % post_id)
            self.assertEqual(response.status_code, 302)
        self.client.post('/post/%d/unlike' % post_id)
        self.client.post('/post/%d/like' % post_id)
        self.assertEqual(self.stored('like'),
                         [(post_id, self.bob_id, self.alice_id)])


class OutRouteTests(WebCase):
    def test_it_redirects_to_the_n_th_url_of_the_post(self):
        post_id = self.add_post(BODY)
        for n, url in enumerate(('https://example.com/first',
                                 'https://example.org/second'), 1):
            response = self.client.get('/out/%d/%d' % (post_id, n))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], url)

    def test_every_click_is_a_link_click(self):
        post_id = self.add_post(BODY)
        self.client.get('/out/%d/1' % post_id)
        self.client.get('/out/%d/2' % post_id)
        self.assertEqual(self.stored('link_click'), [
            (post_id, self.bob_id, self.alice_id)] * 2)
        with self.app.app_context():
            self.assertEqual(len(db.session.scalars(
                sa.select(RollupDirty)).all()), 1)

    def test_it_takes_no_address_from_the_request(self):
        post_id = self.add_post(BODY)
        response = self.client.get(
            '/out/%d/1?url=https://evil.example&next=https://evil.example'
            % post_id)
        self.assertEqual(response.headers['Location'],
                         'https://example.com/first')

    def test_a_number_without_a_url_is_404_and_records_nothing(self):
        post_id = self.add_post(BODY)
        plain = self.add_post('no link in this one')
        for url in ('/out/%d/0' % post_id, '/out/%d/3' % post_id,
                    '/out/%d/%d' % (post_id, 2 ** 80), '/out/%d/1' % plain,
                    '/out/%d/1' % (plain + 50)):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertEqual(self.stored('link_click'), [])

    def test_an_oversize_or_zero_post_id_is_404_even_signed_out(self):
        anonymous = self.app.test_client()
        for post_id in (0, 2 ** 63, 2 ** 80):
            for client in (self.client, anonymous):
                self.assertEqual(
                    client.get('/out/%d/1' % post_id).status_code, 404)

    def test_a_signed_out_visitor_is_sent_to_login(self):
        post_id = self.add_post(BODY)
        response = self.app.test_client().get('/out/%d/1' % post_id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.assertEqual(self.stored('link_click'), [])

    def test_a_hidden_post_has_no_link_for_anyone_but_an_admin(self):
        post_id = self.add_post(BODY, hidden=True)
        self.assertEqual(
            self.client.get('/out/%d/1' % post_id).status_code, 404)
        root = self.sign_in('root')
        self.assertEqual(root.get('/out/%d/1' % post_id).status_code, 302)
        self.assertEqual(self.stored('link_click'), [])

    def test_a_locked_post_gives_its_links_to_nobody(self):
        post_id = self.add_post(BODY)
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            response = self.client.get('/out/%d/1' % post_id)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.stored('link_click'), [])

    def test_the_author_follows_their_own_link_without_a_click(self):
        post_id = self.add_post(BODY, user_id=self.alice_id)
        response = self.client.get('/out/%d/1' % post_id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored('link_click'), [])

    def test_a_click_that_cannot_be_stored_still_goes_on(self):
        post_id = self.add_post(BODY)
        with mock.patch('app.analytics.events.record_event',
                        side_effect=RuntimeError('boom')):
            response = self.client.get('/out/%d/1' % post_id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored('link_click'), [])


class HooksTests(unittest.TestCase):
    def test_the_hooks_do_nothing_outside_a_request(self):
        post = mock.Mock(user_id=1, id=2, hidden=False,
                         moderation_status='visible')
        hooks.post_rendered(post, mock.Mock(id=3), False)
        hooks.profile_opened(mock.Mock(id=1), mock.Mock(id=3))


if __name__ == '__main__':
    unittest.main(verbosity=2)
