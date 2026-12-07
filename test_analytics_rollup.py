#!/usr/bin/env python
import contextlib
from datetime import date, datetime, timedelta
import html
import re
import sys
import types
import unittest
from unittest import mock
from flask import g
from flask_login import AnonymousUserMixin, current_user
import pytz
import sqlalchemy as sa
from app import create_app, db, jobs
from app.analytics import events, hooks, jobs as analytics_jobs, rollup
from app.analytics.links import linkify, nth_url, post_urls, url_spans
from app.feed.likes import like_post
from app.main.creator_hooks import linkify_of
from app.models import (
    AnalyticsEvent, Post, PostLike, RollupDay, RollupDirty, RollupPostDay,
    User)
from app.moderation import utcnow
from app.post_view import PostView
from config import Config

NOW = datetime(2026, 12, 8, 12, 30)
DAY_ONE = datetime(2026, 12, 5, 9, 0)
DAY_TWO = datetime(2026, 12, 6, 9, 0)
NOTHING = {'changed': 0, 'unchanged': 0, 'frozen': 0, 'skipped': 0}
BODY = 'read https://example.com/first and (https://example.org/second).'
LONG_LABEL = 'a' * 64
# text that looks like a URL but that a redirect cannot use: a host that does
# not parse, a port that is not a number in range, an empty or too long label
BAD_URLS = ('http://[oops', 'http://[abc]/x', 'http://\uff20.com/',
            'http://a:99999/', 'http://a:abc/', 'http://a..b/',
            'http://%s.example/' % LONG_LABEL, 'http://\u00e9:99999/',
            'http://\u00e4..b/')
# urlsplit reads the host of a bracketed address only from Python 3.11.4
BRACKET_URL = 'http://[abc]/x'
BRACKET_CHECKED = sys.version_info >= (3, 11, 4)
# a netloc with no host in it: urlsplit takes it, a redirect has nowhere to go
NO_HOST = ('http://:80/', 'http://user@/')
UNPARSEABLE = ('a http://[oops b http://[abc]/x c https://ok.example/1 '
               'd http://\uff20.com/ e http://a:99999/ f http://a:abc/ '
               'g http://a..b/ h http://%s.example/ i https://ok.example/2'
               % LONG_LABEL)
WIKI = 'https://en.wikipedia.org/wiki/Python_(programming_language)'
LINK = re.compile(r'<a href="/out/(\d+)/(\d+)" rel="nofollow noopener" '
                  r'target="_blank">(.*?)</a>')


def anchor(post_id, n, url):
    return ('<a href="/out/%d/%d" rel="nofollow noopener" target="_blank">%s'
            '</a>' % (post_id, n, url))


def raise_operational_error(*args, **kwargs):
    """A real OperationalError, from the database itself."""
    db.session.execute(sa.text('SELECT 1 FROM no_such_table'))


def raise_integrity_error(*args, **kwargs):
    """A real IntegrityError, from the unique key of the table."""
    creator_id = db.session.scalar(sa.select(User.id).order_by(User.id))
    db.session.add_all([AnalyticsEvent(kind='like', creator_id=creator_id,
                                       dedupe_key='same') for _ in range(2)])
    db.session.flush()


