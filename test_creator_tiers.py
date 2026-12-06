#!/usr/bin/env python
from contextlib import ExitStack
from datetime import datetime, timedelta
import json
import unittest
from unittest import mock
import requests
import sqlalchemy as sa
from app import create_app, db, usage
from app.creator import CreatorError, helper, profile, tiers
from app.models import (
    GeminiCall, Post, Subscription, Tier, UsageCounter, User)
from app.moderation import utcnow
from config import Config

FAKE_KEY = 'test-gemini-key'
POST_TARGET = 'app.gemini.requests.post'
NOW = datetime(2026, 12, 6, 10, 30, 15)
UNAVAILABLE = 'Writing help unavailable'
ANSWER = {'name': 'Insider', 'description': 'Early posts and a badge.'}
BAD_PRICES = (0, 101, -5, 5.5, 5.0, 1e2, 100.0, '5', True, None, [],
              10 ** 30)
REFUSED_TEXT = ('a\x00b', 'a\ud800b', 'a\x07b', 'a\x1bb', 'a\x7fb',
                'a\x85b', 'a\u202eb', 'a\u202ab', 'a\u2066b', 'a\u2069b')
CLOCK = ('app.usage.utcnow', 'app.creator.helper.utcnow')
NOT_OBJECTS = [{'json': ['gold']}, {'json': 'gold'}, {'json': 5},
               {'data': 'null', 'content_type': 'application/json'},
               {'data': 'name=gold'}, {}]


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


def upstream(text):
    response = mock.Mock(status_code=200)
    response.json.return_value = {
        'candidates': [{'content': {'parts': [{'text': text}]}}]}
    return response


def answering(**fields):
    return upstream(json.dumps({**ANSWER, **fields}))


def prompt_of(post):
    return post.call_args.kwargs['json']['contents'][0]['parts'][0]['text']


class Upstream:
    """Stands in for requests.post. It answers with `responses` in turn (the
    last one again when they run out; an exception is raised) and notes
    whether the session held a transaction as each call went out. An
    assertion raised in here would be taken for a failed call, so the test
    reads `in_transaction` afterwards instead."""

    def __init__(self, *responses):
        self.responses = list(responses) or [answering()]
        self.in_transaction = []

    def __call__(self, *args, **kwargs):
        self.in_transaction.append(db.session.in_transaction())
        response = (self.responses.pop(0) if len(self.responses) > 1
                    else self.responses[0])
        if isinstance(response, Exception):
            raise response
        return response


def at(now):
    """Both clocks of the helper's quota, held at `now`."""
    stack = ExitStack()
    for target in CLOCK:
        stack.enter_context(mock.patch(target, return_value=now))
    return stack


class ServiceCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice', is_creator=True)
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol', is_creator=True)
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

    def add_tier(self, creator=None, name='Gold', price=5, **fields):
        return tiers.create_tier(creator or self.alice, name, price, **fields)

    def subscribe(self, tier, subscriber=None, status='active'):
        now = utcnow()
        db.session.add(Subscription(
            subscriber_id=(subscriber or self.bob).id,
            creator_id=tier.creator_id, tier_id=tier.id,
            price_cents=tier.price_cents, status=status,
            current_period_start=now,
            current_period_end=now + timedelta(days=30)))
        db.session.commit()

    def rows(self, creator=None):
        return db.session.scalars(sa.select(Tier).where(
            Tier.creator_id == (creator or self.alice).id)
            .order_by(Tier.id)).all()

    def refusal(self, call, *args, **kwargs):
        """The (status, message) of the CreatorError `call` raises. The
        message is read inside a request, as the API reads it."""
        with self.assertRaises(CreatorError) as caught:
            call(*args, **kwargs)
        with self.app.test_request_context():
            return caught.exception.status, str(caught.exception.message)


class ProfileTests(ServiceCase):
    def test_turning_the_mode_on_without_the_terms_is_a_400(self):
        status, message = self.refusal(
            profile.update_profile, self.bob, is_creator=True)
        self.assertEqual(status, 400)
        self.assertIn('terms', message)
        db.session.refresh(self.bob)
        self.assertFalse(self.bob.is_creator)
        self.assertIsNone(self.bob.creator_terms_at)

    def test_accepting_the_terms_in_the_same_call_turns_it_on(self):
        result = profile.update_profile(
            self.bob, is_creator=True, accept_terms=True)
        db.session.refresh(self.bob)
        self.assertTrue(self.bob.is_creator)
        self.assertIsNotNone(self.bob.creator_terms_at)
        self.assertEqual(result, {'is_creator': True,
                                  'terms_at': self.bob.creator_terms_at})

    def test_accepting_the_terms_alone_does_not_turn_it_on(self):
        profile.update_profile(self.bob, accept_terms=True)
        db.session.refresh(self.bob)
        self.assertFalse(self.bob.is_creator)
        self.assertIsNotNone(self.bob.creator_terms_at)
        profile.update_profile(self.bob, is_creator=True)
        db.session.refresh(self.bob)
        self.assertTrue(self.bob.is_creator)

    def test_turning_it_off_keeps_the_terms_and_back_on_needs_no_new_ones(
            self):
        profile.update_profile(self.bob, is_creator=True, accept_terms=True)
        accepted = db.session.get(User, self.bob.id).creator_terms_at
        profile.update_profile(self.bob, is_creator=False)
        db.session.refresh(self.bob)
        self.assertFalse(self.bob.is_creator)
        self.assertEqual(self.bob.creator_terms_at, accepted)
        profile.update_profile(self.bob, is_creator=True)
        db.session.refresh(self.bob)
        self.assertTrue(self.bob.is_creator)
        self.assertEqual(self.bob.creator_terms_at, accepted)

    def test_accepting_again_keeps_the_first_moment(self):
        profile.update_profile(self.bob, accept_terms=True)
        first = db.session.get(User, self.bob.id).creator_terms_at
        self.bob.creator_terms_at = first - timedelta(days=3)
        db.session.commit()
        profile.update_profile(self.bob, accept_terms=True)
        db.session.refresh(self.bob)
        self.assertEqual(self.bob.creator_terms_at, first - timedelta(days=3))

    def test_a_flag_that_is_not_a_boolean_is_a_400(self):
        for value in ('true', 'false', 1, 0, [], {}):
            for field in ('is_creator', 'accept_terms'):
                status, _ = self.refusal(
                    profile.update_profile, self.bob, **{field: value})
                self.assertEqual(status, 400, (field, value))
        db.session.refresh(self.bob)
        self.assertFalse(self.bob.is_creator)
        self.assertIsNone(self.bob.creator_terms_at)

    def test_a_call_that_changes_nothing_is_a_400(self):
        status, _ = self.refusal(profile.update_profile, self.bob)
        self.assertEqual(status, 400)

    def test_the_profile_says_the_mode_and_the_terms(self):
        self.assertEqual(profile.profile_of(self.bob),
                         {'is_creator': False, 'terms_at': None})


