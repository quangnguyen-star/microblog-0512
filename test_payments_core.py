#!/usr/bin/env python
import ast
from functools import partial
import inspect
import random
import unittest
from unittest import mock
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from app import create_app, db
from app.models import LedgerAccount, LedgerEntry, Payment, PaymentMethod, User
from app.moderation import utcnow
from app.payments import PaymentError, cards, errors, ledger, provider
from config import Config

OK_CARD = '4242 4242 4242 4242'
DECLINED_CARD = '4000 0000 0000 0002'
RENEWAL_CARD = '4000 0000 0000 0341'
CVC = '123'
ERROR_STATUSES = {
    'declined': 402, 'unknown_card_number': 400, 'bad_card_number': 400,
    'bad_expiry': 400, 'expired_card': 400, 'bad_cvc': 400,
    'card_not_found': 404, 'payment_not_found': 404, 'refund_too_large': 409,
    'key_in_use': 409, 'insufficient_funds': 409}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def expiry():
    return 12, utcnow().year + 2


def new_card_body(**fields):
    month, year = expiry()
    body = {'number': OK_CARD, 'exp_month': month, 'exp_year': year,
            'cvc': CVC}
    body.update(fields)
    return body


def dump_tables():
    """Every row of every table as text, to look for what must not be there."""
    parts = []
    for table in db.metadata.sorted_tables:
        for row in db.session.execute(sa.select(table)):
            parts.append(repr(tuple(row)))
    return '\n'.join(parts)


class ServiceCase(unittest.TestCase):
    """Services against in-memory SQLite, in one app context."""

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.creator = self.add_user('cora', is_creator=True)
        self.fan = self.add_user('fan')
        self.brand = self.add_user('brandy', brand_status='approved')
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, name, **fields):
        user = User(username=name, email=f'{name}@example.com', **fields)
        db.session.add(user)
        db.session.flush()
        return user

    def add_card(self, user=None, number=OK_CARD):
        month, year = expiry()
        return cards.add_card(user or self.fan, number, month, year, CVC)

    def count(self, model):
        return db.session.scalar(sa.select(sa.func.count()).select_from(model))

    def entries(self):
        return db.session.scalars(
            sa.select(LedgerEntry).order_by(LedgerEntry.id)).all()

    def rows(self, group_key):
        return [(entry.account, entry.type, entry.amount_cents)
                for entry in ledger.group_entries(group_key)]

    def check_books(self):
        """The rows of the whole ledger sum to 0, every account's rows sum to
        its balance and each row's balance_after is that sum so far."""
        db.session.flush()
        total = db.session.scalar(sa.select(
            sa.func.coalesce(sa.func.sum(LedgerEntry.amount_cents), 0)))
        self.assertEqual(total, 0)
        accounts = db.session.scalars(sa.select(LedgerAccount)).all()
        self.assertLessEqual({entry.account for entry in self.entries()},
                             {row.account for row in accounts})
        for account in accounts:
            running = 0
            for entry in self.entries():
                if entry.account == account.account:
                    running += entry.amount_cents
                    self.assertEqual(entry.balance_after, running)
            self.assertEqual(account.balance_cents, running)

    def first_lookup_misses(self):
        """provider.payment_for answers None the first time it is asked, as it
        does for a request that read before its twin wrote, and truthfully
        after that, so the INSERT that follows loses to the twin for real."""
        real = provider.payment_for
        asked = []

        def lookup(idem_key):
            asked.append(idem_key)
            return None if len(asked) == 1 else real(idem_key)
        return mock.patch.object(provider, 'payment_for', lookup)

    def assertPaymentError(self, status, function, *args):
        with self.assertRaises(PaymentError) as caught:
            function(*args)
        self.assertEqual(caught.exception.status, status)
        self.assertNotIsInstance(caught.exception.message, str)
        return caught.exception


class TokenizeTests(ServiceCase):
    def tokenize(self, number=OK_CARD, **fields):
        body = new_card_body(number=number, **fields)
        return provider.tokenize(body['number'], body['exp_month'],
                                 body['exp_year'], body['cvc'], self.fan)

    def test_a_known_card_gives_a_token_and_its_last_four(self):
        token = self.tokenize()
        self.assertEqual(token.last4, '4242')
        self.assertRegex(token.token, r'^tok_ok_[0-9a-f]{24}$')

    def test_a_number_may_have_spaces_or_dashes(self):
        for number in ('4242424242424242', '4242-4242-4242-4242'):
            self.assertEqual(self.tokenize(number).last4, '4242')

    def test_every_token_is_new(self):
        self.assertNotEqual(self.tokenize().token, self.tokenize().token)

    def test_the_card_that_fails_renewals_has_its_own_kind_of_token(self):
        token = self.tokenize(RENEWAL_CARD)
        self.assertEqual(token.last4, '0341')
        self.assertTrue(token.token.startswith('tok_norenew_'))

    def test_the_declined_card_is_a_402(self):
        self.assertPaymentError(402, self.tokenize, DECLINED_CARD)

    def test_an_unknown_number_is_a_400(self):
        for number in ('4111 1111 1111 1111', '4242 4242 4242 4241'):
            self.assertPaymentError(400, self.tokenize, number)

    def test_a_malformed_card_is_a_400(self):
        for number in (None, 4242424242424242, '', '4242', 'four two',
                       '4242 4242 4242 424x'):
            self.assertPaymentError(400, self.tokenize, number)
        for month in (0, 13, -1, 'x', None, True, 1.5):
            self.assertPaymentError(400, self.tokenize, OK_CARD,
                                    exp_month=month)
        for year in (None, 'x', True, 1.5, 12345, 100):
            self.assertPaymentError(400, self.tokenize, OK_CARD,
                                    exp_year=year)
        for cvc in (None, '', '12', '12345', 'abc', 1.5, True):
            self.assertPaymentError(400, self.tokenize, OK_CARD, cvc=cvc)

    def test_a_card_past_its_expiry_is_a_400(self):
        self.assertPaymentError(400, self.tokenize, OK_CARD,
                                exp_year=utcnow().year - 1)

    def test_the_month_of_the_expiry_is_still_good(self):
        now = utcnow()
        self.assertEqual(
            self.tokenize(exp_month=now.month, exp_year=now.year).last4,
            '4242')

    def test_a_two_digit_year_and_numbers_in_strings_are_read(self):
        year = utcnow().year + 2
        self.assertEqual(self.tokenize(
            exp_month='12', exp_year=str(year % 100), cvc=123).last4, '4242')

    def test_tokenizing_writes_nothing(self):
        self.tokenize()
        self.assertPaymentError(402, self.tokenize, DECLINED_CARD)
        self.assertPaymentError(400, self.tokenize, '4111111111111111')
        db.session.flush()
        self.assertEqual(self.count(PaymentMethod), 0)
        self.assertEqual(self.count(Payment), 0)


class CardTests(ServiceCase):
    def test_a_card_keeps_a_token_and_the_last_four_only(self):
        card = self.add_card()
        self.assertEqual(card.user_id, self.fan.id)
        self.assertEqual(card.last4, '4242')
        self.assertRegex(card.token, r'^tok_ok_[0-9a-f]{24}$')
        self.assertEqual(
            {column.name for column in PaymentMethod.__table__.columns},
            {'id', 'user_id', 'token', 'last4', 'created_at', 'deleted_at'})

    def test_a_declined_card_creates_nothing(self):
        month, year = expiry()
        self.assertPaymentError(402, cards.add_card, self.fan, DECLINED_CARD,
                                month, year, CVC)
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_card_for_finds_the_users_own_live_card(self):
        card = self.add_card()
        self.assertEqual(cards.card_for(self.fan, card.token).id, card.id)

    def test_card_for_hides_other_cards(self):
        card = self.add_card()
        removed = self.add_card()
        removed.deleted_at = utcnow()
        db.session.flush()
        for user, token in ((self.brand, card.token),
                            (self.fan, removed.token),
                            (self.fan, 'tok_ok_' + '0' * 24),
                            (self.fan, None), (self.fan, ''),
                            (self.fan, 7)):
            self.assertPaymentError(404, cards.card_for, user, token)


class ChargeTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.ok = self.add_card()
        self.norenew = self.add_card(number=RENEWAL_CARD)
        db.session.commit()

    def payments(self, idem_key):
        return db.session.scalars(sa.select(Payment).where(
            Payment.idem_key == idem_key)).all()

    def test_a_charge_succeeds_for_every_kind(self):
        for kind in ('initial', 'renewal', 'change'):
            result = provider.charge(self.ok.token, 500, 'k-' + kind, kind)
            self.assertEqual(result.status, 'succeeded')
            self.assertRegex(result.provider_ref, r'^ch_[0-9a-f]{20}$')
            payment = provider.payment_for('k-' + kind)
            self.assertEqual(
                (payment.kind, payment.status, payment.amount_cents,
                 payment.user_id, payment.payment_method_id,
                 payment.provider_ref, payment.error),
                (kind, 'succeeded', 500, self.fan.id, self.ok.id,
                 result.provider_ref, None))

    def test_the_same_key_twice_charges_once(self):
        first = provider.charge(self.ok.token, 500, 'once', 'initial')
        again = provider.charge(self.ok.token, 500, 'once', 'initial')
        self.assertEqual(first, again)
        self.assertEqual(len(self.payments('once')), 1)
        self.assertEqual(self.count(Payment), 1)

    def test_the_repeat_holds_after_a_commit(self):
        first = provider.charge(self.ok.token, 500, 'once', 'initial')
        db.session.commit()
        self.assertEqual(
            provider.charge(self.ok.token, 500, 'once', 'initial'), first)
        self.assertEqual(self.count(Payment), 1)

    def test_a_key_reused_for_another_request_is_a_409(self):
        first = provider.charge(self.ok.token, 500, 'once', 'initial')
        for token, cents, kind in (
                (self.norenew.token, 500, 'initial'),
                (self.ok.token, 900, 'initial'),
                (self.ok.token, 500, 'change'),
                (self.norenew.token, 900, 'renewal')):
            self.assertPaymentError(409, provider.charge, token, cents,
                                    'once', kind)
        payment = provider.payment_for('once')
        self.assertEqual((payment.kind, payment.amount_cents,
                          payment.payment_method_id),
                         ('initial', 500, self.ok.id))
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(
            provider.charge(self.ok.token, 500, 'once', 'initial'), first)

    def test_a_declined_charge_key_reused_for_another_request_is_a_409(self):
        provider.charge(self.norenew.token, 500, 'late', 'renewal')
        self.assertPaymentError(409, provider.charge, self.norenew.token, 500,
                                'late', 'initial')
        self.assertPaymentError(409, provider.charge, self.norenew.token, 600,
                                'late', 'renewal')
        self.assertEqual(provider.charge(
            self.norenew.token, 500, 'late', 'renewal').status, 'declined')
        self.assertEqual(self.count(Payment), 1)

    def test_the_renewal_card_works_except_for_a_renewal(self):
        for kind in ('initial', 'change'):
            self.assertEqual(provider.charge(
                self.norenew.token, 500, 'k-' + kind, kind).status,
                'succeeded')
        result = provider.charge(self.norenew.token, 500, 'k-renewal',
                                 'renewal')
        self.assertEqual(result, provider.ChargeResult('declined', None))
        payment = provider.payment_for('k-renewal')
        self.assertEqual((payment.status, payment.provider_ref),
                         ('declined', None))
        self.assertEqual(payment.error, errors.CARD_DECLINED)
        self.assertIsInstance(payment.error, str)

    def test_a_declined_renewal_repeats_as_declined_once(self):
        provider.charge(self.norenew.token, 500, 'late', 'renewal')
        again = provider.charge(self.norenew.token, 500, 'late', 'renewal')
        self.assertEqual(again.status, 'declined')
        self.assertEqual(len(self.payments('late')), 1)

    def test_a_removed_card_is_declined(self):
        self.ok.deleted_at = utcnow()
        result = provider.charge(self.ok.token, 500, 'gone', 'initial')
        self.assertEqual(result.status, 'declined')
        self.assertEqual(provider.payment_for('gone').error,
                         errors.CARD_REMOVED)

    def test_an_unknown_token_is_a_404(self):
        for token in ('tok_ok_' + '0' * 24, 'tok_ok_nope', 'nonsense', '',
                      None, 5):
            self.assertPaymentError(404, provider.charge, token, 500, 'x',
                                    'initial')
        self.assertEqual(self.count(Payment), 0)

    def test_a_key_that_another_operation_holds_is_a_409(self):
        result = provider.charge(self.ok.token, 500, 'shared', 'initial')
        self.assertPaymentError(409, provider.payout, self.creator, 100,
                                'shared')
        self.assertPaymentError(409, provider.refund, result.provider_ref,
                                100, 'shared')
        provider.payout(self.creator, 100, 'paid')
        self.assertPaymentError(409, provider.charge, self.ok.token, 100,
                                'paid', 'initial')
        self.assertEqual(self.count(Payment), 2)

    def test_bad_arguments_are_refused_before_anything_is_written(self):
        for cents in (0, -5, 1.5, True, '5', None, 10 ** 13):
            with self.assertRaises(ValueError, msg=repr(cents)):
                provider.charge(self.ok.token, cents, 'k', 'initial')
        for key in ('', '  ', None, 5, 'k' * 97, 'k\x00', '\x00'):
            with self.assertRaises(ValueError, msg=repr(key)):
                provider.charge(self.ok.token, 500, key, 'initial')
        for kind in ('weekly', None, ''):
            with self.assertRaises(ValueError, msg=repr(kind)):
                provider.charge(self.ok.token, 500, 'k', kind)
        self.assertEqual(self.count(Payment), 0)

    def race_winner(self, **fields):
        winner = Payment(
            user_id=self.fan.id, kind='initial', status='succeeded',
            amount_cents=500, idem_key='race', provider_ref='ch_winner',
            payment_method_id=self.ok.id)
        for name, value in fields.items():
            setattr(winner, name, value)
        db.session.add(winner)
        db.session.flush()
        return winner

    def test_a_charge_that_lost_a_race_for_its_key_returns_the_winner(self):
        self.race_winner()
        with self.first_lookup_misses():
            result = provider.charge(self.ok.token, 500, 'race', 'initial')
        self.assertEqual(result, provider.ChargeResult('succeeded',
                                                       'ch_winner'))
        self.assertEqual(self.count(Payment), 1)

    def test_a_charge_that_lost_a_race_to_another_request_is_a_409(self):
        self.race_winner(amount_cents=900)
        with self.first_lookup_misses():
            self.assertPaymentError(409, provider.charge, self.ok.token, 500,
                                    'race', 'initial')
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(provider.payment_for('race').amount_cents, 900)


class RefundTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.ok = self.add_card()
        self.ref = provider.charge(
            self.ok.token, 1000, 'charge', 'initial').provider_ref
        db.session.commit()

    def test_a_full_refund_marks_the_charge_refunded(self):
        result = provider.refund(self.ref, 1000, 'refund')
        self.assertEqual(result.status, 'succeeded')
        self.assertRegex(result.provider_ref, r'^re_[0-9a-f]{20}$')
        charge = provider.payment_for('charge')
        self.assertEqual((charge.status, charge.refunded_cents),
                         ('refunded', 1000))
        row = provider.payment_for('refund')
        self.assertEqual((row.kind, row.status, row.amount_cents,
                          row.user_id, row.provider_ref),
                         ('refund', 'succeeded', 1000, self.fan.id,
                          result.provider_ref))

    def test_refunds_add_up_and_stop_at_the_charge(self):
        provider.refund(self.ref, 400, 'first')
        charge = provider.payment_for('charge')
        self.assertEqual((charge.status, charge.refunded_cents),
                         ('succeeded', 400))
        self.assertPaymentError(409, provider.refund, self.ref, 601, 'big')
        provider.refund(self.ref, 600, 'second')
        self.assertEqual(charge.status, 'refunded')
        self.assertPaymentError(409, provider.refund, self.ref, 1, 'extra')
        self.assertEqual(charge.refunded_cents, 1000)
        self.assertIsNone(provider.payment_for('big'))
        self.assertIsNone(provider.payment_for('extra'))

    def test_the_same_refund_key_twice_refunds_once(self):
        first = provider.refund(self.ref, 300, 'refund')
        again = provider.refund(self.ref, 300, 'refund')
        self.assertEqual(first, again)
        self.assertEqual(provider.payment_for('charge').refunded_cents, 300)
        self.assertEqual(self.count(Payment), 2)

    def test_a_repeated_charge_key_after_a_full_refund_still_succeeded(self):
        provider.refund(self.ref, 1000, 'refund')
        again = provider.charge(self.ok.token, 1000, 'charge', 'initial')
        self.assertEqual(again, provider.ChargeResult('succeeded', self.ref))

    def test_an_unknown_charge_is_a_404(self):
        for ref in ('ch_nope', '', None, 5, 'x' * 65, self.ref + '\x00'):
            self.assertPaymentError(404, provider.refund, ref, 100, 'r')
        refund = provider.refund(self.ref, 100, 'real')
        self.assertPaymentError(404, provider.refund, refund.provider_ref,
                                50, 'of-a-refund')

    def test_bad_arguments_are_refused(self):
        for cents in (0, -1, 2.5, True, None):
            with self.assertRaises(ValueError, msg=repr(cents)):
                provider.refund(self.ref, cents, 'r')
        for key in ('', None, 'r' * 97, 'r\x00'):
            with self.assertRaises(ValueError, msg=repr(key)):
                provider.refund(self.ref, 100, key)

    def test_a_refund_key_reused_for_another_request_is_a_409(self):
        other = provider.charge(self.ok.token, 1000, 'other-charge',
                                'initial').provider_ref
        first = provider.refund(self.ref, 300, 'refund')
        self.assertPaymentError(409, provider.refund, self.ref, 301, 'refund')
        self.assertPaymentError(409, provider.refund, other, 300, 'refund')
        self.assertEqual(provider.refund(self.ref, 300, 'refund'), first)
        self.assertEqual(provider.payment_for('charge').refunded_cents, 300)
        self.assertEqual(provider.payment_for('other-charge').refunded_cents,
                         0)
        self.assertEqual(self.count(Payment), 3)

    def test_a_refund_row_names_its_charge_in_its_ref(self):
        other = provider.charge(self.ok.token, 1000, 'other-charge',
                                'initial').provider_ref
        refunds = [provider.refund(self.ref, 100, 'a'),
                   provider.refund(self.ref, 100, 'b'),
                   provider.refund(other, 100, 'c')]
        self.assertEqual(len({one.provider_ref for one in refunds}), 3)
        tag = provider.ref_tag
        for one in refunds:
            self.assertRegex(one.provider_ref, r'^re_[0-9a-f]{20}$')
        self.assertEqual({one.provider_ref[3:13] for one in refunds[:2]},
                         {tag(self.ref)})
        self.assertEqual(refunds[2].provider_ref[3:13], tag(other))
        self.assertNotEqual(tag(self.ref), tag(other))

    def test_a_key_that_holds_a_charge_is_not_a_repeat_of_a_refund(self):
        other = provider.charge(self.ok.token, 1000, 'other-charge',
                                'initial').provider_ref
        for charge_ref in (self.ref, other):
            self.assertPaymentError(409, provider.refund, charge_ref, 1000,
                                    'other-charge')
        self.assertEqual(self.count(Payment), 2)

    def test_the_refund_locks_the_charge_row(self):
        sql = str(provider.locked_charge_query(self.ref).compile(
            dialect=postgresql.dialect()))
        self.assertIn('FOR UPDATE', sql)
        self.assertIn('FROM payment', sql)
        self.assertIn('provider_ref', sql)
        with mock.patch.object(provider, 'locked_charge_query',
                               wraps=provider.locked_charge_query) as query:
            provider.refund(self.ref, 100, 'refund')
            provider.refund(self.ref, 100, 'refund')
        self.assertEqual(query.call_args_list,
                         [mock.call(self.ref), mock.call(self.ref)])

    def test_a_refund_that_lost_a_race_for_its_key_returns_the_winner(self):
        first = provider.refund(self.ref, 300, 'refund')
        with self.first_lookup_misses():
            again = provider.refund(self.ref, 300, 'refund')
        self.assertEqual(again, first)
        self.assertEqual(provider.payment_for('charge').refunded_cents, 300)
        self.assertEqual(self.count(Payment), 2)

    def test_a_refund_that_lost_a_race_to_another_request_is_a_409(self):
        provider.refund(self.ref, 300, 'refund')
        with self.first_lookup_misses():
            self.assertPaymentError(409, provider.refund, self.ref, 400,
                                    'refund')
        self.assertEqual(provider.payment_for('charge').refunded_cents, 300)
        self.assertEqual(provider.payment_for('refund').amount_cents, 300)
        self.assertEqual(self.count(Payment), 2)


class StoreTests(ServiceCase):
    """`provider.store` against the real UNIQUE idem_key and SAVEPOINT."""

    def payment(self, key, **fields):
        values = dict(user_id=self.fan.id, kind='initial', status='succeeded',
                      amount_cents=500, idem_key=key, provider_ref='ch_' + key)
        values.update(fields)
        return Payment(**values)

    def test_a_row_that_loses_the_unique_key_gives_way_to_the_winner(self):
        kept = self.payment('kept')
        winner = self.payment('dup')
        db.session.add_all([kept, winner])
        db.session.flush()
        loser = self.payment('dup', amount_cents=900)
        self.assertIs(provider.store(loser), winner)
        self.assertNotIn(loser, db.session)
        self.assertEqual(winner.amount_cents, 500)
        db.session.flush()
        self.assertEqual(self.count(Payment), 2)
        self.assertIn(kept, db.session)
        self.assertIn(winner, db.session)

    def test_the_savepoint_keeps_what_the_transaction_wrote_before(self):
        user = self.add_user('later')
        db.session.add(self.payment('first', user_id=user.id))
        db.session.flush()
        provider.store(self.payment('second'))
        loser = self.payment('second', amount_cents=1)
        self.assertEqual(provider.store(loser).amount_cents, 500)
        db.session.commit()
        self.assertEqual(
            sorted(db.session.scalars(sa.select(Payment.idem_key))),
            ['first', 'second'])
        self.assertIsNotNone(db.session.scalar(
            sa.select(User.id).where(User.username == 'later')))

    def test_a_new_row_is_stored_and_returned(self):
        row = self.payment('new')
        self.assertIs(provider.store(row), row)
        self.assertIsNotNone(row.id)
        self.assertEqual(self.count(Payment), 1)

    def test_an_integrity_error_that_is_not_a_duplicate_key_is_raised(self):
        db.session.add(self.payment('kept'))
        db.session.flush()
        with self.assertRaises(IntegrityError):
            provider.store(self.payment('broken', amount_cents=None))
        self.assertIsNone(provider.payment_for('broken'))
        self.assertEqual(self.count(Payment), 1)


class PayoutTests(ServiceCase):
    def test_a_payout_pays_once_per_key(self):
        first = provider.payout(self.creator, 2500, 'payout-1')
        again = provider.payout(self.creator, 2500, 'payout-1')
        self.assertEqual(first, again)
        self.assertEqual(first.status, 'succeeded')
        self.assertRegex(first.provider_ref, r'^po_[0-9a-f]{20}$')
        payment = provider.payment_for('payout-1')
        self.assertEqual((payment.kind, payment.user_id,
                          payment.amount_cents, payment.status),
                         ('payout', self.creator.id, 2500, 'succeeded'))
        self.assertEqual(self.count(Payment), 1)

    def test_a_key_reused_for_another_request_is_a_409(self):
        first = provider.payout(self.creator, 2500, 'payout-1')
        self.assertPaymentError(409, provider.payout, self.creator, 2501,
                                'payout-1')
        self.assertPaymentError(409, provider.payout, self.fan, 2500,
                                'payout-1')
        self.assertEqual(provider.payout(self.creator, 2500, 'payout-1'),
                         first)
        payment = provider.payment_for('payout-1')
        self.assertEqual((payment.user_id, payment.amount_cents),
                         (self.creator.id, 2500))
        self.assertEqual(self.count(Payment), 1)

    def test_a_different_key_pays_again(self):
        provider.payout(self.creator, 2500, 'payout-1')
        provider.payout(self.creator, 2500, 'payout-2')
        self.assertEqual(self.count(Payment), 2)

    def test_bad_amounts_are_refused(self):
        for cents in (0, -1, 2.5, True, None):
            with self.assertRaises(ValueError, msg=repr(cents)):
                provider.payout(self.creator, cents, 'payout')

    def test_bad_keys_are_refused(self):
        for key in ('', '  ', None, 5, 'k' * 97, 'k\x00'):
            with self.assertRaises(ValueError, msg=repr(key)):
                provider.payout(self.creator, 100, key)
        self.assertEqual(self.count(Payment), 0)


