#!/usr/bin/env python
from datetime import datetime, timedelta
import itertools
import json
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.creator import CreatorError, jobs, subscriptions, tiers
from app.models import (
    AuditLog, LedgerEntry, Notice, Payment, Subscription, SubscriptionPeriod,
    Tier, User, UserBlock)
from app.moderation import utcnow
from app.payments import PaymentError, cards, ledger, provider
from config import Config

NOW = datetime(2026, 12, 6, 10, 30, 15, 250000)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
PERIOD = subscriptions.PERIOD
GRACE = subscriptions.GRACE
OK_CARD = '4242 4242 4242 4242'
DECLINED_CARD = '4000 0000 0000 0002'
RENEWAL_CARD = '4000 0000 0000 0341'
CVC = '123'
DECLINED = provider.ChargeResult('declined', None)
KEY_IN_USE = 'That request key was already used for something else.'
IDLE = {'renewed': 0, 'past_due': 0, 'retried': 0, 'recovered': 0,
        'ended': 0, 'failed': 0}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def counts(**changed):
    return {**IDLE, **changed}


def card_body(number=OK_CARD):
    return {'number': number, 'exp_month': 12,
            'exp_year': utcnow().year + 2, 'cvc': CVC}


class ServiceCase(unittest.TestCase):
    """Services against in-memory SQLite, in one app context, with the clock
    passed in as `now`."""

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice', is_creator=True)
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol', is_creator=True)
        self.dave = self.add_user('dave')
        db.session.commit()
        self.gold = tiers.create_tier(self.alice, 'Gold', 5)
        self.platinum = tiers.create_tier(self.alice, 'Platinum', 10)
        self.ok = self.card(self.bob)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, name, **fields):
        user = User(username=name, email=name + '@example.com', **fields)
        db.session.add(user)
        return user

    def card(self, user, number=OK_CARD):
        card = cards.add_card(user, number, 12, utcnow().year + 2, CVC)
        db.session.commit()
        return card

    def subscribe(self, tier=None, user=None, card=None, now=NOW):
        tier = tier or self.gold
        user = user or self.bob
        card = card or (self.ok if user is self.bob else self.card(user))
        return subscriptions.subscribe(user, tier.creator_id, tier.id,
                                       card.token, now)

    def count(self, model, *where):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model).where(*where))

    def payments(self, kind):
        return db.session.scalars(
            sa.select(Payment).where(Payment.kind == kind)
            .order_by(Payment.id)).all()

    def periods(self, sub):
        return db.session.scalars(
            sa.select(SubscriptionPeriod)
            .where(SubscriptionPeriod.subscription_id == sub.id)
            .order_by(SubscriptionPeriod.period_start)).all()

    def notices(self, user, kind):
        return [json.loads(notice.data_json) for notice in
                db.session.scalars(sa.select(Notice).where(
                    Notice.user_id == user.id, Notice.kind == kind)
                    .order_by(Notice.id))]

    def audits(self, action):
        return db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)
            .order_by(AuditLog.id)).all()

    def balance(self, user):
        return ledger.balance(ledger.user_account(user.id))

    def refusal(self, call, *args, **kwargs):
        """The (status, message) of the error `call` raises. The message is
        lazy: it is read inside a request, as the API reads it, and never
        before."""
        with self.assertRaises((CreatorError, PaymentError)) as caught:
            call(*args, **kwargs)
        self.assertNotIsInstance(caught.exception.message, str)
        with self.app.test_request_context():
            return caught.exception.status, str(caught.exception.message)

    def run_job(self, now):
        return jobs.renewals_job(now)


class SubscribeTests(ServiceCase):
    def test_subscribing_charges_the_tier_price_once(self):
        sub = self.subscribe()
        self.assertEqual(
            (sub.status, sub.price_cents, sub.tier_id, sub.creator_id,
             sub.subscriber_id, sub.cancel_at_period_end),
            ('active', 500, self.gold.id, self.alice.id, self.bob.id, False))
        self.assertEqual((sub.current_period_start, sub.current_period_end),
                         (NOW, NOW + PERIOD))
        self.assertEqual(sub.payment_method_id, self.ok.id)
        charges = self.payments('initial')
        self.assertEqual(len(charges), 1)
        self.assertEqual(
            (charges[0].amount_cents, charges[0].status,
             charges[0].user_id, charges[0].payment_method_id),
            (500, 'succeeded', self.bob.id, self.ok.id))
        period, = self.periods(sub)
        self.assertEqual(
            (period.period_start, period.period_end, period.amount_cents,
             period.status, period.payment_id, period.attempts,
             period.paid_at),
            (NOW, NOW + PERIOD, 500, 'paid', charges[0].id, 1, NOW))

    def test_the_money_goes_to_the_creator_less_the_fee(self):
        self.subscribe()
        self.assertEqual(self.balance(self.alice), 450)
        self.assertEqual(ledger.balance(ledger.PLATFORM), 50)
        self.assertEqual(ledger.balance(ledger.EXTERNAL), -500)
        total = db.session.scalar(sa.select(
            sa.func.sum(LedgerEntry.amount_cents)))
        self.assertEqual(total, 0)

    def test_the_creator_is_told_and_the_audit_trail_has_a_row(self):
        sub = self.subscribe()
        self.assertEqual(
            self.notices(self.alice, 'sub_new'),
            [{'text': 'bob subscribed to Gold.', 'url': '/user/bob'}])
        entry, = self.audits('sub_created')
        self.assertEqual((entry.actor_id, entry.target_type,
                          entry.target_id), (self.bob.id, 'subscription',
                                             sub.id))
        self.assertEqual(json.loads(entry.detail_json),
                         {'tier_id': self.gold.id, 'price_cents': 500})

    def test_every_new_subscriber_is_recorded_for_analytics(self):
        with mock.patch('app.analytics.events.record_event') as record:
            self.subscribe()
            self.subscribe(user=self.dave)
        self.assertEqual(record.call_args_list, [
            mock.call('subscriber_new', self.alice.id,
                      actor_id=self.bob.id, occurred_at=NOW),
            mock.call('subscriber_new', self.alice.id,
                      actor_id=self.dave.id, occurred_at=NOW)])

    def test_a_failing_analytics_write_does_not_undo_the_subscription(self):
        with mock.patch('app.analytics.events.record_event',
                        side_effect=RuntimeError('down')):
            sub = self.subscribe()
        self.assertEqual(db.session.get(Subscription, sub.id).status,
                         'active')
        self.assertEqual(len(self.payments('initial')), 1)

    def test_a_declined_card_creates_nothing(self):
        with mock.patch.object(provider, 'charge', return_value=DECLINED), \
                mock.patch('app.analytics.events.record_event') as record:
            status, message = self.refusal(self.subscribe)
        self.assertEqual((status, message), (402, 'Your card was declined.'))
        for model in (Subscription, SubscriptionPeriod, Payment,
                      LedgerEntry, Notice, AuditLog):
            self.assertEqual(self.count(model), 0, model)
        record.assert_not_called()

    def test_the_declined_test_card_never_gives_a_token(self):
        self.assertEqual(
            self.refusal(cards.add_card, self.bob, DECLINED_CARD, 12,
                         utcnow().year + 2, CVC)[0], 402)
        self.assertEqual(self.count(Subscription), 0)

    def test_a_second_subscription_to_the_creator_is_a_409(self):
        self.subscribe()
        for tier in (self.gold, self.platinum):
            status, _ = self.refusal(self.subscribe, tier)
            self.assertEqual(status, 409)
        self.assertEqual(self.count(Subscription), 1)
        self.assertEqual(len(self.payments('initial')), 1)

    def test_the_database_backs_the_409_when_two_requests_race(self):
        self.subscribe()
        with mock.patch.object(subscriptions, 'live_subscription_id',
                               return_value=None):
            status, _ = self.refusal(self.subscribe)
        self.assertEqual(status, 409)
        self.assertEqual(self.count(Subscription), 1)
        self.assertEqual(len(self.payments('initial')), 1)
        self.assertEqual(self.balance(self.alice), 450)

    def test_a_subscriber_can_subscribe_again_once_it_has_ended(self):
        first = self.subscribe()
        subscriptions.cancel(self.bob, first.id, NOW + DAY)
        self.assertEqual(self.run_job(NOW + PERIOD), counts(ended=1))
        again = self.subscribe(now=NOW + PERIOD + HOUR)
        self.assertNotEqual(again.id, first.id)
        self.assertEqual(
            self.count(Subscription, Subscription.status == 'active'), 1)

    def test_the_first_charge_is_keyed_by_the_pair_and_the_number_before_it(
            self):
        first = self.subscribe()
        self.subscribe(user=self.dave)
        subscriptions.cancel(self.bob, first.id, NOW + DAY)
        self.assertEqual(self.run_job(NOW + PERIOD),
                         counts(ended=1, renewed=1))
        self.subscribe(now=NOW + PERIOD + HOUR)
        self.assertEqual(
            [p.idem_key for p in self.payments('initial')],
            ['initial:%d:%d:0' % (self.bob.id, self.alice.id),
             'initial:%d:%d:0' % (self.dave.id, self.alice.id),
             'initial:%d:%d:1' % (self.bob.id, self.alice.id)])

    def test_a_subscribe_repeated_after_a_crash_replays_the_charge(self):
        key = 'initial:%d:%d:0' % (self.bob.id, self.alice.id)
        provider.charge(self.ok.token, 500, key, 'initial')
        db.session.commit()
        sub = self.subscribe()
        charge, = self.payments('initial')
        self.assertEqual(charge.idem_key, key)
        period, = self.periods(sub)
        self.assertEqual((period.payment_id, period.status),
                         (charge.id, 'paid'))
        self.assertEqual(self.balance(self.alice), 450)
        self.assertEqual(ledger.balance(ledger.PLATFORM), 50)

    def test_a_replay_at_another_price_is_a_409_and_creates_nothing(self):
        key = 'initial:%d:%d:0' % (self.bob.id, self.alice.id)
        provider.charge(self.ok.token, 400, key, 'initial')
        db.session.commit()
        status, message = self.refusal(self.subscribe)
        self.assertEqual((status, message), (409, KEY_IN_USE))
        self.assertEqual(self.count(Subscription), 0)
        self.assertEqual(self.count(SubscriptionPeriod), 0)
        self.assertEqual(self.balance(self.alice), 0)

    def test_a_declined_first_charge_leaves_nothing_under_its_key(self):
        slow = self.card(self.bob, RENEWAL_CARD)
        key = 'initial:%d:%d:0' % (self.bob.id, self.alice.id)
        real_charge = provider.charge

        def declining(token, cents, key, kind):
            # A real declined payment written under the key, as a card that
            # declines the first charge leaves: the savepoint of the
            # request has to take it back.
            return real_charge(token, cents, key, 'renewal')

        with mock.patch.object(provider, 'charge', side_effect=declining):
            status, message = self.refusal(self.subscribe, card=slow)
        self.assertEqual((status, message), (402, 'Your card was declined.'))
        self.assertIsNone(provider.payment_for(key))
        self.assertEqual(self.count(Payment), 0)
        self.assertEqual(self.count(Subscription), 0)
        sub = self.subscribe(card=self.ok)
        charge, = self.payments('initial')
        self.assertEqual(
            (charge.idem_key, charge.status, charge.payment_method_id),
            (key, 'succeeded', self.ok.id))
        self.assertEqual((sub.status, sub.payment_method_id),
                         ('active', self.ok.id))
        self.assertEqual(self.balance(self.alice), 450)

    def test_other_creators_are_independent(self):
        basic = tiers.create_tier(self.carol, 'Basic', 3)
        self.subscribe()
        sub = self.subscribe(basic)
        self.assertEqual(sub.price_cents, 300)
        self.assertEqual(self.count(Subscription), 2)

    def test_the_subscriber_pays_the_pending_price_of_a_new_subscriber(self):
        self.subscribe(user=self.dave)
        with mock.patch('app.creator.tiers.utcnow', return_value=NOW + HOUR):
            tiers.update_tier(self.alice, self.gold.id, price=8)
        sub = self.subscribe(now=NOW + 2 * HOUR)
        self.assertEqual(sub.price_cents, 800)
        self.assertEqual(self.payments('initial')[-1].amount_cents, 800)

    def test_refusals_leave_nothing_behind(self):
        cases = (
            (self.bob, 99999, self.gold.id, self.ok.token, 404),
            (self.bob, self.dave.id, self.gold.id, self.ok.token, 404),
            (self.bob, self.alice.id, 99999, self.ok.token, 404),
            (self.bob, self.alice.id, self.gold.id, 'tok_ok_nothing', 404),
            (self.bob, self.alice.id, self.gold.id, None, 404),
            (self.alice, self.alice.id, self.gold.id, self.ok.token, 400),
            (self.bob, self.alice.id, 2 ** 63, self.ok.token, 404),
            (self.bob, 2 ** 63, self.gold.id, self.ok.token, 404),
            (self.bob, True, self.gold.id, self.ok.token, 404),
            (self.bob, self.alice.id, 0, self.ok.token, 404))
        for subscriber, creator_id, tier_id, token, expected in cases:
            status, _ = self.refusal(
                subscriptions.subscribe, subscriber, creator_id, tier_id,
                token, NOW)
            self.assertEqual(status, expected, (creator_id, tier_id, token))
        for model in (Subscription, Payment, LedgerEntry, Notice):
            self.assertEqual(self.count(model), 0, model)

    def test_a_tier_of_another_creator_is_a_404(self):
        basic = tiers.create_tier(self.carol, 'Basic', 3)
        status, _ = self.refusal(
            subscriptions.subscribe, self.bob, self.alice.id, basic.id,
            self.ok.token, NOW)
        self.assertEqual(status, 404)

    def test_another_users_card_is_a_404(self):
        theirs = self.card(self.dave)
        status, message = self.refusal(
            subscriptions.subscribe, self.bob, self.alice.id, self.gold.id,
            theirs.token, NOW)
        self.assertEqual((status, message), (404, 'Card not found.'))
        self.assertEqual(self.count(Subscription), 0)

    def test_a_block_in_either_direction_is_a_404(self):
        db.session.add(UserBlock(blocker_id=self.alice.id,
                                 blocked_id=self.bob.id))
        db.session.commit()
        self.assertEqual(self.refusal(self.subscribe)[0], 404)
        db.session.execute(sa.delete(UserBlock))
        db.session.add(UserBlock(blocker_id=self.bob.id,
                                 blocked_id=self.alice.id))
        db.session.commit()
        self.assertEqual(self.refusal(self.subscribe)[0], 404)
        self.assertEqual(self.count(Subscription), 0)

    def test_a_user_who_is_not_a_creator_cannot_be_subscribed_to(self):
        theirs = tiers.create_tier(self.carol, 'Basic', 3)
        self.carol.is_creator = False
        db.session.commit()
        status, _ = self.refusal(
            subscriptions.subscribe, self.bob, self.carol.id, theirs.id,
            self.ok.token, NOW)
        self.assertEqual(status, 404)


class ChangeTierTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.sub = self.subscribe()

    def change(self, tier, now, **kwargs):
        return subscriptions.change_tier(
            self.bob, self.sub.id, tier.id, now=now, **kwargs)

    def test_an_upgrade_charges_the_prorated_difference(self):
        sub = self.change(self.platinum, NOW + 15 * DAY)
        self.assertEqual((sub.tier_id, sub.price_cents, sub.status),
                         (self.platinum.id, 1000, 'active'))
        self.assertIsNone(sub.pending_tier_id)
        charge, = self.payments('change')
        self.assertEqual((charge.amount_cents, charge.status,
                          charge.user_id), (250, 'succeeded', self.bob.id))
        self.assertEqual(self.balance(self.alice), 450 + 225)
        self.assertEqual(ledger.balance(ledger.PLATFORM), 50 + 25)
        self.assertEqual((sub.current_period_start, sub.current_period_end),
                         (NOW, NOW + PERIOD))
        self.assertEqual(len(self.periods(sub)), 1)

    def test_the_proration_rounds_half_up_to_the_cent(self):
        end = NOW + PERIOD
        for left, cents in ((2592, 1), (2591, 0), (7776, 2), (7775, 1),
                            (0, 0)):
            with self.subTest(left=left):
                self.assertEqual(subscriptions.prorated(
                    500, self.sub, end - timedelta(seconds=left)), cents)

    def test_the_proration_stays_inside_the_period(self):
        self.assertEqual(subscriptions.prorated(500, self.sub, NOW - DAY),
                         500)
        self.assertEqual(
            subscriptions.prorated(500, self.sub, NOW + PERIOD + DAY), 0)

    def test_half_a_cent_left_is_charged_as_a_cent(self):
        self.change(self.platinum,
                    NOW + PERIOD - timedelta(seconds=2592))
        self.assertEqual([c.amount_cents for c in self.payments('change')],
                         [1])
        self.assertEqual(self.balance(self.alice), 451)

    def test_less_than_half_a_cent_changes_the_tier_without_a_charge(self):
        sub = self.change(self.platinum,
                          NOW + PERIOD - timedelta(seconds=2591))
        self.assertEqual((sub.tier_id, sub.price_cents),
                         (self.platinum.id, 1000))
        self.assertEqual(self.payments('change'), [])
        self.assertEqual(self.balance(self.alice), 450)

    def test_the_charge_is_audited_and_has_one_ledger_group(self):
        self.change(self.platinum, NOW + 15 * DAY)
        entry, = self.audits('sub_tier_changed')
        self.assertEqual(json.loads(entry.detail_json), {
            'from_tier_id': self.gold.id, 'to_tier_id': self.platinum.id,
            'applies': 'now', 'charged_cents': 250})
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.sum(LedgerEntry.amount_cents))),
            0)

    def test_a_declined_upgrade_changes_nothing(self):
        with mock.patch.object(provider, 'charge', return_value=DECLINED):
            status, _ = self.refusal(self.change, self.platinum,
                                     NOW + 15 * DAY)
        self.assertEqual(status, 402)
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.tier_id, sub.price_cents, sub.pending_tier_id),
                         (self.gold.id, 500, None))
        self.assertEqual(self.payments('change'), [])
        self.assertEqual(self.balance(self.alice), 450)
        self.assertEqual(self.audits('sub_tier_changed'), [])

    def test_a_downgrade_waits_for_the_renewal_and_refunds_nothing(self):
        sub = subscriptions.subscribe(
            self.dave, self.alice.id, self.platinum.id,
            self.card(self.dave).token, NOW)
        before = self.balance(self.alice)
        subscriptions.change_tier(self.dave, sub.id, self.gold.id,
                                  now=NOW + DAY)
        self.assertEqual((sub.tier_id, sub.pending_tier_id, sub.price_cents),
                         (self.platinum.id, self.gold.id, 1000))
        self.assertEqual(self.payments('change'), [])
        self.assertEqual(self.payments('refund'), [])
        self.assertEqual(self.balance(self.alice), before)
        entry, = self.audits('sub_tier_changed')
        self.assertEqual(json.loads(entry.detail_json)['applies'], 'renewal')
        self.assertEqual(self.run_job(NOW + PERIOD - HOUR), IDLE)
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=2))
        self.assertEqual((sub.tier_id, sub.pending_tier_id, sub.price_cents),
                         (self.gold.id, None, 500))
        renewal = [p for p in self.payments('renewal')
                   if p.user_id == self.dave.id]
        self.assertEqual([p.amount_cents for p in renewal], [500])

    def test_choosing_the_current_tier_is_a_409(self):
        self.assertEqual(self.refusal(self.change, self.gold, NOW)[0], 409)

    def test_choosing_the_current_tier_drops_a_pending_downgrade(self):
        sub = subscriptions.subscribe(
            self.dave, self.alice.id, self.platinum.id,
            self.card(self.dave).token, NOW)
        subscriptions.change_tier(self.dave, sub.id, self.gold.id, now=NOW)
        subscriptions.change_tier(self.dave, sub.id, self.platinum.id,
                                  now=NOW)
        self.assertIsNone(sub.pending_tier_id)
        self.assertEqual(self.payments('change'), [])

    def test_a_tier_that_costs_the_same_applies_at_once_without_a_charge(self):
        silver = tiers.create_tier(self.alice, 'Silver', 5)
        sub = self.change(silver, NOW + DAY)
        self.assertEqual((sub.tier_id, sub.price_cents, sub.pending_tier_id),
                         (silver.id, 500, None))
        self.assertEqual(self.payments('change'), [])

    def test_two_upgrades_in_one_period_are_two_charges(self):
        gem = tiers.create_tier(self.alice, 'Gem', 20)
        self.change(self.platinum, NOW + 15 * DAY)
        sub = self.change(gem, NOW + 15 * DAY)
        self.assertEqual(sub.price_cents, 2000)
        self.assertEqual([c.amount_cents for c in self.payments('change')],
                         [250, 500])

    def test_an_upgrade_uses_the_price_a_new_subscriber_would_pay(self):
        self.subscribe(self.platinum, user=self.dave)
        with mock.patch('app.creator.tiers.utcnow', return_value=NOW + HOUR):
            tiers.update_tier(self.alice, self.platinum.id, price=20)
        tier = db.session.get(Tier, self.platinum.id)
        self.assertEqual((tier.price_cents, tier.pending_price_cents),
                         (1000, 2000))
        self.change(self.platinum, NOW + 15 * DAY)
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual(sub.price_cents, 2000)
        self.assertEqual([c.amount_cents for c in self.payments('change')],
                         [750])

    def test_a_new_card_pays_the_difference_and_stays_on_file(self):
        other = self.card(self.bob, RENEWAL_CARD)
        sub = self.change(self.platinum, NOW + 15 * DAY,
                          card_token=other.token)
        self.assertEqual(sub.payment_method_id, other.id)
        self.assertEqual(self.payments('change')[0].payment_method_id,
                         other.id)

    def test_another_users_card_is_a_404(self):
        theirs = self.card(self.dave)
        status, _ = self.refusal(self.change, self.platinum, NOW,
                                 card_token=theirs.token)
        self.assertEqual(status, 404)
        self.assertEqual(self.payments('change'), [])

    def test_a_subscription_without_a_card_needs_one_for_an_upgrade(self):
        self.sub.payment_method_id = None
        db.session.commit()
        status, _ = self.refusal(self.change, self.platinum, NOW + DAY)
        self.assertEqual(status, 409)
        self.assertEqual(self.sub.tier_id, self.gold.id)
        sub = self.change(self.platinum, NOW + DAY, card_token=self.ok.token)
        self.assertEqual(sub.tier_id, self.platinum.id)

    def key_of(self, old, new, tail):
        return 'change:%d:%d:%d:%d:%s' % (
            self.sub.id, old.id, new.id, subscriptions.seconds(NOW), tail)

    def test_the_charge_key_holds_the_change_the_period_and_the_clients_key(
            self):
        self.change(self.platinum, NOW + 15 * DAY)
        charge, = self.payments('change')
        self.assertEqual(charge.idem_key,
                         self.key_of(self.gold, self.platinum, 'auto'))
        gem = tiers.create_tier(self.alice, 'Gem', 20)
        self.change(gem, NOW + 16 * DAY, idem_key='try-1')
        self.assertEqual(self.payments('change')[-1].idem_key,
                         self.key_of(self.platinum, gem, 'try-1'))

    def test_a_change_repeated_after_a_crash_replays_the_charge(self):
        key = self.key_of(self.gold, self.platinum, 'try-1')
        provider.charge(self.ok.token, 250, key, 'change')
        db.session.commit()
        sub = self.change(self.platinum, NOW + 15 * DAY, idem_key='try-1')
        self.assertEqual((sub.tier_id, sub.price_cents),
                         (self.platinum.id, 1000))
        charge, = self.payments('change')
        self.assertEqual((charge.idem_key, charge.amount_cents),
                         (key, 250))
        self.assertEqual(self.balance(self.alice), 450 + 225)

    def test_a_replay_at_another_amount_is_a_409_and_changes_nothing(self):
        key = self.key_of(self.gold, self.platinum, 'try-1')
        provider.charge(self.ok.token, 100, key, 'change')
        db.session.commit()
        status, message = self.refusal(
            self.change, self.platinum, NOW + 15 * DAY, idem_key='try-1')
        self.assertEqual((status, message), (409, KEY_IN_USE))
        self.assertEqual((self.sub.tier_id, self.sub.price_cents),
                         (self.gold.id, 500))
        self.assertEqual(len(self.payments('change')), 1)
        self.assertEqual(self.balance(self.alice), 450)

    def test_a_change_repeated_after_it_committed_is_a_409_not_a_replay(self):
        self.change(self.platinum, NOW + 15 * DAY, idem_key='try-1')
        status, message = self.refusal(
            self.change, self.platinum, NOW + 15 * DAY + HOUR,
            idem_key='try-1')
        self.assertEqual((status, message),
                         (409, 'You are already on this tier.'))
        self.assertEqual((self.sub.tier_id, self.sub.price_cents),
                         (self.platinum.id, 1000))
        self.assertEqual(len(self.payments('change')), 1)
        self.assertEqual(self.balance(self.alice), 450 + 225)

    def test_a_declined_change_leaves_nothing_under_its_key(self):
        slow = self.card(self.bob, RENEWAL_CARD)
        key = self.key_of(self.gold, self.platinum, 'auto')
        real_charge = provider.charge

        def declining(token, cents, key, kind):
            # A real declined payment written under the key, which the
            # savepoint of the change has to take back.
            return real_charge(token, cents, key, 'renewal')

        with mock.patch.object(provider, 'charge', side_effect=declining):
            status, message = self.refusal(
                self.change, self.platinum, NOW + 15 * DAY,
                card_token=slow.token)
        self.assertEqual((status, message), (402, 'Your card was declined.'))
        self.assertIsNone(provider.payment_for(key))
        self.assertEqual(self.payments('change'), [])
        sub = self.change(self.platinum, NOW + 15 * DAY + HOUR,
                          card_token=self.ok.token)
        self.assertEqual((sub.tier_id, sub.payment_method_id),
                         (self.platinum.id, self.ok.id))
        charge, = self.payments('change')
        self.assertEqual((charge.idem_key, charge.status,
                          charge.payment_method_id),
                         (key, 'succeeded', self.ok.id))

    def test_an_idempotency_key_is_bounded_and_has_no_nul(self):
        for key in ('', '   ', 'x' * (subscriptions.IDEM_KEY_MAX + 1),
                    'a\x00b'):
            status, _ = self.refusal(self.change, self.platinum, NOW + DAY,
                                     idem_key=key)
            self.assertEqual(status, 400, repr(key))
        self.assertEqual(self.sub.tier_id, self.gold.id)
        self.assertEqual(self.payments('change'), [])
        longest = 'x' * subscriptions.IDEM_KEY_MAX
        sub = self.change(self.platinum, NOW + DAY, idem_key=longest)
        self.assertEqual(sub.tier_id, self.platinum.id)

    def test_a_card_sent_with_a_downgrade_is_a_400(self):
        silver = tiers.create_tier(self.alice, 'Silver', 3)
        other = self.card(self.bob, RENEWAL_CARD)
        status, _ = self.refusal(self.change, silver, NOW + DAY,
                                 card_token=other.token)
        self.assertEqual(status, 400)
        self.assertEqual(
            (self.sub.pending_tier_id, self.sub.payment_method_id),
            (None, self.ok.id))
        self.assertEqual(self.audits('sub_tier_changed'), [])
        sub = self.change(silver, NOW + DAY)
        self.assertEqual((sub.pending_tier_id, sub.payment_method_id),
                         (silver.id, self.ok.id))

    def test_a_card_sent_with_dropping_a_downgrade_is_a_400(self):
        silver = tiers.create_tier(self.alice, 'Silver', 3)
        other = self.card(self.bob, RENEWAL_CARD)
        self.change(silver, NOW + DAY)
        status, _ = self.refusal(self.change, self.gold, NOW + 2 * DAY,
                                 card_token=other.token)
        self.assertEqual(status, 400)
        self.assertEqual(
            (self.sub.pending_tier_id, self.sub.payment_method_id),
            (silver.id, self.ok.id))

    def test_a_card_sent_with_an_upgrade_that_costs_nothing_is_kept(self):
        same = tiers.create_tier(self.alice, 'Same', 5)
        other = self.card(self.bob, RENEWAL_CARD)
        sub = self.change(same, NOW + DAY, card_token=other.token)
        self.assertEqual((sub.tier_id, sub.payment_method_id),
                         (same.id, other.id))
        self.assertEqual(self.payments('change'), [])

    def test_a_tier_a_subscriber_is_moving_to_cannot_be_deleted(self):
        silver = tiers.create_tier(self.alice, 'Silver', 3)
        self.change(silver, NOW + DAY)
        status, message = self.refusal(tiers.delete_tier, self.alice,
                                       silver.id)
        self.assertEqual(status, 409)
        self.assertIn('moving to', message)
        self.assertIn('cannot be deleted', message)
        self.assertIsNotNone(db.session.get(Tier, silver.id))
        self.assertEqual(self.sub.pending_tier_id, silver.id)
        self.change(self.gold, NOW + 2 * DAY)
        self.assertIsNone(self.sub.pending_tier_id)
        tiers.delete_tier(self.alice, silver.id)
        self.assertIsNone(db.session.get(Tier, silver.id))

    def test_a_tier_of_another_creator_is_a_404(self):
        basic = tiers.create_tier(self.carol, 'Basic', 3)
        self.assertEqual(self.refusal(self.change, basic, NOW)[0], 404)

    def test_someone_elses_subscription_is_a_404(self):
        status, _ = self.refusal(
            subscriptions.change_tier, self.dave, self.sub.id,
            self.platinum.id, now=NOW)
        self.assertEqual(status, 404)

    def test_oversize_ids_are_a_404(self):
        for sub_id in (0, 2 ** 63, 10 ** 30, True):
            status, _ = self.refusal(
                subscriptions.change_tier, self.bob, sub_id,
                self.platinum.id, now=NOW)
            self.assertEqual(status, 404, sub_id)
        status, _ = self.refusal(
            subscriptions.change_tier, self.bob, self.sub.id, 2 ** 63,
            now=NOW)
        self.assertEqual(status, 404)

    def test_a_past_due_subscription_cannot_change_tier(self):
        self.sub.status = 'past_due'
        db.session.commit()
        self.assertEqual(self.refusal(self.change, self.platinum, NOW)[0],
                         409)

    def test_an_ending_subscription_cannot_change_tier(self):
        subscriptions.cancel(self.bob, self.sub.id, NOW)
        self.assertEqual(self.refusal(self.change, self.platinum, NOW)[0],
                         409)

    def test_a_cancelled_subscription_cannot_change_tier(self):
        subscriptions.cancel(self.bob, self.sub.id, NOW)
        self.run_job(NOW + PERIOD)
        self.assertEqual(self.refusal(self.change, self.platinum,
                                      NOW + PERIOD)[0], 409)


class CancelTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.sub = self.subscribe()

    def test_cancelling_keeps_access_to_the_end_of_the_period(self):
        sub = subscriptions.cancel(self.bob, self.sub.id, NOW + DAY)
        self.assertEqual((sub.status, sub.cancel_at_period_end),
                         ('active', True))
        self.assertEqual(sub.current_period_end, NOW + PERIOD)
        self.assertIsNone(sub.cancelled_at)

    def test_the_creator_is_told_and_it_is_audited(self):
        subscriptions.cancel(self.bob, self.sub.id, NOW + DAY)
        text, = self.notices(self.alice, 'sub_cancelled')
        self.assertEqual(text['text'], 'bob cancelled their subscription, '
                         'which ends 2027-01-05.')
        self.assertEqual(text['url'], '/user/bob')
        entry, = self.audits('sub_cancelled')
        self.assertEqual(json.loads(entry.detail_json),
                         {'reason': 'requested', 'ends_at': '2027-01-05'})

    def test_it_ends_cleanly_at_the_end_of_the_period(self):
        subscriptions.cancel(self.bob, self.sub.id, NOW + DAY)
        self.assertEqual(self.run_job(NOW + PERIOD - HOUR), IDLE)
        self.assertEqual(self.run_job(NOW + PERIOD), counts(ended=1))
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.status, sub.cancelled_at),
                         ('cancelled', NOW + PERIOD))
        self.assertEqual(self.payments('renewal'), [])
        self.assertEqual(len(self.periods(sub)), 1)
        self.assertEqual(self.balance(self.alice), 450)
        self.assertEqual(
            self.notices(self.bob, 'sub_ended'),
            [{'text': 'Your subscription to alice has ended.',
              'url': '/user/alice'}])
        self.assertEqual(self.notices(self.alice, 'sub_ended'), [])
        self.assertEqual(self.run_job(NOW + PERIOD + DAY), IDLE)

    def test_cancelling_twice_is_a_409(self):
        subscriptions.cancel(self.bob, self.sub.id, NOW)
        status, message = self.refusal(subscriptions.cancel, self.bob,
                                       self.sub.id, NOW)
        self.assertEqual(
            (status, message), (409, 'This subscription is already '
                                'cancelled.'))
        self.assertEqual(len(self.audits('sub_cancelled')), 1)

    def test_a_cancelled_subscription_cannot_be_cancelled_again(self):
        subscriptions.cancel(self.bob, self.sub.id, NOW)
        self.run_job(NOW + PERIOD)
        self.assertEqual(self.refusal(subscriptions.cancel, self.bob,
                                      self.sub.id, NOW + PERIOD)[0], 409)

    def test_a_past_due_subscription_ends_at_once(self):
        card = self.card(self.dave, RENEWAL_CARD)
        sub = self.subscribe(user=self.dave, card=card)
        self.run_job(NOW + PERIOD)
        self.assertEqual(sub.status, 'past_due')
        after = NOW + PERIOD + HOUR
        subscriptions.cancel(self.dave, sub.id, after)
        self.assertEqual((sub.status, sub.cancelled_at,
                          sub.cancel_at_period_end),
                         ('cancelled', after, True))
        self.assertEqual(self.run_job(after + HOUR), IDLE)
        self.assertEqual(len(self.payments('renewal')), 2)

    def test_someone_elses_subscription_is_a_404(self):
        status, _ = self.refusal(subscriptions.cancel, self.dave,
                                 self.sub.id, NOW)
        self.assertEqual(status, 404)
        self.assertFalse(self.sub.cancel_at_period_end)

    def test_oversize_ids_are_a_404(self):
        for sub_id in (0, -1, 2 ** 63, 10 ** 30, True, None, '1'):
            status, _ = self.refusal(subscriptions.cancel, self.bob, sub_id,
                                     NOW)
            self.assertEqual(status, 404, sub_id)


class RenewalTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.sub = self.subscribe()

    def test_nothing_happens_before_the_period_is_over(self):
        self.assertEqual(self.run_job(NOW), IDLE)
        self.assertEqual(self.run_job(NOW + PERIOD - timedelta(seconds=1)),
                         IDLE)
        self.assertEqual(self.payments('renewal'), [])

    def test_a_due_period_is_charged_and_the_next_one_begins(self):
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=1))
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.status, sub.price_cents, sub.grace_until),
                         ('active', 500, None))
        self.assertEqual((sub.current_period_start, sub.current_period_end),
                         (NOW + PERIOD, NOW + 2 * PERIOD))
        charge, = self.payments('renewal')
        self.assertEqual((charge.amount_cents, charge.status),
                         (500, 'succeeded'))
        _, second = self.periods(sub)
        self.assertEqual(
            (second.period_start, second.period_end, second.amount_cents,
             second.status, second.payment_id, second.attempts,
             second.paid_at),
            (NOW + PERIOD, NOW + 2 * PERIOD, 500, 'paid', charge.id, 1,
             NOW + PERIOD))
        self.assertEqual(self.balance(self.alice), 900)

    def test_running_the_job_twice_charges_each_period_once(self):
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=1))
        self.assertEqual(self.run_job(NOW + PERIOD), IDLE)
        self.assertEqual(self.run_job(NOW + PERIOD + HOUR), IDLE)
        self.assertEqual(len(self.payments('renewal')), 1)
        self.assertEqual(self.run_job(NOW + 2 * PERIOD), counts(renewed=1))
        self.assertEqual(self.run_job(NOW + 2 * PERIOD), IDLE)
        self.assertEqual(len(self.payments('renewal')), 2)
        self.assertEqual(len(self.periods(self.sub)), 3)
        self.assertEqual(self.balance(self.alice), 1350)

    def test_a_paid_period_row_is_the_guard_even_if_the_subscription_lags(self):
        self.run_job(NOW + PERIOD)
        sub = db.session.get(Subscription, self.sub.id)
        sub.current_period_start = NOW
        sub.current_period_end = NOW + PERIOD
        db.session.commit()
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=1))
        self.assertEqual(len(self.payments('renewal')), 1)
        self.assertEqual(sub.current_period_end, NOW + 2 * PERIOD)
        self.assertEqual(self.balance(self.alice), 900)

    def test_a_subscription_more_than_a_period_late_renews_once_per_run(self):
        other = self.subscribe(user=self.dave, now=NOW + 2 * DAY)
        now = NOW + 2 * PERIOD + DAY
        self.assertEqual(self.run_job(now), counts(renewed=2))
        self.assertEqual(self.sub.current_period_end, NOW + 2 * PERIOD)
        self.assertEqual(other.current_period_end, NOW + 2 * DAY + 2 * PERIOD)
        self.assertEqual(len(self.payments('renewal')), 2)
        self.assertEqual(self.run_job(now), counts(renewed=1))
        self.assertEqual(self.sub.current_period_end, NOW + 3 * PERIOD)
        self.assertEqual(len(self.payments('renewal')), 3)
        self.assertEqual(len(self.periods(self.sub)), 3)
        self.assertEqual(self.run_job(now), IDLE)
        self.assertEqual(self.balance(self.alice), 5 * 450)

    def test_a_repeat_is_skipped_when_it_is_on_a_later_page(self):
        self.subscribe(user=self.dave, now=NOW + 2 * DAY)
        with mock.patch.object(jobs, 'BATCH', 1):
            self.assertEqual(self.run_job(NOW + 2 * PERIOD + DAY),
                             counts(renewed=2))
        self.assertEqual(len(self.payments('renewal')), 2)
        self.assertEqual(self.sub.current_period_end, NOW + 2 * PERIOD)

    def test_a_late_run_charges_from_the_end_of_the_paid_period(self):
        self.run_job(NOW + PERIOD + 2 * DAY)
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.current_period_start, sub.current_period_end),
                         (NOW + PERIOD, NOW + 2 * PERIOD))

    def test_a_pending_price_applies_at_the_renewal_and_becomes_the_price(self):
        other = self.subscribe(user=self.dave)
        with mock.patch('app.creator.tiers.utcnow', return_value=NOW + HOUR):
            tiers.update_tier(self.alice, self.gold.id, price=8)
        tier = db.session.get(Tier, self.gold.id)
        self.assertEqual((tier.price_cents, tier.pending_price_cents),
                         (500, 800))
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=2))
        self.assertEqual([p.amount_cents for p in self.payments('renewal')],
                         [800, 800])
        self.assertEqual((self.sub.price_cents, other.price_cents), (800, 800))
        self.assertEqual((tier.price_cents, tier.pending_price_cents,
                          tier.pending_from), (800, None, None))

    def test_a_pending_price_that_has_not_begun_is_not_charged(self):
        with mock.patch('app.creator.tiers.utcnow',
                        return_value=NOW + PERIOD + DAY):
            tiers.update_tier(self.alice, self.gold.id, price=8)
        self.run_job(NOW + PERIOD)
        self.assertEqual(self.payments('renewal')[0].amount_cents, 500)
        tier = db.session.get(Tier, self.gold.id)
        self.assertEqual((tier.price_cents, tier.pending_price_cents),
                         (500, 800))

    def test_a_price_edit_made_after_the_due_time_is_not_applied_back_in_time(
            self):
        with mock.patch('app.creator.tiers.utcnow',
                        return_value=NOW + PERIOD + HOUR):
            tiers.update_tier(self.alice, self.gold.id, price=8)
        self.assertEqual(self.run_job(NOW + PERIOD + 2 * HOUR),
                         counts(renewed=1))
        tier = db.session.get(Tier, self.gold.id)
        self.assertEqual((self.sub.price_cents, tier.price_cents,
                          tier.pending_price_cents), (500, 500, 800))
        self.assertEqual(self.run_job(NOW + 2 * PERIOD), counts(renewed=1))
        self.assertEqual([p.amount_cents for p in self.payments('renewal')],
                         [500, 800])
        self.assertEqual((self.sub.price_cents, tier.price_cents,
                          tier.pending_price_cents), (800, 800, None))

    def test_a_downgrade_whose_tier_is_gone_keeps_the_current_tier(self):
        silver = tiers.create_tier(self.alice, 'Silver', 3)
        subscriptions.change_tier(self.bob, self.sub.id, silver.id,
                                  now=NOW + DAY)
        db.session.execute(sa.delete(Tier).where(Tier.id == silver.id))
        db.session.commit()
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=1))
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.tier_id, sub.pending_tier_id, sub.price_cents),
                         (self.gold.id, None, 500))
        self.assertEqual([p.amount_cents for p in self.payments('renewal')],
                         [500])
        self.assertEqual(
            self.notices(self.bob, 'sub_cancelled'),
            [{'text': 'The tier you chose to move to for alice is no longer '
              'offered, so you stay on Gold.', 'url': '/user/alice'}])
        _, kept = self.audits('sub_tier_changed')
        self.assertEqual(
            json.loads(kept.detail_json),
            {'from_tier_id': self.gold.id, 'to_tier_id': silver.id,
             'applies': 'kept', 'reason': 'tier_removed'})
        self.assertIsNone(kept.actor_id)
        self.assertEqual(self.run_job(NOW + PERIOD), IDLE)
        self.assertEqual(len(self.notices(self.bob, 'sub_cancelled')), 1)

    def test_a_renewal_repeated_after_a_crash_replays_the_charge(self):
        key = 'renewal:%d:%d:%d:1' % (
            self.sub.id, subscriptions.seconds(NOW + PERIOD), self.ok.id)
        provider.charge(self.ok.token, 500, key, 'renewal')
        db.session.commit()
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=1))
        charge, = self.payments('renewal')
        self.assertEqual(charge.idem_key, key)
        self.assertEqual(self.balance(self.alice), 900)
        self.assertEqual(self.run_job(NOW + PERIOD), IDLE)
        self.assertEqual(len(self.payments('renewal')), 1)

    def test_a_failure_of_one_subscription_leaves_the_others(self):
        other = self.subscribe(user=self.dave)
        real = subscriptions.process_due

        def process(sub_id, now):
            if sub_id == self.sub.id:
                raise RuntimeError('boom')
            return real(sub_id, now)
        with mock.patch.object(subscriptions, 'process_due', process):
            self.assertEqual(self.run_job(NOW + PERIOD),
                             counts(renewed=1, failed=1))
        self.assertEqual(db.session.get(Subscription, other.id)
                         .current_period_start, NOW + PERIOD)
        self.assertEqual(self.sub.current_period_start, NOW)
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=1))

    def test_a_subscription_that_fails_on_every_run_is_logged_and_left(self):
        with mock.patch.object(subscriptions, 'step',
                               side_effect=RuntimeError('boom')):
            for run in range(4):
                with self.assertLogs(self.app.logger, 'ERROR') as logs:
                    self.assertEqual(
                        self.run_job(NOW + PERIOD + run * HOUR),
                        counts(failed=1))
                self.assertEqual(len(logs.output), 1)
                self.assertIn('RuntimeError', logs.output[0])
                self.assertNotIn('boom', logs.output[0])
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.status, sub.grace_until, sub.current_period_end),
                         ('active', None, NOW + PERIOD))
        self.assertEqual(self.payments('renewal'), [])

    def test_an_error_with_a_lazy_message_is_survived_outside_a_request(self):
        refusal = subscriptions.no_subscription()
        with mock.patch.object(subscriptions, 'step', side_effect=refusal):
            self.assertEqual(self.run_job(NOW + PERIOD), counts(failed=1))

    def test_a_run_stops_when_its_time_is_spent(self):
        self.subscribe(user=self.dave)
        ticks = iter([0, 0, jobs.BUDGET_SECONDS, jobs.BUDGET_SECONDS])
        result = jobs.renewals_job(NOW + PERIOD, clock=lambda: next(ticks))
        self.assertEqual(result, counts(renewed=1))
        self.assertEqual(self.run_job(NOW + PERIOD), counts(renewed=1))

    def test_a_removed_card_makes_the_renewal_fail(self):
        self.ok.deleted_at = NOW
        db.session.commit()
        self.assertEqual(self.run_job(NOW + PERIOD), counts(past_due=1))
        self.assertEqual(self.payments('renewal')[0].error, 'card_removed')

    def test_a_subscription_with_no_card_row_goes_past_due_unpaid(self):
        self.sub.payment_method_id = None
        db.session.commit()
        self.assertEqual(self.run_job(NOW + PERIOD), counts(past_due=1))
        self.assertEqual(self.payments('renewal'), [])
        period = self.periods(self.sub)[-1]
        self.assertEqual((period.status, period.attempts), ('unpaid', 1))