class TierRulesTests(ServiceCase):
    def test_a_tier_is_stored_with_its_price_in_cents(self):
        tier = self.add_tier(
            name='Gold', price=5, description='Early posts',
            perks=['dms_open', 'badge', 'badge'])
        self.assertEqual(tier.creator_id, self.alice.id)
        self.assertEqual((tier.name, tier.description, tier.price_cents),
                         ('Gold', 'Early posts', 500))
        self.assertEqual(tiers.tier_perks(tier), ['badge', 'dms_open'])
        self.assertIsNone(tier.pending_price_cents)
        self.assertIsNone(tier.pending_from)

    def test_a_creator_can_have_three_tiers_and_a_fourth_is_a_409(self):
        for name in ('One', 'Two', 'Three'):
            self.add_tier(name=name)
        status, message = self.refusal(self.add_tier, name='Four')
        self.assertEqual(status, 409)
        self.assertEqual(message, 'You can have at most 3 tiers.')
        self.assertEqual([t.name for t in self.rows()],
                         ['One', 'Two', 'Three'])
        self.assertEqual([t.name for t in tiers.tiers_of(self.alice)],
                         ['One', 'Two', 'Three'])

    def test_the_limit_is_per_creator_and_frees_up_on_delete(self):
        first = [self.add_tier(name=n) for n in ('One', 'Two', 'Three')][0]
        self.add_tier(self.carol, name='Mine')
        self.assertEqual(self.refusal(self.add_tier, name='Four')[0], 409)
        tiers.delete_tier(self.alice, first.id)
        fourth = self.add_tier(name='Four')
        self.assertEqual([t.name for t in tiers.tiers_of(self.alice)],
                         ['Two', 'Three', 'Four'])
        self.assertGreater(fourth.position, 1)

    def test_a_price_is_a_whole_number_of_dollars_from_1_to_100(self):
        for price in BAD_PRICES:
            status, _ = self.refusal(self.add_tier, price=price)
            self.assertEqual(status, 400, repr(price))
        self.assertEqual(self.rows(), [])
        for price, cents in ((1, 100), (100, 10000), (5, 500)):
            tier = self.add_tier(name=f'P{cents}', price=price)
            self.assertEqual(tier.price_cents, cents)
            tiers.delete_tier(self.alice, tier.id)

    def test_a_float_is_never_a_price_even_with_no_fraction(self):
        tier = self.add_tier()
        for price in (5.0, 1e2, 100.0, 1.0, float('nan'), float('inf')):
            self.assertEqual(self.refusal(self.add_tier, name='F',
                                          price=price)[0], 400, repr(price))
            self.assertEqual(self.refusal(
                tiers.update_tier, self.alice, tier.id, price=price)[0], 400,
                repr(price))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(tier.price_cents, 500)

    def test_a_price_edit_is_held_to_the_same_bounds(self):
        tier = self.add_tier()
        for price in BAD_PRICES:
            status, _ = self.refusal(
                tiers.update_tier, self.alice, tier.id, price=price)
            self.assertEqual(status, 400, repr(price))
        db.session.refresh(tier)
        self.assertEqual(tier.price_cents, 500)
        self.assertIsNone(tier.pending_price_cents)

    def test_a_name_is_one_to_thirty_characters_on_one_line(self):
        for name in ('', '   ', None, 5, ['Gold'], 'x' * 31, 'Gold\ntier',
                     'Gold\ttier', 'Gold\r\ntier'):
            status, _ = self.refusal(self.add_tier, name=name)
            self.assertEqual(status, 400, repr(name))
        tier = self.add_tier(name='  Gold    tier ')
        self.assertEqual(tier.name, 'Gold tier')
        longest = self.add_tier(name='y' * 30)
        self.assertEqual(len(longest.name), 30)

    def test_a_description_is_at_most_500_characters(self):
        self.assertEqual(
            self.refusal(self.add_tier, description='d' * 501)[0], 400)
        self.assertEqual(self.refusal(self.add_tier, description=5)[0], 400)
        full = self.add_tier(name='A', description='d' * 500)
        self.assertEqual(len(full.description), 500)
        blank = self.add_tier(name='B', description='  ')
        self.assertIsNone(blank.description)
        self.assertIsNone(tiers.clean_description(None))
        self.assertEqual(tiers.clean_description('one\r\ntwo\r\n'),
                         'one\ntwo')

    def test_control_direction_and_broken_characters_are_a_400(self):
        base = self.add_tier(name='Base', description='Kept', perks=['badge'])
        for text in REFUSED_TEXT:
            for field in ('name', 'description'):
                fields = {'name': 'Fine', 'description': 'Fine', field: text}
                self.assertEqual(self.refusal(
                    self.add_tier, price=5, **fields)[0], 400, (field, text))
                self.assertEqual(self.refusal(
                    tiers.update_tier, self.alice, base.id,
                    **{field: text})[0], 400, (field, text))
            self.assertEqual(self.refusal(
                self.add_tier, name='Fine', perks=['badge', text])[0], 400,
                text)
            self.assertEqual(self.refusal(
                tiers.update_tier, self.alice, base.id,
                perks=[text])[0], 400, text)
        self.assertEqual([(t.name, t.description) for t in self.rows()],
                         [('Base', 'Kept')])
        db.session.refresh(base)
        self.assertEqual(tiers.tier_perks(base), ['badge'])

    def test_the_refusal_names_the_field_and_is_lazy(self):
        with self.assertRaises(CreatorError) as caught:
            self.add_tier(name='Go\x00ld')
        self.assertNotIsInstance(caught.exception.message, str)
        with self.app.test_request_context():
            self.assertEqual(str(caught.exception.message),
                             'The name has a character that is not allowed.')

    def test_only_a_description_may_hold_a_newline_or_a_tab(self):
        tier = self.add_tier(description='one\r\ntwo\n\tthree\rfour')
        self.assertEqual(tier.description, 'one\ntwo\n\tthree\nfour')
        for char in ('\n', '\t', '\r'):
            self.assertEqual(self.refusal(
                tiers.update_tier, self.alice, tier.id,
                name='a' + char + 'b')[0], 400, repr(char))
        self.assertEqual(self.refusal(
            self.add_tier, name='X', perks=['badge\n'])[0], 400)

    def test_ordinary_text_in_any_script_is_kept(self):
        tier = self.add_tier(name='Caf\u00e9 \u65e5\u672c', description=(
            'Gr\u00fc\u00dfe, \u0645\u0631\u062d\u0628\u0627 \U00010348 '
            'a\u200eb'))
        self.assertEqual(tier.name, 'Caf\u00e9 \u65e5\u672c')
        self.assertIn('\U00010348', tier.description)

    def test_perks_are_kept_in_order_and_only_known_ones_are_allowed(self):
        tier = self.add_tier(perks=['dms_open', 'subscriber_posts'])
        self.assertEqual(tiers.tier_perks(tier),
                         ['subscriber_posts', 'dms_open'])
        for perks in (['vip'], 'badge', [5], [['badge']], {'badge': 1}):
            status, _ = self.refusal(self.add_tier, name='X', perks=perks)
            self.assertEqual(status, 400, repr(perks))
        self.assertEqual(tiers.tier_perks(self.add_tier(name='Y', perks=None)),
                         [])

    def test_only_a_creator_can_change_tiers(self):
        tier = self.add_tier()
        for call in (
                lambda: tiers.create_tier(self.bob, 'Gold', 5),
                lambda: tiers.update_tier(self.bob, tier.id, name='Mine'),
                lambda: tiers.delete_tier(self.bob, tier.id),
                lambda: helper.suggest(self.bob, perks=['badge'])):
            self.assertEqual(self.refusal(call)[0], 403)
        self.assertEqual(self.rows(self.bob), [])

    def test_a_tier_of_someone_else_or_that_does_not_exist_is_a_404(self):
        theirs = self.add_tier(self.carol, name='Theirs')
        for tier_id in (theirs.id, 99999, 0, -1, 2 ** 63, True, '1', None):
            for call in (
                    lambda: tiers.update_tier(self.alice, tier_id, name='X'),
                    lambda: tiers.delete_tier(self.alice, tier_id)):
                self.assertEqual(self.refusal(call)[0], 404, repr(tier_id))
        self.assertEqual(db.session.get(Tier, theirs.id).name, 'Theirs')

    def test_an_unknown_field_is_not_ignored(self):
        tier = self.add_tier()
        with self.assertRaises(TypeError):
            tiers.update_tier(self.alice, tier.id, price_cents=100)

    def test_perks_of_none_is_a_400_on_an_edit_and_keeps_the_perks(self):
        tier = self.add_tier(perks=['badge'])
        self.assertEqual(self.refusal(
            tiers.update_tier, self.alice, tier.id, perks=None)[0], 400)
        self.assertEqual(self.refusal(
            tiers.update_tier, self.alice, tier.id, name=None)[0], 400)
        db.session.refresh(tier)
        self.assertEqual(tiers.tier_perks(tier), ['badge'])
        tiers.update_tier(self.alice, tier.id, perks=[])
        self.assertEqual(tiers.tier_perks(tier), [])

    def test_the_error_messages_are_lazy_outside_a_request(self):
        for call in (lambda: self.add_tier(price=0),
                     lambda: tiers.update_tier(self.alice, 99999, name='X'),
                     lambda: profile.update_profile(self.bob, is_creator=True),
                     lambda: helper.suggest(self.alice)):
            with self.assertRaises(CreatorError) as caught:
                call()
            self.assertNotIsInstance(caught.exception.message, str)


