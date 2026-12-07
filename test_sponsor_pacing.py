#!/usr/bin/env python
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from flask import g
from sqlalchemy.orm import Session
from app import create_app, db
from app.main import creator_hooks
from app.models import (
    AnalyticsEvent, Bookmark, Campaign, JobRun, LedgerAccount, LedgerEntry,
    MutedTerm, Offer, PacingSlot, Post, PostTag, PromotedView, Tag, User,
    UserBlock, UserMute, UserTopic)
from app.moderation import utcnow
from app.payments import errors, ledger
from app.sponsor import SponsorError, campaigns, pacing, promote, stats
from config import Config

BIG_ID = 2 ** 63

# The day of every test, far enough ahead that no campaign of it is in the
# past, and fixed: a day taken from the real clock would change under a test
# that runs across 00:00 UTC.
DAY = date(2099, 6, 10)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class Unprintable:
    """A message that fails the test if anything turns it into text."""

    def __str__(self):
        raise AssertionError('a lazy message was turned into text')


class FakeClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self):
        self.seconds = 0.0

    def __call__(self):
        return self.seconds


class PacingCase(unittest.TestCase):
    """The services and the pages against in-memory SQLite, in one app
    context. The clock is injected: `at` is a moment of the test's day, DAY."""

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.today = DAY
        self.funded = 0
        self.brand = self.add_user('brandy', brand_status='approved',
                                   brand_name='Brandy')
        self.rival = self.add_user('rival', brand_status='approved',
                                   brand_name='Rival')
        self.cora = self.add_user('cora', is_creator=True)
        self.fan = self.add_user('fan')
        self.follow_topics(self.fan, 'fashion')
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def at(self, hour, minute=0, days=0):
        return datetime.combine(self.today + timedelta(days=days),
                                time(hour, minute))

    def add_user(self, name, **fields):
        user = User(username=name, email=f'{name}@example.com', **fields)
        db.session.add(user)
        db.session.flush()
        return user

    def follow_topics(self, user, *names):
        for name in names:
            db.session.add(UserTopic(user_id=user.id, topic=name))
        db.session.flush()

    def fund(self, brand, cents):
        self.funded += 1
        ledger.post_topup('seed:%d:%d' % (brand.id, self.funded), brand.id,
                          cents)
        db.session.commit()

    def campaign_body(self, **fields):
        body = {
            'name': 'Spring launch', 'brief': 'Show our new shoes.',
            'topics': ['fashion'], 'budget_cents': 20000,
            'daily_cap_cents': 5000, 'starts_on': self.today.isoformat(),
            'ends_on': (self.today + timedelta(days=30)).isoformat(),
            'required_words': ['shoes']}
        body.update(fields)
        return body

    def launch(self, brand=None, **fields):
        """A running campaign of `brand`, funded to the exact budget."""
        brand = brand or self.brand
        body = self.campaign_body(**fields)
        self.fund(brand, body['budget_cents'])
        campaign = campaigns.create(brand, body)
        campaigns.launch_campaign(brand, campaign.id, now=self.at(9))
        db.session.commit()
        return campaign.id

    def sponsor(self, campaign_id, creator=None, status='posted', rate=1000,
                settled=True, **fields):
        """A sponsored post of the campaign. The offer is settled by default
        (as if the creator were paid), so it owes nothing."""
        campaign = db.session.get(Campaign, campaign_id)
        creator = creator or self.cora
        offer = Offer(
            campaign_id=campaign_id, brand_id=campaign.brand_id,
            creator_id=creator.id, rate_cents=rate, status=status,
            expires_at=utcnow() + timedelta(days=3),
            settled_at=utcnow() if settled else None)
        db.session.add(offer)
        db.session.flush()
        post = Post(body='Try our new shoes', user_id=creator.id,
                    sponsor_offer_id=offer.id, **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def serve(self, campaign_id, post, viewer, now=None):
        now = now or self.at(12)
        result = pacing.serve(campaign_id, post, viewer, now)
        db.session.commit()
        self.date_views(now)
        return result

    def date_views(self, now):
        """The ledger dates a row by the real clock when it is written, and
        the views of these tests are served at an injected moment: give the
        debits of the views of that day the moment, as the real clock would
        have. Core, because the ORM refuses to change a ledger row."""
        db.session.execute(
            sa.update(LedgerEntry)
            .where(LedgerEntry.type == 'promoted_view',
                   LedgerEntry.group_key.like('%:' + now.date().isoformat()))
            .values(created_at=now)
            .execution_options(synchronize_session=False))
        db.session.commit()

    @contextmanager
    def statements(self):
        """The SQL statements sent while the block runs, in a list."""
        sent = []

        def note(connection, cursor, statement, *rest):
            sent.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', note)
        try:
            yield sent
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', note)

    def job(self, now=None):
        return pacing.sponsor_pacing_job(now or self.at(9))

    def viewers(self, count, prefix='viewer'):
        users = [self.add_user('%s%d' % (prefix, number))
                 for number in range(count)]
        db.session.commit()
        return users

    def with_password(self, user):
        """Let `user` sign in to a page (hashing one is slow, so only the
        page tests do)."""
        user.set_password('cat')
        db.session.commit()
        return user

    def slot(self, campaign_id, hour, days=0):
        db.session.expire_all()
        return db.session.scalar(sa.select(PacingSlot).where(
            PacingSlot.campaign_id == campaign_id,
            PacingSlot.day == self.today + timedelta(days=days),
            PacingSlot.hour == hour))

    def campaign(self, campaign_id):
        db.session.expire_all()
        return db.session.get(Campaign, campaign_id)

    def count(self, model, *where):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model).where(*where))

    def balance(self, user):
        return ledger.balance(ledger.user_account(user.id))

    def campaign_balance(self, campaign_id):
        return ledger.balance(ledger.campaign_account(campaign_id))

    def check_books(self):
        """The whole ledger sums to 0 and every balance is its rows' sum."""
        db.session.flush()
        total = db.session.scalar(sa.select(
            sa.func.coalesce(sa.func.sum(LedgerEntry.amount_cents), 0)))
        self.assertEqual(total, 0)
        for account in db.session.scalars(sa.select(LedgerAccount)).all():
            rows = db.session.scalar(sa.select(
                sa.func.coalesce(sa.func.sum(LedgerEntry.amount_cents), 0))
                .where(LedgerEntry.account == account.account))
            self.assertEqual(account.balance_cents, rows, account.account)


