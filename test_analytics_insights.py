#!/usr/bin/env python
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import re
import time
import unittest
from unittest import mock
from flask_login import login_user
from flask import render_template
import requests
import sqlalchemy as sa
from app import create_app, db, mail, usage
from app.analytics import AnalyticsError, insights
from app.creator import earnings
from app.models import (
    GeminiCall, InsightWeek, LedgerEntry, Post, RollupDay, RollupDirty,
    UsageCounter, User)
from app.payments import ledger
from config import Config

FAKE_KEY = 'test-gemini-key'
POST_TARGET = 'app.gemini.requests.post'
MONDAY = datetime(2026, 12, 7, 6, 30)
WEEK = earnings.week_label(MONDAY)
LAST_WEEK = date(2026, 11, 30)
WEEK_BEFORE = date(2026, 11, 23)
GOOD = 'Your posts were viewed 120 times last week.'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'


class NoKeyConfig(TestConfig):
    GEMINI_API_KEY = None


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


def upstream(text, status=200):
    response = mock.Mock(status_code=status)
    response.json.return_value = {
        'candidates': [{'content': {'parts': [{'text': text}]}}]}
    return response


def answering(*texts):
    return upstream(json.dumps({'insights': list(texts)}))


def wide(text):
    """`text` in full-width forms, which NFKC reads as the plain text."""
    return ''.join(chr(ord(char) + 0xFEE0) if '!' <= char <= '~' else char
                   for char in text)


def prompt_of(post):
    return post.call_args.kwargs['json']['contents'][0]['parts'][0]['text']


class InsightsCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice', is_creator=True)
        self.bob = self.add_user('bob', is_creator=True)
        self.carol = self.add_user('carol')
        db.session.commit()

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

    def add_day(self, creator, day, **numbers):
        db.session.add(RollupDay(creator_id=creator.id, day=day, **numbers))
        db.session.commit()

    def add_ledger(self, creator, moment, cents, kind=ledger.EARNING):
        """One row of the creator's ledger account at `moment` (UTC)."""
        number = db.session.scalar(
            sa.select(sa.func.count()).select_from(LedgerEntry))
        db.session.add(LedgerEntry(
            group_key='g%d' % number, account=ledger.user_account(creator.id),
            user_id=creator.id, type=kind, amount_cents=cents,
            balance_after=cents, idem_key='g%d:1' % number,
            created_at=moment))
        db.session.commit()

    def add_activity(self, creator=None):
        """Last week 120 views, 7 likes and 1250 cents earned (1400 and a
        fee of 150, in the ledger); the week before 80 views."""
        creator = creator or self.alice
        self.add_day(creator, LAST_WEEK + timedelta(days=2), post_views=70,
                     likes=7)
        self.add_day(creator, LAST_WEEK + timedelta(days=5), post_views=50)
        self.add_day(creator, WEEK_BEFORE + timedelta(days=1), post_views=80)
        moment = datetime(2026, 12, 2, 10, 0)
        self.add_ledger(creator, moment, 1400)
        self.add_ledger(creator, moment, -150, ledger.FEE)

    def run_job(self, answer=None, now=MONDAY, **kwargs):
        with mock.patch(POST_TARGET, return_value=answer or answering(GOOD)):
            return insights.insights_job(now, **kwargs)

    def row(self, creator=None, week=WEEK):
        return db.session.scalar(sa.select(InsightWeek).where(
            InsightWeek.creator_id == (creator or self.alice).id,
            InsightWeek.iso_week == week))

    def texts(self, creator=None, week=WEEK):
        return json.loads(self.row(creator, week).insights_json)

    def refusal(self, call, *args):
        with self.assertRaises(AnalyticsError) as caught:
            call(*args)
        with self.app.test_request_context():
            return caught.exception.status, str(caught.exception.message)


