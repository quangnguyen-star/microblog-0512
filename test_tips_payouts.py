#!/usr/bin/env python
import csv
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import inspect
import io
import json
import time
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db, jobs, usage
from app.creator import CreatorError, earnings, payouts, refunds, tips
from app.models import (
    AuditLog, LedgerAccount, LedgerEntry, Notice, Payment, PaymentMethod, Post,
    Tip, UsageCounter, User, UserBlock)
from app.moderation import utcnow
from app.payments import cards, ledger, provider
from app.post_view import post_json
from app.services import RetryableError
from config import Config

OK_CARD = '4242 4242 4242 4242'
CVC = '123'
# Monday 06:00 UTC, the moment the payouts of ISO week 2026-W50 fall due.
NOW = datetime(2026, 12, 7, 6, 0, 0)
WEEK = '2026-W50'
CAP_NOW = datetime(2026, 12, 6, 10, 30, 15)
SECONDS_TO_MIDNIGHT = 24 * 3600 - (10 * 3600 + 30 * 60 + 15)
CLOCK = ('app.usage.utcnow', 'app.creator.helper.utcnow')
BAD_AMOUNTS = (0, 201, -1, 2.5, 5.0, '5', True, False, None, [], {}, 10 ** 30)
ZERO = {'due': 0, 'paid': 0, 'paid_cents': 0, 'skipped': 0, 'failed': 0,
        'deferred': 0}
DECLINE_CARD = '4000 0000 0000 0002'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def expiry():
    return 12, utcnow().year + 2


def at(now):
    """The clocks of the daily tip cap, held at `now`."""
    stack = ExitStack()
    for target in CLOCK:
        stack.enter_context(mock.patch(target, return_value=now))
    return stack


class Case(unittest.TestCase):
    """Services against in-memory SQLite, in one app context."""

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.cora = self.add_user('cora', is_creator=True)
        self.dana = self.add_user('dana', is_creator=True)
        self.fan = self.add_user('fan')
        self.other = self.add_user('other')
        self.admin = self.add_user('admin', is_admin=True)
        self.post = self.add_post(self.cora)
        db.session.commit()
        self.card_tokens = {}
        self.earned = 0
        self.subscriptions = 0
        self.tips_made = 0

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, name, **fields):
        user = User(username=name, email=name + '@example.com', **fields)
        db.session.add(user)
        db.session.flush()
        return user

    def add_post(self, author, **fields):
        post = Post(body='hello', author=author, **fields)
        db.session.add(post)
        db.session.flush()
        return post

    def card_token(self, user):
        if user.username not in self.card_tokens:
            month, year = expiry()
            card = cards.add_card(user, OK_CARD, month, year, CVC)
            db.session.commit()
            self.card_tokens[user.username] = card.token
        return self.card_tokens[user.username]

    def tip(self, amount=5, tipper=None, post=None, **fields):
        """A tip with a key of its own, unless the test names one: a tip with
        no key is a 400."""
        tipper = tipper or self.fan
        fields.setdefault('card_token', self.card_token(tipper))
        if 'key' not in fields:
            self.tips_made += 1
            fields['key'] = 'auto-%d' % self.tips_made
        return tips.tip_post(tipper, post or self.post, amount, **fields)[0]

    def block(self, blocker, blocked):
        db.session.add(UserBlock(blocker_id=blocker.id, blocked_id=blocked.id))
        db.session.commit()

    def count(self, model, *conditions):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model).where(*conditions))

    def payout_payments(self):
        return self.count(Payment, Payment.kind == 'payout')

    def account(self, user):
        return ledger.user_account(user.id)

    def refusal(self, call, *args, **kwargs):
        """The (status, message) of the error `call` raises. The message is
        lazy, so it is read inside a request, as the API reads it. Whatever
        the call had staged is rolled back, as a request that fails does."""
        with self.assertRaises(RetryableError) as caught:
            call(*args, **kwargs)
        error = caught.exception
        db.session.rollback()
        self.assertNotIsInstance(error.message, str)
        with self.app.test_request_context():
            return error.status, str(error.message)

    def assertNothingWritten(self):
        for model in (Payment, Tip, LedgerEntry, Notice, UsageCounter):
            self.assertEqual(self.count(model), 0, model.__name__)

    def check_books(self):
        """The rows of the whole ledger sum to 0 and every account's rows sum
        to its balance."""
        db.session.flush()
        total = db.session.scalar(sa.select(
            sa.func.coalesce(sa.func.sum(LedgerEntry.amount_cents), 0)))
        self.assertEqual(total, 0)
        entries = db.session.scalars(
            sa.select(LedgerEntry).order_by(LedgerEntry.id)).all()
        for account in db.session.scalars(sa.select(LedgerAccount)):
            running = 0
            for entry in entries:
                if entry.account == account.account:
                    running += entry.amount_cents
                    self.assertEqual(entry.balance_after, running)
            self.assertEqual(account.balance_cents, running)

    def stamp_ledger(self, when, *conditions):
        """Date the ledger rows that match, as the rows of an old event are.
        A Core update, because the ORM refuses to edit a ledger row."""
        db.session.execute(sa.update(LedgerEntry.__table__)
                           .where(*conditions).values(created_at=when))
        db.session.commit()

    def stamp_payment(self, payment_id, when):
        db.session.execute(sa.update(Payment.__table__)
                           .where(Payment.id == payment_id)
                           .values(created_at=when))
        db.session.commit()

    def age_tip(self, tip, when):
        """Date the ledger rows of a tip."""
        payment = db.session.get(Payment, tip.payment_id)
        self.stamp_ledger(when, LedgerEntry.provider_ref
                          == payment.provider_ref)

    def earn(self, gross, when, creator=None):
        """Credit a creator with a charge of `gross` cents (the four rows of
        a tip, with no payment row), dated `when`."""
        self.earned += 1
        key = 'earn:%d' % self.earned
        ledger.post_charge(key, (creator or self.cora).id, gross)
        db.session.commit()
        self.stamp_ledger(when, LedgerEntry.group_key == key)
        return key

    def charge_subscription(self, kind, cents=1000):
        """A subscription charge of the fan to cora: a payment and its four
        ledger rows. Returns the payment id."""
        self.subscriptions += 1
        key = 'sub:%d' % self.subscriptions
        result = provider.charge(self.card_token(self.fan), cents, key, kind)
        payment = provider.payment_for(key)
        ledger.post_charge(key, self.cora.id, cents, payer_id=self.fan.id,
                           provider_ref=result.provider_ref,
                           related_id=payment.id)
        db.session.commit()
        return payment.id


class TipTests(Case):
    def test_the_preset_and_custom_amounts_are_charged(self):
        for amount in (1, 3, 5, 10, 17, 200):
            tip = self.tip(amount)
            self.assertEqual(tip.amount_cents, amount * 100)
            payment = db.session.get(Payment, tip.payment_id)
            self.assertEqual(
                (payment.kind, payment.status, payment.amount_cents,
                 payment.user_id),
                ('tip', 'succeeded', amount * 100, self.fan.id))

    def test_an_amount_that_is_not_whole_dollars_from_1_to_200_is_a_400(self):
        for amount in BAD_AMOUNTS:
            status, _ = self.refusal(self.tip, amount)
            self.assertEqual(status, 400, amount)
        self.assertNothingWritten()

    def test_a_note_is_optional_and_up_to_140_characters(self):
        self.assertIsNone(self.tip(note=None).note)
        self.assertIsNone(self.tip(note='   \n ').note)
        self.assertEqual(self.tip(note='x' * 140).note, 'x' * 140)
        self.assertEqual(self.tip(note='é' * 140).note, 'é' * 140)
        self.assertEqual(self.tip(note='  thanks   a\nlot ').note,
                         'thanks a lot')

    def test_a_longer_or_unclean_note_is_a_400(self):
        for note in ('x' * 141, 'a\x00b', 'a\x07b', 'a‮b', 5, ['x'], {}):
            status, _ = self.refusal(self.tip, note=note)
            self.assertEqual(status, 400, note)
        self.assertNothingWritten()

    def test_a_missing_or_malformed_key_is_a_400(self):
        for key in (None, '', ' ', 'x' * 49, 'k' * 64, 'a b', 'é', 5, ['k'],
                    'a\nb', 'a\x00b', 'k\n'):
            status, _ = self.refusal(self.tip, key=key)
            self.assertEqual(status, 400, key)
        self.assertNothingWritten()
        self.assertEqual(self.tip(key='k' * 48).amount_cents, 500)
        self.assertEqual(self.tip(key='a.B_c:1-2').amount_cents, 500)

    def test_a_tip_needs_one_of_the_tippers_own_cards(self):
        others = self.card_token(self.other)
        for token in (others, 'tok_ok_' + '0' * 24, 'nope', 5):
            status, _ = self.refusal(self.tip, card_token=token)
            self.assertEqual(status, 404, token)
        status, _ = self.refusal(self.tip, card_token=None)
        self.assertEqual(status, 400)
        self.assertNothingWritten()

    def test_you_cannot_tip_your_own_post(self):
        status, _ = self.refusal(self.tip, tipper=self.cora)
        self.assertEqual(status, 403)
        self.assertNothingWritten()

    def test_the_author_has_to_be_a_creator(self):
        post = self.add_post(self.fan)
        status, _ = self.refusal(self.tip, tipper=self.other, post=post)
        self.assertEqual(status, 409)
        self.assertNothingWritten()

    def test_a_post_the_tipper_may_not_read_is_a_404(self):
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            status, _ = self.refusal(self.tip)
        self.assertEqual(status, 404)
        self.assertNothingWritten()