class SlotTests(PacingCase):
    def test_the_hour_allowance_is_a_fourteenth_of_the_cap_times_1_2(self):
        self.assertEqual(pacing.hour_allowance(5000), 428)
        self.assertEqual(pacing.hour_allowance(140), 12)
        self.assertEqual(pacing.hour_allowance(10000), 857)
        self.assertEqual(pacing.hour_allowance(11), 1)
        self.assertEqual(pacing.hour_allowance(1), 1)
        self.assertEqual(pacing.hour_allowance(12), 1)
        self.assertEqual(pacing.hour_allowance(280), 24)

    def test_the_job_creates_the_hour_slots_and_the_day_slot(self):
        campaign_id = self.launch()
        counts = self.job()
        self.assertEqual(counts['slots_created'], 15)
        slots = db.session.scalars(
            sa.select(PacingSlot).where(PacingSlot.campaign_id == campaign_id)
            .order_by(PacingSlot.hour)).all()
        self.assertEqual([slot.hour for slot in slots],
                         list(range(8, 22)) + [24])
        self.assertEqual({slot.allowance_cents for slot in slots[:-1]}, {428})
        self.assertEqual(slots[-1].allowance_cents, 5000)
        self.assertEqual({slot.day for slot in slots}, {self.today})
        self.assertEqual({slot.spent_cents for slot in slots}, {0})

    def test_a_small_cap_has_an_hour_allowance_of_a_cent_and_the_cap_as_day(
            self):
        campaign_id = self.launch(daily_cap_cents=5)
        self.job()
        slots = db.session.scalars(
            sa.select(PacingSlot).where(PacingSlot.campaign_id == campaign_id)
            .order_by(PacingSlot.hour)).all()
        self.assertEqual({slot.allowance_cents for slot in slots[:-1]}, {1})
        self.assertEqual(slots[-1].allowance_cents, 5)

    def test_a_second_run_creates_nothing_and_keeps_the_spend(self):
        campaign_id = self.launch()
        post = self.sponsor(campaign_id)
        self.job()
        self.assertEqual(self.serve(campaign_id, post, self.fan),
                         pacing.CHARGED)
        counts = self.job()
        self.assertEqual(counts['slots_created'], 0)
        self.assertEqual(self.slot(campaign_id, 12).spent_cents, 1)
        self.assertEqual(self.slot(campaign_id, 24).spent_cents, 1)
        self.assertEqual(self.count(PacingSlot), 15)

    def test_only_a_running_campaign_in_its_dates_gets_slots(self):
        draft = campaigns.create(self.brand, self.campaign_body())
        paused = self.launch()
        campaigns.pause(self.brand, paused)
        future = self.launch(
            starts_on=(self.today + timedelta(days=2)).isoformat())
        cancelled = self.launch()
        campaigns.cancel(self.brand, cancelled)
        db.session.commit()
        self.assertEqual(self.job()['slots_created'], 0)
        self.assertEqual(self.count(PacingSlot), 0)
        self.assertEqual(draft.status, 'draft')
        self.assertEqual(self.campaign(future).status, 'running')

    def test_each_day_has_slots_of_its_own(self):
        campaign_id = self.launch()
        self.job()
        self.assertEqual(self.job(self.at(9, days=1))['slots_created'], 15)
        self.assertEqual(self.count(
            PacingSlot, PacingSlot.campaign_id == campaign_id), 30)