REAL_ERRORS = (raise_operational_error, raise_integrity_error)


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

    def test_a_text_that_does_not_parse_is_not_a_link_and_takes_no_number(
            self):
        self.assertEqual(post_urls(UNPARSEABLE), [
            'https://ok.example/1', 'https://ok.example/2'])
        self.assertEqual(nth_url(UNPARSEABLE, 1), 'https://ok.example/1')
        self.assertEqual(nth_url(UNPARSEABLE, 2), 'https://ok.example/2')
        self.assertIsNone(nth_url(UNPARSEABLE, 3))
        for text in BAD_URLS:
            self.assertEqual(post_urls(text), [])
            self.assertIsNone(nth_url(text, 1))
            self.assertEqual(url_spans('see (%s).' % text), [])

    def test_a_netloc_with_no_host_is_not_a_link_and_takes_no_number(self):
        for text in NO_HOST:
            self.assertEqual(post_urls(text), [], text)
            self.assertIsNone(nth_url(text, 1), text)
            self.assertEqual(url_spans('see (%s).' % text), [], text)
        body = 'a http://:80/ b http://user@/ c https://ok.example/1'
        self.assertEqual(post_urls(body), ['https://ok.example/1'])
        self.assertEqual(nth_url(body, 1), 'https://ok.example/1')

    def test_a_bracket_that_the_url_opened_stays_with_it(self):
        for text, url in ((WIKI, WIKI), (WIKI + '.', WIKI),
                          ('(%s)' % WIKI, WIKI), ('(%s).' % WIKI, WIKI),
                          ('http://[::1]', 'http://[::1]'),
                          ('http://[::1]:8080/x).', 'http://[::1]:8080/x'),
                          ('http://[::1].', 'http://[::1]'),
                          ('https://a.com/{x}', 'https://a.com/{x}'),
                          ('https://a.com/a_(b)).', 'https://a.com/a_(b)')):
            self.assertEqual(post_urls(text), [url], text)
            self.assertEqual(nth_url(text, 1), url)

    def test_a_bracket_that_the_text_opened_is_not_part_of_the_url(self):
        for text, url in (('see (https://a.com/x).', 'https://a.com/x'),
                          ('(see https://a.com/x.)', 'https://a.com/x'),
                          ('[https://a.com/x]', 'https://a.com/x'),
                          ('{https://a.com/x}!', 'https://a.com/x'),
                          ('(https://a.com/x), then', 'https://a.com/x')):
            self.assertEqual(post_urls(text), [url], text)

    def test_the_text_of_a_url_with_a_bracket_is_what_the_span_cuts(self):
        body = 'see (%s) and (https://a.com/x).' % WIKI
        spans = url_spans(body)
        self.assertEqual([url for _, _, url in spans],
                         [WIKI, 'https://a.com/x'])
        for start, end, url in spans:
            self.assertEqual(body[start:end], url)

    def test_a_span_is_the_text_of_its_url_and_the_numbers_are_the_same(self):
        body = 'x ' + UNPARSEABLE + ' ' + BODY + ' http://[oops.'
        spans = url_spans(body)
        for start, end, url in spans:
            self.assertEqual(body[start:end], url)
        self.assertEqual([url for _, _, url in spans], post_urls(body))
        self.assertEqual(url_spans(None), [])


class LinkifyTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.context = self.app.test_request_context()
        self.context.push()

    def tearDown(self):
        self.context.pop()

    def test_each_url_the_post_numbers_becomes_a_link_through_out(self):
        self.assertEqual(
            str(linkify(BODY, 7)),
            'read ' + anchor(7, 1, 'https://example.com/first') + ' and ('
            + anchor(7, 2, 'https://example.org/second') + ').')

    def test_the_rest_of_the_text_stays_escaped(self):
        body = '<script>alert("x")</script> & \'quoted\' https://example.com/a'
        self.assertEqual(
            str(linkify(body, 4)),
            '&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt; &amp; '
            '&#39;quoted&#39; ' + anchor(4, 1, 'https://example.com/a'))
        self.assertEqual(str(linkify('plain <b>text</b>', 4)),
                         'plain &lt;b&gt;text&lt;/b&gt;')

    def test_a_url_that_holds_a_quote_or_a_bracket_cannot_open_markup(self):
        body = ('https://example.com/a"onmouseover="alert(1) '
                'https://example.com/b<script>alert(1)</script>')
        rendered = str(linkify(body, 4))
        self.assertEqual(
            rendered,
            anchor(4, 1, 'https://example.com/a')
            + '&#34;onmouseover=&#34;alert(1) '
            + anchor(4, 2, 'https://example.com/b')
            + '&lt;script&gt;alert(1)&lt;/script&gt;')
        self.assertNotIn('<script', rendered)
        self.assertNotIn('onmouseover="', rendered)

    def test_the_text_of_a_link_is_escaped_too(self):
        self.assertEqual(
            str(linkify('https://example.com/?a=1&b=2', 4)),
            anchor(4, 1, 'https://example.com/?a=1&amp;b=2'))

    def test_a_link_keeps_its_own_bracket_and_the_sentence_keeps_its_own(self):
        self.assertEqual(
            str(linkify('see (%s) and (https://a.com/x).' % WIKI, 4)),
            'see (' + anchor(4, 1, WIKI) + ') and ('
            + anchor(4, 2, 'https://a.com/x') + ').')

    def test_what_is_not_an_http_url_is_not_a_link(self):
        body = 'javascript:alert(1) ftp://example.com/x data:text/html,hi'
        self.assertEqual(str(linkify(body, 4)), body)

    def test_the_numbers_on_the_page_are_the_numbers_of_the_redirect(self):
        bodies = (BODY, UNPARSEABLE, 'no link', 'http://[oops',
                  ' '.join('https://example.com/%d.' % n for n in range(12)),
                  'a https://example.com/x?q=1&r=2, b (http://example.org/y)',
                  'see (%s) and http://[::1]:8080/x).' % WIKI)
        for body in bodies:
            shown = [(int(post_id), int(n), html.unescape(text))
                     for post_id, n, text in LINK.findall(
                         str(linkify(body, 9)))]
            self.assertEqual(shown, [
                (9, n, url) for n, url in enumerate(post_urls(body), 1)])
            for _, n, text in shown:
                self.assertEqual(nth_url(body, n), text)

    def test_a_locked_or_hidden_post_is_only_escaped(self):
        visible = types.SimpleNamespace(id=6, hidden=False)
        hidden = types.SimpleNamespace(id=6, hidden=True)

        def shown(locked):
            return PostView(body=BODY + ' <b>', gif_url=None, locked=locked,
                            sponsored_by=None)

        self.assertIn(anchor(6, 1, 'https://example.com/first'),
                      str(linkify_of(shown(False), visible)))
        for view, post in ((shown(True), visible), (shown(False), hidden)):
            rendered = str(linkify_of(view, post))
            self.assertNotIn('<a', rendered)
            self.assertIn('https://example.com/first', rendered)
            self.assertTrue(rendered.endswith('&lt;b&gt;'))