class DeleteTests(ServiceCase):
    def test_a_tier_nobody_uses_is_deleted(self):
        tier = self.add_tier()
        tiers.delete_tier(self.alice, tier.id)
        self.assertEqual(self.rows(), [])

    def test_a_tier_with_a_subscription_is_a_409(self):
        tier = self.add_tier()
        now = utcnow()
        db.session.add(Subscription(
            subscriber_id=self.bob.id, creator_id=self.alice.id,
            tier_id=tier.id, price_cents=500, status='cancelled',
            current_period_start=now,
            current_period_end=now + timedelta(days=30)))
        db.session.commit()
        status, message = self.refusal(tiers.delete_tier, self.alice, tier.id)
        self.assertEqual(status, 409)
        self.assertIn('cannot be deleted', message)
        self.assertEqual(len(self.rows()), 1)

    def test_a_tier_a_post_is_limited_to_is_a_409(self):
        tier = self.add_tier()
        db.session.add(Post(body='for subscribers', author=self.alice,
                            required_tier_id=tier.id))
        db.session.commit()
        self.assertEqual(
            self.refusal(tiers.delete_tier, self.alice, tier.id)[0], 409)
        self.assertEqual(len(self.rows()), 1)


class PendingPriceTests(ServiceCase):
    def edit(self, tier, price, now=NOW):
        with mock.patch('app.creator.tiers.utcnow', return_value=now):
            return tiers.update_tier(self.alice, tier.id, price=price)

    def subscribed_tier(self, price=5, **fields):
        """A tier a live subscription is on, so a price edit has to wait."""
        tier = self.add_tier(price=price, **fields)
        self.subscribe(tier)
        return tier

    def test_a_price_edit_is_pending_and_the_price_stays(self):
        tier = self.edit(self.subscribed_tier(), 8)
        self.assertEqual(tier.price_cents, 500)
        self.assertEqual(tier.pending_price_cents, 800)
        self.assertEqual(tier.pending_from, NOW)

    def test_a_second_edit_replaces_the_pending_price(self):
        tier = self.edit(self.subscribed_tier(), 8)
        later = NOW + timedelta(hours=2)
        tier = self.edit(tier, 9, later)
        self.assertEqual((tier.price_cents, tier.pending_price_cents,
                          tier.pending_from), (500, 900, later))

    def test_saving_the_pending_price_again_keeps_when_it_began(self):
        tier = self.edit(self.subscribed_tier(), 8)
        tier = self.edit(tier, 8, NOW + timedelta(hours=2))
        self.assertEqual(tier.pending_from, NOW)

    def test_editing_back_to_the_price_drops_the_pending_price(self):
        tier = self.edit(self.subscribed_tier(), 8)
        tier = self.edit(tier, 5)
        self.assertEqual(tier.price_cents, 500)
        self.assertIsNone(tier.pending_price_cents)
        self.assertIsNone(tier.pending_from)

    def test_an_edit_to_the_same_price_makes_nothing_pending(self):
        tier = self.edit(self.subscribed_tier(), 5)
        self.assertIsNone(tier.pending_price_cents)
        self.assertIsNone(tier.pending_from)

    def test_a_name_edit_leaves_the_prices_alone(self):
        tier = self.edit(self.subscribed_tier(), 8)
        tier = tiers.update_tier(
            self.alice, tier.id, name='Platinum', description='More',
            perks=['badge'])
        self.assertEqual((tier.name, tier.description), ('Platinum', 'More'))
        self.assertEqual(tiers.tier_perks(tier), ['badge'])
        self.assertEqual((tier.price_cents, tier.pending_price_cents,
                          tier.pending_from), (500, 800, NOW))

    def test_a_refused_edit_changes_nothing(self):
        tier = self.add_tier(price=5, description='Early posts')
        self.assertEqual(self.refusal(
            tiers.update_tier, self.alice, tier.id, name='Platinum',
            description='d' * 501, price=8)[0], 400)
        db.session.refresh(tier)
        self.assertEqual((tier.name, tier.description, tier.price_cents,
                          tier.pending_price_cents),
                         ('Gold', 'Early posts', 500, None))

    def test_with_no_subscriber_the_edit_is_the_price_at_once(self):
        tier = self.edit(self.add_tier(price=5), 8)
        self.assertEqual(tier.price_cents, 800)
        self.assertIsNone(tier.pending_price_cents)
        self.assertIsNone(tier.pending_from)
        db.session.refresh(tier)
        self.assertEqual(tier.price_cents, 800)

    def test_a_typo_fixed_before_the_first_subscriber_takes_effect(self):
        tier = self.edit(self.add_tier(price=50), 5)
        self.assertEqual((tier.price_cents, tier.pending_price_cents),
                         (500, None))
        self.assertEqual(tiers.price_for_new_subscriber(tier, NOW), 500)

    def test_a_cancelled_subscription_does_not_make_the_edit_wait(self):
        tier = self.add_tier(price=5)
        self.subscribe(tier, status='cancelled')
        tier = self.edit(tier, 8)
        self.assertEqual((tier.price_cents, tier.pending_price_cents),
                         (800, None))

    def test_an_active_and_a_past_due_subscription_each_make_it_wait(self):
        for status, name in (('active', 'One'), ('past_due', 'Two')):
            tier = self.add_tier(name=name, price=5)
            self.subscribe(tier, status=status)
            tier = self.edit(tier, 8)
            self.assertEqual((tier.price_cents, tier.pending_price_cents),
                             (500, 800), status)

    def test_a_subscription_to_another_tier_does_not_make_it_wait(self):
        other = self.subscribed_tier(price=5, name='Other')
        tier = self.edit(self.add_tier(name='Mine', price=5), 8)
        self.assertEqual((tier.price_cents, tier.pending_price_cents),
                         (800, None))
        self.assertEqual(other.price_cents, 500)

    def test_the_price_at_once_clears_a_pending_one_left_when_the_last_left(
            self):
        tier = self.subscribed_tier()
        tier = self.edit(tier, 8)
        self.assertEqual(tier.pending_price_cents, 800)
        subscription = db.session.scalar(sa.select(Subscription))
        subscription.status = 'cancelled'
        db.session.commit()
        tier = self.edit(tier, 9)
        self.assertEqual((tier.price_cents, tier.pending_price_cents,
                          tier.pending_from), (900, None, None))

    def test_a_new_subscriber_pays_the_pending_price_once_it_has_begun(self):
        tier = self.edit(self.subscribed_tier(), 8)
        before = NOW - timedelta(seconds=1)
        after = NOW + timedelta(seconds=1)
        self.assertEqual(tiers.price_for_new_subscriber(tier, before), 500)
        self.assertEqual(tiers.price_for_new_subscriber(tier, NOW), 800)
        self.assertEqual(tiers.price_for_new_subscriber(tier, after), 800)

    def test_a_new_subscriber_pays_the_price_when_nothing_is_pending(self):
        tier = self.add_tier(price=7)
        self.assertEqual(tiers.price_for_new_subscriber(tier, NOW), 700)
        tier.pending_price_cents = 900
        self.assertEqual(tiers.price_for_new_subscriber(tier, NOW), 700)

    def test_the_price_for_a_new_subscriber_never_changes_the_tier(self):
        tier = self.edit(self.subscribed_tier(), 8)
        tiers.price_for_new_subscriber(tier, NOW + timedelta(days=40))
        db.session.refresh(tier)
        self.assertEqual((tier.price_cents, tier.pending_price_cents,
                          tier.pending_from), (500, 800, NOW))