class TipLedgerTests(Case):
    def test_a_tip_is_four_ledger_rows_and_the_creator_keeps_90_percent(self):
        tip = self.tip(5, key='k1')
        creator = self.account(self.cora)
        entries = ledger.group_entries('tip:%d:k1' % self.fan.id)
        self.assertEqual(
            [(e.account, e.type, e.amount_cents) for e in entries],
            [('external', 'charge', -500), (creator, 'earning', 500),
             (creator, 'fee', -50), ('platform', 'fee', 50)])
        payment = db.session.get(Payment, tip.payment_id)
        for entry in entries:
            self.assertEqual(entry.related_id, payment.id)
            self.assertEqual(entry.provider_ref, payment.provider_ref)
        self.assertEqual(entries[0].user_id, self.fan.id)
        self.assertEqual(ledger.balance(creator), 450)
        self.assertEqual(ledger.balance('platform'), 50)
        self.assertEqual(ledger.balance('external'), -500)
        self.check_books()

    def test_the_fee_is_10_percent_of_the_amount_in_cents(self):
        self.tip(1, key='one')
        self.assertEqual(ledger.balance(self.account(self.cora)), 90)
        self.assertEqual(ledger.balance('platform'), 10)

    def test_a_post_shows_how_many_tips_it_has_and_never_the_amounts(self):
        second = self.add_post(self.cora)
        db.session.commit()
        self.assertEqual(tips.tip_count(self.post.id), 0)
        self.tip(1)
        self.tip(200, tipper=self.other)
        self.assertEqual(tips.tip_count(self.post.id), 2)
        self.assertEqual(
            tips.tip_counts([self.post.id, second.id]),
            {self.post.id: 2, second.id: 0})
        self.assertEqual(tips.tip_counts([]), {})
        view = post_json(self.post, self.fan)
        self.assertEqual(
            [key for key in view if 'tip' in key or 'amount' in key], [])
        self.assertNotIn(20000, view.values())

    def test_a_tip_is_recorded_once_as_an_analytics_event(self):
        cora_id, post_id, fan_id = self.cora.id, self.post.id, self.fan.id
        with mock.patch('app.analytics.events.record_event') as record:
            self.tip(key='k1')
            self.tip(key='k1')
        record.assert_called_once_with(
            'tip', cora_id, post_id=post_id, actor_id=fan_id)

    def test_the_creator_is_told_without_names_or_amounts(self):
        tip = self.tip(5, note='great post')
        notice = db.session.scalar(sa.select(Notice))
        self.assertEqual((notice.kind, notice.user_id, notice.post_id),
                         ('payment_tip_received', self.cora.id,
                          self.post.id))
        self.assertEqual(
            json.loads(notice.data_json),
            {'text': 'Your post received a tip.',
             'url': '/post/%d' % self.post.id, 'payment_id': tip.payment_id})
        self.assertEqual(self.count(Notice), 1)


class TipKeyTests(Case):
    def tip_with(self, key, amount=5, post=None, tipper=None):
        tipper = tipper or self.fan
        return tips.tip_post(tipper, post or self.post, amount,
                             card_token=self.card_token(tipper), key=key)

    def test_the_same_key_tips_once(self):
        first, made = self.tip_with('once')
        again, repeated = self.tip_with('once')
        self.assertEqual((made, repeated), (True, False))
        self.assertEqual(first.id, again.id)
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(self.count(LedgerEntry), 4)
        self.assertEqual(ledger.balance(self.account(self.cora)), 450)
        self.assertEqual(usage.used('tip', self.fan.id, 'day'), 1)

    def test_the_key_with_another_amount_post_or_card_is_a_409(self):
        self.tip_with('once')
        elsewhere = self.add_post(self.cora)
        db.session.commit()
        month, year = expiry()
        second_card = cards.add_card(self.fan, OK_CARD, month, year, CVC)
        db.session.commit()
        for call in (
                lambda: self.tip_with('once', amount=7),
                lambda: self.tip_with('once', post=elsewhere),
                lambda: tips.tip_post(self.fan, self.post, 5,
                                      card_token=second_card.token,
                                      key='once')):
            status, _ = self.refusal(call)
            self.assertEqual(status, 409)
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(LedgerEntry), 4)

    def test_another_users_key_is_a_different_key(self):
        self.tip_with('once')
        self.tip_with('once', tipper=self.other)
        self.assertEqual(self.count(Tip), 2)
        self.assertEqual(self.count(Payment), 2)

    def test_a_tip_with_no_key_is_a_400_and_charges_nothing(self):
        token = self.card_token(self.fan)
        status, message = self.refusal(
            tips.tip_post, self.fan, self.post, 5, card_token=token)
        self.assertEqual(status, 400)
        self.assertIn('Idempotency-Key', message)
        self.assertNothingWritten()
        self.assertEqual(usage.used('tip', self.fan.id, 'day'), 0)

    def test_a_double_click_with_one_key_is_one_charge(self):
        for _ in range(3):
            self.tip_with('click')
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(self.count(LedgerEntry), 4)
        self.assertEqual(usage.used('tip', self.fan.id, 'day'), 1)


class TipBlockTests(Case):
    def assert_not_found(self):
        with mock.patch.object(provider, 'charge') as charge:
            status, message = self.refusal(self.tip)
        self.assertEqual((status, message), (404, 'Post not found.'))
        charge.assert_not_called()
        self.assertNothingWritten()

    def test_a_tipper_who_blocked_the_creator_gets_a_404(self):
        self.block(self.fan, self.cora)
        self.assert_not_found()

    def test_a_tipper_the_creator_blocked_gets_a_404(self):
        self.block(self.cora, self.fan)
        self.assert_not_found()

    def test_a_block_is_refused_before_the_cap_and_a_slot_is_never_taken(self):
        with at(CAP_NOW):
            for _ in range(20):
                self.tip(1)
            self.block(self.cora, self.fan)
            status, _ = self.refusal(self.tip, 1)
            self.assertEqual(usage.used('tip', self.fan.id, 'day'), 20)
        self.assertEqual(status, 404)
        self.assertEqual(self.count(Tip), 20)

    def test_a_block_between_other_users_changes_nothing(self):
        self.block(self.other, self.cora)
        self.block(self.fan, self.dana)
        self.assertEqual(self.tip().amount_cents, 500)


class TipEventTests(Case):
    def test_a_failing_analytics_event_never_breaks_the_tip(self):
        with mock.patch('app.analytics.events.record_event',
                        side_effect=RuntimeError('secret detail')), \
                self.assertLogs(self.app.logger, 'WARNING') as logs:
            tip = self.tip(5, key='k1')
        self.assertEqual(tip.amount_cents, 500)
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('secret detail', logs.output[0])
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(LedgerEntry), 4)
        self.assertEqual(self.count(Notice), 1)
        self.assertEqual(tips.tip_count(self.post.id), 1)
        self.assertEqual(ledger.balance(self.account(self.cora)), 450)

    def test_what_a_failing_event_had_staged_is_dropped_with_it(self):
        def stage_then_fail(*args, **kwargs):
            db.session.add(UsageCounter(scope='stray', subject_id=1,
                                        bucket='x', count=1))
            db.session.flush()
            raise RuntimeError('boom')
        with mock.patch('app.analytics.events.record_event',
                        side_effect=stage_then_fail), \
                self.assertLogs(self.app.logger, 'WARNING'):
            self.tip(5)
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(
            self.count(UsageCounter, UsageCounter.scope == 'stray'), 0)