class DayCutTests(unittest.TestCase):
    """One helper cuts a day, for the event that marks it and for the rollup
    that reads it."""
    NEW_YORK = 'America/New_York'
    HAVANA = 'America/Havana'

    @staticmethod
    def utc(zone_name, local, is_dst):
        return pytz.timezone(zone_name).localize(
            local, is_dst=is_dst).astimezone(pytz.utc).replace(tzinfo=None)

    def test_a_day_that_loses_an_hour_lasts_23_hours(self):
        start, end = events.day_bounds(date(2026, 3, 8), self.NEW_YORK)
        self.assertEqual((start, end),
                         (datetime(2026, 3, 8, 5), datetime(2026, 3, 9, 4)))
        self.assertEqual(end - start, timedelta(hours=23))

    def test_a_day_that_gains_an_hour_lasts_25_hours(self):
        start, end = events.day_bounds(date(2026, 11, 1), self.NEW_YORK)
        self.assertEqual((start, end),
                         (datetime(2026, 11, 1, 4), datetime(2026, 11, 2, 5)))
        self.assertEqual(end - start, timedelta(hours=25))

    def test_a_midnight_that_happens_twice_starts_the_day_at_the_first(self):
        midnight = datetime(2026, 11, 1)
        first = self.utc(self.HAVANA, midnight, True)
        second = self.utc(self.HAVANA, midnight, False)
        # Havana turns its clocks back at midnight: 00:00 comes twice
        self.assertEqual(second - first, timedelta(hours=1))
        start, end = events.day_bounds(date(2026, 11, 1), self.HAVANA)
        self.assertEqual(start, first)
        self.assertEqual(end - start, timedelta(hours=25))
        self.assertEqual(
            events.day_bounds(date(2026, 10, 31), self.HAVANA)[1], start)
        half = timedelta(minutes=30)
        for moment in (first, first + half, second, second + half,
                       end - timedelta(seconds=1)):
            self.assertEqual(events.local_day(moment, self.HAVANA),
                             date(2026, 11, 1), moment)
        self.assertEqual(
            events.local_day(first - timedelta(seconds=1), self.HAVANA),
            date(2026, 10, 31))
        self.assertEqual(events.local_day(end, self.HAVANA),
                         date(2026, 11, 2))

    def test_a_midnight_that_never_happens_starts_the_day_after_the_gap(self):
        start, end = events.day_bounds(date(2026, 3, 8), self.HAVANA)
        self.assertEqual(start, datetime(2026, 3, 8, 5))
        self.assertEqual(end - start, timedelta(hours=23))
        self.assertEqual(
            events.day_bounds(date(2026, 3, 7), self.HAVANA)[1], start)
        before = start - timedelta(seconds=1)
        self.assertEqual(events.local_day(before, self.HAVANA),
                         date(2026, 3, 7))
        self.assertEqual(events.local_day(start, self.HAVANA),
                         date(2026, 3, 8))

    def test_every_moment_lies_in_the_day_that_local_day_names(self):
        for zone_name, first in ((self.NEW_YORK, date(2026, 3, 6)),
                                 (self.NEW_YORK, date(2026, 10, 30)),
                                 (self.HAVANA, date(2026, 3, 6)),
                                 (self.HAVANA, date(2026, 10, 30)),
                                 ('Asia/Tokyo', date(2026, 12, 5))):
            moment = events.day_start(first, zone_name)
            stop = events.day_start(first + timedelta(days=5), zone_name)
            while moment < stop:
                day = events.local_day(moment, zone_name)
                lower, upper = events.day_bounds(day, zone_name)
                self.assertTrue(lower <= moment < upper, (zone_name, moment))
                moment += timedelta(minutes=30)

    def test_the_rollup_cuts_its_days_with_the_same_helper(self):
        self.assertIs(rollup.day_bounds, events.day_bounds)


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

    def statements(self, call):
        """The SQL statements `call()` sends to the database."""
        seen = []

        def record(conn, cursor, statement, *rest):
            seen.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            call()
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', record)
        return seen

    @contextlib.contextmanager
    def transactions(self):
        """Count the commits and rollbacks of the whole transaction that the
        block makes."""
        seen = {'commit': 0, 'rollback': 0}

        def counter(name):
            def count(conn):
                seen[name] += 1
            return count

        listeners = {name: counter(name) for name in seen}
        for name, count in listeners.items():
            sa.event.listen(db.engine, name, count)
        try:
            yield seen
        finally:
            for name, count in listeners.items():
                sa.event.remove(db.engine, name, count)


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

    def test_a_link_click_is_recorded_once_per_actor_post_link_and_hour(self):
        at = datetime(2026, 12, 6, 12, 10)

        def click(minutes, post, n, actor):
            return events.record_event(
                'link_click', self.bob.id, post_id=post.id,
                actor_id=actor.id, occurred_at=at + timedelta(minutes=minutes),
                link_number=n)

        self.assertIsNotNone(click(0, self.first, 1, self.alice))
        self.assertIsNone(click(40, self.first, 1, self.alice))
        self.assertEqual(len(db.session.scalars(
            sa.select(RollupDirty)).all()), 1)
        for other in (click(40, self.first, 2, self.alice),
                      click(40, self.second, 1, self.alice),
                      click(40, self.first, 1, self.carol),
                      click(50, self.first, 1, self.alice)):
            self.assertIsNotNone(other)
        db.session.commit()
        self.assertEqual(self.kinds(), ['link_click'] * 5)
        key = db.session.scalar(sa.select(AnalyticsEvent.dedupe_key).where(
            AnalyticsEvent.occurred_at == at))
        self.assertEqual(key, 'link_click:%d:%d:1:2026120612' % (
            self.alice.id, self.first.id))

    def test_a_click_that_does_not_name_its_link_is_counted_every_time(self):
        self.record('link_click', DAY_ONE, self.first, self.alice)
        self.record('link_click', DAY_ONE, self.first, self.alice)
        self.assertEqual(self.kinds(), ['link_click'] * 2)

    def test_a_visitor_who_is_not_signed_in_is_recorded_nowhere(self):
        for kind in ('post_view', 'profile_visit', 'link_click', 'like'):
            self.assertIsNone(self.record(kind, DAY_ONE, self.first))
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.dirty(), [])

    def test_a_visitor_who_is_not_signed_in_costs_no_query(self):
        items = [(kind, self.bob.id, self.first.id, None, DAY_ONE)
                 for kind in ('post_view', 'profile_visit', 'like')]
        self.assertEqual(self.statements(
            lambda: events.record_events(items)), [])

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