class DuplicateNameTests(ServiceCase):
    def test_the_same_name_twice_is_a_409(self):
        self.add_tier(name='Gold')
        status, message = self.refusal(self.add_tier, name='Gold')
        self.assertEqual(status, 409)
        self.assertEqual(message, 'You already have a tier with that name.')
        self.assertEqual([t.name for t in self.rows()], ['Gold'])

    def test_capitals_and_blanks_around_the_name_do_not_make_it_another(self):
        self.add_tier(name='Gold Club')
        for name in ('gold club', 'GOLD CLUB', '  Gold Club  ',
                     'gold   club'):
            self.assertEqual(
                self.refusal(self.add_tier, name=name)[0], 409, name)
        self.add_tier(name='Stra\u00dfe')
        self.assertEqual(
            self.refusal(self.add_tier, name='STRASSE')[0], 409)
        self.assertEqual(len(self.rows()), 2)

    def test_the_cap_is_still_a_409_with_its_own_message(self):
        for name in ('One', 'Two', 'Three'):
            self.add_tier(name=name)
        self.assertEqual(self.refusal(self.add_tier, name='One'),
                         (409, 'You can have at most 3 tiers.'))

    def test_another_creator_may_use_the_name(self):
        self.add_tier(name='Gold')
        self.assertEqual(self.add_tier(self.carol, name='Gold').name, 'Gold')

    def test_a_name_is_free_again_after_the_tier_is_deleted(self):
        first = self.add_tier(name='Gold')
        tiers.delete_tier(self.alice, first.id)
        self.assertEqual(self.add_tier(name='gold').name, 'gold')

    def test_renaming_to_another_tiers_name_is_a_409_and_changes_nothing(self):
        self.add_tier(name='Gold', description='First')
        silver = self.add_tier(name='Silver', description='Second')
        status, _ = self.refusal(tiers.update_tier, self.alice, silver.id,
                                 name=' GOLD ', description='Changed',
                                 price=9)
        self.assertEqual(status, 409)
        db.session.refresh(silver)
        self.assertEqual((silver.name, silver.description, silver.price_cents),
                         ('Silver', 'Second', 500))

    def test_a_tier_may_keep_its_own_name_or_change_its_case(self):
        gold = self.add_tier(name='Gold')
        self.add_tier(name='Silver')
        self.assertEqual(tiers.update_tier(
            self.alice, gold.id, name='Gold', price=6).price_cents, 600)
        self.assertEqual(tiers.update_tier(
            self.alice, gold.id, name='GOLD').name, 'GOLD')

    def test_an_edit_that_leaves_the_name_alone_needs_no_unique_name(self):
        gold = self.add_tier(name='Gold')
        self.add_tier(name='Silver')
        tier = tiers.update_tier(self.alice, gold.id, description='New')
        self.assertEqual((tier.name, tier.description), ('Gold', 'New'))

    def test_a_refusal_leaves_the_session_usable_and_staged_work_alone(self):
        self.add_tier(name='Gold')
        silver = self.add_tier(name='Silver')
        self.bob.about_me = 'staged'
        self.refusal(self.add_tier, name='gold')
        self.refusal(tiers.update_tier, self.alice, silver.id, name='gold')
        self.assertEqual(self.bob.about_me, 'staged')
        self.assertEqual([t.name for t in self.rows()], ['Gold', 'Silver'])