class DueTests(InsightsCase):
    def test_nothing_happens_on_any_other_day_than_monday(self):
        self.add_activity()
        for day in range(1, 7):
            with mock.patch(POST_TARGET) as post:
                counts = insights.insights_job(MONDAY + timedelta(days=day))
            self.assertEqual(counts['due'], 0)
            post.assert_not_called()
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(InsightWeek)), 0)

    def test_it_writes_one_row_per_creator_for_the_iso_week(self):
        self.add_activity()
        counts = self.run_job()
        self.assertEqual((counts['due'], counts['written']), (1, 2))
        self.assertEqual(WEEK, '2026-W50')
        self.assertEqual(self.row().status, 'ready')
        self.assertEqual(self.texts(), [GOOD])
        self.assertIsNone(self.row(self.carol))

    def test_a_rerun_writes_and_calls_nothing_again(self):
        self.add_activity()
        self.run_job()
        with mock.patch(POST_TARGET) as post:
            counts = insights.insights_job(MONDAY + timedelta(hours=5))
        post.assert_not_called()
        self.assertEqual(counts['written'], 0)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(InsightWeek)), 2)

    def test_a_row_that_a_second_runner_wrote_first_is_kept(self):
        self.add_activity()
        real = insights.write_week

        def second_runner(creator_id, zone, week, first, enabled, counts):
            other = InsightWeek(creator_id=creator_id, iso_week=week,
                                insights_json='["first"]')
            db.session.add(other)
            db.session.commit()
            return real(creator_id, zone, week, first, enabled, counts)

        with mock.patch.object(insights, 'write_week', second_runner):
            counts = self.run_job()
        self.assertEqual(counts['written'], 0)
        self.assertEqual(self.texts(), ['first'])

    def test_the_next_monday_is_another_week(self):
        self.add_activity()
        self.run_job()
        self.run_job(now=MONDAY + timedelta(days=7))
        self.assertEqual(
            sorted(row.iso_week for row in db.session.scalars(
                sa.select(InsightWeek).where(
                    InsightWeek.creator_id == self.alice.id))),
            ['2026-W50', '2026-W51'])

    def test_only_creators_who_are_not_bots_get_a_row(self):
        self.add_user('robot', is_creator=True, is_bot=True)
        db.session.commit()
        self.run_job()
        self.assertEqual(
            sorted(row.creator_id for row in db.session.scalars(
                sa.select(InsightWeek))),
            sorted([self.alice.id, self.bob.id]))

    def test_a_creator_whose_sunday_is_not_over_waits_for_a_later_run(self):
        samoa = self.add_user('samoa', is_creator=True,
                              timezone='Pacific/Pago_Pago')
        db.session.commit()
        counts = self.run_job()
        self.assertEqual(counts['waiting'], 1)
        self.assertIsNone(self.row(samoa))
        counts = self.run_job(now=MONDAY.replace(hour=12, minute=30))
        self.assertEqual(counts['written'], 1)
        self.assertEqual(self.row(samoa).status, 'ready')

    def test_a_run_stops_at_its_limit_and_the_next_one_goes_on(self):
        with mock.patch.object(insights, 'RUN_LIMIT', 1):
            counts = self.run_job()
        self.assertEqual((counts['written'], counts['deferred']), (1, 1))
        counts = self.run_job()
        self.assertEqual((counts['written'], counts['deferred']), (1, 0))

    def test_a_run_stops_at_its_time_budget(self):
        ticks = iter([0, 0])
        counts = self.run_job(
            clock=lambda: next(ticks, insights.RUN_SECONDS))
        self.assertEqual((counts['written'], counts['deferred']), (1, 1))

    def test_the_emails_share_the_budget_of_the_run(self):
        self.alice.email_insights = True
        db.session.commit()
        self.add_activity()
        ticks = iter([0, 0, 0])
        with mail.record_messages() as outbox:
            counts = self.run_job(
                clock=lambda: next(ticks, insights.RUN_SECONDS))
        self.assertEqual((counts['written'], counts['deferred']), (2, 0))
        self.assertEqual((counts['emailed'], len(outbox)), (0, 0))
        self.assertIsNone(self.row().emailed_at)
        with mail.record_messages() as outbox:
            counts = self.run_job(now=MONDAY + timedelta(hours=1))
        self.assertEqual((counts['emailed'], len(outbox)), (1, 1))

    def test_a_creator_who_fails_is_logged_and_the_run_goes_on(self):
        real = insights.week_figures

        def broken(creator_id, zone, first):
            if creator_id == self.alice.id:
                raise RuntimeError('secret detail')
            return real(creator_id, zone, first)

        with mock.patch.object(insights, 'week_figures', broken), \
                self.assertLogs(self.app.logger, 'ERROR') as logs:
            counts = self.run_job()
        self.assertEqual((counts['failed'], counts['written']), (1, 1))
        self.assertIsNone(self.row())
        self.assertIsNotNone(self.row(self.bob))
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('secret detail', logs.output[0])

    def mark_dirty(self, creator, day):
        db.session.add(RollupDirty(creator_id=creator.id, day=day))
        db.session.commit()

    def test_a_creator_whose_rollups_are_not_final_waits_for_the_rollup(self):
        self.add_activity()
        self.mark_dirty(self.alice, LAST_WEEK + timedelta(days=3))
        with mock.patch(POST_TARGET, return_value=answering(GOOD)) as post:
            counts = insights.insights_job(MONDAY)
        self.assertEqual((counts['waiting'], counts['written']), (1, 1))
        post.assert_not_called()
        self.assertIsNone(self.row())
        self.assertIsNotNone(self.row(self.bob))
        db.session.execute(sa.delete(RollupDirty))
        db.session.commit()
        counts = self.run_job(now=MONDAY + timedelta(hours=1))
        self.assertEqual((counts['waiting'], counts['written']), (0, 1))
        self.assertEqual(self.texts(), [GOOD])

    def test_only_the_fourteen_days_the_figures_read_hold_a_week_back(self):
        for day in (WEEK_BEFORE, LAST_WEEK + timedelta(days=6)):
            self.mark_dirty(self.alice, day)
            counts = self.run_job()
            self.assertEqual(counts['waiting'], 1, day)
            self.assertIsNone(self.row(), day)
            db.session.execute(sa.delete(RollupDirty))
            db.session.commit()
        for day in (WEEK_BEFORE - timedelta(days=1), MONDAY.date(),
                    LAST_WEEK + timedelta(days=60)):
            self.mark_dirty(self.alice, day)
            counts = self.run_job()
            self.assertEqual(counts['waiting'], 0, day)
            self.assertIsNotNone(self.row(), day)
            db.session.execute(sa.delete(RollupDirty))
            db.session.delete(self.row())
            db.session.commit()

    def test_another_creators_dirty_day_does_not_hold_a_creator_back(self):
        self.mark_dirty(self.bob, LAST_WEEK)
        counts = self.run_job()
        self.assertEqual((counts['waiting'], counts['written']), (1, 1))
        self.assertIsNotNone(self.row())
        self.assertIsNone(self.row(self.bob))

    def user_selects(self):
        """How many SELECTs from the user table one run makes."""
        found = []

        def watch(conn, cursor, statement, *args):
            if re.search(r'FROM\s+"?user"?\s', statement):
                found.append(statement)

        engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', watch)
        try:
            self.run_job()
        finally:
            sa.event.remove(engine, 'before_cursor_execute', watch)
        return len(found)

    def test_the_creators_are_read_once_per_page_not_once_each(self):
        few = self.user_selects()
        db.session.execute(sa.delete(InsightWeek))
        for number in range(5):
            self.add_user('more%d' % number, is_creator=True,
                          timezone='Asia/Tokyo')
        db.session.commit()
        self.assertEqual(self.user_selects(), few)


