#!/usr/bin/env python
from datetime import date, datetime, timedelta
import hashlib
import hmac
import importlib.util
import json
import os
import unittest
from unittest import mock
from flask import request
from flask_login import login_user
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import create_app, db
from app.articles import analytics, service
from app.models import (
    Article, ArticleCtaClick, ArticleRead, ArticleView, CtaDomain, User)
from config import Config

ROOT = os.path.dirname(os.path.abspath(__file__))
NOW = datetime(2026, 3, 10, 12, 0, 0)
TODAY = NOW.date()
CTA_URL = 'https://example.com/buy'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    PUBLIC_BASE_URL = 'https://blog.example.com'


def days(count):
    return timedelta(days=count)


def visitor(number=1, agent='Mozilla/5.0 (test)'):
    return {'ip': '203.0.113.%d' % number, 'user_agent': agent}


class AnalyticsCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.author = self.add_user('writer')
        self.other = self.add_user('reader')
        db.session.add(CtaDomain(domain='example.com'))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email=f'{username}@example.com')
        db.session.add(user)
        db.session.commit()
        return user

    def article(self, title='My first article', author=None, url=CTA_URL):
        """A published article, with a call to action when `url` is given."""
        author = author or self.author
        cta = {'label': 'Buy it', 'url': url} if url else None
        article = service.create_article(
            author, title=title, body_md='Some words.', cta=cta)
        return service.publish_article(author, article)

    def count(self, model, *conditions):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model).where(*conditions))

    def view_and_read(self, article, number, now=NOW):
        info = visitor(number)
        analytics.record_view(article, info, now=now)
        analytics.record_read(article, info, now=now)
        db.session.commit()

    def click(self, article, times=1, now=NOW):
        for _ in range(times):
            analytics.record_cta_click(article, article.cta_token, now=now)
        db.session.commit()

    def add_views(self, article, views, reads=0, now=NOW):
        """`views` visitors view the article on `now`, `reads` of them read."""
        for number in range(views):
            info = visitor(number + 1)
            analytics.record_view(article, info, now=now)
            if number < reads:
                analytics.record_read(article, info, now=now)
        db.session.commit()


class VisitorHashTests(AnalyticsCase):
    def expected_hash(self, info, day, secret=None):
        """The visitor hash worked out here, not by the module: HMAC of the
        message under HMAC(SECRET_KEY, label)."""
        secret = (secret or self.app.config['SECRET_KEY']).encode()
        key = hmac.new(
            secret, b'microblog.article-visitor.v1', hashlib.sha256).digest()
        message = '\0'.join(
            (info['ip'], info['user_agent'], day.isoformat())).encode()
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def test_the_hash_is_the_expected_hmac_of_the_visitor_and_the_day(self):
        hashed = analytics.visitor_hash(visitor(7), TODAY)
        self.assertEqual(len(hashed), 64)
        int(hashed, 16)
        self.assertEqual(hashed, self.expected_hash(visitor(7), TODAY))

    def test_the_hash_is_not_keyed_with_the_raw_secret_key(self):
        info = visitor(7)
        message = '\0'.join(
            (info['ip'], info['user_agent'], TODAY.isoformat())).encode()
        raw = hmac.new(self.app.config['SECRET_KEY'].encode(), message,
                       hashlib.sha256).hexdigest()
        self.assertNotEqual(analytics.visitor_hash(info, TODAY), raw)

    def test_the_same_visitor_on_the_same_day_hashes_alike(self):
        self.assertEqual(analytics.visitor_hash(visitor(), TODAY),
                         analytics.visitor_hash(visitor(), TODAY))

    def test_another_address_agent_or_day_hashes_differently(self):
        cases = [(visitor(1), TODAY), (visitor(2), TODAY),
                 (visitor(1, agent='Other/1'), TODAY),
                 (visitor(1), TODAY + days(1))]
        hashes = [analytics.visitor_hash(info, day) for info, day in cases]
        self.assertEqual(len(set(hashes)), len(cases))
        for hashed, (info, day) in zip(hashes, cases):
            self.assertEqual(hashed, self.expected_hash(info, day))

    def test_the_hash_depends_on_the_secret_key(self):
        before = analytics.visitor_hash(visitor(), TODAY)
        self.app.config['SECRET_KEY'] = 'test-secret'
        after = analytics.visitor_hash(visitor(), TODAY)
        self.assertNotEqual(before, after)
        self.assertEqual(
            after, self.expected_hash(visitor(), TODAY, 'test-secret'))

    def test_fields_cannot_run_together_into_the_same_visitor(self):
        self.assertNotEqual(
            analytics.visitor_hash({'ip': 'ab', 'user_agent': 'c'}, TODAY),
            analytics.visitor_hash({'ip': 'a', 'user_agent': 'bc'}, TODAY))

    def test_a_missing_field_counts_as_empty(self):
        empty = analytics.visitor_hash({'ip': '', 'user_agent': ''}, TODAY)
        for info in ({}, {'ip': None, 'user_agent': None}):
            self.assertEqual(empty, analytics.visitor_hash(info, TODAY))