class RenewalOrderTests(ServiceCase):
    """Which subscription a run takes first and what it leaves to the next."""

    def setUp(self):
        super().setUp()
        self.erin = self.add_user('erin')
        self.frank = self.add_user('frank')
        db.session.commit()
        self.due = NOW + PERIOD

    def run_cut(self, now, handled):
        """A run whose time is spent after it has handled `handled`
        subscriptions."""
        ticks = itertools.chain([0] * (handled + 1),
                                itertools.repeat(jobs.BUDGET_SECONDS))
        return jobs.renewals_job(now, clock=lambda: next(ticks))

    def test_the_subscription_that_has_waited_longest_is_first(self):
        early = self.subscribe(user=self.erin)
        late = self.subscribe(user=self.frank, now=NOW - 5 * DAY)
        self.assertGreater(late.id, early.id)
        self.assertEqual(self.run_cut(self.due, 1), counts(renewed=1))
        self.assertEqual(late.current_period_end, NOW - 5 * DAY + 2 * PERIOD)
        self.assertEqual(early.current_period_end, NOW + PERIOD)
        self.assertEqual(self.run_cut(self.due, 1), counts(renewed=1))
        self.assertEqual(early.current_period_end, NOW + 2 * PERIOD)
        self.assertEqual(self.run_job(self.due), IDLE)
        self.assertEqual(len(self.payments('renewal')), 2)

    def test_what_a_cut_off_run_left_is_first_in_the_next(self):
        subs = [self.subscribe(user=user)
                for user in (self.erin, self.frank, self.dave)]
        for _ in subs:
            self.assertEqual(self.run_cut(self.due, 1), counts(renewed=1))
        self.assertEqual(self.run_job(self.due), IDLE)
        self.assertEqual(
            [sub.current_period_end for sub in subs],
            [NOW + 2 * PERIOD] * 3)
        self.assertEqual(len(self.payments('renewal')), 3)

    def test_overdue_rows_just_tried_do_not_spend_the_time_of_a_run(self):
        slow = [self.card(self.erin, RENEWAL_CARD),
                self.card(self.frank, RENEWAL_CARD)]
        for user, card in ((self.erin, slow[0]), (self.frank, slow[1])):
            self.subscribe(user=user, card=card)
        five = 5 * timedelta(minutes=1)
        fresh = self.subscribe(now=NOW + five)
        self.assertEqual(self.run_job(self.due), counts(past_due=2))
        later = self.due + 2 * five
        self.assertEqual(self.run_cut(later, 1), counts(renewed=1))
        self.assertEqual(fresh.current_period_end, NOW + five + 2 * PERIOD)
        self.assertEqual(self.run_job(self.due + HOUR), counts(retried=2))

    def test_the_pages_of_a_run_follow_one_another(self):
        dave = self.card(self.dave, RENEWAL_CARD)
        self.subscribe(user=self.erin)
        self.subscribe(user=self.frank, now=NOW - 5 * DAY)
        self.subscribe()
        self.subscribe(user=self.dave, card=dave, now=NOW - DAY)
        with mock.patch.object(jobs, 'BATCH', 1):
            self.assertEqual(self.run_job(self.due),
                             counts(renewed=3, past_due=1))
        self.assertEqual(len(self.payments('renewal')), 4)
        self.assertEqual(self.run_job(self.due), IDLE)


class PastDueTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.slow = self.card(self.bob, RENEWAL_CARD)
        self.sub = self.subscribe(card=self.slow)
        self.due = NOW + PERIOD

    def overdue(self):
        self.assertEqual(self.run_job(self.due), counts(past_due=1))
        return db.session.get(Subscription, self.sub.id)

    def test_a_declined_renewal_makes_the_subscription_past_due(self):
        sub = self.overdue()
        self.assertEqual(sub.status, 'past_due')
        self.assertEqual(sub.grace_until, self.due + GRACE)
        self.assertEqual((sub.current_period_start, sub.current_period_end),
                         (NOW, self.due))
        self.assertEqual(sub.tier_id, self.gold.id)
        charge, = self.payments('renewal')
        self.assertEqual((charge.status, charge.error, charge.provider_ref),
                         ('declined', 'card_declined', None))
        period = self.periods(sub)[-1]
        self.assertEqual(
            (period.period_start, period.amount_cents, period.status,
             period.attempts, period.last_attempt_at, period.payment_id,
             period.paid_at),
            (self.due, 500, 'unpaid', 1, self.due, charge.id, None))
        self.assertEqual(self.balance(self.alice), 450)

    def test_a_first_decline_after_the_grace_period_ends_it_at_once(self):
        late = self.due + GRACE + DAY
        self.assertEqual(self.run_job(late), counts(ended=1))
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.status, sub.cancelled_at, sub.pending_tier_id),
                         ('cancelled', late, None))
        self.assertEqual(self.notices(self.bob, 'sub_past_due'), [])
        self.assertEqual(self.audits('sub_past_due'), [])
        self.assertEqual(
            self.notices(self.bob, 'sub_ended'),
            [{'text': 'Your subscription to alice ended because it was not '
              'paid.', 'url': '/user/alice'}])
        self.assertEqual(
            self.notices(self.alice, 'sub_ended'),
            [{'text': 'The subscription of bob ended because it was not '
              'paid.', 'url': '/user/bob'}])
        entry, = self.audits('sub_cancelled')
        self.assertEqual(json.loads(entry.detail_json), {'reason': 'unpaid'})
        charge, = self.payments('renewal')
        self.assertEqual(charge.status, 'declined')
        period = self.periods(sub)[-1]
        self.assertEqual((period.status, period.attempts), ('unpaid', 1))
        self.assertEqual(self.balance(self.alice), 450)
        self.assertEqual(self.run_job(late), IDLE)
        self.assertEqual(self.run_job(late + HOUR), IDLE)
        self.assertEqual(len(self.payments('renewal')), 1)

    def test_a_first_decline_just_inside_the_grace_period_is_past_due(self):
        inside = self.due + GRACE - timedelta(seconds=1)
        self.assertEqual(self.run_job(inside), counts(past_due=1))
        self.assertEqual(self.notices(self.bob, 'sub_ended'), [])

    def test_a_first_decline_at_the_end_of_the_grace_period_ends_it(self):
        self.assertEqual(self.run_job(self.due + GRACE), counts(ended=1))
        self.assertEqual(self.notices(self.bob, 'sub_past_due'), [])

    def test_the_subscriber_is_told_and_it_is_audited(self):
        self.overdue()
        text, = self.notices(self.bob, 'sub_past_due')
        self.assertEqual(text['url'], '/user/alice')
        self.assertIn('2027-01-08', text['text'])
        entry, = self.audits('sub_past_due')
        self.assertEqual(json.loads(entry.detail_json),
                         {'grace_until': '2027-01-08'})
        self.assertIsNone(entry.actor_id)

    def test_it_is_tried_again_about_once_an_hour(self):
        self.overdue()
        self.assertEqual(self.run_job(self.due + 30 * timedelta(minutes=1)),
                         IDLE)
        self.assertEqual(self.run_job(self.due + HOUR), counts(retried=1))
        self.assertEqual(self.run_job(self.due + HOUR), IDLE)
        self.assertEqual(self.run_job(self.due + 2 * HOUR),
                         counts(retried=1))
        period = self.periods(self.sub)[-1]
        self.assertEqual(period.attempts, 3)
        keys = [p.idem_key for p in self.payments('renewal')]
        self.assertEqual(len(set(keys)), 3)
        self.assertEqual(self.sub.status, 'past_due')
        self.assertEqual(self.balance(self.alice), 450)

    def test_a_run_a_little_early_still_counts_as_the_next_hour(self):
        self.overdue()
        early = self.due + HOUR - timedelta(seconds=30)
        self.assertEqual(self.run_job(early), counts(retried=1))

    def test_it_ends_once_the_grace_period_has_passed(self):
        self.overdue()
        self.assertEqual(self.run_job(self.due + GRACE - timedelta(
            seconds=1)), counts(retried=1))
        attempts = len(self.payments('renewal'))
        self.assertEqual(self.run_job(self.due + GRACE), counts(ended=1))
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.status, sub.cancelled_at),
                         ('cancelled', self.due + GRACE))
        self.assertEqual(len(self.payments('renewal')), attempts)
        self.assertEqual(self.run_job(self.due + GRACE + HOUR), IDLE)

    def test_both_sides_are_told_when_it_ends_unpaid(self):
        self.overdue()
        self.run_job(self.due + GRACE)
        self.assertEqual(
            self.notices(self.bob, 'sub_ended'),
            [{'text': 'Your subscription to alice ended because it was not '
              'paid.', 'url': '/user/alice'}])
        self.assertEqual(
            self.notices(self.alice, 'sub_ended'),
            [{'text': 'The subscription of bob ended because it was not '
              'paid.', 'url': '/user/bob'}])
        entry, = self.audits('sub_cancelled')
        self.assertEqual(json.loads(entry.detail_json), {'reason': 'unpaid'})

    def test_a_subscription_that_ended_unpaid_can_be_taken_again(self):
        self.overdue()
        self.run_job(self.due + GRACE)
        again = self.subscribe(card=self.ok, now=self.due + GRACE + HOUR)
        self.assertEqual(again.status, 'active')

    def test_a_retry_with_a_new_card_in_time_makes_it_active(self):
        self.overdue()
        sub = subscriptions.retry(self.bob, self.sub.id, self.ok.token,
                                  self.due + DAY)
        self.assertEqual((sub.status, sub.grace_until, sub.price_cents,
                          sub.payment_method_id),
                         ('active', None, 500, self.ok.id))
        self.assertEqual((sub.current_period_start, sub.current_period_end),
                         (self.due, self.due + PERIOD))
        period = self.periods(sub)[-1]
        self.assertEqual((period.status, period.attempts, period.paid_at),
                         ('paid', 2, self.due + DAY))
        declined, paid = self.payments('renewal')
        self.assertEqual((declined.status, paid.status, paid.amount_cents,
                          period.payment_id),
                         ('declined', 'succeeded', 500, paid.id))
        self.assertNotEqual(declined.idem_key, paid.idem_key)
        self.assertEqual(self.balance(self.alice), 900)
        self.assertEqual(self.run_job(self.due + DAY), IDLE)
        self.assertEqual(self.run_job(self.due + PERIOD), counts(renewed=1))

    def test_a_retry_just_before_the_end_of_the_grace_period_is_in_time(self):
        self.overdue()
        sub = subscriptions.retry(
            self.bob, self.sub.id, self.ok.token,
            self.due + GRACE - timedelta(seconds=1))
        self.assertEqual(sub.status, 'active')

    def test_a_retry_after_the_grace_period_is_a_409(self):
        self.overdue()
        status, _ = self.refusal(subscriptions.retry, self.bob, self.sub.id,
                                 self.ok.token, self.due + GRACE)
        self.assertEqual(status, 409)
        self.assertEqual(len(self.payments('renewal')), 1)

    def test_a_retry_with_a_declining_card_counts_and_stays_past_due(self):
        self.overdue()
        other = self.card(self.bob, RENEWAL_CARD)
        status, message = self.refusal(subscriptions.retry, self.bob,
                                       self.sub.id, other.token,
                                       self.due + DAY)
        self.assertEqual((status, message), (402, 'Your card was declined.'))
        sub = db.session.get(Subscription, self.sub.id)
        self.assertEqual((sub.status, sub.payment_method_id),
                         ('past_due', self.slow.id))
        self.assertEqual(self.periods(sub)[-1].attempts, 2)
        self.assertEqual(len(self.payments('renewal')), 2)

    def test_the_same_card_can_be_tried_again_later(self):
        self.overdue()
        for attempt in range(2, 4):
            self.refusal(subscriptions.retry, self.bob, self.sub.id,
                         self.slow.token, self.due + attempt * HOUR)
        self.assertEqual(len({p.idem_key
                              for p in self.payments('renewal')}), 3)

    def test_nothing_overdue_is_a_409(self):
        healthy = self.subscribe(user=self.dave)
        theirs = self.card(self.dave)
        status, message = self.refusal(
            subscriptions.retry, self.dave, healthy.id, theirs.token, NOW)
        self.assertEqual(status, 409)
        self.assertEqual(message, 'Nothing is overdue on this subscription.')

    def test_a_retry_with_the_card_a_healthy_subscription_pays_with_is_a_200(
            self):
        theirs = self.card(self.dave)
        healthy = self.subscribe(user=self.dave, card=theirs)
        payments, balance = self.count(Payment), self.balance(self.alice)
        again = subscriptions.retry(self.dave, healthy.id, theirs.token,
                                    NOW + DAY)
        self.assertEqual((again.id, again.status, again.grace_until),
                         (healthy.id, 'active', None))
        self.assertEqual(self.count(Payment), payments)
        self.assertEqual(self.balance(self.alice), balance)
        self.assertEqual(len(self.periods(again)), 1)
        other = self.card(self.dave)
        status, message = self.refusal(
            subscriptions.retry, self.dave, healthy.id, other.token,
            NOW + DAY)
        self.assertEqual(
            (status, message),
            (409, 'Nothing is overdue on this subscription.'))
        self.assertEqual(self.count(Payment), payments)

    def test_a_retry_that_worked_and_is_repeated_is_a_replay(self):
        self.overdue()
        subscriptions.retry(self.bob, self.sub.id, self.ok.token,
                            self.due + DAY)
        self.assertEqual(self.balance(self.alice), 900)
        again = subscriptions.retry(self.bob, self.sub.id, self.ok.token,
                                    self.due + DAY + HOUR)
        self.assertEqual((again.id, again.status, again.grace_until),
                         (self.sub.id, 'active', None))
        self.assertEqual(len(self.payments('renewal')), 2)
        self.assertEqual(self.balance(self.alice), 900)
        self.assertEqual(len(self.periods(again)), 2)

    def test_a_repeated_retry_with_another_card_is_still_a_409(self):
        self.overdue()
        subscriptions.retry(self.bob, self.sub.id, self.ok.token,
                            self.due + DAY)
        other = self.card(self.bob)
        status, message = self.refusal(
            subscriptions.retry, self.bob, self.sub.id, other.token,
            self.due + DAY + HOUR)
        self.assertEqual(
            (status, message),
            (409, 'Nothing is overdue on this subscription.'))
        self.assertEqual(len(self.payments('renewal')), 2)

    def test_a_cancelled_subscription_is_not_replayed(self):
        self.overdue()
        subscriptions.retry(self.bob, self.sub.id, self.ok.token,
                            self.due + DAY)
        subscriptions.cancel(self.bob, self.sub.id, self.due + 2 * DAY)
        self.run_job(self.due + PERIOD)
        status, _ = self.refusal(subscriptions.retry, self.bob, self.sub.id,
                                 self.ok.token, self.due + PERIOD + HOUR)
        self.assertEqual(status, 409)

    def test_a_retry_needs_the_subscribers_own_card_and_subscription(self):
        self.overdue()
        theirs = self.card(self.dave)
        self.assertEqual(self.refusal(
            subscriptions.retry, self.bob, self.sub.id, theirs.token,
            self.due + DAY)[0], 404)
        self.assertEqual(self.refusal(
            subscriptions.retry, self.dave, self.sub.id, theirs.token,
            self.due + DAY)[0], 404)
        for sub_id in (0, 2 ** 63):
            self.assertEqual(self.refusal(
                subscriptions.retry, self.bob, sub_id, self.ok.token,
                self.due + DAY)[0], 404)
        self.assertEqual(db.session.get(Subscription, self.sub.id).status,
                         'past_due')

    def test_a_pending_tier_applies_when_the_overdue_period_is_paid(self):
        silver = tiers.create_tier(self.alice, 'Silver', 3)
        sub = self.sub
        sub.tier_id = self.platinum.id
        sub.price_cents = 1000
        db.session.commit()
        subscriptions.change_tier(self.bob, sub.id, silver.id, now=NOW + DAY)
        self.assertEqual(self.run_job(self.due), counts(past_due=1))
        period = self.periods(sub)[-1]
        self.assertEqual(period.amount_cents, 300)
        subscriptions.retry(self.bob, sub.id, self.ok.token, self.due + HOUR)
        self.assertEqual((sub.tier_id, sub.pending_tier_id, sub.price_cents),
                         (silver.id, None, 300))


class ApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        self.ids = {}
        self.tokens = {}
        with self.app.app_context():
            db.create_all()
            for name, creator in (('alice', True), ('bob', False),
                                  ('carol', True), ('dave', False)):
                db.session.add(User(
                    username=name, email=name + '@example.com',
                    is_creator=creator))
            db.session.commit()
            for user in db.session.scalars(sa.select(User)):
                self.ids[user.username] = user.id
                self.tokens[user.username] = user.get_token()
            db.session.commit()
            alice = db.session.get(User, self.ids['alice'])
            self.gold = tiers.create_tier(alice, 'Gold', 5).id
            self.platinum = tiers.create_tier(alice, 'Platinum', 10).id
        self.card = self.add_card('bob')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def send(self, method, url, user='bob', now=NOW, headers=None, **kwargs):
        headers = dict(headers or {})
        if user is not None:
            headers['Authorization'] = 'Bearer ' + self.tokens[user]
        with mock.patch('app.creator.subscriptions.utcnow',
                        return_value=now):
            return getattr(self.client, method)(
                url, headers=headers, **kwargs)

    def add_card(self, user, number=OK_CARD):
        response = self.send('post', '/api/payments/cards', user,
                             json=card_body(number))
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()['token']

    def body(self, **fields):
        return {'creator_id': self.ids['alice'], 'tier_id': self.gold,
                'card_token': self.card, **fields}

    def subscribe(self, user='bob', card=None, **fields):
        response = self.send(
            'post', '/api/subscriptions', user,
            json=self.body(card_token=card or self.card, **fields))
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    def run_job(self, now):
        with self.app.app_context():
            return jobs.renewals_job(now)

    def assertStatus(self, response, status, message=None):
        self.assertEqual(response.status_code, status, response.get_json())
        if message is not None:
            self.assertEqual(response.get_json()['message'], message)


class SubscribeApiTests(ApiCase):
    def test_the_token_is_required(self):
        for method, url in (('post', '/api/subscriptions'),
                            ('get', '/api/subscriptions'),
                            ('get', '/api/subscriptions/1'),
                            ('put', '/api/subscriptions/1'),
                            ('delete', '/api/subscriptions/1'),
                            ('post', '/api/subscriptions/1/retry')):
            response = self.send(method, url, None, json=self.body())
            self.assertEqual(response.status_code, 401, (method, url))

    def test_subscribing_answers_201_with_the_subscription(self):
        data = self.subscribe()
        self.assertEqual(
            {key: data[key] for key in (
                'creator', 'tier', 'pending_tier', 'status',
                'cancel_at_period_end', 'price', 'price_cents',
                'current_period_start', 'current_period_end',
                'grace_until', 'cancelled_at', 'card_last4')},
            {'creator': {'id': self.ids['alice'], 'username': 'alice'},
             'tier': {'id': self.gold, 'name': 'Gold'},
             'pending_tier': None, 'status': 'active',
             'cancel_at_period_end': False, 'price': 5, 'price_cents': 500,
             'current_period_start': '2026-12-06T10:30:15.250000+00:00',
             'current_period_end': '2027-01-05T10:30:15.250000+00:00',
             'grace_until': None, 'cancelled_at': None,
             'card_last4': '4242'})
        self.assertEqual(data['_links']['self'],
                         '/api/subscriptions/%d' % data['id'])

    def test_no_answer_carries_the_card_token(self):
        data = self.subscribe()
        for response in (
                self.send('get', '/api/subscriptions'),
                self.send('get', '/api/subscriptions/%d' % data['id'])):
            self.assertNotIn(self.card, response.get_data(as_text=True))
        self.assertNotIn('token', json.dumps(data))
        self.assertNotIn('card_token', json.dumps(data))

    def test_a_second_subscription_to_the_creator_is_a_409(self):
        self.subscribe()
        response = self.send('post', '/api/subscriptions', json=self.body(
            tier_id=self.platinum))
        self.assertStatus(response, 409,
                         'You already subscribe to this creator.')

    def test_a_declined_card_is_a_402_and_creates_nothing(self):
        with mock.patch.object(provider, 'charge', return_value=DECLINED):
            response = self.send('post', '/api/subscriptions',
                                 json=self.body())
        self.assertStatus(response, 402, 'Your card was declined.')
        self.assertEqual(response.get_json()['error'], 'Payment Required')
        self.assertEqual(self.send('get', '/api/subscriptions')
                         .get_json()['items'], [])
        with self.app.app_context():
            self.assertEqual(db.session.scalar(
                sa.select(sa.func.count()).select_from(Payment)), 0)

    def test_the_declined_test_card_cannot_be_added_to_subscribe_with(self):
        response = self.send('post', '/api/payments/cards',
                             json=card_body(DECLINED_CARD))
        self.assertStatus(response, 402)
        self.assertNotIn('token', response.get_json())

    def test_missing_or_misshapen_fields_are_a_400(self):
        for fields in ({'card_token': None}, {'card_token': 5},
                       {'card_token': ''}, {'creator_id': '1'},
                       {'creator_id': True}, {'creator_id': 1.5},
                       {'tier_id': None}, {'tier_id': [1]}):
            response = self.send('post', '/api/subscriptions',
                                 json=self.body(**fields))
            self.assertStatus(response, 400)
        for body in ([], 'text', 5, None):
            self.assertStatus(self.send('post', '/api/subscriptions',
                                       json=body), 400)

    def test_unknown_and_oversize_ids_are_a_404(self):
        for fields in ({'creator_id': self.ids['bob']},
                       {'creator_id': self.ids['carol'] + 100},
                       {'creator_id': 2 ** 63}, {'creator_id': 10 ** 30},
                       {'creator_id': 0}, {'tier_id': 2 ** 63},
                       {'tier_id': 0}, {'tier_id': self.platinum + 100}):
            self.assertStatus(self.send('post', '/api/subscriptions',
                                       json=self.body(**fields)), 404)

    def test_another_users_card_is_a_404(self):
        theirs = self.add_card('dave')
        self.assertStatus(
            self.send('post', '/api/subscriptions',
                      json=self.body(card_token=theirs)),
            404, 'Card not found.')

    def test_the_list_is_the_callers_own_with_a_status_filter(self):
        data = self.subscribe()
        mine = self.send('get', '/api/subscriptions').get_json()
        self.assertEqual([item['id'] for item in mine['items']],
                         [data['id']])
        self.assertEqual(mine['_meta']['total_items'], 1)
        self.assertEqual(self.send('get', '/api/subscriptions?status=active')
                         .get_json()['_meta']['total_items'], 1)
        self.assertEqual(
            self.send('get', '/api/subscriptions?status=cancelled')
            .get_json()['items'], [])
        self.assertEqual(self.send('get', '/api/subscriptions', 'dave')
                         .get_json()['items'], [])
        self.assertStatus(self.send('get', '/api/subscriptions?status=x'),
                         400)

    def test_one_subscription_is_the_subscribers_alone(self):
        data = self.subscribe()
        url = '/api/subscriptions/%d' % data['id']
        self.assertEqual(self.send('get', url).get_json()['id'], data['id'])
        self.assertStatus(self.send('get', url, 'dave'), 404)
        self.assertStatus(self.send('get', url, 'alice'), 404)

    def test_oversize_path_ids_are_a_404_for_every_route(self):
        for sub_id in (0, 2 ** 63, 10 ** 30):
            url = '/api/subscriptions/%d' % sub_id
            for method, path in (('get', url), ('delete', url),
                                 ('put', url), ('post', url + '/retry')):
                response = self.send(method, path, json={})
                self.assertStatus(response, 404)
        response = self.send('post', '/api/subscriptions/%d/retry' % 2 ** 63,
                             json=[])
        self.assertStatus(response, 404)


class ManageApiTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.data = self.subscribe()
        self.url = '/api/subscriptions/%d' % self.data['id']

    def test_an_upgrade_charges_the_prorated_difference(self):
        response = self.send('put', self.url, now=NOW + 15 * DAY,
                             json={'tier_id': self.platinum})
        self.assertStatus(response, 200)
        data = response.get_json()
        self.assertEqual((data['tier']['name'], data['price_cents'],
                          data['pending_tier']), ('Platinum', 1000, None))
        with self.app.app_context():
            charge, = db.session.scalars(
                sa.select(Payment).where(Payment.kind == 'change')).all()
            self.assertEqual(charge.amount_cents, 250)

    def test_a_downgrade_shows_as_pending(self):
        self.send('put', self.url, now=NOW + DAY,
                  json={'tier_id': self.platinum})
        response = self.send('put', self.url, now=NOW + 2 * DAY,
                             json={'tier_id': self.gold})
        data = response.get_json()
        self.assertEqual((data['tier']['name'], data['pending_tier']),
                         ('Platinum', {'id': self.gold, 'name': 'Gold'}))

    def test_a_change_needs_a_tier_of_the_creator_and_a_new_one(self):
        self.assertStatus(self.send('put', self.url, json={}), 400)
        self.assertStatus(self.send('put', self.url, json={'tier_id': '2'}),
                         400)
        self.assertStatus(self.send('put', self.url,
                                   json={'tier_id': self.gold,
                                         'card_token': 5}), 400)
        self.assertStatus(self.send('put', self.url,
                                   json={'tier_id': self.gold}), 409)
        self.assertStatus(self.send('put', self.url,
                                   json={'tier_id': self.platinum + 50}), 404)
        self.assertStatus(self.send('put', self.url, 'dave',
                                   json={'tier_id': self.platinum}), 404)

    def test_the_idempotency_key_header_keys_the_charge(self):
        response = self.send('put', self.url, now=NOW + 15 * DAY,
                             json={'tier_id': self.platinum},
                             headers={'Idempotency-Key': 'try-1'})
        self.assertStatus(response, 200)
        with self.app.app_context():
            charge, = db.session.scalars(
                sa.select(Payment).where(Payment.kind == 'change')).all()
            self.assertTrue(charge.idem_key.endswith(':try-1'))

    def test_repeating_a_change_that_went_through_is_a_409(self):
        headers = {'Idempotency-Key': 'try-1'}
        first = self.send('put', self.url, now=NOW + 15 * DAY,
                          json={'tier_id': self.platinum}, headers=headers)
        self.assertStatus(first, 200)
        again = self.send('put', self.url, now=NOW + 15 * DAY + HOUR,
                          json={'tier_id': self.platinum}, headers=headers)
        self.assertStatus(again, 409, 'You are already on this tier.')
        with self.app.app_context():
            charge, = db.session.scalars(
                sa.select(Payment).where(Payment.kind == 'change')).all()
            self.assertEqual(charge.amount_cents, 250)

    def test_an_oversize_idempotency_key_is_a_400(self):
        key = 'x' * (subscriptions.IDEM_KEY_MAX + 1)
        response = self.send('put', self.url, now=NOW + DAY,
                             json={'tier_id': self.platinum},
                             headers={'Idempotency-Key': key})
        self.assertStatus(response, 400)
        self.assertEqual(self.send('get', self.url).get_json()['tier']['name'],
                         'Gold')

    def test_a_card_sent_with_a_downgrade_is_a_400(self):
        self.send('put', self.url, now=NOW + DAY,
                  json={'tier_id': self.platinum})
        other = self.add_card('bob', RENEWAL_CARD)
        response = self.send('put', self.url, now=NOW + 2 * DAY,
                             json={'tier_id': self.gold, 'card_token': other})
        self.assertStatus(response, 400)
        data = self.send('get', self.url).get_json()
        self.assertEqual(
            (data['tier']['name'], data['pending_tier'], data['card_last4']),
            ('Platinum', None, '4242'))

    def test_cancelling_answers_with_the_subscription(self):
        response = self.send('delete', self.url, now=NOW + DAY)
        self.assertStatus(response, 200)
        data = response.get_json()
        self.assertEqual((data['status'], data['cancel_at_period_end']),
                         ('active', True))
        self.assertStatus(self.send('delete', self.url), 409)
        self.assertStatus(self.send('delete', self.url, 'dave'), 404)
        self.assertEqual(self.run_job(NOW + PERIOD), counts(ended=1))
        ended = self.send('get', self.url).get_json()
        self.assertEqual(ended['status'], 'cancelled')
        self.assertEqual(ended['cancelled_at'],
                         '2027-01-05T10:30:15.250000+00:00')


class RetryApiTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.slow = self.add_card('bob', RENEWAL_CARD)
        self.data = self.subscribe(card=self.slow)
        self.url = '/api/subscriptions/%d/retry' % self.data['id']
        self.due = NOW + PERIOD
        self.assertEqual(self.run_job(self.due), counts(past_due=1))

    def test_the_overdue_subscription_shows_its_grace_period(self):
        data = self.send('get', '/api/subscriptions/%d' % self.data['id'],
                         now=self.due).get_json()
        self.assertEqual((data['status'], data['grace_until']),
                         ('past_due', '2027-01-08T10:30:15.250000+00:00'))

    def test_a_new_card_within_three_days_makes_it_active(self):
        response = self.send('post', self.url, now=self.due + DAY,
                             json={'card_token': self.card})
        self.assertStatus(response, 200)
        data = response.get_json()
        self.assertEqual((data['status'], data['grace_until'],
                          data['card_last4']), ('active', None, '4242'))
        self.assertEqual(data['current_period_end'],
                         '2027-02-04T10:30:15.250000+00:00')

    def test_a_declined_card_is_a_402(self):
        other = self.add_card('bob', RENEWAL_CARD)
        response = self.send('post', self.url, now=self.due + DAY,
                             json={'card_token': other})
        self.assertStatus(response, 402, 'Your card was declined.')
        data = self.send('get', '/api/subscriptions/%d' % self.data['id'],
                         now=self.due + DAY).get_json()
        self.assertEqual(data['status'], 'past_due')

    def test_repeating_a_retry_that_worked_answers_200(self):
        first = self.send('post', self.url, now=self.due + DAY,
                          json={'card_token': self.card})
        self.assertStatus(first, 200)
        again = self.send('post', self.url, now=self.due + DAY + HOUR,
                          json={'card_token': self.card})
        self.assertStatus(again, 200)
        self.assertEqual(again.get_json(), first.get_json())

    def test_after_the_grace_period_it_is_a_409(self):
        self.assertStatus(self.send('post', self.url, now=self.due + GRACE,
                                   json={'card_token': self.card}), 409)

    def test_the_body_and_the_owner_are_checked(self):
        self.assertStatus(self.send('post', self.url, json={}), 400)
        self.assertStatus(self.send('post', self.url, json=[]), 400)
        theirs = self.add_card('dave')
        self.assertStatus(self.send('post', self.url, 'dave',
                                   json={'card_token': theirs}), 404)
        self.assertStatus(self.send('post', self.url,
                                   json={'card_token': theirs}), 404)


if __name__ == '__main__':
    unittest.main(verbosity=2)