class ServeTests(PacingCase):
    def setUp(self):
        super().setUp()
        self.campaign_id = self.launch()
        self.post = self.sponsor(self.campaign_id)
        self.job()

    def test_a_view_costs_a_cent_from_the_campaign_to_the_platform(self):
        """The view is recorded by the render hook of the page, never by
        `serve`, whose transaction is the money."""
        with mock.patch('app.analytics.events.record_event') as record:
            result = self.serve(self.campaign_id, self.post, self.fan)
        self.assertEqual(result, pacing.CHARGED)
        view = db.session.scalar(sa.select(PromotedView))
        self.assertEqual((view.post_id, view.user_id, view.campaign_id,
                          view.day, view.cost_cents),
                         (self.post.id, self.fan.id, self.campaign_id,
                          self.today, 1))
        self.assertEqual(self.campaign_balance(self.campaign_id), 19999)
        self.assertEqual(ledger.balance(ledger.PLATFORM), 1)
        self.assertEqual(self.campaign(self.campaign_id).spent_cents, 1)
        self.assertEqual(self.slot(self.campaign_id, 12).spent_cents, 1)
        self.assertEqual(self.slot(self.campaign_id, 24).spent_cents, 1)
        record.assert_not_called()
        self.check_books()

    def test_a_user_is_charged_once_for_a_post_a_day(self):
        self.assertEqual(self.serve(self.campaign_id, self.post, self.fan),
                         pacing.CHARGED)
        self.assertEqual(self.serve(self.campaign_id, self.post, self.fan,
                                    self.at(15)), pacing.REPEAT)
        self.assertEqual(self.count(PromotedView), 1)
        self.assertEqual(self.campaign(self.campaign_id).spent_cents, 1)
        self.assertEqual(self.slot(self.campaign_id, 15).spent_cents, 0)
        other = self.viewers(1)[0]
        self.assertEqual(self.serve(self.campaign_id, self.post, other),
                         pacing.CHARGED)
        self.job(self.at(9, days=1))
        self.assertEqual(self.serve(self.campaign_id, self.post, self.fan,
                                    self.at(12, days=1)), pacing.CHARGED)
        self.assertEqual(self.count(PromotedView), 3)
        self.assertEqual(self.campaign(self.campaign_id).spent_cents, 3)
        self.check_books()

    def test_nothing_is_served_before_8_or_from_22(self):
        first, second = self.viewers(2)
        for hour, minute in ((0, 0), (7, 59), (22, 0), (23, 59)):
            self.assertIsNone(self.serve(
                self.campaign_id, self.post, self.fan,
                self.at(hour, minute)), (hour, minute))
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)
        self.assertEqual(self.serve(self.campaign_id, self.post, first,
                                    self.at(8, 0)), pacing.CHARGED)
        self.assertEqual(self.serve(self.campaign_id, self.post, second,
                                    self.at(21, 59)), pacing.CHARGED)
        self.assertEqual(self.count(PromotedView), 2)

    def test_the_hour_allowance_stops_the_views_and_the_next_hour_goes_on(
            self):
        campaign_id = self.launch(self.rival, daily_cap_cents=140)
        post = self.sponsor(campaign_id)
        self.job()
        viewers = self.viewers(13)
        for viewer in viewers[:12]:
            self.assertEqual(self.serve(campaign_id, post, viewer),
                             pacing.CHARGED)
        self.assertIsNone(self.serve(campaign_id, post, viewers[12]))
        self.assertEqual(self.slot(campaign_id, 12).spent_cents, 12)
        self.assertEqual(self.slot(campaign_id, 24).spent_cents, 12)
        self.assertEqual(self.campaign(campaign_id).spent_cents, 12)
        self.assertEqual(self.count(
            PromotedView, PromotedView.campaign_id == campaign_id), 12)
        self.assertEqual(self.serve(campaign_id, post, viewers[12],
                                    self.at(13)), pacing.CHARGED)
        self.assertEqual(self.slot(campaign_id, 13).spent_cents, 1)
        self.assertEqual(self.slot(campaign_id, 24).spent_cents, 13)
        self.check_books()

    def test_the_day_cap_stops_the_views_and_takes_nothing_from_the_hour(
            self):
        campaign_id = self.launch(self.rival, daily_cap_cents=140)
        post = self.sponsor(campaign_id)
        self.job()
        sentinel = self.slot(campaign_id, 24)
        sentinel.spent_cents = 139
        db.session.commit()
        first, second = self.viewers(2)
        self.assertEqual(self.serve(campaign_id, post, first),
                         pacing.CHARGED)
        self.assertIsNone(self.serve(campaign_id, post, second,
                                     self.at(13)))
        self.assertEqual(self.slot(campaign_id, 24).spent_cents, 140)
        self.assertEqual(self.slot(campaign_id, 13).spent_cents, 0)
        self.assertEqual(self.count(
            PromotedView, PromotedView.campaign_id == campaign_id), 1)
        self.assertEqual(self.campaign_balance(campaign_id), 19999)

    def test_two_views_for_the_last_cent_take_one(self):
        campaign_id = self.launch(self.rival, daily_cap_cents=140)
        post = self.sponsor(campaign_id)
        self.job()
        slot = self.slot(campaign_id, 12)
        slot.spent_cents = slot.allowance_cents - 1
        db.session.commit()
        first, second = self.viewers(2)
        results = [self.serve(campaign_id, post, first),
                   self.serve(campaign_id, post, second)]
        self.assertEqual(results, [pacing.CHARGED, None])
        self.assertEqual(self.slot(campaign_id, 12).spent_cents, 12)

    def test_a_daily_cap_of_5_cents_serves_at_most_5_views_a_day(self):
        campaign_id = self.launch(self.rival, daily_cap_cents=5)
        post = self.sponsor(campaign_id)
        self.job()
        viewers = self.viewers(8)
        results = [self.serve(campaign_id, post, viewer, self.at(8 + hour))
                   for hour, viewer in enumerate(viewers)]
        self.assertEqual(results, [pacing.CHARGED] * 5 + [None] * 3)
        self.assertEqual(self.slot(campaign_id, 24).spent_cents, 5)
        self.assertEqual(self.campaign(campaign_id).spent_cents, 5)
        self.assertEqual(self.campaign_balance(campaign_id), 19995)
        self.job(self.at(9, days=1))
        self.assertEqual(
            self.serve(campaign_id, post, viewers[0], self.at(8, days=1)),
            pacing.CHARGED)
        self.check_books()

    def test_a_cap_of_5_cents_gives_each_hour_one_view(self):
        campaign_id = self.launch(self.rival, daily_cap_cents=5)
        post = self.sponsor(campaign_id)
        self.job()
        first, second = self.viewers(2)
        self.assertEqual(self.serve(campaign_id, post, first),
                         pacing.CHARGED)
        self.assertIsNone(self.serve(campaign_id, post, second))
        self.assertEqual(self.serve(campaign_id, post, second, self.at(13)),
                         pacing.CHARGED)

    def test_a_repeat_view_takes_no_lock(self):
        self.assertEqual(self.serve(self.campaign_id, self.post, self.fan),
                         pacing.CHARGED)
        with mock.patch.object(
                campaigns, 'locked', side_effect=AssertionError('locked')
        ) as campaign_lock, mock.patch.object(
                ledger, 'lock_accounts', side_effect=AssertionError('locked')
        ) as account_lock:
            result = pacing.serve(self.campaign_id, self.post, self.fan,
                                  self.at(15))
        self.assertEqual(result, pacing.REPEAT)
        campaign_lock.assert_not_called()
        account_lock.assert_not_called()

    def test_a_view_that_is_charged_takes_the_locks(self):
        with mock.patch.object(campaigns, 'locked',
                               wraps=campaigns.locked) as campaign_lock:
            self.assertEqual(self.serve(self.campaign_id, self.post,
                                        self.fan), pacing.CHARGED)
        campaign_lock.assert_called_once_with(self.campaign_id)

    def test_a_repeat_view_of_a_campaign_that_stopped_is_not_served(self):
        self.serve(self.campaign_id, self.post, self.fan)
        campaigns.pause(self.brand, self.campaign_id)
        db.session.commit()
        self.assertIsNone(self.serve(self.campaign_id, self.post, self.fan,
                                     self.at(15)))

    def test_two_views_for_the_last_cent_of_the_budget_take_one(self):
        campaign_id = self.launch(self.rival)
        post = self.sponsor(campaign_id)
        self.job()
        ledger.post_promoted_view('drain', campaign_id, 19999)
        db.session.commit()
        first, second = self.viewers(2)
        results = [self.serve(campaign_id, post, first),
                   self.serve(campaign_id, post, second)]
        self.assertEqual(results, [pacing.CHARGED, None])
        self.assertEqual(self.campaign_balance(campaign_id), 0)
        self.assertEqual(self.count(
            PromotedView, PromotedView.campaign_id == campaign_id), 1)
        self.assertEqual(self.slot(campaign_id, 12).spent_cents, 1)
        self.check_books()

    def test_a_charge_that_lost_a_race_is_a_repeat_and_takes_nothing(self):
        db.session.add(PromotedView(
            post_id=self.post.id, user_id=self.fan.id,
            campaign_id=self.campaign_id, day=self.today, cost_cents=1))
        db.session.commit()
        with mock.patch.object(pacing, 'charged_today',
                               side_effect=[False, True]):
            result = pacing.serve(self.campaign_id, self.post, self.fan,
                                  self.at(12))
        self.assertEqual(result, pacing.REPEAT)
        db.session.commit()
        self.assertEqual(self.count(PromotedView), 1)
        self.assertEqual(self.slot(self.campaign_id, 12).spent_cents, 0)
        self.assertEqual(self.slot(self.campaign_id, 24).spent_cents, 0)
        self.assertEqual(self.campaign(self.campaign_id).spent_cents, 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)

    def test_a_conflict_that_is_not_a_repeat_is_not_served(self):
        db.session.add(PromotedView(
            post_id=self.post.id, user_id=self.fan.id,
            campaign_id=self.campaign_id, day=self.today, cost_cents=1))
        db.session.commit()
        with mock.patch.object(pacing, 'charged_today',
                               side_effect=[False, False]):
            result = pacing.serve(self.campaign_id, self.post, self.fan,
                                  self.at(12))
        self.assertIsNone(result)
        db.session.commit()
        self.assertEqual(self.slot(self.campaign_id, 12).spent_cents, 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)

    def test_a_refused_posting_is_not_served_and_undoes_the_slots(self):
        with mock.patch.object(ledger, 'post_promoted_view',
                               side_effect=errors.key_in_use()):
            result = pacing.serve(self.campaign_id, self.post, self.fan,
                                  self.at(12))
        self.assertIsNone(result)
        db.session.commit()
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.slot(self.campaign_id, 12).spent_cents, 0)
        self.assertEqual(self.slot(self.campaign_id, 24).spent_cents, 0)
        self.assertEqual(self.campaign(self.campaign_id).spent_cents, 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)
        self.assertEqual(self.serve(self.campaign_id, self.post, self.fan),
                         pacing.CHARGED)

    def test_a_job_that_runs_again_never_lifts_a_cap(self):
        campaign_id = self.launch(self.rival, daily_cap_cents=140)
        post = self.sponsor(campaign_id)
        self.job()
        viewers = self.viewers(14)
        for viewer in viewers[:12]:
            self.serve(campaign_id, post, viewer)
        self.job()
        self.job()
        self.assertIsNone(self.serve(campaign_id, post, viewers[12]))
        self.assertEqual(self.slot(campaign_id, 12).spent_cents, 12)
        self.assertEqual(self.campaign(campaign_id).spent_cents, 12)

    def test_no_slot_means_no_view(self):
        campaign_id = self.launch(self.rival)
        post = self.sponsor(campaign_id)
        self.assertIsNone(self.serve(campaign_id, post, self.fan))
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(campaign_id), 20000)

    def test_a_view_never_takes_what_creators_are_owed(self):
        campaign_id = self.launch(self.rival)
        post = self.sponsor(campaign_id, rate=19999, settled=False)
        self.job()
        first, second = self.viewers(2)
        self.assertEqual(self.serve(campaign_id, post, first),
                         pacing.CHARGED)
        self.assertIsNone(self.serve(campaign_id, post, second))
        self.assertEqual(self.campaign_balance(campaign_id), 19999)
        self.check_books()

    def test_only_a_running_campaign_in_its_dates_serves(self):
        campaigns.pause(self.brand, self.campaign_id)
        db.session.commit()
        self.assertIsNone(self.serve(self.campaign_id, self.post, self.fan))
        campaigns.resume(self.brand, self.campaign_id)
        db.session.commit()
        self.assertIsNone(self.serve(self.campaign_id, self.post, self.fan,
                                     self.at(12, days=40)))
        self.assertEqual(self.serve(self.campaign_id, self.post, self.fan),
                         pacing.CHARGED)

    def test_a_post_whose_offer_is_not_posted_is_not_served(self):
        post = self.sponsor(self.campaign_id, status='approved')
        self.assertIsNone(self.serve(self.campaign_id, post, self.fan))
        self.assertEqual(self.count(PromotedView), 0)

    def test_a_post_is_not_charged_to_another_campaign(self):
        rival_id = self.launch(self.rival)
        self.job()
        self.assertIsNone(self.serve(rival_id, self.post, self.fan))
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(rival_id), 20000)