class RequestInfoTests(AnalyticsCase):
    def info_of(self, headers=None, method='GET', trust=False,
                remote='198.51.100.4'):
        self.app.config['ARTICLE_TRUST_PROXY'] = trust
        with self.app.test_request_context(
                '/', method=method, headers=headers or {},
                environ_base={'REMOTE_ADDR': remote}):
            return analytics.request_info_of(request)

    def test_request_info_comes_from_the_request(self):
        self.assertEqual(
            self.info_of(headers={'User-Agent': 'Agent/1'}), {
                'ip': '198.51.100.4', 'user_agent': 'Agent/1',
                'user_id': None, 'method': 'GET', 'prefetch': False})

    def test_a_signed_in_visitor_brings_their_id(self):
        with self.app.test_request_context('/'):
            login_user(self.other)
            info = analytics.request_info_of(request)
        self.assertEqual(info['user_id'], self.other.id)

    def test_the_method_is_recorded(self):
        self.assertEqual(self.info_of(method='HEAD')['method'], 'HEAD')

    def test_a_prefetch_is_recorded(self):
        for headers in ({'Purpose': 'prefetch'}, {'Purpose': 'Prefetch'},
                        {'Sec-Purpose': 'prefetch'},
                        {'Sec-Purpose': 'prefetch;anonymous-client-ip'}):
            with self.subTest(headers=headers):
                self.assertTrue(self.info_of(headers=headers)['prefetch'])
        for headers in ({}, {'Purpose': 'preview'},
                        {'Sec-Purpose': 'prerender'}):
            with self.subTest(headers=headers):
                self.assertFalse(self.info_of(headers=headers)['prefetch'])

    def test_a_forwarded_address_is_ignored_unless_the_proxy_is_trusted(self):
        self.assertFalse(self.app.config['ARTICLE_TRUST_PROXY'])
        info = self.info_of(headers={'X-Forwarded-For': '203.0.113.9'})
        self.assertEqual(info['ip'], '198.51.100.4')

    def test_a_trusted_proxy_gives_the_rightmost_forwarded_address(self):
        info = self.info_of(
            headers={'X-Forwarded-For': '10.1.1.1, 192.0.2.77, 203.0.113.9'},
            trust=True)
        self.assertEqual(info['ip'], '203.0.113.9')
        self.assertEqual(
            self.info_of(headers={'X-Forwarded-For': '203.0.113.9'},
                         trust=True)['ip'], '203.0.113.9')

    def test_a_forwarded_ipv6_address_is_written_one_way(self):
        info = self.info_of(
            headers={'X-Forwarded-For': '2001:DB8:0:0:0:0:0:1'}, trust=True)
        self.assertEqual(info['ip'], '2001:db8::1')

    def test_a_blank_or_malformed_forwarded_address_is_remote_addr(self):
        for value in ('', ' ', 'garbage', '203.0.113.9, not-an-ip',
                      '203.0.113.9,', '203.0.113.9:443', '999.1.1.1',
                      '203.0.113.9, [2001:db8::1]'):
            with self.subTest(value=value):
                info = self.info_of(
                    headers={'X-Forwarded-For': value}, trust=True)
                self.assertEqual(info['ip'], '198.51.100.4')

    def test_no_forwarded_header_is_remote_addr_even_when_trusted(self):
        self.assertEqual(self.info_of(trust=True)['ip'], '198.51.100.4')

    def test_visitors_behind_the_proxy_are_told_apart_only_when_trusted(self):
        def hashed(address, trust):
            info = self.info_of(
                headers={'User-Agent': 'Agent/1',
                         'X-Forwarded-For': address},
                trust=trust, remote='127.0.0.1')
            return analytics.visitor_hash(info, TODAY)

        self.assertEqual(hashed('203.0.113.1', False),
                         hashed('203.0.113.2', False))
        self.assertNotEqual(hashed('203.0.113.1', True),
                            hashed('203.0.113.2', True))


class TrustProxyConfigTests(unittest.TestCase):
    def load_config(self, **environ):
        """config.py run afresh in a private module, with the setting cleared
        and then `environ` set, so the machine running the tests and a .env
        file cannot change the answer."""
        spec = importlib.util.spec_from_file_location(
            'config_under_test', os.path.join(ROOT, 'config.py'))
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ), mock.patch('dotenv.load_dotenv'):
            os.environ.pop('ARTICLE_TRUST_PROXY', None)
            os.environ.update(environ)
            spec.loader.exec_module(module)
        return module.Config

    def test_it_is_off_unless_the_environment_turns_it_on(self):
        self.assertIs(self.load_config().ARTICLE_TRUST_PROXY, False)
        for value in ('0', 'false', 'no', 'off', '', 'perhaps'):
            with self.subTest(value=value):
                config = self.load_config(ARTICLE_TRUST_PROXY=value)
                self.assertIs(config.ARTICLE_TRUST_PROXY, False)
        for value in ('1', 'true', 'TRUE', 'yes', 'on', ' On '):
            with self.subTest(value=value):
                config = self.load_config(ARTICLE_TRUST_PROXY=value)
                self.assertIs(config.ARTICLE_TRUST_PROXY, True)

    def test_it_is_documented(self):
        for name in ('.env.example', os.path.join('docs', 'environments.md')):
            with open(os.path.join(ROOT, name), encoding='utf-8') as handle:
                self.assertIn('ARTICLE_TRUST_PROXY', handle.read(), name)