class HelperTests(ServiceCase):
    def suggest(self, text=None, **fields):
        fields.setdefault('perks', ['badge'])
        fake = Upstream(text or answering())
        with mock.patch(POST_TARGET, side_effect=fake) as post:
            result = helper.suggest(self.alice, **fields)
        self.assertEqual(fake.in_transaction, [False])
        return result, post

    def calls(self):
        return db.session.scalars(
            sa.select(GeminiCall).order_by(GeminiCall.id)).all()

    def asks(self, fake, creator=None, **fields):
        """Run helper.suggest against `fake` and return the CreatorError it
        raises, or None when it answers."""
        fields.setdefault('perks', ['badge'])
        with mock.patch(POST_TARGET, side_effect=fake):
            try:
                helper.suggest(creator or self.alice, **fields)
            except CreatorError as error:
                return error
        return None

    def forget_usage(self):
        """Start a loop's next round with the caps unspent."""
        db.session.execute(sa.delete(UsageCounter))
        db.session.commit()

    def use(self, scope_window, count, creator=None):
        bucket = usage.current_bucket(scope_window)
        db.session.add(UsageCounter(
            scope='tier_helper', subject_id=(creator or self.alice).id,
            bucket=bucket, count=count))
        db.session.commit()

    def test_it_returns_a_name_and_a_description(self):
        result, post = self.suggest()
        self.assertEqual(result, ANSWER)
        self.assertEqual(post.call_count, 1)

    def test_it_keeps_only_the_name_and_the_description(self):
        tier = self.add_tier(price=5, perks=['badge'])
        extra = answering(price=1, price_cents=1, perks=['dms_open'],
                          pending_price_cents=99, id=tier.id, tiers=[1])
        result, _ = self.suggest(extra)
        self.assertEqual(set(result), {'name', 'description'})
        self.assertEqual(result, ANSWER)
        db.session.refresh(tier)
        self.assertEqual(
            (tier.name, tier.price_cents, tier.pending_price_cents,
             tiers.tier_perks(tier)), ('Gold', 500, None, ['badge']))

    def test_it_stores_nothing_but_its_call(self):
        self.suggest()
        self.assertEqual(self.rows(), [])
        rows = self.calls()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].feature, rows[0].prompt_version,
                          rows[0].user_id, rows[0].outcome),
                         ('tier_helper', 'p1', self.alice.id, 'ok'))

    def test_an_answer_too_long_is_cut_to_the_limits(self):
        long_name = 'The very best tier of all for the biggest fans'
        result, _ = self.suggest(answering(
            name=long_name, description='word ' * 200))
        self.assertLessEqual(len(result['name']), 30)
        self.assertTrue(long_name.startswith(result['name']))
        self.assertLessEqual(len(result['description']), 500)
        self.assertTrue(result['description'].startswith('word word'))

    def test_the_answer_is_put_on_one_line(self):
        result, _ = self.suggest(answering(
            name='  The\n  Insider ', description='Early\n\nposts.'))
        self.assertEqual(result, {'name': 'The Insider',
                                  'description': 'Early posts.'})

    def test_the_prompt_has_the_perks_and_at_most_five_notes(self):
        notes = ['note %d' % number for number in range(1, 8)]
        _, post = self.suggest(
            perks=['dms_open', 'badge'], bullets=['  ', *notes])
        prompt = prompt_of(post)
        self.assertIn(helper.PERK_TEXT['badge'], prompt)
        self.assertIn(helper.PERK_TEXT['dms_open'], prompt)
        self.assertNotIn(helper.PERK_TEXT['subscriber_posts'], prompt)
        for note in notes[:5]:
            self.assertIn('- ' + note, prompt)
        for note in notes[5:]:
            self.assertNotIn(note, prompt)

    def test_a_long_note_is_cut(self):
        _, post = self.suggest(bullets=['n' * 500])
        self.assertIn('- ' + 'n' * helper.BULLET_MAX + '\n', prompt_of(post))
        self.assertNotIn('n' * (helper.BULLET_MAX + 1), prompt_of(post))

    def test_the_price_is_never_sent(self):
        self.add_tier(price=77)
        _, post = self.suggest(bullets=['ad free'])
        self.assertNotIn('77', prompt_of(post))
        self.assertNotIn('$', prompt_of(post))

    def test_a_note_or_a_perk_of_the_wrong_kind_is_a_400_with_no_call(self):
        with mock.patch(POST_TARGET) as post:
            for fields in ({'bullets': 'text'}, {'bullets': [5]},
                           {'bullets': [['x']]}, {'perks': ['vip']},
                           {'perks': 'badge'}, {'perks': [], 'bullets': []},
                           {'perks': None, 'bullets': [' ']}):
                fields.setdefault('perks', ['badge'])
                status, _ = self.refusal(helper.suggest, self.alice, **fields)
                self.assertEqual(status, 400, fields)
        post.assert_not_called()

    def test_a_bad_answer_is_a_503_after_one_repair_call(self):
        bad = ('not json', '[]', '"gold"', '{}', '{"name": "Gold"}',
               '{"description": "Posts"}', '{"name": 5, "description": "x"}',
               '{"name": "  ", "description": "x"}',
               '{"name": "Gold", "description": ["x"]}',
               '{"name": "Gold", "description": ""}')
        for text in bad:
            self.forget_usage()
            fake = Upstream(upstream(text))
            with mock.patch(POST_TARGET, side_effect=fake) as post:
                status, message = self.refusal(
                    helper.suggest, self.alice, perks=['badge'])
            self.assertEqual((status, message), (503, UNAVAILABLE), text)
            self.assertEqual(post.call_count, 2, text)
            self.assertEqual(fake.in_transaction, [False, False], text)
        self.assertEqual({row.outcome for row in self.calls()},
                         {'bad_schema'})

    def test_a_failed_call_is_a_503(self):
        failures = (requests.Timeout(), requests.ConnectionError(),
                    mock.Mock(status_code=500), mock.Mock(status_code=429))
        for failure in failures:
            self.forget_usage()
            fake = Upstream(failure)
            with mock.patch(POST_TARGET, side_effect=fake) as post:
                status, message = self.refusal(
                    helper.suggest, self.alice, perks=['badge'])
            self.assertEqual((status, message), (503, UNAVAILABLE))
            self.assertEqual(post.call_count, 1)
            self.assertEqual(fake.in_transaction, [False])

    def test_no_transaction_is_held_while_gemini_answers(self):
        self.assertTrue(self.alice.is_creator)
        self.assertTrue(db.session.in_transaction())
        fake = Upstream(answering())
        self.assertIsNone(self.asks(fake))
        self.assertEqual(fake.in_transaction, [False])
        self.assertFalse(db.session.in_transaction())

    def test_the_repair_call_is_made_with_no_transaction_too(self):
        fake = Upstream(upstream('not json'), answering())
        with mock.patch(POST_TARGET, side_effect=fake) as post:
            result = helper.suggest(self.alice, perks=['badge'])
        self.assertEqual(result, ANSWER)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(fake.in_transaction, [False, False])
        self.assertEqual([row.outcome for row in self.calls()],
                         ['bad_schema', 'ok'])
        self.assertEqual({row.user_id for row in self.calls()},
                         {self.alice.id})

    def test_an_answer_with_a_link_money_or_a_promise_is_repaired(self):
        names = ('Visit https://example.com', 'see www.example.org',
                 'at gold.example.com', 'ftp://files')
        descriptions = (
            'Only $5 a month', 'Costs 5 USD', 'Just 5 eur', 'For 3 dollars',
            'A full refund if you leave', 'We guarantee early posts',
            'Guaranteed access', 'A money-back promise', 'Only \u20ac5',
            'Only \uff04 5', 'Refundable at any time')
        cases = [{'name': text} for text in names]
        cases += [{'description': text} for text in descriptions]
        for fields in cases:
            self.forget_usage()
            fake = Upstream(answering(**fields), answering())
            with mock.patch(POST_TARGET, side_effect=fake) as post:
                result = helper.suggest(self.alice, perks=['badge'])
            self.assertEqual(result, ANSWER, fields)
            self.assertEqual(post.call_count, 2, fields)
            self.assertEqual(fake.in_transaction, [False, False], fields)

    def test_an_answer_that_keeps_naming_a_price_is_a_503(self):
        for fields in ({'description': 'Only $5 a month'},
                       {'name': 'See https://example.com'},
                       {'description': 'A refund, guaranteed'}):
            self.forget_usage()
            fake = Upstream(answering(**fields))
            error = self.asks(fake)
            self.assertEqual(error.status, 503, fields)
            self.assertEqual(len(fake.in_transaction), 2, fields)

    def test_a_claim_in_the_part_that_would_be_cut_still_counts(self):
        text = 'word ' * 120 + 'refund'
        self.assertGreater(len(text), helper.DESCRIPTION_MAX)
        fake = Upstream(answering(description=text))
        self.assertEqual(self.asks(fake).status, 503)

    def test_an_answer_with_a_refused_character_is_repaired(self):
        for fields in ({'name': 'Gold\u202e'}, {'description': 'a\x00b'},
                       {'description': 'a\x07b'}, {'name': 'a\u2066b'}):
            self.forget_usage()
            fake = Upstream(answering(**fields), answering())
            with mock.patch(POST_TARGET, side_effect=fake) as post:
                result = helper.suggest(self.alice, perks=['badge'])
            self.assertEqual(result, ANSWER, fields)
            self.assertEqual(post.call_count, 2, fields)

    def test_plain_words_about_perks_are_not_taken_for_claims(self):
        text = ('Early posts, a badge by your name and open messages. '
                'Percent of fans love it, e.g. the inner circle.Welcome')
        result, _ = self.suggest(answering(description=text))
        self.assertEqual(result['description'], text)

    def test_a_note_with_a_refused_character_is_a_400_with_no_call(self):
        fake = Upstream()
        for text in REFUSED_TEXT:
            error = self.asks(fake, bullets=[text])
            self.assertEqual(error.status, 400, repr(text))
        self.assertEqual(fake.in_transaction, [])
        self.assertIsNone(self.asks(fake, bullets=['line\none\ttab']))

    def test_one_success_counts_once_in_the_hour_and_the_day(self):
        with at(NOW):
            self.suggest()
            self.assertEqual(usage.used('tier_helper', self.alice.id, 'hour'),
                             1)
            self.assertEqual(usage.used('tier_helper', self.alice.id, 'day'),
                             1)
            self.assertEqual(usage.used('tier_helper', self.carol.id, 'hour'),
                             0)

    def test_the_sixth_call_in_an_hour_is_a_429_and_makes_no_call(self):
        fake = Upstream(answering())
        with at(NOW):
            for _ in range(helper.HOUR_CAP):
                self.assertIsNone(self.asks(fake))
            error = self.asks(fake)
            self.assertEqual(usage.used('tier_helper', self.alice.id, 'day'),
                             helper.HOUR_CAP)
        self.assertEqual(len(fake.in_transaction), helper.HOUR_CAP)
        self.assertEqual((error.status, error.retry_after), (429, 1785))
        self.assertNotIsInstance(error.message, str)
        with self.app.test_request_context():
            self.assertEqual(
                str(error.message),
                'You have used up the writing help for now. '
                'Try again later.')
        self.assertEqual(len(self.calls()), helper.HOUR_CAP)

    def test_the_hours_cap_is_per_creator(self):
        fake = Upstream(answering())
        with at(NOW):
            self.use('hour', helper.HOUR_CAP)
            self.assertEqual(self.asks(fake).status, 429)
            self.assertIsNone(self.asks(fake, creator=self.carol))

    def test_the_hour_rolls_over(self):
        fake = Upstream(answering())
        with at(NOW):
            self.use('hour', helper.HOUR_CAP)
            self.assertEqual(self.asks(fake).status, 429)
        with at(NOW + timedelta(hours=1)):
            self.assertIsNone(self.asks(fake))

    def test_a_day_with_20_calls_is_a_429_until_midnight(self):
        fake = Upstream(answering())
        with at(NOW):
            self.use('day', helper.DAY_CAP)
            error = self.asks(fake)
        self.assertEqual((error.status, error.retry_after), (429, 48585))
        self.assertEqual(fake.in_transaction, [])
        with at(datetime(2026, 12, 7, 0, 0, 0)):
            self.assertIsNone(self.asks(fake))

    def test_the_day_is_spent_by_calls_spread_over_hours(self):
        fake = Upstream(answering())
        for hour in range(4):
            with at(datetime(2026, 12, 6, hour, 10)):
                for _ in range(helper.HOUR_CAP):
                    self.assertIsNone(self.asks(fake))
        with at(datetime(2026, 12, 6, 4, 10)):
            self.assertEqual(self.asks(fake).status, 429)
        with at(datetime(2026, 12, 6, 5, 10)):
            error = self.asks(fake)
        self.assertEqual(error.status, 429)
        self.assertEqual(error.retry_after, 67800)

    def test_the_wait_is_never_less_than_a_second(self):
        with at(datetime(2026, 12, 6, 23, 59, 59, 999999)):
            self.assertEqual(helper.seconds_until_reset('hour'), 1)
            self.assertEqual(helper.seconds_until_reset('day'), 1)
        with at(datetime(2026, 12, 6, 0, 0, 0)):
            self.assertEqual(helper.seconds_until_reset('hour'), 3600)
            self.assertEqual(helper.seconds_until_reset('day'), 86400)

    def test_a_bad_answer_still_costs_a_use(self):
        with at(NOW):
            self.asks(Upstream(upstream('not json')))
            self.assertEqual(usage.used('tier_helper', self.alice.id, 'hour'),
                             1)

    def test_a_body_that_is_a_400_costs_no_use(self):
        fake = Upstream()
        for fields in ({'bullets': 'text'}, {'perks': ['vip']},
                       {'perks': [], 'bullets': []}):
            self.assertEqual(self.asks(fake, **fields).status, 400, fields)
        self.assertEqual(db.session.scalars(sa.select(UsageCounter)).all(), [])

    def test_the_quota_refusal_is_lazy_outside_a_request(self):
        with at(NOW):
            self.use('hour', helper.HOUR_CAP)
            error = self.asks(Upstream())
        self.assertNotIsInstance(error.message, str)
        self.assertIsInstance(error.retry_after, int)