class JobTests(PacingCase):
    state_rows = JobRun.name.like('sponsor_pacing:%')

    def budgeted_job(self, clock, now=None, budget_seconds=300, seconds=200):
        """The job with `clock`, which every campaign it paces moves on by
        `seconds`, so that the job runs out of `budget_seconds` after a
        few."""
        real = pacing.pace

        def slow(campaign_id, when):
            added = real(campaign_id, when)
            clock.seconds += seconds
            return added

        with mock.patch.object(pacing, 'pace', slow):
            return pacing.sponsor_pacing_job(
                now or self.at(9), budget_seconds=budget_seconds,
                clock=clock)

    def test_a_campaign_past_its_end_date_is_completed_and_returns_the_rest(
            self):
        campaign_id = self.launch(ends_on=self.today.isoformat())
        post = self.sponsor(campaign_id)
        self.job()
        for viewer in self.viewers(3):
            self.serve(campaign_id, post, viewer)
        counts = self.job(self.at(12, days=1))
        self.assertEqual(counts['completed'], 1)
        self.assertEqual(counts['returned_cents'], 19997)
        campaign = self.campaign(campaign_id)
        self.assertEqual(campaign.status, 'completed')
        self.assertEqual(campaign.completed_at, self.at(12, days=1))
        self.assertEqual(campaign.returned_cents, 19997)
        self.assertEqual(self.balance(self.brand), 19997)
        self.assertEqual(self.campaign_balance(campaign_id), 0)
        again = self.job(self.at(12, days=1))
        self.assertEqual((again['completed'], again['returned_cents']),
                         (0, 0))
        self.assertEqual(self.count(
            LedgerEntry, LedgerEntry.type == 'unspent_return'), 2)
        self.assertEqual(self.count(JobRun, self.state_rows), 0)
        self.check_books()

    def test_a_paused_campaign_past_its_end_date_is_completed_too(self):
        campaign_id = self.launch(ends_on=self.today.isoformat())
        campaigns.pause(self.brand, campaign_id)
        db.session.commit()
        self.assertEqual(self.job()['completed'], 0)
        self.assertEqual(self.job(self.at(9, days=1))['completed'], 1)
        self.assertEqual(self.campaign(campaign_id).status, 'completed')
        self.assertEqual(self.balance(self.brand), 20000)

    def test_a_campaign_with_an_empty_account_is_completed(self):
        campaign_id = self.launch()
        ledger.post_promoted_view('drain', campaign_id, 20000)
        db.session.commit()
        counts = self.job()
        self.assertEqual((counts['completed'], counts['returned_cents']),
                         (1, 0))
        self.assertEqual(self.campaign(campaign_id).status, 'completed')
        self.assertEqual(self.count(PacingSlot), 0)

    def test_a_campaign_that_owes_a_creator_is_not_completed_early(self):
        campaign_id = self.launch()
        self.sponsor(campaign_id, rate=20000, settled=False)
        self.assertEqual(self.job()['completed'], 0)
        self.assertEqual(self.campaign(campaign_id).status, 'running')
        self.assertEqual(self.job(self.at(9, days=31))['completed'], 1)
        self.assertEqual(self.campaign(campaign_id).returned_cents, 0)
        self.assertEqual(self.campaign_balance(campaign_id), 20000)
        self.check_books()

    def test_a_campaign_that_fails_does_not_stop_the_others(self):
        first = self.launch(ends_on=self.today.isoformat())
        second = self.launch(self.rival, ends_on=self.today.isoformat())
        real = campaigns.complete

        def flaky(campaign, now=None):
            if campaign.id == first:
                raise RuntimeError('boom')
            return real(campaign, now)

        with mock.patch.object(campaigns, 'complete', flaky):
            with self.assertLogs(self.app.logger, 'WARNING') as logged:
                counts = self.job(self.at(9, days=1))
        self.assertEqual((counts['completed'], counts['failed']), (1, 1))
        self.assertEqual(self.campaign(first).status, 'running')
        self.assertEqual(self.campaign(second).status, 'completed')
        self.assertIn('RuntimeError', logged.output[0])
        self.assertNotIn('boom', logged.output[0])
        noted = db.session.scalar(sa.select(JobRun.last_finished_at).where(
            JobRun.name == 'sponsor_pacing:%d' % first))
        self.assertEqual(noted, self.at(9, days=1))
        self.assertEqual(self.count(JobRun, self.state_rows), 1)

    def test_the_note_of_a_campaign_ended_another_way_is_dropped(self):
        cancelled = self.launch()
        paused = self.launch(self.rival)
        running = self.launch(self.rival)
        self.job()
        campaigns.pause(self.rival, paused)
        campaigns.cancel(self.brand, cancelled)
        db.session.commit()
        self.assertEqual(self.count(JobRun, self.state_rows), 3)
        self.job(self.at(9, 5))
        names = set(db.session.scalars(
            sa.select(JobRun.name).where(self.state_rows)))
        self.assertEqual(names, {'sponsor_pacing:%d' % paused,
                                 'sponsor_pacing:%d' % running})
        self.assertEqual(self.campaign(cancelled).status, 'cancelled')

    def test_dropping_stale_notes_leaves_the_other_job_rows_alone(self):
        campaign_id = self.launch()
        self.job()
        db.session.add_all([JobRun(name='sponsor_pacing'),
                            JobRun(name='sponsorXpacing:99'),
                            JobRun(name='trending_computed')])
        campaigns.cancel(self.brand, campaign_id)
        db.session.commit()
        self.job(self.at(9, 5))
        names = set(db.session.scalars(sa.select(JobRun.name)))
        self.assertEqual(names, {'sponsor_pacing', 'sponsorXpacing:99',
                                 'trending_computed'})

    def test_stale_notes_are_dropped_even_when_the_budget_is_spent(self):
        campaign_id = self.launch()
        self.job()
        campaigns.cancel(self.brand, campaign_id)
        db.session.commit()
        counts = pacing.sponsor_pacing_job(
            self.at(9, 5), budget_seconds=0, clock=FakeClock())
        self.assertEqual(counts['deferred'], 0)
        self.assertEqual(self.count(JobRun, self.state_rows), 0)

    def test_a_failure_in_dropping_stale_notes_does_not_stop_the_job(self):
        self.launch()
        real = pacing.state_name
        calls = []

        def fail_once():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('card 4242')
            return real()

        with mock.patch.object(pacing, 'state_name', fail_once):
            with self.assertLogs(self.app.logger, 'WARNING') as logged:
                counts = self.job()
        self.assertEqual(counts['slots_created'], 15)
        log = ' '.join(logged.output)
        self.assertIn('RuntimeError', log)
        self.assertNotIn('4242', log)

    def test_a_refused_move_is_skipped_and_its_message_stays_lazy(self):
        campaign_id = self.launch(ends_on=self.today.isoformat())

        def refuse(campaign, now=None):
            raise SponsorError(409, Unprintable())

        with mock.patch.object(campaigns, 'complete', refuse):
            counts = self.job(self.at(9, days=1))
        self.assertEqual((counts['skipped'], counts['completed']), (1, 0))
        self.assertEqual(self.campaign(campaign_id).status, 'running')

    def test_the_job_stops_starting_campaigns_when_its_budget_is_spent(self):
        ids = [self.launch(), self.launch(), self.launch(self.rival),
               self.launch(self.rival)]
        counts = self.budgeted_job(FakeClock())
        self.assertEqual((counts['slots_created'], counts['deferred']),
                         (30, 2))
        self.assertEqual(self.count(PacingSlot, PacingSlot.campaign_id.in_(
            ids[:2])), 30)
        self.assertEqual(self.count(PacingSlot, PacingSlot.campaign_id.in_(
            ids[2:])), 0)

    def test_a_budget_of_nothing_starts_no_campaign(self):
        self.launch()
        self.launch(self.rival)
        counts = pacing.sponsor_pacing_job(
            self.at(9), budget_seconds=0, clock=FakeClock())
        self.assertEqual((counts['slots_created'], counts['deferred']),
                         (0, 2))
        self.assertEqual(self.count(PacingSlot), 0)

    def test_what_a_run_deferred_comes_first_in_the_next_one(self):
        ids = [self.launch(), self.launch(), self.launch(self.rival),
               self.launch(self.rival)]
        self.budgeted_job(FakeClock())
        self.assertEqual(pacing.active_ids(), [ids[2], ids[3], ids[0],
                                               ids[1]])
        counts = self.budgeted_job(FakeClock(), self.at(9, 5))
        self.assertEqual((counts['slots_created'], counts['deferred']),
                         (30, 2))
        self.assertEqual(self.count(PacingSlot, PacingSlot.campaign_id.in_(
            ids[2:])), 30)
        self.assertEqual(pacing.active_ids(), ids)
        counts = self.job(self.at(9, 10))
        self.assertEqual((counts['slots_created'], counts['deferred']),
                         (0, 0))

    def test_a_high_id_campaign_is_completed_although_the_budget_runs_out(
            self):
        ids = [self.launch(ends_on=self.today.isoformat())
               for _ in range(4)]
        tomorrow = self.at(9, days=1)
        first = self.budgeted_job(FakeClock(), tomorrow)
        self.assertEqual((first['completed'], first['deferred']), (2, 2))
        second = self.budgeted_job(FakeClock(), self.at(9, 5, days=1))
        self.assertEqual((second['completed'], second['deferred']), (2, 0))
        self.assertEqual(
            {self.campaign(campaign_id).status for campaign_id in ids},
            {'completed'})
        self.assertEqual(self.balance(self.brand), 80000)
        self.assertEqual(self.count(JobRun, self.state_rows), 0)

    def test_the_job_reads_its_clock_for_the_budget_only(self):
        self.launch()
        clock = FakeClock()
        clock.seconds = 10 ** 6
        counts = pacing.sponsor_pacing_job(self.at(9), budget_seconds=300,
                                           clock=clock)
        self.assertEqual((counts['slots_created'], counts['deferred']),
                         (15, 0))

    def test_the_job_is_registered_under_its_name(self):
        from app.jobs import run_job
        self.launch()
        counts = run_job('sponsor_pacing', now=self.at(9))
        self.assertEqual(counts['slots_created'], 15)