class ViewTests(AnalyticsCase):
    def test_a_view_is_stored_for_the_article_the_day_and_the_visitor(self):
        article = self.article()
        self.assertTrue(analytics.record_view(article, visitor(), now=NOW))
        row = db.session.scalars(sa.select(ArticleView)).one()
        self.assertEqual(row.article_id, article.id)
        self.assertEqual(row.day, TODAY)
        self.assertEqual(row.visitor_hash,
                         analytics.visitor_hash(visitor(), TODAY))

    def test_a_repeat_view_the_same_day_counts_once(self):
        article = self.article()
        results = [analytics.record_view(article, visitor(), now=NOW)
                   for _ in range(3)]
        self.assertEqual(results, [True, False, False])
        self.assertEqual(self.count(ArticleView), 1)

    def test_the_same_day_at_another_time_is_still_a_repeat(self):
        article = self.article()
        analytics.record_view(
            article, visitor(), now=datetime(2026, 3, 10, 0, 0, 1))
        self.assertFalse(analytics.record_view(
            article, visitor(), now=datetime(2026, 3, 10, 23, 59, 59)))
        self.assertEqual(self.count(ArticleView), 1)

    def test_a_repeat_view_leaves_the_transaction_open_and_usable(self):
        article = self.article()
        analytics.record_view(article, visitor(), now=NOW)
        self.assertFalse(analytics.record_view(article, visitor(), now=NOW))
        self.assertTrue(db.session.in_transaction())
        self.assertEqual(self.count(ArticleView), 1)
        self.assertTrue(analytics.record_view(article, visitor(2), now=NOW))
        self.assertEqual(self.count(ArticleView), 2)
        db.session.rollback()
        self.assertEqual(self.count(ArticleView), 0)

    def test_the_recorders_never_commit(self):
        article = self.article()
        self.assertTrue(analytics.record_view(article, visitor(), now=NOW))
        self.assertTrue(analytics.record_read(article, visitor(), now=NOW))
        self.assertEqual(analytics.record_cta_click(
            article, article.cta_token, now=NOW), CTA_URL)
        self.assertEqual(
            (self.count(ArticleView), self.count(ArticleRead),
             self.count(ArticleCtaClick)), (1, 1, 1))
        db.session.rollback()
        self.assertEqual(
            (self.count(ArticleView), self.count(ArticleRead),
             self.count(ArticleCtaClick)), (0, 0, 0))

    def test_the_callers_staged_work_survives_a_repeat_view(self):
        article = self.article()
        analytics.record_view(article, visitor(), now=NOW)
        db.session.commit()
        db.session.add(User(username='staged', email='staged@example.com'))
        self.assertFalse(analytics.record_view(article, visitor(), now=NOW))
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(
            self.count(User, User.username == 'staged'), 1)
        self.assertEqual(self.count(ArticleView), 1)

    def test_the_callers_staged_work_is_written_with_a_new_view(self):
        article = self.article()
        db.session.add(User(username='staged', email='staged@example.com'))
        self.assertTrue(analytics.record_view(article, visitor(), now=NOW))
        db.session.commit()
        self.assertEqual(self.count(User, User.username == 'staged'), 1)
        self.assertEqual(self.count(ArticleView), 1)

    def test_a_failing_row_of_the_caller_is_not_taken_for_a_repeat_view(self):
        article = self.article()
        analytics.record_view(article, visitor(), now=NOW)
        db.session.commit()
        db.session.add(User(username='writer', email='another@example.com'))
        with self.assertRaises(IntegrityError):
            analytics.record_view(article, visitor(), now=NOW)
        db.session.rollback()
        self.assertEqual(self.count(User, User.username == 'writer'), 1)
        self.assertEqual(self.count(ArticleView), 1)

    def test_a_failing_row_of_the_caller_stops_a_new_view_too(self):
        article = self.article()
        db.session.add(User(username='writer', email='another@example.com'))
        with self.assertRaises(IntegrityError):
            analytics.record_view(article, visitor(), now=NOW)
        db.session.rollback()
        self.assertEqual(self.count(ArticleView), 0)

    def test_two_visitors_count_twice(self):
        article = self.article()
        analytics.record_view(article, visitor(1), now=NOW)
        analytics.record_view(article, visitor(2), now=NOW)
        self.assertEqual(self.count(ArticleView), 2)

    def test_the_same_visitor_counts_again_on_the_next_day(self):
        article = self.article()
        analytics.record_view(article, visitor(), now=NOW)
        self.assertTrue(
            analytics.record_view(article, visitor(), now=NOW + days(1)))
        self.assertEqual(self.count(ArticleView), 2)

    def test_the_same_visitor_counts_once_for_each_article(self):
        first = self.article()
        second = self.article(title='My second article')
        analytics.record_view(first, visitor(), now=NOW)
        self.assertTrue(analytics.record_view(second, visitor(), now=NOW))
        self.assertEqual(self.count(ArticleView, ArticleView.article_id ==
                                    first.id), 1)
        self.assertEqual(self.count(ArticleView, ArticleView.article_id ==
                                    second.id), 1)

    def test_without_now_a_view_is_counted_for_today(self):
        article = self.article()
        analytics.record_view(article, visitor())
        row = db.session.scalars(sa.select(ArticleView)).one()
        self.assertIsInstance(row.day, date)
        self.assertEqual(row.day, analytics.utcnow().date())