class NoKeyTests(ServiceCase):
    config = NoKeyConfig

    def test_the_helper_is_a_503_and_makes_no_call(self):
        with mock.patch(POST_TARGET) as post:
            status, message = self.refusal(
                helper.suggest, self.alice, perks=['badge'],
                bullets=['ad free'])
        self.assertEqual((status, message), (503, UNAVAILABLE))
        post.assert_not_called()
        self.assertEqual(db.session.scalars(sa.select(GeminiCall)).all(), [])

    def test_a_missing_key_spends_no_quota(self):
        for _ in range(helper.HOUR_CAP + 1):
            self.assertEqual(self.refusal(
                helper.suggest, self.alice, perks=['badge'])[0], 503)
        self.assertEqual(db.session.scalars(sa.select(UsageCounter)).all(), [])
        self.assertEqual(usage.used('tier_helper', self.alice.id, 'hour'), 0)
        self.assertEqual(usage.used('tier_helper', self.alice.id, 'day'), 0)

    def test_a_missing_key_is_a_503_even_when_the_caps_are_spent(self):
        with at(NOW):
            for window, cap in helper.CAPS:
                db.session.add(UsageCounter(
                    scope='tier_helper', subject_id=self.alice.id,
                    bucket=usage.current_bucket(window), count=cap))
            db.session.commit()
            self.assertEqual(self.refusal(
                helper.suggest, self.alice, perks=['badge']),
                (503, UNAVAILABLE))

    def test_tiers_still_save_by_hand(self):
        tier = tiers.create_tier(self.alice, 'Gold', 5, description='By hand')
        tier = tiers.update_tier(self.alice, tier.id, price=8)
        self.assertEqual(
            (tier.name, tier.price_cents, tier.pending_price_cents),
            ('Gold', 800, None))


class ApiCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.client = self.app.test_client()
        self.ids = {}
        self.tokens = {}
        with self.app.app_context():
            db.create_all()
            for name, creator in (('alice', True), ('bob', False),
                                  ('carol', True)):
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

    def tier_body(self, **fields):
        return {'name': 'Gold', 'price': 5, **fields}

    def add_tier(self, user='alice', **fields):
        response = self.send('post', '/api/me/tiers', user,
                             json=self.tier_body(**fields))
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    def subscribe(self, tier_id, subscriber='bob', creator='alice'):
        now = utcnow()
        with self.app.app_context():
            db.session.add(Subscription(
                subscriber_id=self.ids[subscriber],
                creator_id=self.ids[creator], tier_id=tier_id,
                price_cents=500, current_period_start=now,
                current_period_end=now + timedelta(days=30)))
            db.session.commit()

    def tier_rows(self, user='alice'):
        with self.app.app_context():
            return [(tier.name, tier.price_cents, tier.pending_price_cents)
                    for tier in db.session.scalars(sa.select(Tier).where(
                        Tier.creator_id == self.ids[user]).order_by(Tier.id))]


class ProfileApiTests(ApiCase):
    def test_the_profile_needs_a_token(self):
        for method in ('get', 'put'):
            self.assertEqual(
                self.send(method, '/api/me/creator', None).status_code, 401)

    def test_a_user_sees_their_mode_and_terms(self):
        self.assertEqual(self.send('get', '/api/me/creator', 'bob').get_json(),
                         {'is_creator': False, 'terms_at': None})

    def test_the_mode_without_the_terms_is_a_400(self):
        response = self.send('put', '/api/me/creator', 'bob',
                             json={'is_creator': True})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {
            'error': 'Bad Request',
            'message': 'Accept the creator terms to turn on Creator mode.'})
        data = self.send('get', '/api/me/creator', 'bob').get_json()
        self.assertFalse(data['is_creator'])

    def test_accepting_the_terms_turns_the_mode_on_and_opens_tiers(self):
        self.assertEqual(
            self.send('get', '/api/me/tiers', 'bob').status_code, 403)
        response = self.send('put', '/api/me/creator', 'bob', json={
            'is_creator': True, 'accept_terms': True})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data['is_creator'])
        self.assertTrue(data['terms_at'].endswith('+00:00'))
        self.assertEqual(self.send('get', '/api/me/creator', 'bob').get_json(),
                         data)
        self.assertEqual(
            self.send('get', '/api/me/tiers', 'bob').status_code, 200)

    def test_turning_the_mode_off_closes_tiers_again(self):
        self.send('put', '/api/me/creator', 'bob', json={
            'is_creator': True, 'accept_terms': True})
        response = self.send('put', '/api/me/creator', 'bob',
                             json={'is_creator': False})
        self.assertEqual(response.get_json()['is_creator'], False)
        self.assertEqual(
            self.send('get', '/api/me/tiers', 'bob').status_code, 403)

    def test_a_bad_body_is_a_400(self):
        for body in NOT_OBJECTS:
            response = self.send('put', '/api/me/creator', 'bob', **body)
            self.assertEqual(response.status_code, 400, body)
        for body in ({'is_creator': 'yes'}, {'accept_terms': 1}, {}):
            response = self.send('put', '/api/me/creator', 'bob', json=body)
            self.assertEqual(response.status_code, 400, body)