class PromptTests(InsightsCase):
    def prompt(self, activity=True):
        if activity:
            self.add_activity()
        db.session.add(Post(body='a secret post about unicorns',
                            user_id=self.alice.id))
        db.session.commit()
        with mock.patch(POST_TARGET, return_value=answering(GOOD)) as post:
            insights.insights_job(MONDAY)
        self.assertEqual(post.call_count, 1)
        return prompt_of(post)

    def test_the_prompt_carries_last_weeks_numbers(self):
        prompt = self.prompt()
        last, _, before = prompt.partition('The week before:')
        self.assertIn('- post views: 120', last)
        self.assertIn('- likes: 7', last)
        self.assertIn('- earnings in US dollars: 12.50', last)
        self.assertIn('- post views: 80', before)
        self.assertIn('- likes: 0', before)

    def test_the_prompt_has_no_name_and_no_post_text(self):
        prompt = self.prompt()
        for text in ('alice', 'bob', 'example.com', 'unicorns', 'secret'):
            self.assertNotIn(text, prompt)

    def test_no_transaction_is_held_while_the_call_is_out(self):
        self.add_activity()
        seen = []
        answers = [upstream('{"insights": "words"}'), answering(GOOD)]

        def post(*args, **kwargs):
            seen.append(db.session.in_transaction())
            return answers[len(seen) - 1]

        with mock.patch(POST_TARGET, side_effect=post):
            insights.insights_job(MONDAY)
        self.assertEqual(seen, [False, False])
        self.assertEqual(self.texts(), [GOOD])

    def test_earnings_are_counted_by_the_dashboards_function(self):
        self.add_activity()
        with mock.patch.object(
                insights, 'earned_between', wraps=insights.earned_between) \
                as earned:
            self.prompt(activity=False)
        spans = [call.args[:2] for call in earned.call_args_list][:2]
        self.assertEqual(spans, [
            (datetime(2026, 11, 30), datetime(2026, 12, 7)),
            (datetime(2026, 11, 23), datetime(2026, 11, 30))])

    def test_it_writes_one_gemini_call_row(self):
        self.prompt()
        row = db.session.scalar(sa.select(GeminiCall))
        self.assertEqual((row.feature, row.prompt_version, row.outcome,
                          row.user_id),
                         ('weekly_insights', 'p1', 'ok', self.alice.id))

    def test_a_creator_with_no_activity_costs_no_call(self):
        with mock.patch(POST_TARGET) as post:
            counts = insights.insights_job(MONDAY)
        post.assert_not_called()
        self.assertEqual(counts['written'], 2)
        self.assertEqual((self.row().status, self.texts()), ('ready', []))

    def test_the_week_before_alone_is_enough_to_ask(self):
        self.add_day(self.alice, WEEK_BEFORE, post_views=9)
        with mock.patch(POST_TARGET, return_value=answering()) as post:
            insights.insights_job(MONDAY)
        self.assertEqual(post.call_count, 1)

    def test_days_outside_the_two_weeks_are_not_counted(self):
        self.add_day(self.alice, LAST_WEEK - timedelta(days=15),
                     post_views=999)
        self.add_day(self.alice, LAST_WEEK + timedelta(days=7),
                     post_views=888)
        prompt = self.prompt()
        self.assertNotIn('999', prompt)
        self.assertNotIn('888', prompt)

    def test_earnings_come_from_the_ledger_and_not_from_the_rollup(self):
        self.add_activity()
        self.add_day(self.alice, LAST_WEEK, earnings_cents=999)
        moment = datetime(2026, 12, 3, 9, 0)
        self.add_ledger(self.alice, moment, -300, ledger.REFUND)
        self.add_ledger(self.alice, moment, -500, ledger.PAYOUT)
        self.add_ledger(self.alice, datetime(2026, 11, 29, 23, 59), 777)
        self.add_ledger(self.alice, datetime(2026, 12, 7, 0, 0), 888)
        self.add_ledger(self.bob, moment, 4000)
        with mock.patch(POST_TARGET, return_value=answering(GOOD)) as post:
            insights.insights_job(MONDAY)
        alice, bob = [
            call.kwargs['json']['contents'][0]['parts'][0]['text']
            for call in post.call_args_list]
        last, _, before = alice.partition('The week before:')
        self.assertIn('- earnings in US dollars: 12.50', last)
        self.assertIn('- earnings in US dollars: 7.77', before)
        self.assertNotIn('9.99', alice)
        self.assertIn('- earnings in US dollars: 40.00', bob)

    def test_a_week_is_cut_in_the_creators_own_days(self):
        tokyo = self.add_user('tokyo', is_creator=True, timezone='Asia/Tokyo')
        db.session.commit()
        self.add_day(tokyo, LAST_WEEK, post_views=1)
        for moment, cents in ((datetime(2026, 11, 29, 14, 59), 100),
                              (datetime(2026, 11, 29, 15, 0), 200),
                              (datetime(2026, 12, 6, 14, 59), 400),
                              (datetime(2026, 12, 6, 15, 0), 800)):
            self.add_ledger(tokyo, moment, cents)
        with mock.patch(POST_TARGET, return_value=answering(GOOD)) as post:
            insights.insights_job(MONDAY)
        last, _, before = prompt_of(post).partition('The week before:')
        self.assertIn('- earnings in US dollars: 6.00', last)
        self.assertIn('- earnings in US dollars: 1.00', before)

    def test_a_week_with_only_a_fee_shows_a_negative_amount(self):
        self.add_ledger(self.alice, datetime(2026, 12, 2, 10, 0), -150,
                        ledger.FEE)
        prompt = self.prompt(activity=False)
        self.assertIn('- earnings in US dollars: -1.50', prompt)

    def test_earnings_alone_are_activity_enough_to_ask(self):
        self.add_ledger(self.alice, datetime(2026, 12, 2, 10, 0), 500)
        with mock.patch(POST_TARGET, return_value=answering()) as post:
            insights.insights_job(MONDAY)
        self.assertEqual(post.call_count, 1)


class ValidationTests(InsightsCase):
    def setUp(self):
        super().setUp()
        self.add_activity()

    def kept(self, *texts):
        """What is stored for alice from an answer of `texts`, on a clean
        slate: no row yet and none of the day's calls spent."""
        db.session.execute(sa.delete(InsightWeek))
        db.session.execute(sa.delete(UsageCounter))
        db.session.commit()
        self.run_job(answering(*texts))
        return self.texts()

    def test_an_insight_with_an_invented_number_is_never_stored(self):
        kept = self.kept(GOOD, 'Views grew 50% on the week before.',
                         'You got 9 new followers.', 'Likes: 7.')
        self.assertEqual(kept, [GOOD, 'Likes: 7.'])

    def test_the_dropped_ones_are_counted(self):
        counts = self.run_job(
            answering(GOOD, 'You got 9 followers.', 'Up 50%.'))
        self.assertEqual(counts['dropped'], 2)

    def test_a_number_is_compared_by_value_not_by_spelling(self):
        self.add_day(self.alice, LAST_WEEK, post_views=1000)
        texts = ['Views: 1,120.', 'Views: 1120.0 in all.',
                 'Earnings were $12.50.', 'Likes were 7.00 in all.']
        self.assertEqual(self.kept(*texts), texts)

    def test_a_trailing_zero_and_a_leading_zero_are_the_same_number(self):
        texts = ['Earnings were 12.5.', 'Likes were 07.']
        self.assertEqual(self.kept(*texts), texts)

    def test_a_number_spelled_out_is_a_number_too(self):
        kept = self.kept('Twelve people visited.', 'Seven likes came in.',
                         'Twenty-five tips came in.',
                         'A great week with no surprises.')
        self.assertEqual(kept, ['Seven likes came in.',
                                'A great week with no surprises.'])

    def test_a_full_width_digit_is_read_as_the_digit(self):
        self.assertEqual(self.kept('Views reached \uff11\uff12\uff10.'),
                         ['Views reached \uff11\uff12\uff10.'])

    def test_a_full_width_invented_number_is_dropped(self):
        self.assertEqual(self.kept('Views reached \uff19\uff19.'), [])

    def test_a_percentage_is_dropped_even_when_its_digits_are_in_the_data(
            self):
        texts = ['That is 7% of the likes.', 'Likes are up 7 percent.',
                 'Likes are up 7 per cent.', 'Likes are up 7 Percent.',
                 'Likes are up 7\uff05.', 'A percentage of 7 likes.']
        self.assertEqual(self.kept(*texts), [])
        self.assertEqual(self.kept(GOOD), [GOOD])

    def test_a_number_with_k_m_b_or_x_after_it_is_dropped(self):
        texts = ['Views: 120k.', 'Views: 1.2M.', 'Views: 120 K.',
                 'Likes: 7x.', 'Likes: 7 x the week before.',
                 'Likes: 7\u00d7.', 'Views reached 120B.']
        self.assertEqual(self.kept(*texts), [])

    def test_a_multiple_a_fraction_or_a_size_in_words_is_dropped(self):
        texts = ['Views doubled to 120.', 'Views are double the 80 before.',
                 'Likes tripled to 7.', 'Views were twice 80.',
                 'Half of the 120 views came on one day.',
                 'Hundreds of views came in.', 'Thousands of views.',
                 'Views: ten thousand.', 'A dozen likes.',
                 'Likes were a quarter of 7.', 'Views: 120/80.',
                 'A twofold week for views.']
        self.assertEqual(self.kept(*texts), [])

    def test_digits_that_a_reader_would_group_otherwise_are_dropped(self):
        self.add_day(self.alice, LAST_WEEK, tips=12, link_clicks=34,
                     post_views=1000)
        texts = ['Tips and clicks were 12,34.', 'Views: 1,12.',
                 'Views: 1,20,0.', 'Views: 1 120.', "Views: 1'120.",
                 'Views: 1\u2009120.']
        self.assertEqual(self.kept(*texts), [])
        self.assertEqual(self.kept('Views: 1,120.', 'Tips: 12.'),
                         ['Views: 1,120.', 'Tips: 12.'])

    def test_a_number_must_be_a_figure_of_the_label_the_text_names(self):
        kept = self.kept(
            'Your posts were viewed 7 times.', 'You got 7 likes.',
            'You got 120 likes.', 'Likes were 7 and views were 120.',
            'Views rose from 80 to 120.', 'Earnings were $120.',
            'Tips: 120.', 'A good week with 120.', 'Up from 80 last week.')
        self.assertEqual(kept, ['You got 7 likes.',
                                'Likes were 7 and views were 120.',
                                'Views rose from 80 to 120.'])

    def test_a_sign_is_part_of_the_number(self):
        self.add_ledger(self.alice, datetime(2026, 12, 3, 9, 0), -2000,
                        ledger.FEE)
        texts = ['Earnings were -$7.50.', 'Earnings were \u2212$7.50.',
                 'Earnings were $-7.50.']
        self.assertEqual(self.kept(*texts), texts)
        self.assertEqual(self.kept('Earnings were $7.50.',
                                   'Earnings were 7.50 - 1.'), [])

    def test_a_link_an_address_or_a_handle_is_dropped(self):
        texts = ['See example.com for more views.', 'Mail me@x.org on views.',
                 'Thanks @alice for the 7 likes.', 'Views: 120 on t.co.',
                 'Read https://example.org/a about the views.',
                 'Visit www.example.net, 120 views.',
                 'Views: 120 on ftp://files.example.',
                 wide('http://a.b') + ' about views.',
                 'Views: 120 on example\uff0ecom.',
                 'Views: 120 at x\uff20y.org.']
        self.assertEqual(self.kept(*texts), [])
        self.assertEqual(self.kept('Views: 120. Likes: 7.'),
                         ['Views: 120. Likes: 7.'])

    def test_at_most_four_insights_are_kept(self):
        texts = ['Insight %s about views.' % word for word in
                 ('alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta')]
        self.assertEqual(self.kept(*texts), texts[:4])

    def test_an_insight_of_140_characters_stays_and_one_of_141_goes(self):
        fits = 'x' * 140
        self.assertEqual(self.kept(fits, 'y' * 141), [fits])

    def test_a_repeat_a_blank_and_a_control_character_are_dropped(self):
        self.assertEqual(
            self.kept(GOOD, GOOD.upper(), '   ', 'Bad \u202e text',
                      'Fine  text\non two lines'),
            [GOOD, 'Fine text on two lines'])

    def test_the_answer_may_be_a_bare_list(self):
        self.run_job(upstream(json.dumps([GOOD])))
        self.assertEqual(self.texts(), [GOOD])

    def test_a_fenced_answer_is_read(self):
        self.run_job(upstream('```json\n{"insights": ["Likes: 7."]}\n```'))
        self.assertEqual(self.texts(), ['Likes: 7.'])

    def test_an_answer_of_the_wrong_shape_is_asked_for_again_once(self):
        answers = [upstream('{"insights": "words"}'), answering(GOOD)]
        with mock.patch(POST_TARGET, side_effect=answers) as post:
            insights.insights_job(MONDAY)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.texts(), [GOOD])

    def test_an_answer_nothing_survives_is_ready_and_empty(self):
        self.assertEqual(self.kept('You got 9 followers.'), [])
        self.assertEqual(self.row().status, 'ready')