class ReadTests(AnalyticsCase):
    def test_a_read_after_a_view_is_counted(self):
        article = self.article()
        analytics.record_view(article, visitor(), now=NOW)
        self.assertTrue(analytics.record_read(article, visitor(), now=NOW))
        row = db.session.scalars(sa.select(ArticleRead)).one()
        self.assertEqual(row.article_id, article.id)
        self.assertEqual(row.day, TODAY)
        self.assertEqual(row.visitor_hash,
                         analytics.visitor_hash(visitor(), TODAY))

    def test_a_read_without_a_view_counts_nothing(self):
        article = self.article()
        self.assertFalse(analytics.record_read(article, visitor(), now=NOW))
        self.assertEqual(self.count(ArticleRead), 0)

    def test_a_read_by_someone_who_did_not_view_counts_nothing(self):
        article = self.article()
        analytics.record_view(article, visitor(1), now=NOW)
        self.assertFalse(analytics.record_read(article, visitor(2), now=NOW))
        self.assertEqual(self.count(ArticleRead), 0)

    def test_a_view_of_another_article_does_not_allow_a_read(self):
        first = self.article()
        second = self.article(title='My second article')
        analytics.record_view(first, visitor(), now=NOW)
        self.assertFalse(analytics.record_read(second, visitor(), now=NOW))
        self.assertEqual(self.count(ArticleRead), 0)

    def test_a_read_the_day_after_the_view_counts_nothing(self):
        article = self.article()
        analytics.record_view(article, visitor(), now=NOW)
        self.assertFalse(
            analytics.record_read(article, visitor(), now=NOW + days(1)))
        self.assertEqual(self.count(ArticleRead), 0)

    def test_a_repeat_read_counts_once(self):
        article = self.article()
        analytics.record_view(article, visitor(), now=NOW)
        results = [analytics.record_read(article, visitor(), now=NOW)
                   for _ in range(3)]
        self.assertEqual(results, [True, False, False])
        self.assertEqual(self.count(ArticleRead), 1)
        self.assertFalse(db.session.new)

    def test_a_read_is_counted_again_on_another_day_with_a_new_view(self):
        article = self.article()
        self.view_and_read(article, 1, now=NOW)
        self.view_and_read(article, 1, now=NOW + days(1))
        self.assertEqual(self.count(ArticleRead), 2)


class CtaClickTests(AnalyticsCase):
    def test_a_click_returns_the_link_and_is_counted(self):
        article = self.article()
        url = analytics.record_cta_click(article, article.cta_token, now=NOW)
        self.assertEqual(url, CTA_URL)
        click = db.session.scalars(sa.select(ArticleCtaClick)).one()
        self.assertEqual(click.article_id, article.id)
        self.assertEqual(click.at, NOW)

    def test_every_click_is_counted(self):
        article = self.article()
        self.click(article, times=3)
        self.assertEqual(self.count(ArticleCtaClick), 3)

    def test_a_wrong_token_is_not_counted(self):
        article = self.article()
        for token in ('wrong', '', None, 5, article.cta_token + 'x',
                      article.cta_token[:-1]):
            with self.subTest(token=token):
                self.assertIsNone(analytics.record_cta_click(
                    article, token, now=NOW))
        self.assertEqual(self.count(ArticleCtaClick), 0)

    def test_a_token_that_is_not_ascii_is_not_counted(self):
        article = self.article()
        self.assertIsNone(analytics.record_cta_click(
            article, 'café', now=NOW))
        self.assertEqual(self.count(ArticleCtaClick), 0)

    def test_an_article_without_a_call_to_action_counts_nothing(self):
        article = self.article(url=None)
        self.assertIsNone(article.cta_token)
        for token in (None, '', 'anything'):
            with self.subTest(token=token):
                self.assertIsNone(analytics.record_cta_click(
                    article, token, now=NOW))
        self.assertEqual(self.count(ArticleCtaClick), 0)

    def test_another_articles_token_is_not_counted(self):
        first = self.article()
        second = self.article(title='My second article')
        self.assertIsNone(analytics.record_cta_click(
            first, second.cta_token, now=NOW))
        self.assertEqual(self.count(ArticleCtaClick), 0)

    def test_a_link_no_longer_on_the_list_is_not_counted(self):
        article = self.article()
        db.session.execute(sa.delete(CtaDomain))
        db.session.commit()
        self.assertIsNone(analytics.record_cta_click(
            article, article.cta_token, now=NOW))
        self.assertEqual(self.count(ArticleCtaClick), 0)
        db.session.add(CtaDomain(domain='example.com'))
        db.session.commit()
        self.assertEqual(analytics.record_cta_click(
            article, article.cta_token, now=NOW), CTA_URL)
        self.assertEqual(self.count(ArticleCtaClick), 1)

    def test_a_link_on_a_subdomain_of_a_listed_domain_is_counted(self):
        article = self.article(url='https://shop.example.com/x')
        self.assertEqual(analytics.record_cta_click(
            article, article.cta_token, now=NOW), 'https://shop.example.com/x')

    def test_a_link_that_is_no_longer_https_is_not_counted(self):
        article = self.article()
        article.cta_url = 'http://example.com/buy'
        db.session.commit()
        self.assertIsNone(analytics.record_cta_click(
            article, article.cta_token, now=NOW))
        self.assertEqual(self.count(ArticleCtaClick), 0)

    def test_a_token_with_a_lone_surrogate_is_not_counted(self):
        article = self.article()
        for token in (json.loads('"\\ud800"'),
                      json.loads('"abc\\udfff"'),
                      article.cta_token + json.loads('"\\ud800"')):
            with self.subTest(token=token):
                self.assertIsNone(analytics.record_cta_click(
                    article, token, now=NOW))
        self.assertEqual(self.count(ArticleCtaClick), 0)

    def test_a_click_on_a_deleted_article_is_not_counted(self):
        article = self.article()
        token = article.cta_token
        db.session.execute(
            sa.delete(Article).where(Article.id == article.id)
            .execution_options(synchronize_session=False))
        self.assertIsNone(analytics.record_cta_click(
            article, token, now=NOW))
        self.assertFalse(analytics.record_view(article, visitor(), now=NOW))
        self.assertEqual(
            (self.count(ArticleCtaClick), self.count(ArticleView)), (0, 0))