class PromoteTests(PacingCase):
    def setUp(self):
        super().setUp()
        self.campaign_id = self.launch()
        self.post = self.sponsor(self.campaign_id)
        self.job()
        self.page = list(range(100000, 100010))

    def items(self, viewer=None, ids=None, now=None):
        return promote.page_items(viewer or self.fan, ids or self.page,
                                  now or self.at(12))

    def ordered(self, posts, viewer=None):
        """`posts` in the order the candidates of one campaign come in: the
        hash of the post and the viewer, then the newest."""
        viewer = viewer or self.fan
        return sorted(posts, key=lambda post: (
            promote.viewer_hash(post.id, viewer.id), -post.id))

    def test_a_follower_of_a_topic_gets_the_post_and_pays_for_it(self):
        items = self.items()
        self.assertEqual([item.post.id for item in items], [self.post.id])
        self.assertEqual([item.charged for item in items], [True])
        self.assertEqual(items[0].campaign_id, self.campaign_id)
        db.session.rollback()
        self.assertEqual(self.count(PromotedView), 1)
        self.assertEqual(self.campaign_balance(self.campaign_id), 19999)

    def test_a_page_has_one_item_for_every_10_posts(self):
        second = self.sponsor(self.campaign_id)
        third = self.sponsor(self.campaign_id)
        self.assertEqual(self.items(ids=list(range(100000, 100009))), [])
        self.assertEqual(self.count(PromotedView), 0)
        posts = self.ordered([self.post, second, third])
        once = self.items(ids=list(range(100000, 100019)))
        self.assertEqual([item.post.id for item in once], [posts[0].id])
        twice = self.items(ids=list(range(100000, 100025)))
        self.assertEqual([item.post.id for item in twice],
                         [posts[1].id, posts[2].id])
        self.assertEqual(self.count(PromotedView), 3)

    def test_a_viewer_who_follows_none_of_the_topics_gets_nothing(self):
        other = self.viewers(2)
        self.follow_topics(other[1], 'sports')
        db.session.commit()
        self.assertEqual(self.items(other[0]), [])
        self.assertEqual(self.items(other[1]), [])
        self.follow_topics(other[1], 'fashion')
        db.session.commit()
        self.assertEqual(len(self.items(other[1])), 1)
        self.assertEqual(self.count(PromotedView), 1)

    def test_a_viewer_gets_only_the_campaigns_of_their_topics(self):
        campaign_id = self.launch(self.rival, topics=['food', 'art'])
        food_post = self.sponsor(campaign_id)
        self.job()
        first, second = self.viewers(2)
        self.follow_topics(first, 'fashion')
        self.follow_topics(second, 'art')
        db.session.commit()
        self.assertEqual([item.post.id for item in self.items(first)],
                         [self.post.id])
        self.assertEqual([item.post.id for item in self.items(second)],
                         [food_post.id])

    def test_a_brand_the_viewer_blocked_is_never_promoted(self):
        db.session.add(UserBlock(blocker_id=self.fan.id,
                                 blocked_id=self.brand.id))
        db.session.commit()
        self.assertEqual(self.items(), [])
        self.assertEqual(self.count(PromotedView), 0)

    def test_a_brand_that_blocked_the_viewer_is_not_either(self):
        db.session.add(UserBlock(blocker_id=self.brand.id,
                                 blocked_id=self.fan.id))
        db.session.commit()
        self.assertEqual(self.items(), [])

    def test_a_blocked_creator_is_not_promoted(self):
        db.session.add(UserBlock(blocker_id=self.fan.id,
                                 blocked_id=self.cora.id))
        db.session.commit()
        self.assertEqual(self.items(), [])

    def test_a_block_of_one_brand_leaves_the_other_campaigns(self):
        campaign_id = self.launch(self.rival)
        rival_post = self.sponsor(campaign_id)
        self.job()
        db.session.add(UserBlock(blocker_id=self.fan.id,
                                 blocked_id=self.brand.id))
        db.session.commit()
        self.assertEqual([item.post.id for item in self.items()],
                         [rival_post.id])

    def test_the_own_posts_and_the_posts_on_the_page_are_skipped(self):
        self.follow_topics(self.cora, 'fashion')
        db.session.commit()
        self.assertEqual(self.items(self.cora), [])
        self.follow_topics(self.brand, 'fashion')
        db.session.commit()
        self.assertEqual(self.items(self.brand), [])
        page = self.page[:9] + [self.post.id]
        self.assertEqual(self.items(ids=page), [])
        self.assertEqual(self.count(PromotedView), 0)

    def test_a_hidden_or_removed_post_is_not_promoted(self):
        self.post.hidden = True
        db.session.commit()
        self.assertEqual(self.items(), [])
        self.post.hidden = False
        self.post.moderation_status = 'removed'
        db.session.commit()
        self.assertEqual(self.items(), [])

    def test_a_campaign_that_does_not_run_is_not_promoted(self):
        campaigns.pause(self.brand, self.campaign_id)
        db.session.commit()
        self.assertEqual(self.items(), [])
        campaigns.resume(self.brand, self.campaign_id)
        db.session.commit()
        self.assertEqual(len(self.items()), 1)

    def test_nothing_is_promoted_outside_the_serving_hours(self):
        self.assertEqual(self.items(now=self.at(22)), [])
        self.assertEqual(self.items(now=self.at(7, 59)), [])
        self.assertEqual(self.count(PromotedView), 0)

    def test_a_post_not_yet_paid_for_today_comes_first(self):
        newer = self.sponsor(self.campaign_id)
        older = self.post
        self.serve(self.campaign_id, newer, self.fan)
        items = self.items()
        self.assertEqual([(item.post.id, item.charged) for item in items],
                         [(older.id, True)])
        again = self.items()
        self.assertEqual([(item.post.id, item.charged) for item in again],
                         [(newer.id, False)])
        self.assertEqual(self.count(PromotedView), 2)

    def test_a_campaign_with_no_room_leaves_the_slot_to_the_next(self):
        campaign_id = self.launch(self.rival, daily_cap_cents=140)
        self.sponsor(campaign_id)
        self.job()
        sentinel = self.slot(campaign_id, 24)
        sentinel.spent_cents = sentinel.allowance_cents
        db.session.commit()
        items = self.items()
        self.assertEqual([item.post.id for item in items], [self.post.id])
        self.assertEqual(self.count(
            PromotedView, PromotedView.campaign_id == campaign_id), 0)

    def test_a_failure_in_serving_leaves_the_page_without_the_item(self):
        with mock.patch.object(pacing, 'serve',
                               side_effect=RuntimeError('card 4242')):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                items = self.items()
        self.assertEqual(items, [])
        log = ' '.join(logs.output)
        self.assertIn('RuntimeError', log)
        self.assertNotIn('4242', log)
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)

    def test_a_failure_in_choosing_the_candidates_leaves_no_items(self):
        error = sa.exc.OperationalError('SELECT 1', {}, Exception('lost'))
        with mock.patch.object(promote, 'candidates', side_effect=error):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                items = self.items()
        self.assertEqual(items, [])
        self.assertIn('OperationalError', ' '.join(logs.output))
        self.assertEqual(self.items()[0].post.id, self.post.id)

    def test_a_failure_stops_the_choosing_and_keeps_the_items_before_it(self):
        second = self.sponsor(self.campaign_id)
        real = pacing.serve
        calls = []

        def serve_then_fail(*args, **kwargs):
            calls.append(args[1].id)
            if len(calls) == 2:
                raise RuntimeError('boom')
            return real(*args, **kwargs)

        with mock.patch.object(pacing, 'serve', side_effect=serve_then_fail):
            with self.assertLogs(self.app.logger, 'WARNING'):
                items = self.items(ids=list(range(100000, 100025)))
        self.assertEqual([item.post.id for item in items],
                         [self.ordered([self.post, second])[0].id])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.count(PromotedView), 1)

    def test_a_muted_creator_is_not_promoted_and_not_charged(self):
        db.session.add(UserMute(user_id=self.fan.id,
                                muted_user_id=self.cora.id))
        db.session.commit()
        self.assertEqual(self.items(), [])
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)
        self.assertEqual(self.campaign(self.campaign_id).spent_cents, 0)

    def test_a_muted_brand_is_not_promoted_and_not_charged(self):
        db.session.add(UserMute(user_id=self.fan.id,
                                muted_user_id=self.brand.id))
        db.session.commit()
        self.assertEqual(self.items(), [])
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)

    def test_a_mute_of_one_brand_leaves_the_other_campaigns(self):
        campaign_id = self.launch(self.rival)
        rival_post = self.sponsor(campaign_id)
        self.job()
        db.session.add(UserMute(user_id=self.fan.id,
                                muted_user_id=self.brand.id))
        db.session.commit()
        self.assertEqual([item.post.id for item in self.items()],
                         [rival_post.id])

    def test_a_muted_word_in_the_sponsored_text_is_not_promoted(self):
        db.session.add(MutedTerm(user_id=self.fan.id, kind='word',
                                 value='hats'))
        db.session.commit()
        self.assertEqual(len(self.items()), 1)
        other = self.viewers(1)[0]
        self.follow_topics(other, 'fashion')
        db.session.add(MutedTerm(user_id=other.id, kind='word',
                                 value='SHOES'))
        db.session.commit()
        self.assertEqual(self.items(other), [])
        self.assertEqual(self.count(PromotedView), 1)
        self.assertEqual(self.campaign_balance(self.campaign_id), 19999)

    def test_a_muted_tag_of_the_sponsored_post_is_not_promoted(self):
        tag = Tag(name='sneakers')
        db.session.add(tag)
        db.session.flush()
        db.session.add(PostTag(post_id=self.post.id, tag_id=tag.id))
        db.session.add(MutedTerm(user_id=self.fan.id, kind='tag',
                                 value='Sneakers'))
        db.session.commit()
        self.assertEqual(self.items(), [])
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)

    def test_a_post_that_is_hidden_from_the_timeline_is_not_promoted(self):
        self.post.hidden = True
        db.session.commit()
        self.assertEqual(self.items(), [])
        self.assertEqual(self.count(PromotedView), 0)

    def rival_with_post(self, cap=140):
        campaign_id = self.launch(self.rival, daily_cap_cents=cap)
        post = self.sponsor(campaign_id)
        self.job()
        return campaign_id, post

    def use_of_the_day(self, campaign_id, cents):
        slot = self.slot(campaign_id, 24)
        slot.spent_cents = cents
        db.session.commit()

    def test_the_campaign_with_the_smaller_share_used_comes_first(self):
        rival_id, rival_post = self.rival_with_post()
        first, second = self.viewers(2)
        self.follow_topics(first, 'fashion')
        self.follow_topics(second, 'fashion')
        db.session.commit()
        self.use_of_the_day(self.campaign_id, 100)
        self.use_of_the_day(rival_id, 10)
        self.assertEqual([item.post.id for item in self.items(first)],
                         [self.post.id])
        self.use_of_the_day(self.campaign_id, 400)
        self.use_of_the_day(rival_id, 10)
        self.assertEqual([item.post.id for item in self.items(second)],
                         [rival_post.id])

    def test_a_campaign_with_no_slot_for_today_comes_last(self):
        rival_id, rival_post = self.rival_with_post()
        db.session.execute(sa.delete(PacingSlot).where(
            PacingSlot.campaign_id == self.campaign_id))
        db.session.commit()
        rows = promote.candidates(self.fan, self.page, self.today)
        self.assertEqual([post.id for post, _ in rows],
                         [rival_post.id, self.post.id])
        items = self.items(ids=list(range(100000, 100025)))
        self.assertEqual([item.post.id for item in items], [rival_post.id])
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)

    def test_the_candidates_come_in_the_order_of_the_hash_of_the_viewer(self):
        posts = [self.post] + [self.sponsor(self.campaign_id)
                               for _ in range(5)]
        other = self.viewers(1)[0]
        self.follow_topics(other, 'fashion')
        db.session.commit()
        for viewer in (self.fan, other):
            rows = promote.candidates(viewer, self.page, self.today)
            self.assertEqual([post.id for post, _ in rows],
                             [post.id for post in self.ordered(posts,
                                                               viewer)])

    def test_the_viewer_hash_needs_no_more_than_64_bits(self):
        self.assertLess(promote.HASH_MODULUS * promote.HASH_MULTIPLIER,
                        2 ** 63)
        self.assertEqual(promote.viewer_hash(5, 7),
                         12 * promote.HASH_MULTIPLIER % promote.HASH_MODULUS)

    def test_the_candidates_of_a_page_are_one_query_whatever_their_number(
            self):
        with self.statements() as few:
            promote.candidates(self.fan, self.page, self.today)
        for _ in range(7):
            self.sponsor(self.campaign_id)
        with self.statements() as many:
            rows = promote.candidates(self.fan, self.page, self.today)
        self.assertEqual(len(rows), 8)
        self.assertEqual(len(many), len(few))
        self.assertLess(len(many), len(rows))

    def test_the_statements_of_a_page_do_not_grow_with_the_candidates(self):
        first, second = self.viewers(2)
        self.follow_topics(first, 'fashion')
        self.follow_topics(second, 'fashion')
        db.session.commit()
        with self.statements() as few:
            self.assertEqual(len(self.items(first)), 1)
        for _ in range(7):
            self.sponsor(self.campaign_id)
        with self.statements() as many:
            self.assertEqual(len(self.items(second)), 1)
        self.assertLessEqual(len(many), len(few))

    def test_serving_commits_without_expiring_what_the_page_shows(self):
        items = self.items()
        self.assertIn('username', self.fan.__dict__)
        self.assertIn('body', items[0].post.__dict__)
        self.assertTrue(db.session().expire_on_commit)
        self.assertEqual(self.count(PromotedView), 1)