class DailyCapTests(Case):
    def test_the_21st_tip_in_a_utc_day_is_a_429_with_the_time_left(self):
        with at(CAP_NOW):
            for _ in range(20):
                self.tip(1)
            with self.assertRaises(CreatorError) as caught:
                self.tip(1)
            self.assertEqual(usage.used('tip', self.fan.id, 'day'), 20)
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, SECONDS_TO_MIDNIGHT)
        self.assertNotIsInstance(caught.exception.message, str)
        self.assertEqual(self.count(Tip), 20)
        self.assertEqual(self.count(Payment), 20)
        self.assertEqual(self.count(LedgerEntry), 80)

    def test_the_count_starts_again_in_the_next_utc_day(self):
        with at(CAP_NOW):
            for _ in range(20):
                self.tip(1)
        with at(CAP_NOW + timedelta(days=1)):
            self.tip(1)
        self.assertEqual(self.count(Tip), 21)

    def test_the_cap_is_per_user(self):
        with at(CAP_NOW):
            for _ in range(20):
                self.tip(1)
            self.tip(1, tipper=self.other)
        self.assertEqual(self.count(Tip), 21)

    def test_a_refused_tip_does_not_use_a_slot(self):
        with at(CAP_NOW):
            for _ in range(25):
                status, _ = self.refusal(self.tip, 0)
                self.assertEqual(status, 400)
            self.assertEqual(usage.used('tip', self.fan.id, 'day'), 0)
            for _ in range(20):
                self.tip(1)
            status, _ = self.refusal(self.tip, 1)
        self.assertEqual(status, 429)

    def card_removed_after_lookup(self):
        """The way a tip's charge is really declined: the card the tipper
        named is removed between the lookup and the charge, and the provider
        declines a removed card."""
        real = cards.card_for

        def lookup(user, token):
            card = real(user, token)
            card.deleted_at = utcnow()
            db.session.flush()
            return card
        return mock.patch.object(cards, 'card_for', lookup)

    def test_the_decline_test_card_is_refused_when_added_so_it_cannot_tip(
            self):
        status, _ = self.refusal(
            cards.add_card, self.fan, DECLINE_CARD, *expiry(), CVC)
        self.assertEqual(status, 402)
        self.assertEqual(self.count(PaymentMethod), 0)
        status, _ = self.refusal(self.tip, card_token='tok_ok_' + '0' * 24)
        self.assertEqual(status, 404)
        self.assertEqual(usage.used('tip', self.fan.id, 'day'), 0)
        self.assertNothingWritten()

    def test_a_declined_charge_uses_the_slot_and_keeps_the_declined_payment(
            self):
        with at(CAP_NOW), self.card_removed_after_lookup():
            status, _ = self.refusal(self.tip, 5, key='k1')
            self.assertEqual(usage.used('tip', self.fan.id, 'day'), 1)
        self.assertEqual(status, 402)
        payment = provider.payment_for('tip:%d:k1' % self.fan.id)
        self.assertEqual(
            (payment.kind, payment.status, payment.error, payment.provider_ref,
             payment.amount_cents),
            ('tip', 'declined', 'card_removed', None, 500))
        for model in (Tip, LedgerEntry, Notice):
            self.assertEqual(self.count(model), 0, model.__name__)
        self.assertEqual(ledger.balance(self.account(self.cora)), 0)

    def test_declined_cards_run_down_the_day_like_any_other_try(self):
        declined = provider.ChargeResult('declined', None)
        with at(CAP_NOW), mock.patch.object(
                provider, 'charge', return_value=declined):
            for _ in range(20):
                status, _ = self.refusal(self.tip, 1)
                self.assertEqual(status, 402)
            status, _ = self.refusal(self.tip, 1)
            self.assertEqual(usage.used('tip', self.fan.id, 'day'), 20)
        self.assertEqual(status, 429)

    def test_any_other_failure_after_the_slot_is_taken_keeps_the_slot(self):
        with at(CAP_NOW), mock.patch.object(
                provider, 'charge', side_effect=RuntimeError('provider down')):
            with self.assertRaises(RuntimeError):
                self.tip(1)
            db.session.rollback()
            self.assertEqual(usage.used('tip', self.fan.id, 'day'), 1)
        for model in (Payment, Tip, LedgerEntry, Notice):
            self.assertEqual(self.count(model), 0, model.__name__)

    def test_a_repeat_of_a_key_uses_no_slot_even_at_the_cap(self):
        token = self.card_token(self.fan)
        with at(CAP_NOW):
            first, _ = tips.tip_post(self.fan, self.post, 1,
                                     card_token=token, key='first')
            for _ in range(19):
                self.tip(1)
            again, created = tips.tip_post(self.fan, self.post, 1,
                                           card_token=token, key='first')
            self.assertFalse(created)
            self.assertEqual(again.id, first.id)
            self.assertEqual(usage.used('tip', self.fan.id, 'day'), 20)
            status, _ = self.refusal(self.tip, 1)
        self.assertEqual(status, 429)


class RefundTests(Case):
    def date_payment(self, tip, days):
        self.stamp_payment(tip.payment_id, utcnow() - timedelta(days=days))

    def test_the_creator_refunds_a_tip_and_the_ledger_reverses_it_in_new_rows(
            self):
        tip = self.tip(5, key='k1')
        payment_id = tip.payment_id
        creator = self.account(self.cora)
        originals = [
            (e.id, e.account, e.type, e.amount_cents, e.balance_after)
            for e in db.session.scalars(
                sa.select(LedgerEntry).order_by(LedgerEntry.id))]
        refund = refunds.refund_payment(self.cora, payment_id)
        entries = ledger.group_entries('refund:%d' % payment_id)
        self.assertEqual(
            [(e.account, e.type, e.amount_cents) for e in entries],
            [('external', 'refund', 500), (creator, 'refund', -450),
             ('platform', 'refund', -50)])
        for entry in entries:
            self.assertEqual(entry.related_id, refund.id)
        self.assertEqual(self.count(LedgerEntry), 7)
        self.assertEqual(
            originals,
            [(e.id, e.account, e.type, e.amount_cents, e.balance_after)
             for e in db.session.scalars(
                 sa.select(LedgerEntry).order_by(LedgerEntry.id).limit(4))])
        for account in (creator, 'platform', 'external'):
            self.assertEqual(ledger.balance(account), 0, account)
        charged = db.session.get(Payment, payment_id)
        self.assertEqual((charged.status, charged.refunded_cents),
                         ('refunded', 500))
        self.assertEqual((refund.kind, refund.amount_cents), ('refund', 500))
        db.session.refresh(tip)
        self.assertEqual(tip.status, 'refunded')
        self.assertIsNotNone(tip.refunded_at)
        self.assertEqual(tips.tip_count(self.post.id), 0)
        self.check_books()

    def test_the_payer_is_told_and_the_refund_is_audited(self):
        tip = self.tip(5)
        refunds.refund_payment(self.cora, tip.payment_id)
        notice = db.session.scalar(
            sa.select(Notice).where(Notice.kind == 'payment_refunded'))
        self.assertEqual(notice.user_id, self.fan.id)
        self.assertEqual(
            json.loads(notice.data_json),
            {'text': 'A payment you made was refunded.',
             'payment_id': tip.payment_id})
        audit = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'payment_refunded'))
        self.assertEqual((audit.actor_id, audit.target_type, audit.target_id),
                         (self.cora.id, 'payment', tip.payment_id))
        self.assertEqual(json.loads(audit.detail_json),
                         {'amount_cents': 500, 'by': 'creator'})

    def test_a_second_refund_of_one_payment_is_a_409(self):
        tip = self.tip(5)
        refunds.refund_payment(self.cora, tip.payment_id)
        for actor in (self.cora, self.admin):
            status, _ = self.refusal(
                refunds.refund_payment, actor, tip.payment_id)
            self.assertEqual(status, 409)
        self.assertEqual(self.count(LedgerEntry), 7)
        self.assertEqual(self.count(Payment, Payment.kind == 'refund'), 1)

    def test_after_14_days_the_creator_gets_a_409_and_an_admin_can_refund(
            self):
        tip = self.tip(5)
        self.date_payment(tip, 15)
        status, _ = self.refusal(
            refunds.refund_payment, self.cora, tip.payment_id)
        self.assertEqual(status, 409)
        self.assertEqual(self.count(LedgerEntry), 4)
        refunds.refund_payment(self.admin, tip.payment_id)
        self.assertEqual(self.count(LedgerEntry), 7)
        self.assertEqual(ledger.balance(self.account(self.cora)), 0)
        audit = db.session.scalar(sa.select(AuditLog))
        self.assertEqual(json.loads(audit.detail_json)['by'], 'admin')

    def test_within_14_days_the_creator_may_still_refund(self):
        tip = self.tip(5)
        self.date_payment(tip, 13)
        refunds.refund_payment(self.cora, tip.payment_id)
        self.assertEqual(self.count(LedgerEntry), 7)

    def test_anyone_but_the_creator_and_admins_gets_a_404(self):
        tip = self.tip(5)
        for actor in (self.fan, self.other, self.dana):
            status, _ = self.refusal(
                refunds.refund_payment, actor, tip.payment_id)
            self.assertEqual(status, 404)
        self.assertEqual(self.count(LedgerEntry), 4)

    def test_an_id_that_is_not_a_payment_is_a_404(self):
        self.tip(5)
        for payment_id in (0, -1, 10 ** 6, 2 ** 31, 2 ** 63, 10 ** 30):
            for actor in (self.cora, self.admin):
                status, _ = self.refusal(
                    refunds.refund_payment, actor, payment_id)
                self.assertEqual(status, 404, payment_id)

    def test_a_top_up_and_a_refund_are_not_refundable(self):
        token = self.card_token(self.other)
        result = provider.charge(token, 5000, 'top:1', 'topup')
        topup = provider.payment_for('top:1')
        ledger.post_topup('top:1', self.other.id, 5000,
                          provider_ref=result.provider_ref,
                          related_id=topup.id)
        db.session.commit()
        topup_id = topup.id
        tip = self.tip(5)
        refund = refunds.refund_payment(self.cora, tip.payment_id)
        for payment_id in (topup_id, refund.id):
            status, _ = self.refusal(
                refunds.refund_payment, self.admin, payment_id)
            self.assertEqual(status, 409, payment_id)
            status, _ = self.refusal(
                refunds.refund_payment, self.cora, payment_id)
            self.assertEqual(status, 404, payment_id)
        self.assertEqual(ledger.balance(self.account(self.other)), 5000)

    def test_a_creator_may_refund_only_the_last_subscription_charge(self):
        first = self.charge_subscription('initial')
        last = self.charge_subscription('renewal')
        creator = self.account(self.cora)
        status, _ = self.refusal(refunds.refund_payment, self.cora, first)
        self.assertEqual(status, 409)
        self.assertEqual(self.count(LedgerEntry), 8)
        refunds.refund_payment(self.cora, last)
        self.assertEqual(ledger.balance(creator), 900)
        status, _ = self.refusal(refunds.refund_payment, self.cora, first)
        self.assertEqual(status, 409)
        refunds.refund_payment(self.admin, first)
        self.assertEqual(ledger.balance(creator), 0)
        self.assertEqual(ledger.balance('platform'), 0)
        self.check_books()

    def test_a_subscription_charge_older_than_14_days_is_a_409_for_the_creator(
            self):
        charge = self.charge_subscription('initial')
        self.stamp_payment(charge, utcnow() - timedelta(days=20))
        status, _ = self.refusal(refunds.refund_payment, self.cora, charge)
        self.assertEqual(status, 409)
        refunds.refund_payment(self.admin, charge)
        self.assertEqual(ledger.balance(self.account(self.cora)), 0)