class GuardTests(ModelCase):
    """A like or a follow never fails because of analytics: its own commit is
    the only one, whatever the database says about the event."""

    def fail_in(self, error, where='record_events'):
        """Make `where`, a function of app.analytics.events that the hook
        calls, raise `error`."""
        return mock.patch('app.analytics.events.' + where, side_effect=error)

    def test_a_like_is_saved_when_recording_it_fails_with_a_database_error(
            self):
        for fail, post in zip(REAL_ERRORS, (self.first, self.second)):
            self.carol.about_me = 'pending %s' % fail.__name__
            with self.fail_in(fail, 'known_keys'), \
                    self.transactions() as seen:
                self.assertEqual(like_post(self.alice, post), 1)
            self.assertEqual(seen, {'commit': 1, 'rollback': 0},
                             fail.__name__)
            db.session.expire_all()
            self.assertIsNotNone(
                db.session.get(PostLike, (self.alice.id, post.id)))
            self.assertEqual(self.carol.about_me,
                             'pending %s' % fail.__name__)
            self.assertEqual(self.kinds(), [])
            self.assertEqual(self.dirty(), [])

    def test_a_follow_is_saved_when_recording_it_fails(self):
        for fail in REAL_ERRORS:
            with self.fail_in(fail), self.transactions() as seen:
                self.alice.follow(self.bob)
                db.session.commit()
            self.assertEqual(seen, {'commit': 1, 'rollback': 0},
                             fail.__name__)
            self.assertTrue(self.alice.is_following(self.bob))
            with self.fail_in(fail), self.transactions() as seen:
                self.alice.unfollow(self.bob)
                db.session.commit()
            self.assertEqual(seen, {'commit': 1, 'rollback': 0},
                             fail.__name__)
            self.assertFalse(self.alice.is_following(self.bob))
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.dirty(), [])

    def test_the_guard_never_commits_or_rolls_back_the_caller(self):
        self.carol.about_me = 'pending'
        with self.fail_in(raise_integrity_error), self.transactions() as seen:
            hooks.record_staged('follow', self.bob.id, actor_id=self.alice.id)
        self.assertEqual(seen, {'commit': 0, 'rollback': 0})
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.carol.about_me, 'pending')

    def test_only_the_exception_class_is_logged(self):
        with self.fail_in(raise_operational_error), self.assertLogs(
                self.app.logger, 'WARNING') as logged:
            hooks.record_staged('follow', self.bob.id, actor_id=self.alice.id)
        self.assertEqual(logged.output, [
            'WARNING:%s:analytics event not stored: OperationalError'
            % self.app.logger.name])

    def test_a_failure_of_the_callers_own_row_is_not_hidden(self):
        db.session.add(User(username='bob', email='other@example.com'))
        with self.assertRaises(sa.exc.IntegrityError):
            hooks.record_staged('follow', self.bob.id, actor_id=self.alice.id)
        db.session.rollback()

    def test_the_event_is_stored_with_the_follow_when_nothing_fails(self):
        self.alice.follow(self.bob)
        db.session.commit()
        self.assertEqual(self.kinds(), ['follow'])
        self.alice.unfollow(self.bob)
        db.session.commit()
        self.assertEqual(self.kinds(), ['follow', 'unfollow'])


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

    def test_a_repeated_midnight_hour_belongs_to_one_day(self):
        self.bob.timezone = 'America/Havana'
        db.session.commit()
        moments = (
            DayCutTests.utc('America/Havana', datetime(2026, 10, 31, 23, 30),
                            False),
            DayCutTests.utc('America/Havana', datetime(2026, 11, 1, 0, 30),
                            True),
            DayCutTests.utc('America/Havana', datetime(2026, 11, 1, 0, 30),
                            False),
            DayCutTests.utc('America/Havana', datetime(2026, 11, 2, 0, 30),
                            False))
        for moment in moments:
            self.record('post_view', moment, self.first, self.alice)
        days = [date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)]
        self.assertEqual(sorted(self.dirty()),
                         [(self.bob.id, day) for day in days])
        self.assertEqual(self.run_rollup(), {
            'changed': 3, 'unchanged': 0, 'frozen': 0, 'skipped': 0})
        self.assertEqual([self.day(day).post_views for day in days],
                         [1, 2, 1])

    def test_a_day_that_loses_an_hour_holds_the_events_of_its_23_hours(self):
        self.bob.timezone = 'America/New_York'
        db.session.commit()
        for moment in (datetime(2026, 3, 8, 4, 59), datetime(2026, 3, 8, 5),
                       datetime(2026, 3, 9, 3, 59), datetime(2026, 3, 9, 4)):
            self.record('post_view', moment, self.first, self.alice)
        self.run_rollup(datetime(2026, 3, 20))
        self.assertEqual(
            [self.day(date(2026, 3, day)).post_views for day in (7, 8, 9)],
            [1, 2, 1])

    def test_a_changed_zone_applies_when_an_old_day_is_recomputed(self):
        self.record('post_view', datetime(2026, 12, 6, 14, 30), self.first,
                    self.alice)
        self.record('post_view', datetime(2026, 12, 6, 15, 30), self.first,
                    self.carol)
        self.run_rollup()
        self.assertEqual(self.day(date(2026, 12, 6)).post_views, 2)
        self.bob.timezone = 'Asia/Tokyo'
        db.session.commit()
        self.assertEqual(self.run_rollup(NOW + timedelta(hours=1)), NOTHING)
        self.assertEqual(self.day(date(2026, 12, 6)).post_views, 2)
        self.mark(date(2026, 12, 6))
        self.run_rollup(NOW + timedelta(hours=2))
        self.assertEqual(self.day(date(2026, 12, 6)).post_views, 1)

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

    def test_the_purge_leaves_the_dirty_markers_to_the_rollup(self):
        self.record('follow', NOW - timedelta(days=100), actor=self.alice)
        self.record('follow', NOW - timedelta(days=1), actor=self.alice)
        before = rows_of(RollupDirty)
        self.assertEqual(len(before), 2)
        self.assertEqual(analytics_jobs.purge_job(NOW), {'deleted': 1})
        self.assertEqual(rows_of(RollupDirty), before)
        self.assertEqual(rollup.rollup_job(NOW), {
            'changed': 1, 'unchanged': 0, 'frozen': 1, 'skipped': 0})
        self.assertEqual(rows_of(RollupDirty), [])

    def test_a_like_redone_after_the_purge_is_a_second_like_event(self):
        self.assertIsNotNone(self.record(
            'like', NOW - timedelta(days=100), self.first, self.alice))
        self.assertIsNone(self.record(
            'like', NOW - timedelta(days=5), self.first, self.alice))
        self.assertEqual(analytics_jobs.purge_job(NOW), {'deleted': 1})
        self.assertIsNotNone(self.record(
            'like', NOW - timedelta(days=5), self.first, self.alice))
        self.assertEqual(self.kinds(), ['like'])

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

    def add_user(self, username):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            return user.id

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

    def dirty_count(self):
        with self.app.app_context():
            return len(db.session.scalars(sa.select(RollupDirty)).all())

    def clean_analytics(self):
        with self.app.app_context():
            db.session.execute(sa.delete(AnalyticsEvent))
            self.clean_analytics_markers()

    def clean_analytics_markers(self):
        with self.app.app_context():
            db.session.execute(sa.delete(RollupDirty))
            db.session.commit()

    def page(self, path, client=None):
        response = (client or self.client).get(path)
        self.assertEqual(response.status_code, 200, path)
        return response.get_data(as_text=True)

    @contextlib.contextmanager
    def fixed_clock(self, moment=NOW):
        """The analytics read `moment` as the time of now, so that no test
        straddles an hour."""
        with mock.patch('app.analytics.events.utcnow', return_value=moment), \
                mock.patch('app.analytics.hooks.utcnow',
                           return_value=moment):
            yield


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

    def test_the_hook_adds_the_same_statements_for_one_post_or_many_creators(
            self):
        def page_statements(hooked):
            """Every statement the page sends, whatever it touches."""
            self.clean_analytics()
            seen = []

            def record(conn, cursor, statement, *rest):
                seen.append(statement)

            with self.app.app_context():
                engine = db.engine
            sa.event.listen(engine, 'before_cursor_execute', record)
            try:
                with contextlib.nullcontext() if hooked else mock.patch(
                        'app.analytics.hooks.queue'):
                    self.client.get('/explore')
            finally:
                sa.event.remove(engine, 'before_cursor_execute', record)
            return len(seen)

        def added():
            unhooked = page_statements(False)
            return page_statements(True) - unhooked

        self.add_post('first post')
        added()
        one = added()
        creators = [self.bob_id] + [self.add_user(name)
                                    for name in ('carol', 'dave', 'erin')]
        for n in range(8):
            self.add_post('post %d' % n, user_id=creators[n % len(creators)])
        self.assertGreater(one, 0)
        self.assertEqual(added(), one)
        self.assertEqual(len(self.stored('post_view')), 9)
        self.assertEqual(self.dirty_count(), len(creators))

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

    def test_a_failure_to_store_does_not_commit_the_pages_other_changes(self):
        self.add_post('a post')
        queue = hooks.queue

        def queue_after_a_change(item):
            """The page has a change of its own pending when it queues."""
            current_user.about_me = 'unrelated'
            queue(item)

        with self.app.app_context():
            before = db.session.get(User, self.alice_id).about_me
        for fail in (RuntimeError('boom'),) + REAL_ERRORS:
            with mock.patch('app.analytics.hooks.queue',
                            queue_after_a_change), \
                    mock.patch('app.analytics.events.known_keys',
                               side_effect=fail):
                response = self.client.get('/explore')
            self.assertEqual(response.status_code, 200)
            with self.app.app_context():
                self.assertEqual(
                    db.session.get(User, self.alice_id).about_me, before)
        self.assertEqual(self.stored('post_view'), [])

    def test_a_real_database_error_never_fails_the_page(self):
        self.add_post('a post')
        for fail, name in zip(REAL_ERRORS,
                              ('OperationalError', 'IntegrityError')):
            with mock.patch('app.analytics.events.known_keys',
                            side_effect=fail), \
                    self.assertLogs(self.app.logger, 'WARNING') as logged:
                response = self.client.get('/explore')
            self.assertEqual(response.status_code, 200, fail.__name__)
            self.assertEqual(self.stored('post_view'), [], fail.__name__)
            self.assertTrue(any('analytics views not stored: %s' % name
                                in line for line in logged.output))
            self.assertFalse(any('no_such_table' in line
                                 for line in logged.output))
        self.client.get('/explore')
        self.assertEqual(len(self.stored('post_view')), 1)

    def test_a_visitor_who_is_not_signed_in_is_not_a_view(self):
        self.add_post('a post')
        response = self.app.test_client().get('/explore')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored('post_view'), [])