class PostTests(ServiceCase):
    def pair(self, cents=100):
        return [{'account': 'platform', 'type': 'move', 'amount_cents': cents},
                {'account': 'external', 'type': 'move',
                 'amount_cents': -cents}]

    def test_a_group_writes_its_rows_with_the_running_balance(self):
        rows = [
            {'account': 'external', 'type': 'charge', 'amount_cents': -1000,
             'user_id': self.fan.id, 'provider_ref': 'ch_1', 'related_id': 4},
            {'account': 'user:%d' % self.creator.id, 'type': 'earning',
             'amount_cents': 1000},
            {'account': 'user:%d' % self.creator.id, 'type': 'fee',
             'amount_cents': -100},
            {'account': 'platform', 'type': 'fee', 'amount_cents': 100}]
        entries = ledger.post('g1', rows)
        self.assertEqual(
            [(e.account, e.amount_cents, e.balance_after) for e in entries],
            [('external', -1000, -1000),
             ('user:%d' % self.creator.id, 1000, 1000),
             ('user:%d' % self.creator.id, -100, 900),
             ('platform', 100, 100)])
        first = entries[0]
        self.assertEqual((first.group_key, first.user_id, first.provider_ref,
                          first.related_id),
                         ('g1', self.fan.id, 'ch_1', 4))
        self.assertEqual(ledger.balance('external'), -1000)
        self.assertEqual(ledger.balance('user:%d' % self.creator.id), 900)
        self.assertEqual(ledger.balance('platform'), 100)
        self.assertEqual(ledger.balance('campaign:9'), 0)
        self.check_books()

    def test_a_missing_idem_key_and_user_id_are_filled_in(self):
        entries = ledger.post('g1', [
            {'account': 'user:%d' % self.creator.id, 'type': 'payout',
             'amount_cents': -5, 'idem_key': 'mine'},
            {'account': 'external', 'type': 'payout', 'amount_cents': 5}])
        self.assertEqual([e.idem_key for e in entries], ['mine', 'g1:1'])
        self.assertEqual([e.user_id for e in entries], [self.creator.id, None])

    def test_a_balance_after_from_the_caller_is_ignored(self):
        rows = self.pair()
        rows[0]['balance_after'] = 999999
        self.assertEqual(ledger.post('g1', rows)[0].balance_after, 100)

    def test_posting_a_group_again_writes_nothing(self):
        first = ledger.post('g1', self.pair(100))
        again = ledger.post('g1', self.pair(100))
        self.assertEqual([e.id for e in again], [e.id for e in first])
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(ledger.balance('platform'), 100)
        db.session.commit()
        ledger.post('g1', self.pair(100))
        self.assertEqual(len(self.entries()), 2)
        self.check_books()

    def test_a_group_key_reused_with_other_rows_is_a_409(self):
        def changed(index, **fields):
            rows = self.pair(100)
            rows[index].update(fields)
            return rows

        first = ledger.post('g1', self.pair(100))
        other = [
            self.pair(777),
            changed(0, type='other'),
            changed(0, user_id=self.fan.id),
            changed(0, provider_ref='ch_1'),
            changed(0, related_id=3),
            changed(0, idem_key='mine'),
            changed(1, account='campaign:1'),
            self.pair(100) + self.pair(5),
            self.pair(100)[:1] + [{'account': 'user:%d' % self.fan.id,
                                   'type': 'move', 'amount_cents': -100}]]
        for rows in other:
            self.assertPaymentError(409, ledger.post, 'g1', rows)
        self.assertEqual(ledger.balance('platform'), 100)
        self.assertEqual(ledger.balance('external'), -100)
        self.assertEqual(len(self.entries()), 2)
        again = ledger.post('g1', self.pair(100))
        self.assertEqual([e.id for e in again], [e.id for e in first])
        self.check_books()

    def test_a_repeat_with_the_rows_spelled_out_is_still_a_repeat(self):
        first = ledger.post('g1', self.pair(100))
        spelled = [{'account': e.account, 'type': e.type,
                    'amount_cents': e.amount_cents, 'user_id': e.user_id,
                    'idem_key': e.idem_key, 'provider_ref': e.provider_ref,
                    'related_id': e.related_id, 'balance_after': 5}
                   for e in first]
        again = ledger.post('g1', spelled)
        self.assertEqual([e.id for e in again], [e.id for e in first])
        self.assertEqual(len(self.entries()), 2)

    def test_an_unbalanced_group_is_refused_before_anything_is_written(self):
        rows = self.pair()
        rows[1]['amount_cents'] = -99
        with self.assertRaises(ValueError):
            ledger.post('g1', rows)
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 0)
        self.assertEqual(self.count(LedgerAccount), 0)

    def test_a_malformed_group_is_refused(self):
        def changed(index, **fields):
            rows = self.pair()
            rows[index].update(fields)
            return rows

        bad = [
            ('g', []), ('g', None), ('g', 'rows'), ('g', self.pair()[:1]),
            ('', self.pair()), ('  ', self.pair()), (None, self.pair()),
            (7, self.pair()), ('g' * 91, self.pair()),
            ('g\x00', self.pair()), ('\x00', self.pair()),
            ('g', changed(0, account='bank')),
            ('g', changed(0, account='user:0')),
            ('g', changed(0, account='user:1; drop')),
            ('g', changed(0, account=None)),
            ('g', changed(0, amount_cents=1.5)),
            ('g', changed(0, amount_cents=True)),
            ('g', changed(0, amount_cents='100')),
            ('g', changed(0, amount_cents=0)),
            ('g', changed(0, amount_cents=10 ** 13)),
            ('g', changed(0, type=None)),
            ('g', changed(0, type='t' * 25)),
            ('g', changed(0, idem_key='k' * 97)),
            ('g', changed(0, idem_key='k\x00')),
            ('g', changed(0, user_id='1')),
            ('g', changed(0, type='t\x00')),
            ('g', changed(0, provider_ref='r' * 65)),
            ('g', changed(0, provider_ref='r\x00')),
            ('g', changed(0, user_id=True)),
            ('g', changed(0, user_id=0)),
            ('g', changed(0, user_id=-1)),
            ('g', changed(0, user_id=2 ** 31)),
            ('g', changed(0, account='user:%d' % (2 ** 31))),
            ('g', changed(0, related_id=1.5)),
            ('g', changed(0, related_id=True)),
            ('g', changed(0, related_id=0)),
            ('g', changed(0, related_id=-1)),
            ('g', changed(0, related_id=2 ** 31)),
        ]
        for group_key, rows in bad:
            with self.assertRaises(ValueError, msg=repr((group_key, rows))):
                ledger.post(group_key, rows)
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 0)
        self.assertEqual(self.count(LedgerAccount), 0)

    def test_two_rows_with_one_idem_key_are_refused(self):
        rows = self.pair()
        rows[0]['idem_key'] = rows[1]['idem_key'] = 'same'
        with self.assertRaises(ValueError):
            ledger.post('g', rows)

    def test_an_idem_key_that_another_group_holds_is_a_409(self):
        rows = self.pair()
        rows[0]['idem_key'] = 'shared'
        ledger.post('g1', rows)
        other = self.pair(50)
        other[1]['idem_key'] = 'shared'
        self.assertPaymentError(409, ledger.post, 'g2', other)
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(ledger.balance('platform'), 100)

    def test_the_orm_refuses_to_update_or_delete_a_row(self):
        entry = ledger.post('g1', self.pair())[0]
        db.session.commit()
        entry.amount_cents = 5
        with self.assertRaises(ValueError):
            db.session.commit()
        db.session.rollback()
        db.session.delete(db.session.get(LedgerEntry, entry.id))
        with self.assertRaises(ValueError):
            db.session.commit()
        db.session.rollback()
        self.assertEqual(
            [e.amount_cents for e in self.entries()], [100, -100])

    def test_an_account_is_created_at_zero_and_kept_once(self):
        ledger.post('g1', self.pair())
        ledger.post('g2', self.pair())
        accounts = {row.account: row.balance_cents
                    for row in db.session.scalars(sa.select(LedgerAccount))}
        self.assertEqual(accounts, {'platform': 200, 'external': -200})

    def test_the_accounts_of_a_group_are_locked_in_sorted_order(self):
        creator = 'user:%d' % self.creator.id
        rows = [
            {'account': creator, 'type': 'earning', 'amount_cents': 30},
            {'account': 'platform', 'type': 'fee', 'amount_cents': 30},
            {'account': 'external', 'type': 'charge', 'amount_cents': -90},
            {'account': 'campaign:5', 'type': 'settle', 'amount_cents': 30}]
        with mock.patch.object(ledger, 'lock_account',
                               wraps=ledger.lock_account) as lock:
            ledger.post('g1', rows)
        names = [call.args[0] for call in lock.call_args_list]
        self.assertEqual(names, sorted([creator, 'platform', 'external',
                                        'campaign:5']))
        self.assertEqual(names[0], 'campaign:5')

    def test_the_account_row_is_locked_for_update_on_postgresql(self):
        sql = str(ledger.locked_account_query('platform').compile(
            dialect=postgresql.dialect()))
        self.assertIn('FOR UPDATE', sql)
        self.assertIn('ledger_account', sql)

    def test_an_id_at_the_edge_of_its_column_is_written(self):
        rows = self.pair()
        rows[0].update(user_id=self.fan.id, related_id=ledger.MAX_ROW_ID)
        entry = ledger.post('g1', rows)[0]
        self.assertEqual(entry.related_id, ledger.MAX_ROW_ID)
        self.assertEqual(ledger.check_row_id(ledger.MAX_ROW_ID, 'user_id'),
                         ledger.MAX_ROW_ID)
        self.assertIsNone(ledger.check_row_id(None, 'user_id'))

    def test_the_id_bound_is_what_the_columns_hold_on_postgresql(self):
        table = LedgerEntry.__table__
        for name in ('user_id', 'related_id'):
            self.assertEqual(table.c[name].type.compile(
                dialect=postgresql.dialect()), 'INTEGER')
        self.assertEqual(ledger.MAX_ROW_ID, 2 ** 31 - 1)