class EarningsTests(Case):
    def figures(self, creator=None):
        found = earnings.summary((creator or self.cora).id, NOW)
        return (found['balance_cents'], found['pending_cents'],
                found['available_cents'], found['paid_out_cents'])

    def test_the_payout_is_due_each_monday_at_0600_utc(self):
        self.assertEqual(earnings.payout_due_at(datetime(2026, 12, 6, 10, 30)),
                         datetime(2026, 11, 30, 6, 0))
        for now, due in (
                (datetime(2026, 12, 6, 10, 30), datetime(2026, 12, 7, 6, 0)),
                (datetime(2026, 12, 7, 5, 59, 59),
                 datetime(2026, 12, 7, 6, 0)),
                (datetime(2026, 12, 7, 6, 0), datetime(2026, 12, 14, 6, 0))):
            self.assertEqual(earnings.next_payout_at(now), due)
        self.assertEqual(earnings.week_label(datetime(2026, 12, 6, 23, 59)),
                         '2026-W49')
        self.assertEqual(earnings.week_label(datetime(2026, 12, 7)), WEEK)
        self.assertEqual(earnings.week_label(datetime(2027, 1, 1)),
                         '2026-W53')

    def test_a_charge_is_pending_for_7_days_and_then_available(self):
        self.earn(1000, NOW - timedelta(days=8))
        self.earn(1000, NOW - timedelta(days=7))
        self.earn(2000, NOW - timedelta(days=1))
        self.assertEqual(self.figures(), (3600, 1800, 1800, 0))

    def test_refunding_a_pending_tip_leaves_the_available_money_alone(self):
        old = self.tip(10, key='old')
        new = self.tip(10, tipper=self.other, key='new')
        self.age_tip(old, NOW - timedelta(days=8))
        self.age_tip(new, NOW - timedelta(days=1))
        self.assertEqual(self.figures(), (1800, 900, 900, 0))
        refunds.refund_payment(self.cora, new.payment_id)
        self.assertEqual(self.figures(), (900, 0, 900, 0))

    def test_refunding_an_old_tip_lowers_what_is_available(self):
        old = self.tip(10, key='old')
        new = self.tip(10, tipper=self.other, key='new')
        self.age_tip(old, NOW - timedelta(days=8))
        self.age_tip(new, NOW - timedelta(days=9))
        self.assertEqual(self.figures(), (1800, 0, 1800, 0))
        refunds.refund_payment(self.cora, old.payment_id)
        self.assertEqual(self.figures(), (900, 0, 900, 0))

    def test_a_top_up_is_not_earnings(self):
        ledger.post_topup('top:1', self.other.id, 10000)
        db.session.commit()
        self.stamp_ledger(NOW - timedelta(days=30),
                          LedgerEntry.group_key == 'top:1')
        found = earnings.summary(self.other.id, NOW)
        self.assertEqual(
            (found['balance_cents'], found['earned_cents'],
             found['pending_cents'], found['available_cents']),
            (10000, 0, 0, 0))

    def test_the_weeks_and_the_csv_add_up_to_the_ledger(self):
        self.earn(1000, datetime(2026, 11, 25, 12, 0))
        self.earn(2000, datetime(2026, 12, 2, 9, 0))
        ledger.post_payout('po:1', self.cora.id, 1000)
        db.session.commit()
        self.stamp_ledger(datetime(2026, 12, 3, 6, 0),
                          LedgerEntry.group_key == 'po:1')
        found = earnings.summary(self.cora.id, NOW)
        self.assertEqual(
            [(w['week'], w['week_start'], w['earned_cents'],
              w['refunded_cents'], w['paid_out_cents'], w['net_cents'])
             for w in found['weeks']],
            [('2026-W49', date(2026, 11, 30), 1800, 0, 1000, 1800),
             ('2026-W48', date(2026, 11, 23), 900, 0, 0, 900)])
        self.assertEqual(
            (found['balance_cents'], found['earned_cents'],
             found['paid_out_cents']), (1700, 2700, 1000))
        text = earnings.weeks_csv(self.cora.id, NOW)
        self.assertEqual(
            text.splitlines()[0],
            'week,week_start,earned_cents,refunded_cents,paid_out_cents')
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual([row['week'] for row in rows],
                         ['2026-W49', '2026-W48'])
        self.assertEqual(
            sum(int(row['earned_cents']) - int(row['refunded_cents'])
                - int(row['paid_out_cents']) for row in rows),
            ledger.balance(self.account(self.cora)))

    def test_a_refund_is_a_week_of_its_own_in_the_figures(self):
        tip = self.tip(10)
        self.age_tip(tip, datetime(2026, 11, 25, 12, 0))
        refunds.refund_payment(self.cora, tip.payment_id)
        self.stamp_ledger(datetime(2026, 12, 2, 9, 0),
                          LedgerEntry.type == ledger.REFUND)
        found = earnings.summary(self.cora.id, NOW)
        self.assertEqual(
            [(w['week'], w['earned_cents'], w['refunded_cents'])
             for w in found['weeks']],
            [('2026-W49', 0, 900), ('2026-W48', 900, 0)])
        self.assertEqual(found['balance_cents'], 0)

    def test_the_overview_lists_the_recent_charges_and_the_next_payout(self):
        tip = self.tip(5)
        found = earnings.overview(self.cora.id, NOW)
        self.assertEqual(found['min_payout_cents'], 2000)
        self.assertEqual(found['next_payout_at'], datetime(2026, 12, 14, 6))
        self.assertEqual(
            [{key: value for key, value in item.items()
              if key != 'created_at'} for item in found['payments']],
            [{'payment_id': tip.payment_id, 'kind': 'tip',
              'amount_cents': 500, 'refunded': False}])

    def test_someone_with_no_earnings_has_zeros_and_an_empty_csv(self):
        self.assertEqual(self.figures(self.fan), (0, 0, 0, 0))
        self.assertEqual(
            earnings.weeks_csv(self.fan.id, NOW),
            'week,week_start,earned_cents,refunded_cents,paid_out_cents\n')

    def reference(self, creator, now):
        """The figures of `earnings.summary` as they were first computed:
        every row of the account read into Python and added up one by one."""
        account = ledger.user_account(creator.id)
        rows = db.session.execute(
            sa.select(LedgerEntry.created_at, LedgerEntry.type,
                      LedgerEntry.amount_cents, LedgerEntry.provider_ref,
                      LedgerEntry.group_key)
            .where(LedgerEntry.account == account,
                   LedgerEntry.type.in_(('earning', 'fee', 'refund',
                                         'payout')))
            .order_by(LedgerEntry.id)).all()
        cutoff = now - timedelta(days=7)
        recent = [(ref, group) for created_at, kind, _, ref, group in rows
                  if kind == 'earning' and created_at > cutoff]
        recent_refs = {ref for ref, _ in recent if ref is not None}
        recent_groups = {group for _, group in recent}
        earned = paid_out = pending = 0
        weeks = {}
        for created_at, kind, amount, ref, group in rows:
            week = weeks.setdefault(earnings.week_start(created_at),
                                    earnings.empty_week())
            if kind == 'payout':
                paid_out -= amount
                week['paid_out_cents'] -= amount
                continue
            earned += amount
            if kind == 'refund':
                week['refunded_cents'] -= amount
                if ref in recent_refs:
                    pending += amount
            else:
                week['earned_cents'] += amount
                if group in recent_groups:
                    pending += amount
        balance = ledger.balance(account)
        pending = max(0, pending)
        return {
            'balance_cents': balance, 'earned_cents': earned,
            'pending_cents': pending,
            'available_cents': max(
                0, min(balance, earned - paid_out) - pending),
            'paid_out_cents': paid_out,
            'weeks': [
                {'week': earnings.week_label(start),
                 'week_start': start.date(), **week,
                 'net_cents': week['earned_cents'] - week['refunded_cents']}
                for start, week in sorted(weeks.items(), reverse=True)]}

    def test_the_sql_figures_equal_the_per_row_computation_on_a_mixed_ledger(
            self):
        old = self.tip(10, key='old')
        recent = self.tip(10, tipper=self.other, key='recent')
        kept = self.tip(5, tipper=self.other, key='kept')
        self.age_tip(old, NOW - timedelta(days=40))
        self.age_tip(recent, NOW - timedelta(days=1))
        self.age_tip(kept, datetime(2026, 11, 29, 23, 59, 59))
        self.earn(1000, NOW - timedelta(days=60))
        self.earn(700, datetime(2026, 11, 30, 0, 0, 0))
        self.earn(2000, NOW - timedelta(days=2))
        for tip, when in ((old, NOW - timedelta(days=2)),
                          (recent, NOW - timedelta(hours=12))):
            refunds.refund_payment(self.cora, tip.payment_id)
            self.stamp_ledger(when, LedgerEntry.group_key
                              == 'refund:%d' % tip.payment_id)
        ledger.post_payout('po:1', self.cora.id, 1000)
        ledger.post_topup('top:1', self.cora.id, 5000)
        db.session.commit()
        self.stamp_ledger(NOW - timedelta(days=3),
                          LedgerEntry.group_key == 'po:1')
        self.stamp_ledger(NOW - timedelta(days=20),
                          LedgerEntry.group_key == 'top:1')
        found = earnings.summary(self.cora.id, NOW, weeks=300)
        self.assertEqual(found['pending_cents'], 1800)
        self.assertEqual(found['paid_out_cents'], 1000)
        self.assertGreater(found['available_cents'], 0)
        self.assertEqual(len(found['weeks']), 4)
        for now in (NOW, NOW + timedelta(days=5), NOW + timedelta(days=30)):
            for creator in (self.cora, self.dana, self.fan, self.other):
                self.assertEqual(
                    earnings.summary(creator.id, now, weeks=300),
                    self.reference(creator, now), (creator.username, now))
        self.check_books()

    def test_the_overview_has_52_weeks_and_the_csv_104_but_totals_cover_all(
            self):
        self.earn(1000, datetime(2025, 12, 15, 0, 0, 0))
        self.earn(2000, datetime(2025, 12, 14, 23, 59, 59))
        self.earn(3000, datetime(2024, 12, 16, 0, 0, 0))
        self.earn(4000, datetime(2024, 12, 15, 23, 59, 59))
        overview = earnings.overview(self.cora.id, NOW)
        self.assertEqual([week['week_start'] for week in overview['weeks']],
                         [date(2025, 12, 15)])
        rows = list(csv.DictReader(io.StringIO(
            earnings.weeks_csv(self.cora.id, NOW))))
        self.assertEqual([row['week_start'] for row in rows],
                         ['2025-12-15', '2025-12-08', '2024-12-16'])
        self.assertEqual([row['earned_cents'] for row in rows],
                         ['900', '1800', '2700'])
        everything = earnings.summary(self.cora.id, NOW, weeks=300)
        self.assertEqual(len(everything['weeks']), 4)
        for found in (overview, earnings.summary(self.cora.id, NOW, weeks=0),
                      everything):
            self.assertEqual(
                (found['balance_cents'], found['earned_cents'],
                 found['pending_cents'], found['available_cents']),
                (9000, 9000, 0, 9000))
        self.assertEqual(earnings.summary(self.cora.id, NOW, weeks=0)['weeks'],
                         [])

    def test_the_week_is_grouped_in_the_database_on_postgresql_too(self):
        from sqlalchemy.dialects import postgresql
        bind = mock.Mock()
        bind.dialect.name = 'postgresql'
        with mock.patch.object(db.session, 'get_bind', return_value=bind):
            expression = earnings.week_column()
        text = str(expression.compile(dialect=postgresql.dialect()))
        self.assertIn("date_trunc('week', ledger_entry.created_at)", text)
        self.assertIn('AS DATE', text)