class UnavailableTests(InsightsCase):
    def calls_used(self):
        return usage.used(insights.FEATURE, self.alice.id, 'day')

    def test_an_answer_that_never_takes_the_shape_is_unavailable(self):
        self.add_activity()
        with mock.patch(POST_TARGET, return_value=upstream('not json')) \
                as post:
            counts = insights.insights_job(MONDAY)
        self.assertEqual(post.call_count, 2)
        self.assertEqual((self.row().status, self.texts()),
                         ('unavailable', []))
        self.assertEqual((counts['unavailable'], counts['retry']), (1, 0))
        with mock.patch(POST_TARGET, return_value=answering(GOOD)) as post:
            insights.insights_job(MONDAY + timedelta(hours=1))
        post.assert_not_called()

    def test_a_timeout_writes_no_row_and_the_next_run_asks_again(self):
        self.add_activity()
        with mock.patch(POST_TARGET, side_effect=requests.Timeout) as post:
            counts = insights.insights_job(MONDAY)
        self.assertEqual(post.call_count, 1)
        self.assertIsNone(self.row())
        self.assertEqual((counts['retry'], counts['unavailable']), (1, 0))
        self.run_job(now=MONDAY + timedelta(hours=1))
        self.assertEqual((self.row().status, self.texts()),
                         ('ready', [GOOD]))

    def test_an_http_error_writes_no_row_and_the_next_run_asks_again(self):
        self.add_activity()
        with mock.patch(POST_TARGET, return_value=upstream('boom', 500)):
            counts = insights.insights_job(MONDAY)
        self.assertIsNone(self.row())
        self.assertEqual(counts['retry'], 1)
        self.run_job(now=MONDAY + timedelta(hours=1))
        self.assertEqual(self.row().status, 'ready')

    def test_a_repair_that_times_out_is_asked_for_again_too(self):
        self.add_activity()
        answers = [upstream('{"insights": "words"}'), requests.Timeout()]
        with mock.patch(POST_TARGET, side_effect=answers):
            counts = insights.insights_job(MONDAY)
        self.assertIsNone(self.row())
        self.assertEqual(counts['retry'], 1)

    def test_the_other_creators_of_the_run_still_get_their_rows(self):
        self.add_activity()
        with mock.patch(POST_TARGET, side_effect=requests.Timeout):
            counts = insights.insights_job(MONDAY)
        self.assertEqual((counts['retry'], counts['written']), (1, 1))
        self.assertEqual(self.row(self.bob).status, 'ready')