class ShownArticleTests(AnalyticsCase):
    TAKEDOWNS = ('unpublished', 'hidden', 'removed', 'no companion')

    def take_down(self, article, how):
        companion = service.companion_of(article)
        if how == 'unpublished':
            service.unpublish_article(self.author, article)
        elif how == 'hidden':
            companion.hidden = True
        elif how == 'removed':
            companion.hidden = True
            companion.moderation_status = 'removed'
        else:
            article.companion_post_id = None
        db.session.commit()

    def assert_nothing_counts(self, article):
        self.assertTrue(article.cta_token)
        self.assertFalse(analytics.record_view(article, visitor(), now=NOW))
        self.assertFalse(analytics.record_read(article, visitor(), now=NOW))
        self.assertIsNone(analytics.record_cta_click(
            article, article.cta_token, now=NOW))
        self.assertEqual(
            (self.count(ArticleView), self.count(ArticleRead),
             self.count(ArticleCtaClick)), (0, 0, 0))

    def draft(self):
        return service.create_article(
            self.author, title='Draft article', body_md='Some words.',
            cta={'label': 'Buy it', 'url': CTA_URL})

    def test_a_draft_counts_nothing(self):
        self.assert_nothing_counts(self.draft())

    def test_a_scheduled_article_counts_nothing(self):
        article = service.schedule_article(
            self.author, self.draft(), analytics.utcnow() + days(2))
        self.assertEqual(article.status, 'scheduled')
        self.assert_nothing_counts(article)

    def test_a_taken_down_article_counts_nothing(self):
        for how in self.TAKEDOWNS:
            with self.subTest(how=how):
                article = self.article(title='Article %s' % how)
                self.take_down(article, how)
                self.assert_nothing_counts(article)

    def test_a_read_needs_the_article_to_still_be_shown(self):
        for how in self.TAKEDOWNS:
            with self.subTest(how=how):
                article = self.article(title='Article %s' % how)
                self.assertTrue(analytics.record_view(
                    article, visitor(), now=NOW))
                db.session.commit()
                self.take_down(article, how)
                self.assertFalse(analytics.record_read(
                    article, visitor(), now=NOW))
                self.assertEqual(self.count(ArticleRead), 0)

    def test_a_republished_article_counts_again(self):
        article = self.article()
        service.unpublish_article(self.author, article)
        self.assertFalse(analytics.record_view(article, visitor(), now=NOW))
        service.publish_article(self.author, article)
        self.assertTrue(analytics.record_view(article, visitor(), now=NOW))

    def test_the_stats_of_a_taken_down_article_stay_in_the_tables(self):
        article = self.article()
        self.add_views(article, views=2, reads=1)
        self.click(article)
        service.unpublish_article(self.author, article)
        self.assertEqual(analytics.article_stats(article)['views'], 2)

    def test_a_taken_down_article_is_left_out_of_the_summaries(self):
        gone = self.article(title='Gone article')
        kept = self.article(title='Kept article')
        for article in (gone, kept):
            self.add_views(article, views=2)
            self.click(article)
        db.session.add(CtaDomain(domain='gone.example.org'))
        db.session.commit()
        service.update_article(
            self.author, gone, cta={'label': 'Buy it',
                                    'url': 'https://gone.example.org/x'})
        self.click(gone)
        service.unpublish_article(self.author, gone)
        weekly = analytics.author_weekly(self.author, now=NOW)
        self.assertEqual([row['article_id'] for row in weekly['articles']],
                         [kept.id])
        self.assertEqual(weekly['views'], 2)
        top = analytics.admin_top(now=NOW)
        self.assertEqual([row['article_id'] for row in top['articles']],
                         [kept.id])
        self.assertEqual(top['cta_domains'],
                         [{'domain': 'example.com', 'clicks': 1}])


class OwnViewTests(AnalyticsCase):
    def test_the_authors_own_view_and_read_do_not_count(self):
        article = self.article()
        own = dict(visitor(), user_id=self.author.id)
        self.assertFalse(analytics.record_view(article, own, now=NOW))
        analytics.record_view(article, visitor(), now=NOW)
        self.assertFalse(analytics.record_read(article, own, now=NOW))
        self.assertEqual(
            (self.count(ArticleView), self.count(ArticleRead)), (1, 0))

    def test_another_signed_in_reader_or_an_anonymous_one_counts(self):
        article = self.article()
        for number, user_id in enumerate((self.other.id, None), start=1):
            with self.subTest(user_id=user_id):
                info = dict(visitor(number), user_id=user_id)
                self.assertTrue(analytics.record_view(article, info, now=NOW))
                self.assertTrue(analytics.record_read(article, info, now=NOW))
        self.assertEqual(
            (self.count(ArticleView), self.count(ArticleRead)), (2, 2))

    def test_an_author_is_only_excluded_from_their_own_articles(self):
        theirs = self.article(title='Their article', author=self.other)
        info = dict(visitor(), user_id=self.author.id)
        self.assertTrue(analytics.record_view(theirs, info, now=NOW))
        self.assertTrue(analytics.record_read(theirs, info, now=NOW))