class PayoutLockTests(ServiceCase):
    """A payout locks `external` and the creator's account in the one sorted
    order that every other event locks in, before it checks availability."""

    def locked_names(self):
        return mock.patch.object(ledger, 'lock_account',
                                 wraps=ledger.lock_account)

    def test_the_helper_locks_external_before_the_creator(self):
        creator = 'user:%d' % self.creator.id
        with self.locked_names() as lock:
            row = ledger.lock_for_payout(self.creator.id)
        names = [call.args[0] for call in lock.call_args_list]
        self.assertEqual(names, ['external', creator])
        self.assertEqual(names, sorted(names))
        self.assertEqual((row.account, row.balance_cents), (creator, 0))
        self.assertEqual(
            {account.account for account in
             db.session.scalars(sa.select(LedgerAccount))},
            {'external', creator})

    def test_the_helper_reads_the_balance_fresh(self):
        ledger.post_charge('c1', self.creator.id, 3000)
        row = ledger.lock_for_payout(self.creator.id)
        self.assertEqual(row.balance_cents, 2700)

    def test_the_post_after_the_helper_takes_nothing_in_a_new_order(self):
        creator = 'user:%d' % self.creator.id
        ledger.post_charge('c1', self.creator.id, 3000)
        with self.locked_names() as lock:
            row = ledger.lock_for_payout(self.creator.id)
            self.assertGreaterEqual(row.balance_cents, 2000)
            provider.payout(self.creator, 2000, 'payout-1')
            ledger.post_payout('p1', self.creator.id, 2000)
        names = [call.args[0] for call in lock.call_args_list]
        self.assertEqual(names, ['external', creator, 'external', creator])
        self.assertEqual(ledger.balance(creator), 700)
        self.check_books()

    def test_the_helper_refuses_an_id_that_is_not_a_real_int(self):
        for bad in (True, 0, -1, 1.0, None, '1', 10 ** 18):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ledger.lock_for_payout(bad)
        db.session.flush()
        self.assertEqual(self.count(LedgerAccount), 0)


class OverdraftTests(ServiceCase):
    def move(self, account, kind, cents):
        return [{'account': account, 'type': kind, 'amount_cents': -cents},
                {'account': 'external', 'type': kind, 'amount_cents': cents}]

    def test_only_the_world_and_refunds_may_go_below_zero(self):
        fan = 'user:%d' % self.fan.id
        creator = 'user:%d' % self.creator.id
        brand = 'user:%d' % self.brand.id
        both = self.add_user('both', is_creator=True, brand_status='approved')
        accounts = (fan, creator, brand, 'user:%d' % both.id, 'platform',
                    'campaign:1')
        for account in accounts:
            for kind in ('move', 'payout', 'campaign_launch', 'topup'):
                self.assertPaymentError(
                    409, ledger.post, 'g-%s-%s' % (account, kind),
                    self.move(account, kind, 100))
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 0)
        for account in accounts:
            self.assertEqual(ledger.balance(account), 0, account)
        ledger.post('creator', self.move(creator, 'refund', 100))
        ledger.post('fan', self.move(fan, 'refund', 100))
        self.assertEqual(ledger.balance(creator), -100)
        self.assertEqual(ledger.balance(fan), -100)
        self.assertEqual(ledger.balance('external'), 200)
        ledger.post('world', [
            {'account': 'external', 'type': 'move', 'amount_cents': -300},
            {'account': 'platform', 'type': 'move', 'amount_cents': 300}])
        self.assertEqual(ledger.balance('external'), -100)
        self.check_books()

    def test_a_refund_row_does_not_open_the_platform_or_a_campaign(self):
        for account in ('platform', 'campaign:1'):
            self.assertPaymentError(
                409, ledger.post, 'g-' + account,
                self.move(account, 'refund', 100))
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 0)

    def test_a_creator_who_is_also_a_brand_cannot_launch_on_credit(self):
        both = self.add_user('both', is_creator=True, brand_status='approved')
        account = 'user:%d' % both.id
        self.assertPaymentError(409, ledger.post_campaign_launch, 'launch',
                                both.id, 1, 500)
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 0)
        self.assertEqual(ledger.balance(account), 0)
        self.assertEqual(ledger.balance('campaign:1'), 0)
        ledger.post_charge('earned', both.id, 300)
        self.assertEqual(ledger.balance(account), 270)
        self.assertPaymentError(409, ledger.post_campaign_launch, 'launch',
                                both.id, 1, 500)
        self.assertPaymentError(409, ledger.post_campaign_launch, 'launch',
                                both.id, 1, 271)
        self.assertEqual(ledger.balance('campaign:1'), 0)
        ledger.post_campaign_launch('launch', both.id, 1, 270)
        self.assertEqual(ledger.balance(account), 0)
        self.assertEqual(ledger.balance('campaign:1'), 270)
        self.check_books()

    def test_a_payout_cannot_overdraw_a_creator_either(self):
        creator = 'user:%d' % self.creator.id
        ledger.post_charge('c1', self.creator.id, 1000)
        self.assertPaymentError(409, ledger.post_payout, 'p1', self.creator.id,
                                901)
        ledger.post_payout('p1', self.creator.id, 900)
        self.assertEqual(ledger.balance(creator), 0)
        self.assertPaymentError(409, ledger.post_payout, 'p2', self.creator.id,
                                1)
        self.check_books()

    def test_a_non_creator_can_be_refunded(self):
        fan = 'user:%d' % self.fan.id
        ledger.post_charge('c1', self.fan.id, 1000, provider_ref='ch_1')
        ledger.post_payout('p1', self.fan.id, 900)
        ledger.post_refund('r1', self.fan.id, 1000, provider_ref='ch_1')
        self.assertEqual(ledger.balance(fan), -900)
        self.assertEqual(ledger.balance('platform'), 0)
        self.check_books()

    def test_a_former_creator_can_still_be_refunded(self):
        creator = 'user:%d' % self.creator.id
        ledger.post_charge('c1', self.creator.id, 1000, provider_ref='ch_1')
        ledger.post_payout('p1', self.creator.id, 900)
        self.creator.is_creator = False
        db.session.flush()
        ledger.post_refund('r1', self.creator.id, 1000, provider_ref='ch_1')
        self.assertEqual(ledger.balance(creator), -900)
        self.assertPaymentError(409, ledger.post_payout, 'p2',
                                self.creator.id, 1)
        ledger.post_topup('t1', self.creator.id, 500)
        self.assertEqual(ledger.balance(creator), -400)
        self.assertPaymentError(409, ledger.post_campaign_launch, 'launch',
                                self.creator.id, 1, 1)
        self.check_books()

    def test_a_refused_group_leaves_every_balance_as_it_was(self):
        ledger.post_topup('topup', self.brand.id, 1000)
        self.assertPaymentError(
            409, ledger.post_campaign_launch, 'launch', self.brand.id, 1, 1500)
        self.assertEqual(ledger.balance('user:%d' % self.brand.id), 1000)
        self.assertEqual(ledger.balance('campaign:1'), 0)
        self.assertEqual(len(self.entries()), 2)
        self.check_books()

    def test_a_row_may_pass_through_a_negative_balance_inside_a_group(self):
        fan = 'user:%d' % self.fan.id
        ledger.post('fund', [
            {'account': fan, 'type': 'move', 'amount_cents': 50},
            {'account': 'external', 'type': 'move', 'amount_cents': -50}])
        ledger.post('swap', [
            {'account': fan, 'type': 'move', 'amount_cents': -80},
            {'account': fan, 'type': 'move', 'amount_cents': 80},
            {'account': 'platform', 'type': 'move', 'amount_cents': 1},
            {'account': 'external', 'type': 'move', 'amount_cents': -1}])
        self.assertEqual(ledger.balance(fan), 50)

    def test_a_repeat_of_a_written_group_is_not_an_overdraft(self):
        ledger.post_topup('topup', self.brand.id, 1000)
        ledger.post_campaign_launch('launch', self.brand.id, 1, 1000)
        again = ledger.post_campaign_launch('launch', self.brand.id, 1, 1000)
        self.assertEqual(len(again), 2)
        self.assertEqual(ledger.balance('user:%d' % self.brand.id), 0)