class StatsTests(PacingCase):
    def setUp(self):
        super().setUp()
        self.campaign_id = self.launch()
        self.post = self.sponsor(self.campaign_id)
        self.job()

    def call(self, user=None, campaign_id=None):
        headers = {}
        if user is not None:
            headers['Authorization'] = 'Bearer ' + user.get_token()
            db.session.commit()
        if campaign_id is None:
            campaign_id = self.campaign_id
        return self.client.get('/api/brand/campaigns/%s/stats' % campaign_id,
                               headers=headers)

    def click(self, post, kind='link_click'):
        db.session.add(AnalyticsEvent(kind=kind, creator_id=post.user_id,
                                      post_id=post.id))
        db.session.commit()

    def test_a_new_campaign_has_nothing_spent(self):
        body = self.call(self.brand).get_json()
        self.assertEqual(body, {
            'campaign_id': self.campaign_id, 'status': 'running',
            'budget_cents': 20000, 'daily_cap_cents': 5000,
            'spent_cents': 0, 'remaining_cents': 20000, 'views': 0,
            'clicks': 0, 'cost_per_click_cents': None, 'spend_by_day': []})

    def test_the_figures_follow_the_views_and_the_clicks(self):
        for viewer in self.viewers(3):
            self.serve(self.campaign_id, self.post, viewer)
        self.job(self.at(9, days=1))
        self.serve(self.campaign_id, self.post, self.fan,
                   self.at(12, days=1))
        self.serve(self.campaign_id, self.post, self.viewers(1, 'late')[0],
                   self.at(12, days=1))
        other = self.sponsor(self.launch(self.rival))
        self.click(self.post)
        self.click(self.post)
        self.click(self.post, kind='post_view')
        self.click(other)
        body = self.call(self.brand).get_json()
        self.assertEqual(body['spent_cents'], 5)
        self.assertEqual(body['views'], 5)
        self.assertEqual(body['clicks'], 2)
        self.assertEqual(body['cost_per_click_cents'], 3)
        self.assertEqual(body['remaining_cents'], 19995)
        self.assertEqual(body['spend_by_day'], [
            {'day': self.today.isoformat(), 'spent_cents': 3, 'views': 3},
            {'day': (self.today + timedelta(days=1)).isoformat(),
             'spent_cents': 2, 'views': 2}])

    def test_what_creators_are_owed_is_not_remaining(self):
        self.sponsor(self.campaign_id, rate=5000, settled=False)
        self.serve(self.campaign_id, self.post, self.fan)
        body = self.call(self.brand).get_json()
        self.assertEqual(body['remaining_cents'], 14999)

    def test_a_draft_and_an_ended_campaign_have_nothing_remaining(self):
        draft = campaigns.create(self.brand, self.campaign_body()).id
        db.session.commit()
        self.assertEqual(
            self.call(self.brand, draft).get_json()['remaining_cents'], 0)
        campaigns.cancel(self.brand, self.campaign_id)
        db.session.commit()
        body = self.call(self.brand).get_json()
        self.assertEqual((body['status'], body['remaining_cents']),
                         ('cancelled', 0))

    def test_the_spend_by_day_comes_from_the_ledger(self):
        for viewer in self.viewers(2):
            self.serve(self.campaign_id, self.post, viewer)
        db.session.execute(sa.delete(PromotedView))
        db.session.commit()
        body = self.call(self.brand).get_json()
        self.assertEqual(body['spend_by_day'], [
            {'day': self.today.isoformat(), 'spent_cents': 2, 'views': 2}])
        self.assertEqual((body['views'], body['spent_cents']), (2, 2))

    def test_the_figures_take_the_same_queries_for_any_number_of_days(self):
        for viewer in self.viewers(2):
            self.serve(self.campaign_id, self.post, viewer)
        with self.statements() as one_day:
            stats.campaign_stats(self.campaign(self.campaign_id))
        for day in range(1, 6):
            self.job(self.at(9, days=day))
            self.serve(self.campaign_id, self.post, self.fan,
                       self.at(12, days=day))
        with self.statements() as six_days:
            body = stats.campaign_stats(self.campaign(self.campaign_id))
        self.assertEqual(len(body['spend_by_day']), 6)
        self.assertEqual(len(six_days), len(one_day))

    def test_every_click_of_the_posts_counts_and_the_price_uses_the_spend(
            self):
        self.serve(self.campaign_id, self.post, self.fan)
        self.click(self.post)
        self.click(self.post)
        self.click(self.post)
        body = self.call(self.brand).get_json()
        self.assertEqual((body['clicks'], body['spent_cents']), (3, 1))
        self.assertEqual(body['cost_per_click_cents'], 0)

    def test_the_price_of_a_click_is_rounded_half_up(self):
        self.assertIsNone(stats.cost_per_click(10, 0))
        self.assertEqual(stats.cost_per_click(5, 2), 3)
        self.assertEqual(stats.cost_per_click(1, 3), 0)
        self.assertEqual(stats.cost_per_click(2, 3), 1)
        self.assertEqual(stats.cost_per_click(0, 4), 0)

    def test_only_the_brand_that_owns_the_campaign_sees_it(self):
        self.assertEqual(self.call().status_code, 401)
        self.assertEqual(self.call(self.fan).status_code, 403)
        self.assertEqual(self.call(self.rival).status_code, 404)
        self.assertEqual(self.call(self.brand).status_code, 200)

    def test_an_id_out_of_range_or_unknown_is_a_404(self):
        for campaign_id in (0, BIG_ID, 999):
            response = self.call(self.brand, campaign_id)
            self.assertEqual(response.status_code, 404, campaign_id)
            self.assertEqual(response.get_json()['error'], 'Not Found')