class CallCapTests(InsightsCase):
    def setUp(self):
        super().setUp()
        self.add_activity()

    def used(self):
        return usage.used(insights.FEATURE, self.alice.id, 'day')

    def test_each_call_takes_one_of_the_days_two(self):
        self.run_job()
        self.assertEqual(self.used(), 1)
        self.assertEqual(usage.used(insights.FEATURE, self.bob.id, 'day'), 0)

    def test_the_repair_takes_the_second(self):
        answers = [upstream('{"insights": "words"}'), answering(GOOD)]
        with mock.patch(POST_TARGET, side_effect=answers):
            insights.insights_job(MONDAY)
        self.assertEqual(self.used(), 2)
        self.assertEqual(self.texts(), [GOOD])

    def test_no_third_call_goes_out_and_the_week_is_unavailable(self):
        for hour in (1, 2):
            with mock.patch(POST_TARGET, side_effect=requests.Timeout):
                counts = insights.insights_job(MONDAY + timedelta(hours=hour))
            self.assertEqual((counts['retry'], counts['unavailable']), (1, 0))
            self.assertIsNone(self.row())
        self.assertEqual(self.used(), 2)
        with mock.patch(POST_TARGET, return_value=answering(GOOD)) as post:
            counts = insights.insights_job(MONDAY + timedelta(hours=3))
        post.assert_not_called()
        self.assertEqual((self.row().status, self.texts()),
                         ('unavailable', []))
        self.assertEqual((counts['retry'], counts['unavailable']), (0, 1))
        self.assertEqual(self.used(), 2)

    def test_a_repair_with_no_call_left_makes_the_week_unavailable(self):
        self.assertTrue(usage.reserve(insights.FEATURE, self.alice.id, 2,
                                      'day'))
        answers = [upstream('{"insights": "words"}'), answering(GOOD)]
        with mock.patch(POST_TARGET, side_effect=answers) as post:
            counts = insights.insights_job(MONDAY)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.row().status, 'unavailable')
        self.assertEqual((counts['retry'], counts['unavailable']), (0, 1))

    def test_the_days_after_the_monday_do_nothing_for_that_creator(self):
        self.run_job(upstream('boom', 500))
        self.run_job(upstream('boom', 500), now=MONDAY + timedelta(hours=1))
        self.run_job(now=MONDAY + timedelta(hours=2))
        self.assertEqual(self.row().status, 'unavailable')
        for days in range(1, 7):
            with mock.patch(POST_TARGET) as post:
                counts = insights.insights_job(MONDAY + timedelta(days=days))
            post.assert_not_called()
            self.assertEqual(counts['due'], 0)
        self.assertEqual(
            (self.row().status, self.texts()), ('unavailable', []))
        self.assertEqual(insights.insights_of(self.alice)['status'],
                         'unavailable')

    def test_the_next_monday_has_its_calls_again(self):
        self.run_job(upstream('boom', 500))
        self.run_job(upstream('boom', 500), now=MONDAY + timedelta(hours=1))
        self.run_job(now=MONDAY + timedelta(hours=2))
        self.assertEqual(self.row().status, 'unavailable')
        next_monday = MONDAY + timedelta(days=7)
        with mock.patch('app.usage.utcnow', return_value=next_monday):
            self.run_job(now=next_monday)
        self.assertEqual(self.texts(week='2026-W51'), [GOOD])
        self.assertEqual(self.row().status, 'unavailable')

    def test_a_week_with_nothing_to_say_spends_no_call(self):
        db.session.execute(sa.delete(RollupDay))
        db.session.execute(sa.delete(LedgerEntry.__table__))
        db.session.commit()
        self.run_job()
        self.assertEqual(self.used(), 0)

    def test_the_cap_is_per_creator(self):
        self.add_activity(self.bob)
        usage.reserve(insights.FEATURE, self.alice.id, 2, 'day')
        usage.reserve(insights.FEATURE, self.alice.id, 2, 'day')
        counts = self.run_job()
        self.assertEqual((counts['unavailable'], counts['written']), (1, 1))
        self.assertEqual(self.row().status, 'unavailable')
        self.assertEqual(self.row(self.bob).status, 'ready')


class NoKeyTests(InsightsCase):
    config = NoKeyConfig

    def test_the_row_is_unavailable_and_nothing_is_sent(self):
        self.add_activity()
        with mock.patch(POST_TARGET) as post:
            insights.insights_job(MONDAY)
        post.assert_not_called()
        self.assertEqual((self.row().status, self.texts()),
                         ('unavailable', []))
        self.assertEqual(usage.used(insights.FEATURE, self.alice.id, 'day'),
                         0)

    def test_a_creator_with_no_activity_is_unavailable_too(self):
        counts = insights.insights_job(MONDAY)
        self.assertEqual(counts['unavailable'], 2)
        self.assertEqual(self.row().status, 'unavailable')

    def test_the_card_says_unavailable_with_and_without_a_row(self):
        self.assertEqual(insights.insights_of(self.alice)['status'],
                         'unavailable')
        insights.insights_job(MONDAY)
        self.assertEqual(insights.insights_of(self.alice)['status'],
                         'unavailable')


class EmailTests(InsightsCase):
    def setUp(self):
        super().setUp()
        self.add_activity()
        self.add_activity(self.bob)

    def job(self, now=MONDAY, answer=None):
        with mail.record_messages() as outbox:
            counts = self.run_job(answer, now=now)
        return counts, outbox

    def test_the_email_is_off_by_default_and_nothing_is_sent(self):
        self.assertFalse(self.alice.email_insights)
        counts, outbox = self.job()
        self.assertEqual((counts['emailed'], len(outbox)), (0, 0))
        self.assertIsNone(self.row().emailed_at)

    def test_it_is_sent_once_to_a_creator_who_turned_it_on(self):
        self.alice.email_insights = True
        db.session.commit()
        counts, outbox = self.job()
        self.assertEqual(counts['emailed'], 1)
        self.assertEqual([message.recipients for message in outbox],
                         [['alice@example.com']])
        message = outbox[0]
        self.assertIn(GOOD, message.body)
        self.assertIn(GOOD, message.html)
        self.assertIn('/creator/analytics', message.body)
        self.assertIsNotNone(self.row().emailed_at)
        counts, outbox = self.job(now=MONDAY + timedelta(hours=3))
        self.assertEqual((counts['emailed'], len(outbox)), (0, 0))

    def test_turning_it_on_later_the_same_monday_sends_it(self):
        self.job()
        self.alice.email_insights = True
        db.session.commit()
        counts, outbox = self.job(now=MONDAY + timedelta(hours=4))
        self.assertEqual((counts['emailed'], len(outbox)), (1, 1))

    def test_no_email_for_a_week_without_insights(self):
        self.alice.email_insights = True
        db.session.commit()
        counts, outbox = self.job(answer=answering('You got 9 followers.'))
        self.assertEqual((counts['emailed'], len(outbox)), (0, 0))

    def test_a_failed_send_is_tried_again_by_the_next_run(self):
        self.alice.email_insights = True
        db.session.commit()
        with mock.patch.object(
                insights, 'send_email', side_effect=OSError('smtp secret')), \
                self.assertLogs(self.app.logger, 'WARNING') as logs:
            counts, _ = self.job()
        self.assertEqual((counts['emailed'], counts['email_failed']), (0, 1))
        self.assertIsNone(self.row().emailed_at)
        self.assertIn('OSError', logs.output[0])
        self.assertNotIn('smtp secret', logs.output[0])
        self.assertNotIn('alice@example.com', logs.output[0])
        counts, outbox = self.job(now=MONDAY + timedelta(hours=1))
        self.assertEqual((counts['emailed'], len(outbox)), (1, 1))

    def test_a_claimed_send_is_not_made_again(self):
        self.alice.email_insights = True
        db.session.commit()
        self.job(answer=answering(GOOD))
        self.assertIsNone(insights.send_one(self.row().id, MONDAY))

    def test_an_opt_out_after_the_candidates_were_read_sends_nothing(self):
        self.run_job()
        row_id = self.row().id
        self.assertFalse(self.alice.email_insights)
        with mail.record_messages() as outbox, mock.patch.object(
                insights, 'email_candidates', return_value=[row_id]):
            counts = {'emailed': 0, 'email_failed': 0}
            insights.send_emails(WEEK, MONDAY, time.monotonic,
                                 time.monotonic() + 60, counts)
        self.assertEqual((counts['emailed'], len(outbox)), (0, 0))
        self.assertIsNone(self.row().emailed_at)

    def test_a_creator_who_stopped_being_one_after_the_read_gets_nothing(
            self):
        self.run_job()
        self.alice.email_insights = True
        self.alice.is_creator = False
        db.session.commit()
        with mail.record_messages() as outbox:
            outcome = insights.send_one(self.row().id, MONDAY)
        self.assertIsNone(outcome)
        self.assertEqual(len(outbox), 0)
        self.assertIsNone(self.row().emailed_at)

    def test_a_claim_is_given_back_only_by_the_runner_that_took_it(self):
        self.run_job()
        self.alice.email_insights = True
        db.session.commit()
        row_id = self.row().id
        self.assertTrue(insights.claim_email(row_id, MONDAY))
        self.assertFalse(insights.claim_email(row_id, MONDAY))
        insights.release_email(row_id, MONDAY + timedelta(hours=1))
        self.assertEqual(self.row().emailed_at, MONDAY)
        insights.release_email(row_id, MONDAY)
        self.assertIsNone(self.row().emailed_at)

    def test_a_creator_who_is_no_longer_one_gets_no_email(self):
        self.run_job()
        self.alice.email_insights = True
        self.alice.is_creator = False
        db.session.commit()
        with mail.record_messages() as outbox:
            insights.insights_job(MONDAY + timedelta(hours=1))
        self.assertEqual(len(outbox), 0)