class TierApiTests(ApiCase):
    def test_every_tier_route_needs_a_token_and_a_creator(self):
        routes = (('get', '/api/me/tiers'), ('post', '/api/me/tiers'),
                  ('put', '/api/me/tiers/1'), ('delete', '/api/me/tiers/1'),
                  ('post', '/api/me/tiers/help'))
        for method, url in routes:
            self.assertEqual(self.send(method, url, None).status_code, 401,
                             url)
            response = self.send(method, url, 'bob', json={})
            self.assertEqual(response.status_code, 403, url)
            self.assertEqual(response.get_json(), {'error': 'Forbidden'})

    def test_a_new_creator_has_no_tiers(self):
        self.assertEqual(self.send('get', '/api/me/tiers').get_json(),
                         {'items': [], 'max_tiers': 3})

    def test_a_tier_is_created_and_listed(self):
        tier = self.add_tier(description='Early posts',
                             perks=['dms_open', 'badge'])
        self.assertEqual(tier, {
            'id': tier['id'], 'name': 'Gold', 'description': 'Early posts',
            'price': 5, 'price_cents': 500, 'pending_price': None,
            'pending_price_cents': None, 'pending_from': None,
            'perks': ['badge', 'dms_open'], 'position': 0})
        self.assertEqual(self.send('get', '/api/me/tiers').get_json(),
                         {'items': [tier], 'max_tiers': 3})
        self.assertEqual(
            self.send('get', '/api/me/tiers', 'carol').get_json()['items'], [])

    def test_a_fourth_tier_is_a_409(self):
        for name in ('One', 'Two', 'Three'):
            self.add_tier(name=name)
        response = self.send('post', '/api/me/tiers',
                             json=self.tier_body(name='Four'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(), {
            'error': 'Conflict', 'message': 'You can have at most 3 tiers.'})
        self.assertEqual(len(self.tier_rows()), 3)

    def test_a_price_outside_one_to_a_hundred_dollars_is_a_400(self):
        for price in (0, 101, 5.5, 5.0, 100.0, '5', True, None):
            response = self.send('post', '/api/me/tiers',
                                 json=self.tier_body(price=price))
            self.assertEqual(response.status_code, 400, repr(price))
        response = self.send('post', '/api/me/tiers',
                             json=self.tier_body(price=101))
        self.assertEqual(response.get_json()['message'],
                         'The price must be from 1 to 100 dollars.')
        self.assertEqual(self.tier_rows(), [])
        self.assertEqual(self.add_tier(price=1)['price_cents'], 100)
        self.assertEqual(self.add_tier(name='Top', price=100)['price_cents'],
                         10000)

    def test_a_price_written_as_a_float_is_a_400_however_it_is_spelt(self):
        for text in ('5.0', '1e2', '1E2', '100.0', '5e0'):
            response = self.send(
                'post', '/api/me/tiers', content_type='application/json',
                data='{"name": "Gold", "price": %s}' % text)
            self.assertEqual(response.status_code, 400, text)
            self.assertEqual(response.get_json()['message'],
                             'The price must be a whole number of dollars.')
        tier = self.add_tier()
        for text in ('8.0', '1e1'):
            response = self.send(
                'put', '/api/me/tiers/%d' % tier['id'],
                content_type='application/json', data='{"price": %s}' % text)
            self.assertEqual(response.status_code, 400, text)
        self.assertEqual(self.tier_rows(), [('Gold', 500, None)])

    def test_a_missing_name_or_price_is_a_400(self):
        for body in ({'price': 5}, {'name': 'Gold'}, {}):
            response = self.send('post', '/api/me/tiers', json=body)
            self.assertEqual(response.status_code, 400, body)
        self.assertEqual(self.tier_rows(), [])

    def test_a_body_that_is_not_an_object_is_a_400(self):
        for body in NOT_OBJECTS:
            self.assertEqual(
                self.send('post', '/api/me/tiers', **body).status_code, 400,
                body)
        tier = self.add_tier()
        for body in NOT_OBJECTS:
            response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                                 **body)
            self.assertEqual(response.status_code, 400, body)

    def test_a_description_over_500_characters_is_a_400(self):
        response = self.send('post', '/api/me/tiers',
                             json=self.tier_body(description='d' * 501))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            self.add_tier(description='d' * 500)['description'], 'd' * 500)

    def test_a_price_edit_is_pending_in_the_answer_and_in_the_list(self):
        tier = self.add_tier(price=5)
        self.subscribe(tier['id'])
        response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                             json={'price': 8})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual((data['price'], data['price_cents']), (5, 500))
        self.assertEqual((data['pending_price'], data['pending_price_cents']),
                         (8, 800))
        self.assertTrue(data['pending_from'].endswith('+00:00'))
        self.assertEqual(self.send('get', '/api/me/tiers').get_json()['items'],
                         [data])
        self.assertEqual(self.tier_rows(), [('Gold', 500, 800)])

    def test_with_no_subscriber_a_price_edit_is_the_price_at_once(self):
        tier = self.add_tier(price=50)
        response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                             json={'price': 5})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual((data['price'], data['price_cents']), (5, 500))
        self.assertEqual((data['pending_price'], data['pending_price_cents'],
                          data['pending_from']), (None, None, None))
        self.assertEqual(self.tier_rows(), [('Gold', 500, None)])

    def test_an_edit_changes_only_the_fields_it_names(self):
        tier = self.add_tier(description='Early posts', perks=['badge'])
        response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                             json={'name': 'Platinum'})
        data = response.get_json()
        self.assertEqual((data['name'], data['description'], data['perks'],
                          data['price']),
                         ('Platinum', 'Early posts', ['badge'], 5))
        response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                             json={'description': None, 'perks': []})
        data = response.get_json()
        self.assertEqual((data['description'], data['perks']), (None, []))

    def test_a_key_that_is_not_a_tier_field_is_a_400_that_names_it(self):
        tier = self.add_tier(description='Early posts', perks=['badge'])
        for body, key in (({'prise': 8}, 'prise'),
                          ({'name': 'Platinum', 'ignored': 1}, 'ignored'),
                          ({'price_cents': 100}, 'price_cents'),
                          ({'id': 5}, 'id'),
                          ({'pending_from': 1}, 'pending_from'),
                          ({'zeta': 1, 'alpha': 2}, 'alpha')):
            response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                                 json=body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json(), {
                'error': 'Bad Request',
                'message': 'There is no tier field called %s.' % key})
        self.assertEqual(self.tier_rows(), [('Gold', 500, None)])
        data = self.send('get', '/api/me/tiers').get_json()['items'][0]
        self.assertEqual((data['name'], data['description'], data['perks']),
                         ('Gold', 'Early posts', ['badge']))

    def test_perks_of_null_is_a_400_like_a_name_of_null(self):
        tier = self.add_tier(perks=['badge'])
        for body in ({'perks': None}, {'name': None},
                     {'name': 'Fine', 'perks': None}):
            response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                                 json=body)
            self.assertEqual(response.status_code, 400, body)
        data = self.send('get', '/api/me/tiers').get_json()['items'][0]
        self.assertEqual((data['name'], data['perks']), ('Gold', ['badge']))
        response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                             json={'perks': []})
        self.assertEqual(response.get_json()['perks'], [])

    def test_control_and_direction_characters_are_a_400(self):
        tier = self.add_tier(description='Early posts')
        for text in REFUSED_TEXT:
            for field in ('name', 'description'):
                response = self.send(
                    'post', '/api/me/tiers',
                    json=self.tier_body(**{field: text}))
                self.assertEqual(response.status_code, 400, (field, text))
                response = self.send(
                    'put', '/api/me/tiers/%d' % tier['id'],
                    json={field: text})
                self.assertEqual(response.status_code, 400, (field, text))
        response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                             json={'name': 'Go\nld'})
        self.assertEqual(response.status_code, 400)
        response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                             json={'description': 'one\n\ttwo'})
        self.assertEqual(response.get_json()['description'], 'one\n\ttwo')
        self.assertEqual(self.tier_rows(), [('Gold', 500, None)])

    def test_the_same_name_twice_is_a_409(self):
        self.add_tier(name='Gold')
        response = self.send('post', '/api/me/tiers',
                             json=self.tier_body(name=' gold '))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(), {
            'error': 'Conflict',
            'message': 'You already have a tier with that name.'})
        silver = self.add_tier(name='Silver')
        response = self.send('put', '/api/me/tiers/%d' % silver['id'],
                             json={'name': 'GOLD'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual([row[0] for row in self.tier_rows()],
                         ['Gold', 'Silver'])
        self.assertEqual(
            self.send('post', '/api/me/tiers', 'carol',
                      json=self.tier_body(name='Gold')).status_code, 201)

    def test_a_refused_edit_is_a_400_and_changes_nothing(self):
        tier = self.add_tier()
        for body in ({'price': 0}, {'name': ''}, {'perks': ['vip']},
                     {'name': 'Fine', 'description': 'd' * 501}):
            response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                                 json=body)
            self.assertEqual(response.status_code, 400, body)
        self.assertEqual(self.tier_rows(), [('Gold', 500, None)])

    def test_a_tier_is_deleted(self):
        tier = self.add_tier()
        response = self.send('delete', '/api/me/tiers/%d' % tier['id'])
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.tier_rows(), [])

    def test_a_tier_with_a_subscriber_is_a_409_on_delete(self):
        tier = self.add_tier()
        now = utcnow()
        with self.app.app_context():
            db.session.add(Subscription(
                subscriber_id=self.ids['bob'], creator_id=self.ids['alice'],
                tier_id=tier['id'], price_cents=500, current_period_start=now,
                current_period_end=now + timedelta(days=30)))
            db.session.commit()
        response = self.send('delete', '/api/me/tiers/%d' % tier['id'])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(self.tier_rows()), 1)

    def test_an_oversize_id_or_someone_elses_tier_is_a_404(self):
        theirs = self.add_tier('carol', name='Theirs')
        for tier_id in (0, 99999, 2 ** 63, theirs['id']):
            for method in ('put', 'delete'):
                response = self.send(method, '/api/me/tiers/%d' % tier_id,
                                     json={'name': 'X'})
                self.assertEqual(response.status_code, 404, (method, tier_id))
        self.assertEqual(self.tier_rows('carol'), [('Theirs', 500, None)])

    def test_the_error_body_names_the_status_and_the_message(self):
        response = self.send('put', '/api/me/tiers/99999', json={'name': 'X'})
        self.assertEqual(response.get_json(), {
            'error': 'Not Found', 'message': 'There is no such tier.'})