class PageTests(PacingCase):
    """The home page and the post page. The app context of the test is shared
    with the requests, so `g` outlives a request: `request` clears what a
    page keeps there, and each sign-in has a client of its own."""

    def setUp(self):
        super().setUp()
        self.campaign_id = self.launch()
        self.post = self.sponsor(self.campaign_id)
        self.job()
        self.with_password(self.fan)
        clock = mock.patch('app.sponsor.promote.utcnow',
                           return_value=self.at(12))
        clock.start()
        self.addCleanup(clock.stop)
        self.sign_in(self.fan)

    def request(self, url):
        for name in ('_login_user', 'promoted_page'):
            g.pop(name, None)
        return self.client.get(url)

    def sign_in(self, user):
        self.client = self.app.test_client()
        for name in ('_login_user', 'promoted_page'):
            g.pop(name, None)
        response = self.client.post(
            '/auth/login', data={'username': user.username,
                                 'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def own_posts(self, count, user=None):
        """`count` posts of `user`, the later ones the newer."""
        user = user or self.fan
        for number in range(count):
            db.session.add(Post(
                body='%s post %d' % (user.username, number),
                user_id=user.id,
                timestamp=utcnow() - timedelta(minutes=count - number)))
        db.session.commit()

    def home(self, url='/index'):
        response = self.request(url)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def test_a_full_page_shows_the_promoted_post_with_its_label(self):
        self.own_posts(10)
        html = self.home()
        self.assertIn('data-testid="promoted-item-%d"' % self.post.id, html)
        self.assertIn('data-testid="sponsored-label-%d"' % self.post.id,
                      html)
        self.assertIn('Sponsored by @brandy', html)
        self.assertEqual(self.count(PromotedView), 1)
        self.assertEqual(self.campaign_balance(self.campaign_id), 19999)

    def test_the_item_follows_the_tenth_post(self):
        self.own_posts(12)
        html = self.home()
        self.assertEqual(html.count('data-testid="promoted-item-'), 1)
        item = html.index('data-testid="promoted-item-')
        self.assertGreater(item, html.index('>fan post 2<'))
        self.assertLess(item, html.index('>fan post 1<'))

    def test_a_second_visit_the_same_day_is_not_charged_again(self):
        self.own_posts(10)
        self.home()
        html = self.home('/')
        self.assertIn('data-testid="promoted-item-%d"' % self.post.id, html)
        self.assertEqual(self.count(PromotedView), 1)
        self.assertEqual(self.campaign_balance(self.campaign_id), 19999)

    def test_a_failure_while_serving_does_not_break_the_page(self):
        self.own_posts(10)
        with mock.patch.object(pacing, 'serve',
                               side_effect=RuntimeError('boom')):
            with self.assertLogs(self.app.logger, 'WARNING'):
                html = self.home()
        self.assertNotIn('promoted-item-', html)
        self.assertIn('>fan post 9<', html)
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)

    def test_the_sponsored_label_escapes_the_brand_name(self):
        brand = self.add_user('<i>brand</i>', brand_status='approved',
                              brand_name='Marked')
        post = self.sponsor(self.launch(brand))
        html = self.home('/post/%d' % post.id)
        self.assertIn('Sponsored by @&lt;i&gt;brand&lt;/i&gt;', html)
        self.assertNotIn('<i>brand</i>', html)

    def test_the_items_are_chosen_before_the_page_renders(self):
        self.own_posts(10)
        rendered = []
        chosen = []
        render_post_view = creator_hooks.render_post_view
        page_items = promote.page_items

        def render(post, viewer):
            rendered.append(post.id)
            return render_post_view(post, viewer)

        def choose(*args, **kwargs):
            chosen.append(len(rendered))
            return page_items(*args, **kwargs)

        with mock.patch.object(creator_hooks, 'render_post_view', render), \
                mock.patch.object(promote, 'page_items', choose):
            html = self.home()
        self.assertEqual(chosen, [0])
        self.assertIn('data-testid="promoted-item-%d"' % self.post.id, html)
        self.assertEqual(self.count(PromotedView), 1)

    def test_nothing_staged_while_the_page_renders_is_committed(self):
        """The view stages an object first, so the commit of the charge is
        the one that takes it, between the view and the page; and no commit
        happens while the page renders, which would take whatever the render
        had staged by then."""
        self.own_posts(10)
        log = []
        view = self.app.view_functions['main.index']
        render_post_view = creator_hooks.render_post_view
        commit = Session.commit

        def staging_view(*args, **kwargs):
            db.session.add(Tag(name='staged by the view'))
            log.append('view')
            return view(*args, **kwargs)

        def render(post, viewer):
            log.append('render')
            return render_post_view(post, viewer)

        def noting_commit(session):
            log.append('commit')
            return commit(session)

        with mock.patch.dict(self.app.view_functions,
                             {'main.index': staging_view}), \
                mock.patch.object(Session, 'commit', noting_commit), \
                mock.patch.object(creator_hooks, 'render_post_view', render):
            html = self.home()
        self.assertIn('data-testid="promoted-item-%d"' % self.post.id, html)
        first = log.index('render')
        last = len(log) - 1 - log[::-1].index('render')
        self.assertIn('commit', log[log.index('view'):first])
        self.assertNotIn('commit', log[first:last])
        self.assertEqual(self.count(Tag, Tag.name == 'staged by the view'), 1)
        self.assertEqual(self.count(PromotedView), 1)

    def test_a_failure_looking_up_the_bookmarks_does_not_break_the_page(self):
        self.own_posts(10)
        db.session.add(Bookmark(user_id=self.fan.id, post_id=self.post.id))
        db.session.commit()
        lookup = User.bookmarked_post_ids

        def failing_for_the_promoted(user, post_ids):
            post_ids = list(post_ids)
            if self.post.id in post_ids:
                raise sa.exc.OperationalError('SELECT 1', {},
                                              Exception('card 4242'))
            return lookup(user, post_ids)

        with mock.patch.object(User, 'bookmarked_post_ids',
                               failing_for_the_promoted):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                html = self.home()
        self.assertIn('data-testid="promoted-item-%d"' % self.post.id, html)
        self.assertIn('>fan post 9<', html)
        toggle = (r'data-testid="bookmark-toggle-%d"\s+aria-label="[^"]*"'
                  r'\s+aria-pressed="(\w+)"' % self.post.id)
        self.assertEqual(re.search(toggle, html).group(1), 'false')
        log = ' '.join(logs.output)
        self.assertIn('OperationalError', log)
        self.assertNotIn('4242', log)
        self.assertEqual(self.count(PromotedView), 1)
        self.assertEqual(self.campaign_balance(self.campaign_id), 19999)

    def test_the_promoted_post_shows_whether_it_is_bookmarked(self):
        self.own_posts(10)
        toggle = (r'data-testid="bookmark-toggle-%d"\s+aria-label="[^"]*"'
                  r'\s+aria-pressed="(\w+)"' % self.post.id)
        self.assertEqual(re.search(toggle, self.home()).group(1), 'false')
        db.session.add(Bookmark(user_id=self.fan.id, post_id=self.post.id))
        db.session.commit()
        self.assertEqual(re.search(toggle, self.home()).group(1), 'true')

    def test_a_viewer_who_muted_the_creator_sees_no_item_and_pays_nothing(
            self):
        self.own_posts(10)
        db.session.add(UserMute(user_id=self.fan.id,
                                muted_user_id=self.cora.id))
        db.session.commit()
        self.assertNotIn('promoted-item-', self.home())
        self.assertEqual(self.count(PromotedView), 0)
        self.assertEqual(self.campaign_balance(self.campaign_id), 20000)

    def test_a_short_page_has_no_promoted_item(self):
        self.own_posts(9)
        self.assertNotIn('promoted-item-', self.home())
        self.assertEqual(self.count(PromotedView), 0)

    def test_explore_has_no_promoted_item(self):
        self.own_posts(10)
        self.assertNotIn('promoted-item-', self.home('/explore'))
        self.assertEqual(self.count(PromotedView), 0)

    def test_nothing_is_shown_at_night(self):
        self.own_posts(10)
        with mock.patch('app.sponsor.promote.utcnow',
                        return_value=self.at(23)):
            html = self.home()
        self.assertNotIn('promoted-item-', html)
        self.assertEqual(self.count(PromotedView), 0)

    def test_a_viewer_without_the_topic_sees_none(self):
        other = self.with_password(self.viewers(1)[0])
        self.own_posts(10, other)
        self.sign_in(other)
        self.assertNotIn('promoted-item-', self.home())
        self.assertEqual(self.count(PromotedView), 0)

    def test_the_post_page_labels_a_sponsored_post_only(self):
        plain = Post(body='plain words', user_id=self.cora.id)
        db.session.add(plain)
        db.session.commit()
        html = self.home('/post/%d' % self.post.id)
        self.assertIn('Sponsored by @brandy', html)
        self.assertIn('data-testid="sponsored-label-%d"' % self.post.id,
                      html)
        self.assertNotIn('Sponsored by', self.home('/post/%d' % plain.id))
        self.assertEqual(self.count(PromotedView), 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