class PayoutTests(Case):
    def job(self, now=NOW, **limits):
        return payouts.payouts_job(now, **limits)

    def add_creators(self, count):
        """`count` more creators with 25 dollars each, old enough to be
        available, in creation order."""
        found = []
        for number in range(count):
            creator = self.add_user('extra%d' % number, is_creator=True)
            self.earn(2500, NOW - timedelta(days=8), creator)
            found.append(creator)
        return found

    def test_a_creator_with_20_dollars_available_is_paid_all_of_it(self):
        self.earn(2500, NOW - timedelta(days=8))
        counts = self.job()
        self.assertEqual(counts, {'due': 1, 'paid': 1, 'paid_cents': 2250,
                                  'skipped': 0, 'failed': 0, 'deferred': 0})
        key = 'payout:%d:%s' % (self.cora.id, WEEK)
        payment = provider.payment_for(key)
        self.assertEqual(
            (payment.kind, payment.user_id, payment.amount_cents,
             payment.status),
            ('payout', self.cora.id, 2250, 'succeeded'))
        creator = self.account(self.cora)
        self.assertEqual(
            [(e.account, e.type, e.amount_cents)
             for e in ledger.group_entries(key)],
            [(creator, 'payout', -2250), ('external', 'payout', 2250)])
        self.assertEqual(ledger.balance(creator), 0)
        found = earnings.summary(self.cora.id, NOW)
        self.assertEqual((found['paid_out_cents'], found['available_cents']),
                         (2250, 0))
        notice = db.session.scalar(sa.select(Notice).where(
            Notice.kind == 'payment_payout_paid'))
        self.assertEqual(notice.user_id, self.cora.id)
        audit = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'payment_payout_paid'))
        self.assertIsNone(audit.actor_id)
        self.check_books()

    def test_nothing_is_due_before_monday_0600_utc(self):
        self.earn(2500, NOW - timedelta(days=8))
        self.assertEqual(self.job(datetime(2026, 12, 7, 5, 59, 59)), ZERO)
        self.assertEqual(self.count(Payment), 0)
        self.assertEqual(self.job(NOW)['paid'], 1)

    def test_a_week_is_paid_once_however_often_the_job_runs(self):
        self.earn(2500, NOW - timedelta(days=8))
        self.assertEqual(self.job()['paid'], 1)
        self.earn(2500, NOW - timedelta(days=8))
        for later in (NOW, NOW + timedelta(hours=3),
                      NOW + timedelta(days=3)):
            self.assertEqual(self.job(later), ZERO)
        self.assertEqual(self.payout_payments(), 1)
        counts = self.job(NOW + timedelta(days=7))
        self.assertEqual((counts['paid'], counts['paid_cents']), (1, 2250))
        self.assertEqual(self.payout_payments(), 2)

    def test_a_balance_under_20_dollars_is_skipped(self):
        self.earn(2221, NOW - timedelta(days=8))
        self.assertEqual(
            self.job(), {'due': 1, 'paid': 0, 'paid_cents': 0, 'skipped': 1,
                         'failed': 0, 'deferred': 0})
        self.assertEqual(self.count(Payment), 0)
        self.assertEqual(ledger.balance(self.account(self.cora)), 1999)

    def test_exactly_20_dollars_is_paid(self):
        self.earn(2222, NOW - timedelta(days=8))
        counts = self.job()
        self.assertEqual((counts['paid'], counts['paid_cents']), (1, 2000))

    def test_only_what_is_available_is_paid_and_the_pending_part_waits(self):
        self.earn(2500, NOW - timedelta(days=8))
        self.earn(1000, NOW - timedelta(days=1))
        self.assertEqual(self.job()['paid_cents'], 2250)
        found = earnings.summary(self.cora.id, NOW)
        self.assertEqual(
            (found['balance_cents'], found['pending_cents'],
             found['available_cents']), (900, 900, 0))

    def test_a_refund_after_a_payout_is_netted_from_the_next_payout(self):
        tip = self.tip(100, key='big')
        self.age_tip(tip, NOW - timedelta(days=8))
        self.assertEqual(self.job()['paid_cents'], 9000)
        refunds.refund_payment(self.cora, tip.payment_id)
        creator = self.account(self.cora)
        self.assertEqual(ledger.balance(creator), -9000)
        self.assertEqual(ledger.balance('platform'), 0)
        self.assertEqual(self.figures_available(), 0)
        self.earn(12000, NOW - timedelta(days=8))
        week_two = self.job(NOW + timedelta(days=7))
        self.assertEqual(
            week_two, {'due': 1, 'paid': 0, 'paid_cents': 0, 'skipped': 1,
                       'failed': 0, 'deferred': 0})
        self.assertEqual(ledger.balance(creator), 1800)
        self.earn(500, NOW - timedelta(days=8))
        week_three = self.job(NOW + timedelta(days=14))
        self.assertEqual(week_three['paid_cents'], 2250)
        self.assertEqual(ledger.balance(creator), 0)
        self.assertEqual(self.payout_payments(), 2)
        self.check_books()

    def figures_available(self):
        return earnings.summary(self.cora.id, NOW)['available_cents']

    def test_a_brand_top_up_is_never_paid_out(self):
        ledger.post_topup('top:1', self.cora.id, 10000)
        db.session.commit()
        self.stamp_ledger(NOW - timedelta(days=30),
                          LedgerEntry.group_key == 'top:1')
        self.assertEqual(
            self.job(), {'due': 1, 'paid': 0, 'paid_cents': 0, 'skipped': 0,
                         'failed': 0, 'deferred': 0})
        self.assertEqual(self.payout_payments(), 0)
        self.earn(2500, NOW - timedelta(days=8))
        counts = self.job(NOW + timedelta(days=7))
        self.assertEqual((counts['paid'], counts['paid_cents']), (1, 2250))
        self.assertEqual(ledger.balance(self.account(self.cora)), 10000)

    def test_only_users_with_earning_rows_are_candidates(self):
        bucket = 'week:' + WEEK
        ledger.post_topup('top:1', self.fan.id, 500000)
        ledger.post_topup('top:2', self.cora.id, 10000)
        db.session.commit()
        self.assertEqual(payouts.candidate_ids(bucket, 10), [])
        self.assertEqual(payouts.remaining(bucket), 0)
        self.earn(2500, NOW - timedelta(days=8), self.cora)
        self.earn(2500, NOW - timedelta(days=8), self.dana)
        self.assertEqual(payouts.candidate_ids(bucket, 10),
                         [self.cora.id, self.dana.id])
        self.assertEqual(payouts.remaining(bucket), 2)
        counts = self.job()
        self.assertEqual((counts['paid'], counts['skipped']), (2, 0))
        self.assertEqual(ledger.balance(self.account(self.fan)), 500000)
        self.assertEqual(self.payout_payments(), 2)

    def test_a_creator_is_paid_once_per_week_even_if_asked_again(self):
        self.earn(2500, NOW - timedelta(days=8))
        self.assertEqual(payouts.pay_creator(self.cora.id, WEEK, NOW), 2250)
        self.earn(2500, NOW - timedelta(days=8))
        self.assertEqual(payouts.pay_creator(self.cora.id, WEEK, NOW), 0)
        self.assertEqual(self.payout_payments(), 1)
        self.assertEqual(ledger.balance(self.account(self.cora)), 2250)
        self.assertEqual(
            payouts.pay_creator(self.cora.id, '2026-W51', NOW), 2250)

    def test_one_failure_does_not_stop_the_others_and_the_week_is_retried(
            self):
        self.earn(2500, NOW - timedelta(days=8), self.cora)
        self.earn(2500, NOW - timedelta(days=8), self.dana)
        real = ledger.post_payout
        calls = []

        def flaky(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1:
                raise ValueError('boom')
            return real(*args, **kwargs)
        with mock.patch.object(ledger, 'post_payout', flaky), \
                self.assertLogs(self.app.logger, 'ERROR') as logs:
            counts = self.job()
        self.assertEqual(counts, {'due': 1, 'paid': 1, 'paid_cents': 2250,
                                  'skipped': 0, 'failed': 1, 'deferred': 0})
        self.assertIn('ValueError', logs.output[0])
        self.assertNotIn('boom', logs.output[0])
        self.assertEqual(self.payout_payments(), 1)
        self.assertEqual(
            self.job(), {'due': 1, 'paid': 1, 'paid_cents': 2250,
                         'skipped': 0, 'failed': 0, 'deferred': 0})
        self.assertEqual(self.payout_payments(), 2)
        self.assertEqual(self.job(), ZERO)
        self.check_books()

    def test_a_failing_creator_never_blocks_the_rest_and_is_tried_again(self):
        creators = self.add_creators(3)
        failing = creators[0].id
        real = ledger.post_payout

        def flaky(key, creator_id, *args, **kwargs):
            if creator_id == failing:
                raise ValueError('boom')
            return real(key, creator_id, *args, **kwargs)
        with mock.patch.object(ledger, 'post_payout', flaky), \
                self.assertLogs(self.app.logger, 'ERROR'):
            counts = self.job(limit=10)
        self.assertEqual((counts['paid'], counts['failed']), (2, 1))
        self.assertFalse(payouts.week_done('week:' + WEEK))
        self.assertEqual(payouts.candidate_ids('week:' + WEEK, 10), [failing])
        self.assertEqual(self.job()['paid'], 1)
        self.assertEqual(self.payout_payments(), 3)

    def test_a_run_stops_at_its_creator_limit_and_the_next_one_finishes(self):
        creators = self.add_creators(3)
        bucket = 'week:' + WEEK
        first = self.job(limit=2)
        self.assertEqual(
            (first['due'], first['paid'], first['paid_cents'],
             first['failed'], first['deferred']), (1, 2, 4500, 0, 1))
        self.assertFalse(payouts.week_done(bucket))
        self.assertEqual(payouts.candidate_ids(bucket, 10), [creators[2].id])
        paid = [creator.id for creator in creators if
                provider.payment_for('payout:%d:%s' % (creator.id, WEEK))]
        self.assertEqual(paid, [creators[0].id, creators[1].id])
        second = self.job(limit=2)
        self.assertEqual((second['paid'], second['deferred']), (1, 0))
        self.assertTrue(payouts.week_done(bucket))
        self.assertEqual(self.payout_payments(), 3)
        self.assertEqual(self.job(), ZERO)
        self.assertEqual(self.payout_payments(), 3)
        self.check_books()

    def test_a_run_stops_cleanly_when_its_time_is_up_and_nobody_is_paid_twice(
            self):
        creators = self.add_creators(4)
        bucket = 'week:' + WEEK
        ticks = iter([0, 10, 100, 299, 300, 9999])

        def clock():
            return next(ticks)
        first = self.job(clock=clock, seconds=300)
        self.assertEqual((first['paid'], first['failed'], first['deferred']),
                         (3, 0, 1))
        self.assertFalse(payouts.week_done(bucket))
        self.assertEqual(self.payout_payments(), 3)
        self.assertEqual(payouts.candidate_ids(bucket, 10), [creators[3].id])
        second = self.job(clock=lambda: 0.0)
        self.assertEqual((second['paid'], second['deferred']), (1, 0))
        self.assertTrue(payouts.week_done(bucket))
        self.assertEqual(self.payout_payments(), 4)
        for creator in creators:
            self.assertEqual(ledger.balance(self.account(creator)), 0)
        self.assertEqual(self.job(clock=lambda: 0.0), ZERO)
        self.assertEqual(self.payout_payments(), 4)

    def test_a_run_that_is_out_of_time_at_once_pays_nobody_and_marks_nothing(
            self):
        self.add_creators(2)
        ticks = iter([0, 500])
        counts = self.job(clock=lambda: next(ticks), seconds=300)
        self.assertEqual((counts['due'], counts['paid'], counts['deferred']),
                         (1, 0, 2))
        self.assertFalse(payouts.week_done('week:' + WEEK))
        self.assertEqual(self.payout_payments(), 0)
        self.assertEqual(self.job()['paid'], 2)

    def test_a_run_is_bounded_by_200_creators_and_300_seconds(self):
        parameters = inspect.signature(payouts.payouts_job).parameters
        self.assertEqual(parameters['limit'].default, 200)
        self.assertEqual(parameters['seconds'].default, 300)
        self.assertIs(parameters['clock'].default, time.monotonic)
        self.assertEqual((payouts.RUN_LIMIT, payouts.RUN_SECONDS),
                         (200, 300))

    def test_the_job_is_registered_and_run_job_returns_its_counts(self):
        self.assertIn('payouts', jobs.list_jobs())
        self.earn(2500, NOW - timedelta(days=8))
        self.assertEqual(jobs.run_job('payouts', NOW)['paid_cents'], 2250)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        self.ids = {}
        self.tokens = {}
        self.tips_sent = 0
        with self.app.app_context():
            db.create_all()
            users = {}
            for name, fields in (
                    ('cora', {'is_creator': True}),
                    ('dana', {'is_creator': True}), ('fan', {}),
                    ('other', {}), ('admin', {'is_admin': True})):
                users[name] = User(username=name, email=name + '@example.com',
                                   **fields)
                db.session.add(users[name])
            db.session.flush()
            posts = {'post': Post(body='hello', author=users['cora']),
                     'hidden': Post(body='secret', author=users['cora'],
                                    hidden=True),
                     'plain': Post(body='mine', author=users['fan'])}
            db.session.add_all(posts.values())
            month, year = expiry()
            card = cards.add_card(users['fan'], OK_CARD, month, year, CVC)
            other_card = cards.add_card(users['other'], OK_CARD, month, year,
                                        CVC)
            db.session.commit()
            for name, user in users.items():
                self.ids[name] = user.id
                self.tokens[name] = user.get_token()
            for name, post in posts.items():
                self.ids['post:' + name] = post.id
            self.card = card.token
            self.other_card = other_card.token
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def send(self, method, url, user='fan', **kwargs):
        headers = dict(kwargs.pop('headers', {}))
        if user is not None:
            headers['Authorization'] = 'Bearer ' + self.tokens[user]
        return getattr(self.client, method)(url, headers=headers, **kwargs)

    def tip_url(self, post='post'):
        return '/api/posts/%d/tips' % self.ids['post:' + post]

    def tip(self, user='fan', post='post', **fields):
        """A tip with a key of its own, unless the test names one: a tip with
        no key is a 400."""
        self.tips_sent += 1
        body = {'amount': 5, 'card_token': self.card,
                'idempotency_key': 'k%d' % self.tips_sent, **fields}
        return self.send('post', self.tip_url(post), user, json=body)

    def block(self, blocker, blocked):
        with self.app.app_context():
            db.session.add(UserBlock(blocker_id=self.ids[blocker],
                                     blocked_id=self.ids[blocked]))
            db.session.commit()

    def used(self, user):
        with self.app.app_context():
            return usage.used('tip', self.ids[user], 'day')

    def count(self, model):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model))

    def test_every_endpoint_needs_a_token(self):
        for method, url in (
                ('post', self.tip_url()), ('get', self.tip_url()),
                ('post', '/api/payments/1/refund'),
                ('get', '/api/me/earnings'), ('get', '/api/me/earnings.csv'),
                ('get', '/api/admin/ledger?user=1')):
            response = self.send(method, url, None)
            self.assertEqual(response.status_code, 401, url)

    def test_a_tip_answers_201_and_a_repeat_of_its_key_200(self):
        response = self.tip(note='nice', idempotency_key='k1')
        self.assertEqual(response.status_code, 201, response.get_json())
        body = response.get_json()
        self.assertEqual(
            set(body), {'id', 'post_id', 'amount', 'amount_cents', 'note',
                        'payment_id', 'tip_count', 'created_at'})
        self.assertEqual(
            (body['post_id'], body['amount'], body['amount_cents'],
             body['note'], body['tip_count']),
            (self.ids['post:post'], 5, 500, 'nice', 1))
        again = self.tip(note='nice', idempotency_key='k1')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()['id'], body['id'])
        self.assertEqual(again.get_json()['tip_count'], 1)
        self.assertEqual(self.count(Tip), 1)

    def test_the_idempotency_key_header_works_like_the_body_field(self):
        headers = {'Idempotency-Key': 'hk'}
        first = self.send('post', self.tip_url(), json={
            'amount': 3, 'card_token': self.card}, headers=headers)
        second = self.send('post', self.tip_url(), json={
            'amount': 3, 'card_token': self.card}, headers=headers)
        self.assertEqual((first.status_code, second.status_code), (201, 200))
        self.assertEqual(first.get_json()['id'], second.get_json()['id'])
        third = self.send('post', self.tip_url(), json={
            'amount': 3, 'card_token': self.card, 'idempotency_key': 'bk'})
        fourth = self.send('post', self.tip_url(), json={
            'amount': 3, 'card_token': self.card, 'idempotency_key': 'bk'})
        self.assertEqual((third.status_code, fourth.status_code), (201, 200))
        self.assertEqual(self.count(Tip), 2)
        self.assertEqual(self.count(Payment), 2)

    def test_a_tip_needs_a_key_and_a_double_click_is_one_charge(self):
        body = {'amount': 5, 'card_token': self.card}
        refused = (
            self.send('post', self.tip_url(), json=body),
            self.send('post', self.tip_url(), json={**body, 'key': 'old'}),
            self.send('post', self.tip_url(), json=body,
                      headers={'Idempotency-Key': ''}),
            self.send('post', self.tip_url(), json=body,
                      headers={'Idempotency-Key': 'k' * 49}),
            self.send('post', self.tip_url(), json=body,
                      headers={'Idempotency-Key': 'a b'}),
            self.send('post', self.tip_url(), json={
                **body, 'idempotency_key': ''}),
            self.send('post', self.tip_url(), json={
                **body, 'idempotency_key': 'a\u0000b'}),
            self.send('post', self.tip_url(), json={
                **body, 'idempotency_key': 5}))
        for response in refused:
            self.assertEqual(response.status_code, 400, response.get_json())
        self.assertIn('Idempotency-Key', refused[0].get_json()['message'])
        for model in (Tip, Payment, LedgerEntry, UsageCounter):
            self.assertEqual(self.count(model), 0, model.__name__)
        sent = [self.send('post', self.tip_url(), json={
            **body, 'idempotency_key': 'k' * 48}) for _ in range(3)]
        self.assertEqual([r.status_code for r in sent], [201, 200, 200])
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(self.count(LedgerEntry), 4)
        self.assertEqual(self.used('fan'), 1)

    def test_a_refused_tip_writes_nothing(self):
        cases = (
            (self.tip(amount=0), 400),
            (self.tip(amount='5'), 400),
            (self.tip(note='x' * 141), 400),
            (self.tip(card_token=None), 400),
            (self.tip(card_token=self.other_card), 404),
            (self.tip(user='cora'), 403),
            (self.tip(user='other', post='plain'), 409),
            (self.tip(post='hidden'), 404),
            (self.send('post', self.tip_url(), json=['5']), 400),
            (self.send('post', '/api/posts/999999/tips', json={}), 404))
        for response, status in cases:
            self.assertEqual(response.status_code, status,
                             response.get_json())
        for post_id in (2 ** 31, 2 ** 40, 2 ** 63, 10 ** 30):
            response = self.send('post', '/api/posts/%d/tips' % post_id,
                                 json={'amount': 5, 'card_token': self.card})
            self.assertEqual(response.status_code, 404, post_id)
        self.assertEqual(self.count(Tip), 0)
        self.assertEqual(self.count(Payment), 0)
        self.assertEqual(self.count(LedgerEntry), 0)

    def test_a_post_in_a_block_with_the_tipper_is_a_404_either_way(self):
        for blocker, blocked in (('fan', 'cora'), ('cora', 'fan')):
            self.block(blocker, blocked)
            response = self.tip()
            self.assertEqual(response.status_code, 404, (blocker, blocked))
            with self.app.app_context():
                db.session.execute(sa.delete(UserBlock))
                db.session.commit()
        for model in (Tip, Payment, LedgerEntry, UsageCounter):
            self.assertEqual(self.count(model), 0, model.__name__)
        self.assertEqual(self.tip().status_code, 201)

    def test_a_declined_charge_is_a_402_that_uses_the_slot(self):
        real = cards.card_for

        def lookup(user, token):
            card = real(user, token)
            card.deleted_at = utcnow()
            db.session.flush()
            return card
        with mock.patch.object(cards, 'card_for', lookup):
            response = self.tip(idempotency_key='k1')
        self.assertEqual(response.status_code, 402, response.get_json())
        self.assertEqual(self.used('fan'), 1)
        with self.app.app_context():
            payment = provider.payment_for('tip:%d:k1' % self.ids['fan'])
            self.assertEqual((payment.status, payment.error),
                             ('declined', 'card_removed'))
        self.assertEqual(self.count(Payment), 1)
        for model in (Tip, LedgerEntry, Notice):
            self.assertEqual(self.count(model), 0, model.__name__)

    def test_the_decline_test_card_cannot_be_added(self):
        month, year = expiry()
        response = self.send('post', '/api/payments/cards', json={
            'number': DECLINE_CARD, 'exp_month': month, 'exp_year': year,
            'cvc': CVC})
        self.assertEqual(response.status_code, 402, response.get_json())
        self.assertEqual(self.used('fan'), 0)

    def test_the_21st_tip_of_a_day_is_a_429_with_retry_after(self):
        with at(CAP_NOW):
            for _ in range(20):
                self.assertEqual(self.tip(amount=1).status_code, 201)
            response = self.tip(amount=1)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['Retry-After'],
                         str(SECONDS_TO_MIDNIGHT))
        self.assertIn('20', response.get_json()['message'])
        self.assertEqual(self.count(Tip), 20)

    def test_the_creator_refunds_a_tip_once(self):
        payment_id = self.tip().get_json()['payment_id']
        url = '/api/payments/%d/refund' % payment_id
        for user in ('fan', 'other'):
            self.assertEqual(self.send('post', url, user).status_code, 404)
        response = self.send('post', url, 'cora')
        self.assertEqual(response.status_code, 200, response.get_json())
        body = response.get_json()
        self.assertEqual(set(body), {'id', 'payment_id', 'amount_cents',
                                     'refunded_at'})
        self.assertEqual((body['payment_id'], body['amount_cents']),
                         (payment_id, 500))
        for user in ('cora', 'admin'):
            self.assertEqual(self.send('post', url, user).status_code, 409)
        self.assertEqual(self.count(LedgerEntry), 7)

    def test_an_old_tip_is_refunded_by_an_admin_only(self):
        payment_id = self.tip().get_json()['payment_id']
        with self.app.app_context():
            db.session.execute(
                sa.update(Payment.__table__).where(Payment.id == payment_id)
                .values(created_at=utcnow() - timedelta(days=20)))
            db.session.commit()
        url = '/api/payments/%d/refund' % payment_id
        self.assertEqual(self.send('post', url, 'cora').status_code, 409)
        self.assertEqual(self.send('post', url, 'admin').status_code, 200)

    def test_a_refund_of_an_id_that_is_too_big_or_unknown_is_a_404(self):
        for payment_id in (999999, 2 ** 31, 2 ** 63, 10 ** 30):
            for user in ('cora', 'admin'):
                response = self.send(
                    'post', '/api/payments/%d/refund' % payment_id, user)
                self.assertEqual(response.status_code, 404, payment_id)

    def test_earnings_show_the_ledger_and_the_csv_matches(self):
        self.tip(amount=10)
        body = self.send('get', '/api/me/earnings', 'cora').get_json()
        self.assertEqual(
            (body['balance_cents'], body['pending_cents'],
             body['available_cents'], body['paid_out_cents'],
             body['min_payout_cents']), (900, 900, 0, 0, 2000))
        self.assertEqual(len(body['weeks']), 1)
        self.assertEqual(body['weeks'][0]['earned_cents'], 900)
        self.assertEqual([p['kind'] for p in body['payments']], ['tip'])
        self.assertTrue(body['next_payout_at'].endswith('+00:00'))
        response = self.send('get', '/api/me/earnings.csv', 'cora')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers['Content-Type']
                        .startswith('text/csv'))
        self.assertIn('earnings.csv', response.headers['Content-Disposition'])
        rows = list(csv.DictReader(io.StringIO(
            response.get_data(as_text=True))))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['earned_cents'], rows[0]['refunded_cents'],
                          rows[0]['paid_out_cents']), ('900', '0', '0'))

    def test_a_creator_who_never_earned_sees_zeros(self):
        body = self.send('get', '/api/me/earnings', 'dana').get_json()
        self.assertEqual(
            (body['balance_cents'], body['available_cents'], body['weeks'],
             body['payments']), (0, 0, [], []))
        response = self.send('get', '/api/me/earnings.csv', 'dana')
        self.assertEqual(response.get_data(as_text=True),
                         'week,week_start,earned_cents,refunded_cents,'
                         'paid_out_cents\n')

    def test_the_earnings_are_for_creators_only(self):
        with self.app.app_context():
            ledger.post_topup('top:1', self.ids['other'], 10000)
            db.session.commit()
        for url in ('/api/me/earnings', '/api/me/earnings.csv'):
            for user in ('fan', 'other', 'admin'):
                response = self.send('get', url, user)
                self.assertEqual(response.status_code, 403, (url, user))
                self.assertNotIn(b'balance_cents', response.data)
            self.assertEqual(self.send('get', url, 'cora').status_code, 200)

    def test_a_post_shows_its_tip_count_and_never_an_amount(self):
        url = self.tip_url()
        body = self.send('get', url, 'other').get_json()
        self.assertEqual(body, {'tip_count': 0})
        self.tip()
        refunded = self.tip(user='other', card_token=self.other_card,
                            amount=200)
        self.assertEqual(self.send('get', url, 'other').get_json(),
                         {'tip_count': 2})
        self.assertEqual(self.send('get', url, 'cora').get_json(),
                         {'tip_count': 2})
        payment_id = refunded.get_json()['payment_id']
        self.assertEqual(self.send(
            'post', '/api/payments/%d/refund' % payment_id,
            'cora').status_code, 200)
        response = self.send('get', url, 'fan')
        self.assertEqual(response.get_json(), {'tip_count': 1})
        self.assertNotIn(b'amount', response.data)
        self.assertEqual(
            self.send('get', self.tip_url('plain'), 'other').get_json(),
            {'tip_count': 0})

    def test_the_tip_count_of_a_post_that_is_not_visible_is_a_404(self):
        self.assertEqual(
            self.send('get', self.tip_url('hidden'), 'fan').status_code, 404)
        self.assertEqual(
            self.send('get', self.tip_url('hidden'), 'admin').status_code,
            200)
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            self.assertEqual(
                self.send('get', self.tip_url(), 'fan').status_code, 404)
        for post_id in (0, 999999, 2 ** 31, 2 ** 63, 10 ** 30):
            response = self.send('get', '/api/posts/%d/tips' % post_id, 'fan')
            self.assertEqual(response.status_code, 404, post_id)
        self.assertEqual(self.send('get', self.tip_url()).status_code, 401)

    def test_the_admin_ledger_is_for_admins_and_rows_sum_to_the_balance(self):
        self.tip(amount=10)
        self.tip(amount=5, user='other', card_token=self.other_card)
        url = '/api/admin/ledger?user=%d' % self.ids['cora']
        self.assertEqual(self.send('get', url, 'cora').status_code, 403)
        body = self.send('get', url, 'admin').get_json()
        self.assertEqual((body['balance_cents'], body['entries_sum_cents']),
                         (1350, 1350))
        self.assertEqual(body['total'], 4)
        ids = [item['id'] for item in body['items']]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual({item['account'] for item in body['items']},
                         {'user:%d' % self.ids['cora']})
        self.assertEqual(
            set(body['items'][0]),
            {'id', 'group_key', 'account', 'user_id', 'type', 'amount_cents',
             'balance_after', 'idem_key', 'provider_ref', 'related_id',
             'created_at'})
        second = self.send('get', url + '&per_page=3&page=2',
                           'admin').get_json()
        self.assertEqual(len(second['items']), 1)
        self.assertEqual(second['items'][0]['id'], min(ids))

    def test_the_admin_ledger_refuses_a_bad_user_and_every_change(self):
        for url, status in (
                ('/api/admin/ledger', 400),
                ('/api/admin/ledger?user=abc', 400),
                ('/api/admin/ledger?user=999999', 404),
                ('/api/admin/ledger?user=0', 404),
                ('/api/admin/ledger?user=99999999999999999999', 404)):
            self.assertEqual(self.send('get', url, 'admin').status_code,
                             status, url)
        url = '/api/admin/ledger?user=%d' % self.ids['cora']
        for method in ('post', 'put', 'patch', 'delete'):
            self.assertEqual(self.send(method, url, 'admin').status_code,
                             405, method)


if __name__ == '__main__':
    unittest.main(verbosity=2)