class HelperApiTests(ApiCase):
    def help(self, user='alice', **fields):
        body = {'perks': ['badge'], 'bullets': ['ad free chats']}
        body.update(fields)
        return self.send('post', '/api/me/tiers/help', user, json=body)

    def test_it_answers_a_name_and_a_description_and_nothing_more(self):
        extra = answering(price=1, perks=['dms_open'])
        with mock.patch(POST_TARGET, return_value=extra) as post:
            response = self.help()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), ANSWER)
        self.assertIn('ad free chats', prompt_of(post))

    def test_the_tier_it_helped_with_saves_as_written_by_hand(self):
        with mock.patch(POST_TARGET, return_value=answering()):
            suggestion = self.help().get_json()
        tier = self.add_tier(perks=['badge'], **suggestion)
        self.assertEqual((tier['name'], tier['description'], tier['price']),
                         ('Insider', 'Early posts and a badge.', 5))

    def test_a_bad_answer_is_a_503_with_the_message(self):
        with mock.patch(POST_TARGET, return_value=upstream('{"name": 1}')):
            response = self.help()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {
            'error': 'Service Unavailable', 'message': UNAVAILABLE})
        self.assertNotIn('Retry-After', response.headers)
        self.assertEqual(self.add_tier()['name'], 'Gold')

    def test_nothing_to_go_on_is_a_400(self):
        with mock.patch(POST_TARGET) as post:
            response = self.help(perks=[], bullets=[])
        self.assertEqual(response.status_code, 400)
        post.assert_not_called()

    def test_a_body_that_is_not_an_object_is_a_400(self):
        for body in NOT_OBJECTS:
            response = self.send('post', '/api/me/tiers/help', **body)
            self.assertEqual(response.status_code, 400, body)

    def test_the_key_never_reaches_the_answer(self):
        with mock.patch(POST_TARGET, return_value=answering()):
            response = self.help()
        self.assertNotIn(FAKE_KEY, response.get_data(as_text=True))

    def test_no_transaction_is_held_while_gemini_answers(self):
        fake = Upstream(upstream('not json'), answering())
        with mock.patch(POST_TARGET, side_effect=fake):
            response = self.help()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), ANSWER)
        self.assertEqual(fake.in_transaction, [False, False])

    def test_an_answer_with_a_price_is_repaired_or_a_503(self):
        fake = Upstream(answering(description='Only $5 a month'), answering())
        with mock.patch(POST_TARGET, side_effect=fake):
            self.assertEqual(self.help().get_json(), ANSWER)
        with mock.patch(POST_TARGET, return_value=answering(
                name='Visit https://example.com')):
            response = self.help()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()['message'], UNAVAILABLE)

    def test_the_sixth_request_in_an_hour_is_a_429_with_retry_after(self):
        with at(NOW), mock.patch(
                POST_TARGET, return_value=answering()) as post:
            for _ in range(helper.HOUR_CAP):
                self.assertEqual(self.help().status_code, 200)
            response = self.help()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['Retry-After'], '1785')
        self.assertEqual(response.get_json(), {
            'error': 'Too Many Requests',
            'message': 'You have used up the writing help for now. '
                       'Try again later.'})
        self.assertEqual(post.call_count, helper.HOUR_CAP)
        with at(NOW), mock.patch(POST_TARGET, return_value=answering()):
            self.assertEqual(self.help('carol').status_code, 200)

    def test_a_spent_day_is_a_429_until_midnight(self):
        with self.app.app_context(), at(NOW):
            db.session.add(UsageCounter(
                scope='tier_helper', subject_id=self.ids['alice'],
                bucket=usage.current_bucket('day'), count=helper.DAY_CAP))
            db.session.commit()
        with at(NOW), mock.patch(POST_TARGET) as post:
            response = self.help()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['Retry-After'], '48585')
        post.assert_not_called()


class HelperApiNoKeyTests(ApiCase):
    config = NoKeyConfig

    def test_help_is_a_503_and_tiers_still_save_by_hand(self):
        with mock.patch(POST_TARGET) as post:
            response = self.send('post', '/api/me/tiers/help', json={
                'perks': ['badge'], 'bullets': ['ad free chats']})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {
            'error': 'Service Unavailable', 'message': UNAVAILABLE})
        post.assert_not_called()
        with self.app.app_context():
            self.assertEqual(
                db.session.scalars(sa.select(UsageCounter)).all(), [])
        tier = self.add_tier(name='By hand', description='Written myself')
        self.assertEqual(tier['name'], 'By hand')
        response = self.send('put', '/api/me/tiers/%d' % tier['id'],
                             json={'description': 'Edited by hand'})
        self.assertEqual(response.get_json()['description'], 'Edited by hand')


if __name__ == '__main__':
    unittest.main(verbosity=2)