class CardTests(InsightsCase):
    def test_a_creator_with_no_row_waits_for_monday(self):
        self.assertEqual(
            insights.insights_of(self.alice),
            {'week': None, 'status': 'none', 'insights': [],
             'email_enabled': False})

    def test_the_card_is_the_newest_row(self):
        for week, texts in (('2026-W49', ['older']), ('2026-W50', ['newer'])):
            db.session.add(InsightWeek(
                creator_id=self.alice.id, iso_week=week,
                insights_json=json.dumps(texts)))
        db.session.commit()
        card = insights.insights_of(self.alice)
        self.assertEqual((card['week'], card['status'], card['insights']),
                         ('2026-W50', 'ready', ['newer']))

    def test_a_row_that_cannot_be_read_is_unavailable(self):
        for stored in ('not json', '{"a": 1}', '[1, 2]'):
            row = db.session.scalar(sa.select(InsightWeek)) or InsightWeek(
                creator_id=self.alice.id, iso_week=WEEK)
            row.insights_json = stored
            db.session.add(row)
            db.session.commit()
            self.assertEqual(insights.insights_of(self.alice)['status'],
                             'unavailable', stored)

    def test_stored_insights_still_show_when_the_key_is_gone(self):
        db.session.add(InsightWeek(creator_id=self.alice.id, iso_week=WEEK,
                                   insights_json=json.dumps([GOOD])))
        db.session.commit()
        self.app.config['GEMINI_API_KEY'] = None
        card = insights.insights_of(self.alice)
        self.assertEqual((card['status'], card['insights']),
                         ('ready', [GOOD]))

    def test_the_email_switch_is_a_real_boolean_or_a_400(self):
        self.assertTrue(insights.set_email(self.alice, True))
        self.assertTrue(self.alice.email_insights)
        self.assertFalse(insights.set_email(self.alice, False))
        for value in ('yes', 1, 0, None, [], 'true'):
            status, message = self.refusal(insights.set_email, self.alice,
                                           value)
            self.assertEqual(
                (status, message), (400, 'enabled must be true or false.'))
        self.assertFalse(self.alice.email_insights)


class NumberTests(unittest.TestCase):
    def numbers(self, text):
        return insights.numbers_in(text)

    def test_digits_with_their_formatting(self):
        self.assertEqual(
            self.numbers('1,234 and 12.0 and 7% and $3.50 and 1234'),
            {Decimal(1234), Decimal(12), Decimal(7), Decimal('3.5')})

    def test_a_thousands_separator_is_read_as_one_number(self):
        self.assertEqual(self.numbers('1,234 and 12,345,678.9'),
                         {Decimal(1234), Decimal('12345678.9')})

    def test_digits_a_reader_groups_differently_are_unreadable(self):
        for text in ('12,5', '12,34', '1,23,456', '1,2345', '0,5', '5,6,7',
                     '1 234', "1'234", '1\u2019234', '12 345 678'):
            with self.assertRaises(insights.UnreadableNumber, msg=text):
                self.numbers(text)

    def test_a_list_of_numbers_is_not_a_grouped_number(self):
        self.assertEqual(self.numbers('7, 120 and 1 20'),
                         {Decimal(7), Decimal(120), Decimal(1), Decimal(20)})

    def test_a_minus_sign_is_part_of_the_number_a_hyphen_is_not(self):
        self.assertEqual(
            self.numbers('-$1.50 and $-2 and \u22123 and 7-10 and x-4'),
            {Decimal('-1.5'), Decimal(-2), Decimal(-3), Decimal(7),
             Decimal(10), Decimal(4)})

    def test_words(self):
        self.assertEqual(self.numbers('Twenty-five and seventeen'),
                         {Decimal(25), Decimal(17)})
        self.assertEqual(self.numbers('forty one'), {Decimal(41)})
        self.assertEqual(self.numbers('someone, anyone, tenth'), set())
        self.assertEqual(self.numbers('a hundred, a dozen, a million'), set())

    def test_no_number(self):
        self.assertEqual(self.numbers('A calm week.'), set())

    def test_the_wrong_shapes_of_an_answer_are_refused(self):
        check = insights.validator({'likes': {Decimal(1)}})
        for answer in ({'insights': 'x'}, {'insights': {'a': 1}}, 'x', 3,
                       None, {'other': []}, {'insights': ['ok', 5]}):
            with self.assertRaises(ValueError, msg=repr(answer)):
                check(answer)
        self.assertEqual(check({'insights': []}), ([], 0))
        self.assertEqual(check(['Likes: 1.']), (['Likes: 1.'], 0))
        self.assertEqual(check(['Up 1.']), ([], 1))


class DollarsTests(unittest.TestCase):
    def test_cents_are_written_as_dollars_and_cents(self):
        for cents, text in ((1250, '12.50'), (0, '0.00'), (5, '0.05'),
                            (100, '1.00'), (123456, '1234.56')):
            self.assertEqual(insights.dollars(cents), text)

    def test_a_negative_amount_keeps_its_sign_and_its_cents(self):
        for cents, text in ((-150, '-1.50'), (-5, '-0.05'), (-100, '-1.00'),
                            (-123456, '-1234.56')):
            self.assertEqual(insights.dollars(cents), text)


FIGURES = insights.input_numbers(
    {'post views': '120', 'profile visits': '3', 'likes': '7',
     'link clicks': '0', 'tips': '0', 'new subscribers': '2',
     'followers gained': '5', 'followers lost': '1',
     insights.EARNINGS_LABEL: '12.50'},
    {'post views': '80', 'profile visits': '0', 'likes': '0',
     'link clicks': '0', 'tips': '0', 'new subscribers': '0',
     'followers gained': '0', 'followers lost': '0',
     insights.EARNINGS_LABEL: '-1.50'})