class RenderedLinkTests(WebCase):
    def test_a_post_page_links_each_url_through_out(self):
        post_id = self.add_post(BODY)
        page = self.page('/post/%d' % post_id)
        self.assertIn(
            'read ' + anchor(post_id, 1, 'https://example.com/first')
            + ' and (' + anchor(post_id, 2, 'https://example.org/second')
            + ').</span>', page)

    def test_a_link_on_a_page_is_the_link_out_follows(self):
        post_id = self.add_post(UNPARSEABLE)
        links = LINK.findall(self.page('/explore'))
        self.assertEqual(
            [(int(shown), int(n), text) for shown, n, text in links],
            [(post_id, 1, 'https://ok.example/1'),
             (post_id, 2, 'https://ok.example/2')])
        with self.fixed_clock():
            for _, n, text in links:
                response = self.client.get('/out/%d/%s' % (post_id, n))
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers['Location'], text)
        self.assertEqual(self.stored('link_click'),
                         [(post_id, self.bob_id, self.alice_id)] * 2)

    def test_every_page_that_shows_a_post_links_it(self):
        post_id = self.add_post('go to https://example.com/x now')
        for path in ('/explore', '/user/bob', '/post/%d' % post_id):
            self.assertIn(anchor(post_id, 1, 'https://example.com/x'),
                          self.page(path), path)

    def test_the_rest_of_the_text_stays_escaped_on_the_page(self):
        post_id = self.add_post(
            '<script>alert(1)</script> https://example.com/a"onmouseover='
            '"alert(2) <img src=x onerror=alert(3)> https://example.com/b'
            '<b>bold</b>')
        page = self.page('/post/%d' % post_id)
        self.assertNotIn('<script>alert(1)</script>', page)
        self.assertNotIn('<img src=x', page)
        self.assertNotIn('<b>bold</b>', page)
        self.assertNotIn('onmouseover="', page)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt; '
                      + anchor(post_id, 1, 'https://example.com/a')
                      + '&#34;onmouseover=&#34;alert(2) &lt;img src=x '
                      'onerror=alert(3)&gt; '
                      + anchor(post_id, 2, 'https://example.com/b')
                      + '&lt;b&gt;bold&lt;/b&gt;', page)

    def test_a_locked_post_shows_no_text_and_no_link(self):
        post_id = self.add_post(BODY)
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            page = self.page('/post/%d' % post_id)
        self.assertNotIn('/out/%d/' % post_id, page)
        self.assertNotIn('example.com/first', page)

    def test_a_hidden_post_read_by_an_admin_has_no_link(self):
        post_id = self.add_post(BODY, hidden=True)
        page = self.page('/post/%d' % post_id, self.sign_in('root'))
        self.assertNotIn('/out/%d/' % post_id, page)
        self.assertIn('https://example.com/first', page)

    def test_a_post_with_links_costs_the_statements_of_one_without(self):
        with_links = self.add_post(' '.join(
            'https://example.com/%d' % n for n in range(6)))
        plain = self.add_post('six words and not one link')

        def statements(post_id):
            self.clean_analytics()
            seen = []

            def record(conn, cursor, statement, *rest):
                seen.append(statement)

            with self.app.app_context():
                engine = db.engine
            sa.event.listen(engine, 'before_cursor_execute', record)
            try:
                self.page('/post/%d' % post_id)
            finally:
                sa.event.remove(engine, 'before_cursor_execute', record)
            return len(seen)

        statements(plain)
        self.assertEqual(statements(with_links), statements(plain))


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