class EventTests(ServiceCase):
    def account(self, user):
        return 'user:%d' % user.id

    def test_the_fee_is_ten_percent_rounded_half_up(self):
        expected = {0: 0, 1: 0, 4: 0, 5: 1, 14: 1, 15: 2, 999: 100,
                    1000: 100, 1245: 125, 1255: 126, 10 ** 12: 10 ** 11}
        for cents, fee in expected.items():
            self.assertEqual(ledger.fee_for(cents), fee, cents)
        for cents in (-1, 1.5, True, '5', None):
            with self.assertRaises(ValueError, msg=repr(cents)):
                ledger.fee_for(cents)

    def test_a_charge_pays_the_creator_less_the_fee(self):
        entries = ledger.post_charge(
            'c1', self.creator.id, 1000, payer_id=self.fan.id,
            provider_ref='ch_1', related_id=7)
        creator = self.account(self.creator)
        self.assertEqual(
            [(e.account, e.type, e.amount_cents) for e in entries],
            [('external', 'charge', -1000), (creator, 'earning', 1000),
             (creator, 'fee', -100), ('platform', 'fee', 100)])
        self.assertEqual([e.user_id for e in entries],
                         [self.fan.id, self.creator.id, self.creator.id,
                          None])
        self.assertEqual({(e.provider_ref, e.related_id) for e in entries},
                         {('ch_1', 7)})
        self.assertEqual(ledger.balance(creator), 900)
        self.assertEqual(ledger.balance('platform'), 100)
        self.assertEqual(ledger.balance('external'), -1000)
        self.check_books()

    def test_a_charge_too_small_for_a_fee_has_no_fee_rows(self):
        entries = ledger.post_charge('c1', self.creator.id, 4)
        self.assertEqual([e.type for e in entries], ['charge', 'earning'])
        self.assertEqual(ledger.balance(self.account(self.creator)), 4)
        self.assertEqual(ledger.balance('platform'), 0)
        self.check_books()

    def test_a_full_refund_gives_back_what_the_charge_split(self):
        ledger.post_charge('c1', self.creator.id, 1000, payer_id=self.fan.id)
        entries = ledger.post_refund('r1', self.creator.id, 1000,
                                     refunded_before=0, payer_id=self.fan.id)
        creator = self.account(self.creator)
        self.assertEqual(
            [(e.account, e.type, e.amount_cents) for e in entries],
            [('external', 'refund', 1000), (creator, 'refund', -900),
             ('platform', 'refund', -100)])
        for account in (creator, 'platform', 'external'):
            self.assertEqual(ledger.balance(account), 0, account)
        self.check_books()

    def test_refunds_in_steps_return_the_whole_fee_and_no_more(self):
        ledger.post_charge('c1', self.creator.id, 1255)
        before = 0
        for step, cents in enumerate((100, 555, 600)):
            ledger.post_refund('r%d' % step, self.creator.id, cents, before)
            before += cents
        for account in (self.account(self.creator), 'platform', 'external'):
            self.assertEqual(ledger.balance(account), 0, account)
        self.check_books()

    def test_a_refund_after_a_payout_takes_the_creator_below_zero(self):
        creator = self.account(self.creator)
        ledger.post_charge('c1', self.creator.id, 1000)
        ledger.post_payout('p1', self.creator.id, 900)
        self.assertEqual(ledger.balance(creator), 0)
        ledger.post_refund('r1', self.creator.id, 1000, refunded_before=0)
        self.assertEqual(ledger.balance(creator), -900)
        self.assertEqual(ledger.balance('platform'), 0)
        self.assertEqual(ledger.balance('external'), 900)
        self.check_books()

    def test_a_payout_moves_money_out(self):
        creator = self.account(self.creator)
        ledger.post_charge('c1', self.creator.id, 3000)
        entries = ledger.post_payout('p1', self.creator.id, 2000,
                                     provider_ref='po_1')
        self.assertEqual(
            [(e.account, e.type, e.amount_cents, e.user_id) for e in entries],
            [(creator, 'payout', -2000, self.creator.id),
             ('external', 'payout', 2000, self.creator.id)])
        self.assertEqual(ledger.balance(creator), 700)
        self.check_books()

    def test_a_brand_funds_a_campaign_and_it_runs_to_its_end(self):
        brand = self.account(self.brand)
        creator = self.account(self.creator)
        ledger.post_topup('top', self.brand.id, 5000, provider_ref='ch_2')
        self.assertEqual(ledger.balance(brand), 5000)
        self.assertEqual(ledger.balance('external'), -5000)
        ledger.post_campaign_launch('launch', self.brand.id, 3, 3000)
        self.assertEqual(ledger.balance(brand), 2000)
        self.assertEqual(ledger.balance('campaign:3'), 3000)
        for view in range(3):
            ledger.post_promoted_view('view-%d' % view, 3, 50)
        self.assertEqual(ledger.balance('campaign:3'), 2850)
        self.assertEqual(ledger.balance('platform'), 150)
        entries = ledger.post_settlement('settle', 3, self.creator.id, 1000)
        self.assertEqual(
            [(e.account, e.type, e.amount_cents) for e in entries],
            [('campaign:3', 'settlement', -1000),
             (creator, 'earning', 1000), (creator, 'fee', -100),
             ('platform', 'fee', 100)])
        self.assertEqual(ledger.balance(creator), 900)
        self.assertEqual(ledger.balance('platform'), 250)
        ledger.post_unspent_return('return', 3, self.brand.id, 1850)
        self.assertEqual(ledger.balance('campaign:3'), 0)
        self.assertEqual(ledger.balance(brand), 3850)
        self.check_books()

    def test_a_campaign_cannot_spend_more_than_it_holds(self):
        ledger.post_topup('top', self.brand.id, 100)
        ledger.post_campaign_launch('launch', self.brand.id, 3, 100)
        ledger.post_promoted_view('view-1', 3, 60)
        self.assertPaymentError(409, ledger.post_promoted_view, 'view-2', 3,
                                60)
        self.assertPaymentError(409, ledger.post_settlement, 'settle', 3,
                                self.creator.id, 41)
        self.assertPaymentError(409, ledger.post_unspent_return, 'return', 3,
                                self.brand.id, 41)
        self.assertEqual(ledger.balance('campaign:3'), 40)
        self.check_books()

    def test_every_event_is_written_once_per_key(self):
        events = [
            lambda: ledger.post_topup('top', self.brand.id, 5000),
            lambda: ledger.post_campaign_launch('launch', self.brand.id, 3,
                                                3000),
            lambda: ledger.post_promoted_view('view', 3, 50),
            lambda: ledger.post_settlement('settle', 3, self.creator.id,
                                           500),
            lambda: ledger.post_unspent_return('return', 3, self.brand.id,
                                               100),
            lambda: ledger.post_charge('charge', self.creator.id, 1000),
            lambda: ledger.post_refund('refund', self.creator.id, 200,
                                       refunded_before=0),
            lambda: ledger.post_payout('payout', self.creator.id, 100)]
        for event in events:
            first = event()
            count = len(self.entries())
            again = event()
            self.assertEqual([e.id for e in again], [e.id for e in first])
            self.assertEqual(len(self.entries()), count)
        self.check_books()

    def test_every_event_refuses_an_amount_that_is_not_whole_cents(self):
        events = [
            lambda cents: ledger.post_topup('e', self.brand.id, cents),
            lambda cents: ledger.post_campaign_launch(
                'e', self.brand.id, 3, cents),
            lambda cents: ledger.post_promoted_view('e', 3, cents),
            lambda cents: ledger.post_settlement(
                'e', 3, self.creator.id, cents),
            lambda cents: ledger.post_unspent_return(
                'e', 3, self.brand.id, cents),
            lambda cents: ledger.post_charge('e', self.creator.id, cents),
            lambda cents: ledger.post_refund(
                'e', self.creator.id, cents, refunded_before=0),
            lambda cents: ledger.post_payout('e', self.creator.id, cents)]
        for event in events:
            for cents in (0, -1, 1.5, True, '5', None):
                with self.assertRaises(ValueError, msg=repr(cents)):
                    event(cents)
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 0)

    def test_the_books_balance_after_any_sequence_of_events(self):
        rng = random.Random(20260601)
        brand = self.account(self.brand)
        creator = self.account(self.creator)
        charges = []
        written = 0
        for number in range(250):
            key = 'seq-%d' % number
            event = rng.choice(('charge', 'refund', 'payout', 'topup',
                                'launch', 'view', 'settle', 'return'))
            held = ledger.balance('campaign:1')
            post = None
            if event == 'charge':
                cents = rng.randint(1, 6000)
                charges.append([cents, 0])
                post = partial(ledger.post_charge, key, self.creator.id,
                               cents)
            elif event == 'refund':
                open_charges = [one for one in charges if one[1] < one[0]]
                if open_charges:
                    charge = rng.choice(open_charges)
                    cents = rng.randint(1, charge[0] - charge[1])
                    post = partial(ledger.post_refund, key, self.creator.id,
                                   cents, charge[1])
                    charge[1] += cents
            elif event == 'payout' and ledger.balance(creator) > 0:
                post = partial(ledger.post_payout, key, self.creator.id,
                               rng.randint(1, min(3000,
                                                  ledger.balance(creator))))
            elif event == 'topup':
                post = partial(ledger.post_topup, key, self.brand.id,
                               rng.randint(1, 9000))
            elif event == 'launch' and ledger.balance(brand) > 0:
                post = partial(ledger.post_campaign_launch, key,
                               self.brand.id, 1,
                               rng.randint(1, ledger.balance(brand)))
            elif event == 'view' and held > 0:
                post = partial(ledger.post_promoted_view, key, 1,
                               rng.randint(1, min(80, held)))
            elif event == 'settle' and held > 0:
                post = partial(ledger.post_settlement, key, 1,
                               self.creator.id, rng.randint(1, held))
            elif event == 'return' and held > 0:
                post = partial(ledger.post_unspent_return, key, 1,
                               self.brand.id, rng.randint(1, held))
            if post is None:
                continue
            entries = post()
            written += len(entries)
            if rng.random() < 0.2:
                again = post()
                self.assertEqual([e.id for e in again],
                                 [e.id for e in entries])
            if rng.random() < 0.1:
                db.session.commit()
        self.assertGreater(written, 100)
        self.assertEqual(len(self.entries()), written)
        self.check_books()