class GroundedTests(unittest.TestCase):
    def grounded(self, *texts):
        return [text for text in texts
                if insights.is_grounded(text, FIGURES)]

    def test_a_text_with_no_number_is_grounded(self):
        self.assertEqual(self.grounded('A calm week.', 'Views were steady.'),
                         ['A calm week.', 'Views were steady.'])

    def test_a_number_is_grounded_in_the_label_it_sits_with(self):
        texts = ['Views: 120.', 'Views fell from 120 to 80.',
                 'You got 7 likes.', 'Likes: 0.', 'Earnings: $12.50.',
                 'Earnings were -$1.50 the week before.',
                 'You had 5 new followers and lost 1.',
                 '2 new subscribers joined.', '3 people visited your profile.',
                 'Views were 120 and likes were 7.']
        self.assertEqual(self.grounded(*texts), texts)

    def test_a_number_of_another_label_is_not(self):
        texts = ['Views: 7.', 'You got 120 likes.', 'Likes: 5.',
                 'Earnings were $120.', 'Subscribers: 3.', 'Tips: 7.',
                 'Followers lost: 120.']
        self.assertEqual(self.grounded(*texts), [])

    def test_a_number_that_names_no_label_is_not_grounded(self):
        self.assertEqual(self.grounded('A good week with 120.', 'Up 7.',
                                       'Up from 80 last week.'), [])

    def test_a_number_in_no_week_is_not_grounded(self):
        self.assertEqual(self.grounded('Views: 121.', 'Likes: 6.',
                                       'Earnings: $12.51.'), [])

    def test_a_percentage_is_not_grounded_whatever_its_digits(self):
        texts = ['Views up 7%.', 'Views up 7 %.', 'Views up 7 percent.',
                 'Views up 7 per cent.', 'Views up 7 PERCENT.',
                 'Views up 7\uff05.', 'Views up 7\u066a.',
                 'Views up 7 pct.', 'A percentage of views.']
        self.assertEqual(self.grounded(*texts), [])

    def test_k_m_b_and_x_after_a_number_are_not_grounded(self):
        texts = ['Views: 120k.', 'Views: 120K.', 'Views: 120 k.',
                 'Views: 1.2M.', 'Views: 120B.', 'Views: 80x.',
                 'Views: 2x.', 'Views: 2\u00d7.', 'Views: 120bn.']
        self.assertEqual(self.grounded(*texts), [])

    def test_a_word_that_is_not_a_number_to_a_unit_is_left_alone(self):
        texts = ['Views: 120 in a week.',
                 'Likes: 7 more than the month before.',
                 'Views: 120 with maximum reach.', 'Views: 120 box.']
        self.assertEqual(self.grounded(*texts), texts)

    def test_a_multiple_a_fraction_or_a_size_in_words_is_not_grounded(self):
        texts = ['Views doubled.', 'Views are double.', 'Likes tripled.',
                 'Views were triple what they were.', 'Views twice as high.',
                 'Views fell by half.', 'Views halved.', 'Views thrice.',
                 'A quarter of views.', 'A third of likes.',
                 'Views: hundreds.', 'Views: thousands.', 'Views: millions.',
                 'Views: a dozen.', 'Views: 120/80.', 'Views: 1\u20442.',
                 'A twofold rise in views.', 'Views quadrupled.']
        self.assertEqual(self.grounded(*texts), [])

    def test_numbers_are_read_after_nfkc(self):
        self.assertEqual(
            self.grounded('Views: \uff11\uff12\uff10.',
                          'Views: \uff19\uff19.', 'Likes: \u2077.'),
            ['Views: \uff11\uff12\uff10.', 'Likes: \u2077.'])

    def test_a_label_is_read_whatever_its_case_or_ending(self):
        self.assertEqual(
            self.grounded('VIEWS: 120.', 'Viewed 120 times.',
                          'Visitors: 3.', 'You were tipped 0 times.',
                          'Clicks: 0.'),
            ['VIEWS: 120.', 'Viewed 120 times.', 'Visitors: 3.',
             'You were tipped 0 times.', 'Clicks: 0.'])


class AddressTests(unittest.TestCase):
    def test_a_link_an_address_or_a_handle_is_found(self):
        for text in ('See example.com.', 'Mail a@b.org.', 'Thanks @alice.',
                     'https://example.com', 'go to www.example.com',
                     'ftp://x.y', 'Visit t.co now', 'Try sub.example.io/x',
                     wide('http://a.b'), 'example\uff0ecom', 'x\uff20y.org',
                     'ex\u200bample.com'):
            self.assertTrue(insights.has_address(text), text)

    def test_ordinary_sentences_are_not_addresses(self):
        for text in ('Views: 120. Likes: 7.', 'Earnings were $12.50.',
                     'A calm week, e.g. no tips.', 'Posts, views and likes.',
                     'Up from 80. Next week.'):
            self.assertFalse(insights.has_address(text), text)

    def test_clean_insight_drops_an_address_and_keeps_the_line(self):
        self.assertIsNone(insights.clean_insight('See example.com.'))
        self.assertIsNone(insights.clean_insight('Thanks @alice.'))
        self.assertEqual(insights.clean_insight(' Views:\n 120. '),
                         'Views: 120.')


class ApiCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.client = self.app.test_client()
        self.ids, self.tokens = {}, {}
        with self.app.app_context():
            db.create_all()
            for name, creator in (('alice', True), ('bob', False)):
                db.session.add(User(
                    username=name, email=name + '@example.com',
                    is_creator=creator))
            db.session.commit()
            for user in db.session.scalars(sa.select(User)):
                self.ids[user.username] = user.id
                self.tokens[user.username] = user.get_token()
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def send(self, method, url, user='alice', **kwargs):
        headers = {}
        if user is not None:
            headers['Authorization'] = 'Bearer ' + self.tokens[user]
        return getattr(self.client, method)(url, headers=headers, **kwargs)

    def add_row(self, **fields):
        with self.app.app_context():
            db.session.add(InsightWeek(
                creator_id=self.ids['alice'], iso_week=WEEK, **fields))
            db.session.commit()

    def alice_switch(self):
        with self.app.app_context():
            return db.session.get(User, self.ids['alice']).email_insights