class ProbeTests(AnalyticsCase):
    PROBES = ({'method': 'HEAD'}, {'method': 'head'}, {'prefetch': True},
              {'method': 'HEAD', 'prefetch': True})

    def test_a_head_request_or_a_prefetch_counts_nothing(self):
        article = self.article()
        for probe in self.PROBES:
            with self.subTest(probe=probe):
                info = dict(visitor(), **probe)
                self.assertFalse(analytics.record_view(
                    article, info, now=NOW))
                self.assertFalse(analytics.record_read(
                    article, info, now=NOW))
                self.assertIsNone(analytics.record_cta_click(
                    article, article.cta_token, info, now=NOW))
        self.assertEqual(
            (self.count(ArticleView), self.count(ArticleRead),
             self.count(ArticleCtaClick)), (0, 0, 0))

    def test_a_probe_does_not_use_up_the_visitors_view_or_read(self):
        article = self.article()
        probe = dict(visitor(), method='HEAD')
        analytics.record_view(article, probe, now=NOW)
        self.assertTrue(analytics.record_view(article, visitor(), now=NOW))
        analytics.record_read(article, probe, now=NOW)
        self.assertTrue(analytics.record_read(article, visitor(), now=NOW))

    def test_a_get_request_that_is_not_a_prefetch_counts(self):
        article = self.article()
        info = dict(visitor(), method='GET', prefetch=False, user_id=None)
        self.assertTrue(analytics.record_view(article, info, now=NOW))
        self.assertTrue(analytics.record_read(article, info, now=NOW))
        self.assertEqual(analytics.record_cta_click(
            article, article.cta_token, info, now=NOW), CTA_URL)

    def test_the_authors_own_click_is_still_a_click(self):
        article = self.article()
        info = dict(visitor(), user_id=self.author.id)
        self.assertEqual(analytics.record_cta_click(
            article, article.cta_token, info, now=NOW), CTA_URL)
        self.assertEqual(self.count(ArticleCtaClick), 1)


class StatsTests(AnalyticsCase):
    def test_an_article_with_no_traffic_has_zeros(self):
        self.assertEqual(analytics.article_stats(self.article()), {
            'views': 0, 'reads': 0, 'cta_clicks': 0,
            'read_rate': 0.0, 'cta_click_rate': 0.0})

    def test_the_counts_are_the_stored_rows_and_the_rates_follow(self):
        article = self.article()
        self.add_views(article, views=4, reads=3)
        self.click(article, times=2)
        stats = analytics.article_stats(article)
        self.assertEqual(stats, {
            'views': 4, 'reads': 3, 'cta_clicks': 2,
            'read_rate': 0.75, 'cta_click_rate': 0.5})
        self.assertEqual(stats['views'], self.count(ArticleView))
        self.assertEqual(stats['reads'], self.count(ArticleRead))
        self.assertEqual(stats['cta_clicks'], self.count(ArticleCtaClick))

    def test_a_rate_is_the_exact_ratio(self):
        article = self.article()
        self.add_views(article, views=3, reads=1)
        self.assertEqual(analytics.article_stats(article)['read_rate'], 1 / 3)

    def test_a_click_rate_can_pass_one(self):
        article = self.article()
        self.add_views(article, views=1)
        self.click(article, times=3)
        self.assertEqual(
            analytics.article_stats(article)['cta_click_rate'], 3.0)

    def test_clicks_with_no_views_give_a_zero_rate(self):
        article = self.article()
        self.click(article, times=2)
        stats = analytics.article_stats(article)
        self.assertEqual(stats['cta_clicks'], 2)
        self.assertEqual(stats['cta_click_rate'], 0.0)
        self.assertEqual(stats['read_rate'], 0.0)

    def test_repeat_views_do_not_raise_the_counts(self):
        article = self.article()
        for _ in range(5):
            self.view_and_read(article, 1)
        stats = analytics.article_stats(article)
        self.assertEqual((stats['views'], stats['reads']), (1, 1))
        self.assertEqual(stats['read_rate'], 1.0)

    def test_a_read_without_a_view_changes_nothing(self):
        article = self.article()
        analytics.record_read(article, visitor(), now=NOW)
        stats = analytics.article_stats(article)
        self.assertEqual((stats['views'], stats['reads']), (0, 0))

    def test_stats_are_for_one_article(self):
        first = self.article()
        second = self.article(title='My second article')
        self.add_views(first, views=2, reads=2)
        self.add_views(second, views=1)
        self.assertEqual(analytics.article_stats(first)['views'], 2)
        self.assertEqual(analytics.article_stats(second)['views'], 1)
        self.assertEqual(analytics.article_stats(second)['reads'], 0)