class RefundPostingTests(ServiceCase):
    """The fee share of a refund comes from the ledger, whatever the order of
    the provider call and the posting."""

    def setUp(self):
        super().setUp()
        self.creator_account = 'user:%d' % self.creator.id
        card = self.add_card()
        self.ref = provider.charge(card.token, 1255, 'charge',
                                   'initial').provider_ref
        ledger.post_charge('charge-group', self.creator.id, 1255,
                           payer_id=self.fan.id, provider_ref=self.ref)
        db.session.commit()

    def refund(self, step, cents, ledger_first=False, **kwargs):
        key = 'refund-%d' % step

        def post():
            return ledger.post_refund(
                'group-%d' % step, self.creator.id, cents,
                payer_id=self.fan.id, provider_ref=self.ref, **kwargs)
        if ledger_first:
            post()
            provider.refund(self.ref, cents, key)
        else:
            provider.refund(self.ref, cents, key)
            post()

    def test_either_order_writes_the_same_exact_fee_shares(self):
        for step, (cents, ledger_first) in enumerate(
                ((100, False), (555, True), (600, False))):
            self.refund(step, cents, ledger_first)
        self.assertEqual(self.rows('group-0'), [
            ('external', 'refund', 100),
            (self.creator_account, 'refund', -90),
            ('platform', 'refund', -10)])
        self.assertEqual(self.rows('group-1'), [
            ('external', 'refund', 555),
            (self.creator_account, 'refund', -499),
            ('platform', 'refund', -56)])
        self.assertEqual(self.rows('group-2'), [
            ('external', 'refund', 600),
            (self.creator_account, 'refund', -540),
            ('platform', 'refund', -60)])
        for account in (self.creator_account, 'platform', 'external'):
            self.assertEqual(ledger.balance(account), 0, account)
        self.assertEqual(provider.payment_for('charge').status, 'refunded')
        self.check_books()

    def test_the_figure_read_after_the_provider_call_is_refused(self):
        provider.refund(self.ref, 100, 'refund-0')
        after = provider.payment_for('charge').refunded_cents
        self.assertEqual(after, 100)
        before = len(self.entries())
        with self.assertRaises(ValueError):
            ledger.post_refund('group-0', self.creator.id, 100,
                               refunded_before=after, provider_ref=self.ref)
        db.session.flush()
        self.assertEqual(len(self.entries()), before)
        ledger.post_refund('group-0', self.creator.id, 100,
                           refunded_before=0, provider_ref=self.ref)
        self.assertEqual(self.rows('group-0')[1][2], -90)

    def test_a_refund_counts_only_the_refunds_of_its_own_charge(self):
        other = 'ch_other'
        ledger.post_charge('other-group', self.creator.id, 1000,
                           provider_ref=other)
        self.refund(0, 555)
        ledger.post_refund('other-refund', self.creator.id, 100,
                           provider_ref=other)
        self.assertEqual(self.rows('other-refund')[2], ('platform', 'refund',
                                                        -10))

    def test_a_repeated_group_is_a_repeat_after_later_refunds(self):
        self.refund(0, 100)
        self.refund(1, 555)
        count = len(self.entries())
        again = ledger.post_refund('group-0', self.creator.id, 100,
                                   payer_id=self.fan.id,
                                   provider_ref=self.ref)
        self.assertEqual(len(again), 3)
        self.assertEqual(len(self.entries()), count)
        self.assertPaymentError(
            409, ledger.post_refund, 'group-0', self.creator.id, 101,
            None, self.fan.id, self.ref)
        self.assertEqual(len(self.entries()), count)
        self.check_books()

    def test_a_refund_with_no_ref_takes_the_figure_it_is_given(self):
        ledger.post_refund('group-0', self.creator.id, 100, refunded_before=0)
        ledger.post_refund('group-1', self.creator.id, 555,
                           refunded_before=100)
        self.assertEqual(self.rows('group-1')[2], ('platform', 'refund', -56))

    def test_a_refund_names_its_charge_or_what_was_refunded_before(self):
        with self.assertRaises(ValueError):
            ledger.post_refund('group-0', self.creator.id, 100,
                               payer_id=self.fan.id)
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 4)
        self.assertEqual(ledger.group_entries('group-0'), [])

    def test_the_refunds_own_ref_is_refused_not_given_a_wrong_share(self):
        self.refund(0, 100)
        provider.refund(self.ref, 555, 'refund-1')
        own = provider.payment_for('refund-1').provider_ref
        self.assertRegex(own, r'^re_[0-9a-f]{20}$')
        for before in (None, 100):
            with self.assertRaises(ValueError, msg=repr(before)):
                ledger.post_refund(
                    'group-1', self.creator.id, 555, refunded_before=before,
                    payer_id=self.fan.id, provider_ref=own)
        db.session.flush()
        self.assertEqual(ledger.group_entries('group-1'), [])
        ledger.post_refund('group-1', self.creator.id, 555,
                           payer_id=self.fan.id, provider_ref=self.ref)
        self.assertEqual(self.rows('group-1')[2], ('platform', 'refund', -56))

    def test_a_ref_no_charge_row_carries_is_refused(self):
        ledger.post_payout('payout', self.creator.id, 100,
                           provider_ref='po_1')
        for ref in ('ch_missing', 'po_1', ''):
            with self.assertRaises(ValueError, msg=repr(ref)):
                ledger.post_refund('group-0', self.creator.id, 100,
                                   refunded_before=0, provider_ref=ref)
        db.session.flush()
        self.assertEqual(ledger.group_entries('group-0'), [])

    def test_a_bad_figure_or_ref_is_refused(self):
        for before in (-1, 1.5, True, '5'):
            with self.assertRaises(ValueError, msg=repr(before)):
                ledger.post_refund('g', self.creator.id, 100,
                                   refunded_before=before)
        for ref in (5, 'r' * 65, 'r\x00'):
            with self.assertRaises(ValueError, msg=repr(ref)):
                ledger.post_refund('g', self.creator.id, 100,
                                   provider_ref=ref)
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 4)

    def test_the_refund_reads_the_ledger_after_locking_its_accounts(self):
        order = []
        real_lock = ledger.lock_account
        real_held = ledger.refunds_held

        def lock(name):
            order.append(name)
            return real_lock(name)

        def held(group_key, provider_ref):
            order.append('read')
            return real_held(group_key, provider_ref)
        with mock.patch.object(ledger, 'lock_account', lock), \
                mock.patch.object(ledger, 'refunds_held', held):
            ledger.post_refund('group-0', self.creator.id, 100,
                               provider_ref=self.ref)
        accounts = sorted(['external', 'platform', self.creator_account])
        self.assertEqual(order, accounts + ['read'] + accounts)