class InsightsApiTests(ApiCase):
    def test_a_creator_with_no_row_gets_none(self):
        response = self.send('get', '/api/me/insights')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'week': None, 'status': 'none', 'insights': [],
            'email_enabled': False})

    def test_the_stored_insights_come_back(self):
        self.add_row(insights_json=json.dumps([GOOD, 'Likes: 7.']))
        self.assertEqual(self.send('get', '/api/me/insights').get_json(), {
            'week': WEEK, 'status': 'ready', 'insights': [GOOD, 'Likes: 7.'],
            'email_enabled': False})

    def test_an_unavailable_week_says_so(self):
        self.add_row(status='unavailable')
        card = self.send('get', '/api/me/insights').get_json()
        self.assertEqual((card['status'], card['insights']),
                         ('unavailable', []))

    def test_it_needs_a_token_and_creator_mode(self):
        for method, url in (('get', '/api/me/insights'),
                            ('put', '/api/me/insights/email')):
            self.assertEqual(
                self.send(method, url, None, json={'enabled': True})
                .status_code, 401, url)
            self.assertEqual(
                self.send(method, url, 'bob', json={'enabled': True})
                .status_code, 403, url)

    def test_the_email_is_switched_on_and_off(self):
        response = self.send('put', '/api/me/insights/email',
                             json={'enabled': True})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['email_enabled'])
        self.assertTrue(self.alice_switch())
        response = self.send('put', '/api/me/insights/email',
                             json={'enabled': False})
        self.assertFalse(response.get_json()['email_enabled'])
        self.assertFalse(self.alice_switch())

    def test_a_body_that_is_not_enabled_true_or_false_is_a_400(self):
        for body in ({'enabled': 'yes'}, {'enabled': 1}, {'enabled': None},
                     {}, {'enabled': True, 'extra': 1}, [True], 'true'):
            response = self.send('put', '/api/me/insights/email', json=body)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn('error', response.get_json())
        response = self.send('put', '/api/me/insights/email', data='x')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.alice_switch())

    def test_a_body_that_is_not_the_right_object_says_why(self):
        shape = 'Send a JSON object with enabled.'
        for body, message in (([True], 'the body must be a JSON object'),
                              ({}, shape),
                              ({'enabled': True, 'extra': 1}, shape)):
            response = self.send('put', '/api/me/insights/email', json=body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json()['message'], message, body)

    def test_the_message_of_a_400_is_read_inside_the_request(self):
        response = self.send('put', '/api/me/insights/email',
                             json={'enabled': 'yes'})
        self.assertEqual(response.get_json()['message'],
                         'enabled must be true or false.')


class InsightsApiNoKeyTests(ApiCase):
    config = NoKeyConfig

    def test_the_card_is_unavailable_with_no_key(self):
        card = self.send('get', '/api/me/insights').get_json()
        self.assertEqual((card['status'], card['insights']),
                         ('unavailable', []))


class BoxCase(ApiCase):
    def sign_in(self, username='alice'):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def setUp(self):
        super().setUp()
        with self.app.app_context():
            for user in db.session.scalars(sa.select(User)):
                user.set_password('cat')
            db.session.commit()

    def box(self):
        """The fragment as the dashboard includes it, for alice."""
        with self.app.test_request_context('/creator/analytics'):
            login_user(db.session.get(User, self.ids['alice']))
            return render_template('creator_analytics/_insights.html')


class BoxTests(BoxCase):
    def test_the_insights_are_listed(self):
        self.add_row(insights_json=json.dumps([GOOD, 'Likes: 7.']))
        html = self.box()
        self.assertEqual(
            html.count('data-testid="insights-item-%s"' % WEEK), 2)
        self.assertIn('data-testid="insights-list-%s"' % WEEK, html)
        self.assertNotIn('data-testid="insights-item"', html)
        self.assertIn(GOOD, html)
        self.assertIn(WEEK, html)
        self.assertNotIn('Insights unavailable', html)

    def test_an_insight_is_escaped(self):
        self.add_row(insights_json=json.dumps(['<b>Likes: 7.</b>']))
        html = self.box()
        self.assertNotIn('<b>Likes', html)
        self.assertIn('&lt;b&gt;Likes', html)

    def test_an_unavailable_week_says_insights_unavailable(self):
        self.add_row(status='unavailable')
        html = self.box()
        self.assertIn('data-testid="insights-unavailable"', html)
        self.assertIn('Insights unavailable', html)

    def test_a_week_with_nothing_to_report_says_so(self):
        self.add_row()
        self.assertIn('data-testid="insights-empty"', self.box())

    def test_before_the_first_monday_it_says_when_they_come(self):
        self.assertIn('data-testid="insights-pending"', self.box())

    def test_a_card_that_cannot_be_read_is_unavailable_and_does_not_raise(
            self):
        with mock.patch.object(insights, 'insights_of',
                               side_effect=RuntimeError('db detail')), \
                self.assertLogs(self.app.logger, 'WARNING') as logs:
            html = self.box()
        self.assertIn('Insights unavailable', html)
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('db detail', logs.output[0])

    def test_the_email_box_shows_the_switch(self):
        self.assertNotIn(' checked', self.box())
        self.send('put', '/api/me/insights/email', json={'enabled': True})
        self.assertIn(' checked', self.box())


class BoxWeekTests(BoxCase):
    def test_the_testids_follow_the_week_not_the_position(self):
        for week, text in (('2026-W49', 'Older: 7.'), ('2026-W50', GOOD)):
            self.add_row_for(week, [text, text + ' Again.'])
        html = self.box()
        self.assertIn('insights-item-2026-W50', html)
        self.assertNotIn('insights-item-2026-W49', html)
        self.assertNotRegex(html, r'data-testid="insights-[a-z-]*-\d+"')

    def add_row_for(self, week, texts):
        with self.app.app_context():
            db.session.add(InsightWeek(
                creator_id=self.ids['alice'], iso_week=week,
                insights_json=json.dumps(texts)))
            db.session.commit()


class BoxNoKeyTests(BoxCase):
    config = NoKeyConfig

    def test_the_box_says_unavailable_with_no_key(self):
        html = self.box()
        self.assertIn('data-testid="insights-unavailable"', html)
        self.assertIn('Insights unavailable', html)


class EmailFormTests(BoxCase):
    url = '/creator/analytics/insights/email'

    def test_the_form_turns_the_email_on_and_unticking_turns_it_off(self):
        client = self.sign_in()
        response = client.post(self.url, data={'email': 'y'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/creator/analytics'))
        self.assertTrue(self.alice_switch())
        client.post(self.url, data={})
        self.assertFalse(self.alice_switch())

    def test_a_user_who_is_not_a_creator_is_refused(self):
        client = self.sign_in('bob')
        self.assertEqual(client.post(self.url, data={'email': 'y'})
                         .status_code, 403)

    def test_someone_not_signed_in_is_sent_to_the_sign_in_page(self):
        response = self.app.test_client().post(self.url, data={'email': 'y'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response.headers['Location'])
        self.assertFalse(self.alice_switch())


class EmailFormCsrfTests(BoxCase):
    config = CsrfConfig
    EXPIRED = 'The form has expired. Reload the page and try again.'

    def sign_in_with_token(self):
        client = self.app.test_client()
        html = client.get('/auth/login').get_data(as_text=True)
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                          html).group(1)
        response = client.post('/auth/login', data={
            'username': 'alice', 'password': 'cat', 'csrf_token': token})
        self.assertEqual(response.status_code, 302)
        return client

    def flashed(self, client):
        with client.session_transaction() as session:
            return [message for _, message in session.get('_flashes', [])]

    def test_a_post_without_a_token_is_refused_and_changes_nothing(self):
        client = self.sign_in_with_token()
        response = client.post(EmailFormTests.url, data={'email': 'y'})
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 400)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn(self.EXPIRED, html)
        self.assertNotIn('Location', response.headers)
        self.assertFalse(self.alice_switch())
        self.assertEqual(self.flashed(client), [])

    def test_a_post_with_a_wrong_token_is_refused_too(self):
        client = self.sign_in_with_token()
        response = client.post(
            EmailFormTests.url,
            data={'email': 'y', 'csrf_token': 'not-a-token'})
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 400)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn(self.EXPIRED, html)
        self.assertFalse(self.alice_switch())
        self.assertEqual(self.flashed(client), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