class GuardWebTests(WebCase):
    def test_a_like_is_saved_when_the_hook_fails_with_a_database_error(self):
        for fail in REAL_ERRORS:
            post_id = self.add_post('post for %s' % fail.__name__)
            with mock.patch('app.analytics.events.known_keys',
                            side_effect=fail):
                response = self.client.post('/post/%d/like' % post_id)
            self.assertEqual(response.status_code, 302, fail.__name__)
            with self.app.app_context():
                self.assertIsNotNone(db.session.get(
                    PostLike, (self.alice_id, post_id)))
        self.assertEqual(self.stored('like'), [])

    def test_a_follow_is_saved_when_the_hook_fails_with_a_database_error(
            self):
        for fail, action in zip(REAL_ERRORS, ('follow', 'unfollow')):
            if action == 'unfollow':
                self.client.post('/follow/bob')
            with mock.patch('app.analytics.events.record_events',
                            side_effect=fail):
                response = self.client.post('/%s/bob' % action)
            self.assertEqual(response.status_code, 302, fail.__name__)
            with self.app.app_context():
                alice = db.session.get(User, self.alice_id)
                bob = db.session.get(User, self.bob_id)
                self.assertEqual(alice.is_following(bob),
                                 action == 'follow', action)
        self.assertEqual(self.stored('unfollow'), [])