class AccountNameTests(ServiceCase):
    def test_account_names_take_positive_real_ints_only(self):
        for function, prefix in ((ledger.user_account, 'user:'),
                                 (ledger.campaign_account, 'campaign:')):
            for bad in (True, False, 0, -1, 1.0, 2.5, None, '1', b'1', [1],
                        10 ** 18):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    function(bad)
            self.assertEqual(function(7), prefix + '7')
            self.assertEqual(function(10 ** 18 - 1),
                             prefix + '999999999999999999')

    def test_an_id_the_user_and_related_columns_cannot_hold_is_refused(self):
        big = ledger.MAX_ROW_ID + 1
        events = [
            lambda: ledger.post_charge('e', big, 100),
            lambda: ledger.post_charge('e', self.creator.id, 100,
                                       payer_id=big),
            lambda: ledger.post_charge('e', self.creator.id, 100,
                                       related_id=big),
            lambda: ledger.post_refund('e', self.creator.id, 100,
                                       refunded_before=0, payer_id=big),
            lambda: ledger.post_payout('e', big, 100),
            lambda: ledger.post_topup('e', big, 100),
            lambda: ledger.post_campaign_launch('e', big, 1, 100),
            lambda: ledger.post_unspent_return('e', 1, big, 100)]
        for event in events:
            with self.assertRaises(ValueError):
                event()
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 0)
        self.assertEqual(self.count(LedgerAccount), 0)

    def test_every_event_refuses_an_id_that_is_not_a_real_int(self):
        for bad in (True, 1.0, None, '1', 0):
            events = [
                lambda: ledger.post_topup('e', bad, 100),
                lambda: ledger.post_campaign_launch('e', bad, 1, 100),
                lambda: ledger.post_campaign_launch('e', 1, bad, 100),
                lambda: ledger.post_promoted_view('e', bad, 100),
                lambda: ledger.post_settlement('e', bad, 1, 100),
                lambda: ledger.post_settlement('e', 1, bad, 100),
                lambda: ledger.post_unspent_return('e', bad, 1, 100),
                lambda: ledger.post_unspent_return('e', 1, bad, 100),
                lambda: ledger.post_charge('e', bad, 100),
                lambda: ledger.post_refund('e', bad, 100, refunded_before=0),
                lambda: ledger.post_payout('e', bad, 100)]
            for event in events:
                with self.assertRaises(ValueError, msg=repr(bad)):
                    event()
        db.session.flush()
        self.assertEqual(self.count(LedgerEntry), 0)


class MessageTests(ServiceCase):
    def test_every_error_has_a_lazy_message_and_its_status(self):
        for name, status in ERROR_STATUSES.items():
            error = getattr(errors, name)()
            self.assertIsInstance(error, PaymentError, name)
            self.assertEqual(error.status, status, name)
            self.assertNotIsInstance(error.message, str, name)
            self.assertIsNone(error.retry_after, name)

    def test_the_messages_read_inside_a_request(self):
        with self.app.test_request_context():
            self.assertEqual(str(errors.declined().message),
                             'Your card was declined.')
            self.assertEqual(str(errors.card_not_found().message),
                             'Card not found.')

    def test_no_error_message_names_a_card(self):
        with self.app.test_request_context():
            for name in ERROR_STATUSES:
                message = str(getattr(errors, name)().message)
                self.assertNotRegex(message, r'[0-9]{4}', name)

    def test_the_services_never_reach_for_the_request(self):
        for module in (ledger, provider, cards, errors):
            tree = ast.parse(inspect.getsource(module))
            imported = {alias.name for node in ast.walk(tree)
                        if isinstance(node, (ast.Import, ast.ImportFrom))
                        for alias in node.names}
            self.assertFalse(
                imported & {'request', 'current_user', 'url_for',
                            'current_app'}, module.__name__)


class CardNumberTests(ServiceCase):
    def test_the_number_is_in_no_table(self):
        card = self.add_card()
        norenew = self.add_card(number=RENEWAL_CARD)
        ref = provider.charge(card.token, 1000, 'c1', 'initial').provider_ref
        provider.charge(norenew.token, 1000, 'c2', 'renewal')
        provider.refund(ref, 400, 'r1')
        provider.payout(self.creator, 500, 'p1')
        ledger.post_charge('g1', self.creator.id, 1000, payer_id=self.fan.id,
                           provider_ref=ref)
        db.session.commit()
        text = dump_tables()
        self.assertIn(card.token, text)
        for needle in ('4242424242424242', '4242 4242 4242 4242',
                       '424242424242', '4000000000000341',
                       '4000 0000 0000 0341', '400000000341'):
            self.assertNotIn(needle, text, needle)

    def test_nothing_is_logged(self):
        with self.assertNoLogs(level='INFO'):
            card = self.add_card()
            provider.charge(card.token, 500, 'c1', 'initial')
            self.assertPaymentError(402, cards.add_card, self.fan,
                                    DECLINED_CARD, *expiry(), CVC)


class CardApiTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            fan = User(username='fan', email='fan@example.com')
            db.session.add(fan)
            db.session.commit()
            self.fan_id = fan.id
            self.token = fan.get_token()
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def post_card(self, body=None, token=True):
        headers = {'Authorization': 'Bearer ' + self.token} if token else {}
        return self.client.post('/api/payments/cards', json=body,
                                headers=headers)

    def stored(self, model):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model))

    def test_the_endpoint_needs_a_token(self):
        self.assertEqual(self.post_card(new_card_body(), token=False)
                         .status_code, 401)
        self.assertEqual(self.client.post(
            '/api/payments/cards', json=new_card_body(),
            headers={'Authorization': 'Bearer nope'}).status_code, 401)
        self.assertEqual(self.stored(PaymentMethod), 0)

    def test_a_card_is_added_and_answers_its_token_and_last_four(self):
        response = self.post_card(new_card_body())
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(set(body), {'id', 'token', 'last4', 'created_at'})
        self.assertEqual(body['last4'], '4242')
        self.assertRegex(body['token'], r'^tok_ok_[0-9a-f]{24}$')
        with self.app.app_context():
            card = db.session.get(PaymentMethod, body['id'])
            self.assertEqual((card.user_id, card.token, card.last4),
                             (self.fan_id, body['token'], '4242'))
        text = response.get_data(as_text=True)
        self.assertNotIn('4242424242424242', text)
        self.assertNotIn('cvc', text)

    def test_the_renewal_test_card_is_added_too(self):
        response = self.post_card(new_card_body(number=RENEWAL_CARD))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['last4'], '0341')

    def test_an_unknown_number_is_a_400_and_creates_nothing(self):
        response = self.post_card(new_card_body(number='4111 1111 1111 1111'))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()['error'], 'Bad Request')
        self.assertIn('message', response.get_json())
        self.assertEqual(self.stored(PaymentMethod), 0)

    def test_the_declined_card_is_a_402_and_creates_nothing(self):
        response = self.post_card(new_card_body(number=DECLINED_CARD))
        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.get_json(), {
            'error': 'Payment Required', 'message': 'Your card was declined.'})
        self.assertEqual(self.stored(PaymentMethod), 0)

    def test_a_card_with_a_bad_field_is_a_400(self):
        for field, value in (('exp_month', 13), ('exp_year', 2001),
                             ('cvc', '1'), ('number', 4242424242424242)):
            response = self.post_card(new_card_body(**{field: value}))
            self.assertEqual(response.status_code, 400, field)
        for field in ('number', 'exp_month', 'exp_year', 'cvc'):
            body = new_card_body()
            del body[field]
            self.assertEqual(self.post_card(body).status_code, 400, field)
        self.assertEqual(self.stored(PaymentMethod), 0)

    def test_a_body_that_is_not_a_json_object_is_a_400(self):
        for body in (['4242'], 'text', 5):
            self.assertEqual(self.post_card(body).status_code, 400)
        response = self.client.post(
            '/api/payments/cards', data='number=4242',
            headers={'Authorization': 'Bearer ' + self.token})
        self.assertEqual(response.status_code, 400)

    def test_the_number_is_in_no_table_and_no_log(self):
        with self.assertNoLogs(level='INFO'):
            self.assertEqual(self.post_card(new_card_body()).status_code, 201)
            self.post_card(new_card_body(number=DECLINED_CARD))
            self.post_card(new_card_body(number='4111 1111 1111 1111'))
        with self.app.app_context():
            text = dump_tables()
        for needle in ('4242424242424242', '4242 4242 4242 4242',
                       '424242424242', '4000000000000002',
                       '400000000002', '4111111111111111'):
            self.assertNotIn(needle, text, needle)


if __name__ == '__main__':
    unittest.main(verbosity=2)