class AuthorWeeklyTests(AnalyticsCase):
    def test_an_author_with_no_traffic_gets_zeros_and_no_rows(self):
        self.article()
        self.assertEqual(analytics.author_weekly(self.author, now=NOW), {
            'days': 7, 'since': '2026-03-04', 'views': 0, 'reads': 0,
            'cta_clicks': 0, 'read_rate': 0.0, 'cta_click_rate': 0.0,
            'articles': []})

    def test_the_week_is_seven_days_ending_today(self):
        article = self.article()
        self.add_views(article, views=1, now=NOW - days(7))
        self.add_views(article, views=2, now=NOW - days(6))
        self.add_views(article, views=3, now=NOW)
        weekly = analytics.author_weekly(self.author, now=NOW)
        self.assertEqual(weekly['views'], 2 + 3)

    def test_activity_after_now_is_left_out(self):
        article = self.article()
        later = self.article(title='Later article')
        self.add_views(article, views=1, now=NOW)
        self.add_views(article, views=2, now=NOW + days(1))
        self.click(article, now=NOW)
        self.click(article, now=NOW + timedelta(seconds=1))
        self.add_views(later, views=3, now=NOW + days(1))
        weekly = analytics.author_weekly(self.author, now=NOW)
        self.assertEqual((weekly['views'], weekly['cta_clicks']), (1, 1))
        self.assertEqual([row['article_id'] for row in weekly['articles']],
                         [article.id])

    def test_a_click_counts_from_the_start_of_the_first_day(self):
        article = self.article()
        self.click(article, now=datetime(2026, 3, 3, 23, 59, 59))
        self.click(article, now=datetime(2026, 3, 4, 0, 0, 0))
        self.assertEqual(
            analytics.author_weekly(self.author, now=NOW)['cta_clicks'], 1)

    def test_the_totals_add_up_the_rows_and_the_rates_use_the_totals(self):
        first = self.article()
        second = self.article(title='My second article')
        self.add_views(first, views=3, reads=3)
        self.add_views(second, views=1)
        self.click(first, times=2)
        self.click(second)
        weekly = analytics.author_weekly(self.author, now=NOW)
        self.assertEqual(
            (weekly['views'], weekly['reads'], weekly['cta_clicks']),
            (4, 3, 3))
        self.assertEqual(weekly['read_rate'], 0.75)
        self.assertEqual(weekly['cta_click_rate'], 0.75)
        self.assertEqual(
            sum(row['views'] for row in weekly['articles']), weekly['views'])

    def test_each_row_names_its_article_and_has_its_own_figures(self):
        article = self.article(title='Row article')
        self.add_views(article, views=2, reads=1)
        self.click(article)
        row, = analytics.author_weekly(self.author, now=NOW)['articles']
        self.assertEqual(row, {
            'article_id': article.id, 'title': 'Row article',
            'slug': article.slug, 'author_id': self.author.id,
            'author': 'writer', 'views': 2, 'reads': 1, 'cta_clicks': 1,
            'read_rate': 0.5, 'cta_click_rate': 0.5})

    def test_the_busiest_article_comes_first_and_ties_go_by_age(self):
        quiet = self.article(title='Quiet article')
        busy = self.article(title='Busy article')
        tied = self.article(title='Tied article')
        self.add_views(quiet, views=1)
        self.add_views(busy, views=3)
        self.add_views(tied, views=1)
        rows = analytics.author_weekly(self.author, now=NOW)['articles']
        self.assertEqual([row['article_id'] for row in rows],
                         [busy.id, quiet.id, tied.id])

    def test_an_article_with_only_old_traffic_is_left_out(self):
        old = self.article(title='Old article')
        self.add_views(old, views=2, now=NOW - days(10))
        self.assertEqual(
            analytics.author_weekly(self.author, now=NOW)['articles'], [])

    def test_another_authors_articles_are_not_counted(self):
        mine = self.article()
        theirs = self.article(title='Their article', author=self.other)
        self.add_views(mine, views=1)
        self.add_views(theirs, views=5)
        weekly = analytics.author_weekly(self.author, now=NOW)
        self.assertEqual(weekly['views'], 1)
        self.assertEqual([row['article_id'] for row in weekly['articles']],
                         [mine.id])