class OutRouteTests(WebCase):
    def test_it_redirects_to_the_n_th_url_of_the_post(self):
        post_id = self.add_post(BODY)
        for n, url in enumerate(('https://example.com/first',
                                 'https://example.org/second'), 1):
            response = self.client.get('/out/%d/%d' % (post_id, n))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], url)

    def test_a_link_is_one_click_per_viewer_and_hour(self):
        post_id = self.add_post(BODY)
        click = (post_id, self.bob_id, self.alice_id)
        with self.fixed_clock():
            for _ in range(3):
                self.assertEqual(
                    self.client.get('/out/%d/1' % post_id).status_code, 302)
            self.assertEqual(self.stored('link_click'), [click])
            self.client.get('/out/%d/2' % post_id)
            self.assertEqual(self.stored('link_click'), [click] * 2)
            self.assertEqual(self.dirty_count(), 1)
        with self.fixed_clock(NOW + timedelta(hours=1)):
            self.client.get('/out/%d/1' % post_id)
        self.assertEqual(self.stored('link_click'), [click] * 3)

    def test_another_viewer_s_click_is_a_click_of_its_own(self):
        post_id = self.add_post(BODY)
        with self.fixed_clock():
            self.client.get('/out/%d/1' % post_id)
            self.sign_in('root').get('/out/%d/1' % post_id)
        self.assertEqual(len(self.stored('link_click')), 2)

    def test_a_repeated_click_marks_no_day(self):
        post_id = self.add_post(BODY)
        with self.fixed_clock():
            self.client.get('/out/%d/1' % post_id)
            self.clean_analytics_markers()
            self.client.get('/out/%d/1' % post_id)
        self.assertEqual(self.dirty_count(), 0)

    def test_a_real_database_error_does_not_stop_the_redirect(self):
        post_id = self.add_post(BODY)
        for fail in REAL_ERRORS:
            with mock.patch('app.analytics.events.known_keys',
                            side_effect=fail):
                response = self.client.get('/out/%d/1' % post_id)
            self.assertEqual(response.status_code, 302, fail.__name__)
            self.assertEqual(response.headers['Location'],
                             'https://example.com/first')
            self.assertEqual(self.stored('link_click'), [], fail.__name__)
            self.assertEqual(self.dirty_count(), 0)

    def test_a_post_with_a_url_that_does_not_parse_is_not_a_500(self):
        post_id = self.add_post(UNPARSEABLE)
        for n, url in ((1, 'https://ok.example/1'),
                       (2, 'https://ok.example/2')):
            response = self.client.get('/out/%d/%d' % (post_id, n))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], url)
        self.assertEqual(
            self.client.get('/out/%d/3' % post_id).status_code, 404)

    def test_a_url_the_redirect_cannot_use_is_404_and_records_nothing(self):
        post_id = self.add_post(BODY)
        for url in BAD_URLS:
            if url == BRACKET_URL and not BRACKET_CHECKED:
                continue
            with mock.patch('app.main.out_routes.nth_url', return_value=url):
                response = self.client.get('/out/%d/1' % post_id)
            self.assertEqual(response.status_code, 404, url)
        self.assertEqual(self.stored('link_click'), [])
        self.assertEqual(self.dirty_count(), 0)
        response = self.client.get('/out/%d/1' % post_id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         'https://example.com/first')
        self.assertEqual(len(self.stored('link_click')), 1)

    def test_a_post_with_a_url_the_redirect_cannot_use_has_no_such_link(self):
        post_id = self.add_post(' '.join(BAD_URLS))
        for n in (1, 2):
            self.assertEqual(
                self.client.get('/out/%d/%d' % (post_id, n)).status_code,
                404)
        self.assertEqual(self.stored('link_click'), [])

    def test_a_post_with_a_url_without_a_host_has_no_such_link(self):
        post_id = self.add_post(' '.join(NO_HOST))
        for n in (1, 2):
            self.assertEqual(
                self.client.get('/out/%d/%d' % (post_id, n)).status_code,
                404)
        self.assertEqual(self.stored('link_click'), [])

    def test_a_url_with_its_own_bracket_is_followed_whole(self):
        post_id = self.add_post('see (%s) and http://[::1]:8080/x).' % WIKI)
        for n, url in enumerate((WIKI, 'http://[::1]:8080/x'), 1):
            response = self.client.get('/out/%d/%d' % (post_id, n))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], url)
        self.assertEqual(len(self.stored('link_click')), 2)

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

    def test_a_visitor_who_is_not_signed_in_is_not_queued(self):
        post = mock.Mock(user_id=1, id=2, hidden=False,
                         moderation_status='visible')
        with create_app(TestConfig).test_request_context('/'):
            hooks.post_rendered(post, AnonymousUserMixin(), False)
            hooks.profile_opened(mock.Mock(id=1), AnonymousUserMixin())
            self.assertNotIn(hooks.PENDING, g)
            hooks.post_rendered(post, mock.Mock(id=3), False)
            hooks.profile_opened(mock.Mock(id=1), mock.Mock(id=3))
            self.assertEqual(
                [item[0] for item in g.get(hooks.PENDING)],
                ['post_view', 'profile_visit'])

    def test_a_click_of_a_visitor_who_is_not_signed_in_is_not_recorded(self):
        post = mock.Mock(user_id=1, id=2, hidden=False,
                         moderation_status='visible')
        with mock.patch('app.analytics.events.record_event') as record:
            hooks.link_followed(post, AnonymousUserMixin(), 1)
        record.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