class AdminTopTests(AnalyticsCase):
    def test_nothing_gives_empty_lists(self):
        self.article()
        self.assertEqual(analytics.admin_top(now=NOW), {
            'days': 30, 'since': '2026-02-09', 'articles': [],
            'cta_domains': []})

    def test_the_window_is_thirty_days_ending_today(self):
        article = self.article()
        self.add_views(article, views=1, now=NOW - days(30))
        self.add_views(article, views=2, now=NOW - days(29))
        self.click(article, now=datetime(2026, 2, 8, 23, 59, 59))
        self.click(article, now=datetime(2026, 2, 9, 0, 0, 0))
        row, = analytics.admin_top(now=NOW)['articles']
        self.assertEqual((row['views'], row['cta_clicks']), (2, 1))

    def test_articles_of_all_authors_rank_by_views_reads_then_clicks(self):
        a = self.article(title='A article')
        b = self.article(title='B article', author=self.other)
        c = self.article(title='C article')
        d = self.article(title='D article', author=self.other)
        self.add_views(a, views=2, reads=0)
        self.add_views(b, views=2, reads=1)
        self.add_views(c, views=3)
        self.add_views(d, views=2, reads=1)
        self.click(d)
        rows = analytics.admin_top(now=NOW)['articles']
        self.assertEqual([row['article_id'] for row in rows],
                         [c.id, d.id, b.id, a.id])
        self.assertEqual(rows[1]['author'], 'reader')

    def test_the_limit_caps_the_articles_and_the_domains(self):
        articles = [
            self.article(title='Article %d' % number,
                         url='https://d%d.example.com/x' % number)
            for number in range(3)]
        db.session.add_all(
            [CtaDomain(domain='d%d.example.com' % number)
             for number in range(3)])
        db.session.commit()
        for number, article in enumerate(articles):
            self.add_views(article, views=number + 1)
            self.click(article, times=number + 1)
        top = analytics.admin_top(2, now=NOW)
        self.assertEqual([row['article_id'] for row in top['articles']],
                         [articles[2].id, articles[1].id])
        self.assertEqual([row['domain'] for row in top['cta_domains']],
                         ['d2.example.com', 'd1.example.com'])
        self.assertEqual(len(analytics.admin_top(now=NOW)['articles']), 3)

    def add_published_articles(self, count):
        """`count` published articles with one view each, written straight to
        the tables: only the ranking and its limit are under test."""
        db.session.execute(sa.insert(Article), [
            {'author_id': self.author.id, 'title': 'Bulk %d' % number,
             'slug': 'bulk-%d' % number, 'status': 'published'}
            for number in range(count)])
        ids = db.session.scalars(sa.select(Article.id)).all()
        db.session.execute(sa.insert(ArticleView), [
            {'article_id': article_id, 'day': TODAY,
             'visitor_hash': 'hash-%d' % article_id} for article_id in ids])
        db.session.commit()

    def test_a_limit_below_one_is_one(self):
        first = self.article()
        second = self.article(title='My second article')
        self.add_views(first, views=2)
        self.add_views(second, views=1)
        self.click(first)
        self.click(second)
        for limit in (0, -3):
            with self.subTest(limit=limit):
                top = analytics.admin_top(limit, now=NOW)
                self.assertEqual([row['article_id'] for row in top['articles']],
                                 [first.id])
                self.assertEqual(len(top['cta_domains']), 1)

    def test_a_huge_limit_is_capped(self):
        self.add_published_articles(analytics.TOP_MAX + 5)
        top = analytics.admin_top(10 ** 6, now=NOW)
        self.assertEqual(len(top['articles']), 100)
        self.assertEqual(analytics.TOP_MAX, 100)

    def test_a_limit_that_is_not_a_number_is_twenty(self):
        self.add_published_articles(25)
        for limit in (None, 'many', '', [], {}, float('nan'),
                      float('inf')):
            with self.subTest(limit=limit):
                top = analytics.admin_top(limit, now=NOW)
                self.assertEqual(len(top['articles']), 20)

    def test_a_limit_given_as_text_or_a_fraction_is_read_as_a_whole_number(
            self):
        self.add_published_articles(25)
        for limit, expected in (('7', 7), (' 3 ', 3), (4.9, 4)):
            with self.subTest(limit=limit):
                top = analytics.admin_top(limit, now=NOW)
                self.assertEqual(len(top['articles']), expected)

    def test_the_limit_is_clamped_to_one_through_one_hundred(self):
        for limit, expected in ((10 ** 6, 100), (101, 100), (100, 100),
                                (50, 50), (1, 1), (0, 1), (-3, 1),
                                (None, 20), ('x', 20)):
            with self.subTest(limit=limit):
                self.assertEqual(analytics.clamp_limit(limit), expected)

    def test_the_default_limit_is_twenty(self):
        for number in range(21):
            self.add_views(self.article(title='Article %d' % number), views=1)
        self.assertEqual(len(analytics.admin_top(now=NOW)['articles']), 20)

    def test_clicks_roll_up_to_the_listed_domain_and_rank_by_count(self):
        db.session.add(CtaDomain(domain='partner.org'))
        db.session.commit()
        root = self.article(title='Root link', url='https://example.com/a')
        sub = self.article(title='Sub link', url='https://shop.example.com/b')
        partner = self.article(title='Partner link',
                               url='https://www.partner.org/c')
        self.click(root, times=1)
        self.click(sub, times=2)
        self.click(partner, times=2)
        self.assertEqual(analytics.admin_top(now=NOW)['cta_domains'], [
            {'domain': 'example.com', 'clicks': 3},
            {'domain': 'partner.org', 'clicks': 2}])

    def test_equal_domains_are_ordered_by_name(self):
        db.session.add(CtaDomain(domain='aaa.org'))
        db.session.commit()
        first = self.article(title='First link', url='https://aaa.org/x')
        second = self.article(title='Second link')
        self.click(second)
        self.click(first)
        domains = analytics.admin_top(now=NOW)['cta_domains']
        self.assertEqual([row['domain'] for row in domains],
                         ['aaa.org', 'example.com'])

    def test_the_longest_listed_domain_wins(self):
        db.session.add(CtaDomain(domain='shop.example.com'))
        db.session.commit()
        article = self.article(url='https://eu.shop.example.com/x')
        self.click(article)
        self.assertEqual(analytics.admin_top(now=NOW)['cta_domains'], [
            {'domain': 'shop.example.com', 'clicks': 1}])

    def test_a_domain_taken_off_the_list_shows_as_its_host(self):
        article = self.article(url='https://shop.example.com/x')
        self.click(article)
        db.session.execute(sa.delete(CtaDomain))
        db.session.commit()
        self.assertEqual(analytics.admin_top(now=NOW)['cta_domains'], [
            {'domain': 'shop.example.com', 'clicks': 1}])

    def test_clicks_on_a_removed_call_to_action_have_no_domain(self):
        article = self.article()
        self.click(article, times=2)
        service.update_article(self.author, article, cta=None)
        top = analytics.admin_top(now=NOW)
        self.assertEqual(top['cta_domains'], [])
        self.assertEqual(top['articles'][0]['cta_clicks'], 2)

    def test_old_clicks_are_left_out_of_the_domains(self):
        article = self.article()
        self.click(article, now=NOW - days(30))
        self.assertEqual(analytics.admin_top(now=NOW)['cta_domains'], [])

    def test_clicks_after_now_are_left_out_of_the_domains(self):
        article = self.article()
        self.click(article, now=NOW + timedelta(seconds=1))
        self.assertEqual(analytics.admin_top(now=NOW)['cta_domains'], [])
        self.click(article, now=NOW)
        self.assertEqual(analytics.admin_top(now=NOW)['cta_domains'], [
            {'domain': 'example.com', 'clicks': 1}])

    def test_the_host_is_read_up_to_the_path_query_or_fragment(self):
        links = ('https://example.com', 'https://example.com/a/b',
                 'https://example.com?x=1/2', 'https://example.com#top/1',
                 'https://example.com/a?x=1#top', 'HTTPS://Shop.Example.COM/A')
        for number, url in enumerate(links):
            self.click(self.article(title='Link %d' % number, url=url))
        self.assertEqual(analytics.admin_top(now=NOW)['cta_domains'], [
            {'domain': 'example.com', 'clicks': len(links)}])

    def test_links_on_one_host_reach_python_as_one_row(self):
        for number in range(3):
            self.click(self.article(title='Link %d' % number,
                                    url='https://example.com/page-%d' % number))
        with mock.patch.object(
                analytics, 'listed_domain',
                wraps=analytics.listed_domain) as listed:
            top = analytics.admin_top(now=NOW)
        self.assertEqual(top['cta_domains'], [
            {'domain': 'example.com', 'clicks': 3}])
        listed.assert_called_once()


if __name__ == '__main__':
    unittest.main(verbosity=2)
