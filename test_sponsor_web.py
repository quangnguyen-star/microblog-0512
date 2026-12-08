#!/usr/bin/env python
from datetime import datetime, time, timedelta
from html import unescape
import json
import re
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from markupsafe import escape
import sqlalchemy as sa
from sqlalchemy import event
from flask import g
from app import create_app, db
from app.models import (
    Campaign, MarketplaceProfile, Notice, Offer, Payment, PaymentMethod,
    Post, SponsorReview, User, UserBlock, UserTopic)
from app.moderation import utcnow
from app.payments import cards, ledger, provider
from app.sponsor import budget, campaigns, market, offers, pacing, review
from app.sponsor import topics as sponsor_topics
from app.sponsor.rules import TOPICS
from config import Config

BIG_ID = 2 ** 63
SCRIPT = '<script>alert(1)</script>'
IMAGE = '"><img src=x onerror=alert(1)>'
GOOD_CARD = '4242424242424242'
DECLINED_CARD = '4000000000000002'
UNKNOWN_CARD = '4111111111111111'
GOOD_POST = 'Loving my new shoes from Brandy!'
BRIEF = 'Show our new shoes.'
RATE = 5000
KEY_MESSAGE = 'This form has no valid key. Reload the page'


def tag_of(html, testid):
    """The opening tag of the element that carries the test id, or None."""
    match = re.search(
        r'<[a-z]+[^>]*data-testid="%s"[^>]*>' % re.escape(testid), html)
    return match.group(0) if match else None


def csrf_token_of(html):
    field = re.search(r'<input[^>]*name="csrf_token"[^>]*>', html)
    return re.search(r'value="([^"]+)"', field.group(0)).group(1)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = None


class WebCase(unittest.TestCase):
    """The sponsored pages against in-memory SQLite. The app context of the
    test is shared with the requests, so `g` outlives a request: `send`
    clears what a page keeps there, and each user has a client of their own.
    Gemini has no key, so a submitted post always waits for an admin."""

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.clients = {}
        self.funded = 0
        self.root = self.add_user('root', is_admin=True)
        self.brand = self.add_user('brandy', brand_status='approved',
                                   brand_name='Brandy')
        self.rival = self.add_user('rival', brand_status='approved',
                                   brand_name='Rival')
        self.cora = self.add_creator('cora', topics=['fashion'])
        self.dan = self.add_creator('dan', topics=['music'])
        self.plain = self.add_user('plain')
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

    def add_creator(self, name, rate=RATE, topics=()):
        user = self.add_user(name, is_creator=True)
        db.session.add(MarketplaceProfile(
            user_id=user.id, enabled=True, rate_cents=rate,
            topics_json=json.dumps(list(topics))))
        db.session.commit()
        return user

    def client_for(self, user):
        if user.username not in self.clients:
            user.set_password('cat')
            db.session.commit()
            client = self.app.test_client()
            response = client.post('/auth/login', data={
                'username': user.username, 'password': 'cat'})
            self.assertEqual(response.status_code, 302)
            self.clients[user.username] = client
        return self.clients[user.username]

    def send(self, method, url, user=None, follow=False, **data):
        client = (self.client_for(user) if user is not None
                  else self.app.test_client())
        for name in ('_login_user', 'promoted_page'):
            g.pop(name, None)
        response = getattr(client, method)(
            url, data=data or None, follow_redirects=follow)
        db.session.expire_all()
        return response

    def page(self, url, user, status=200):
        response = self.send('get', url, user)
        self.assertEqual(response.status_code, status, url)
        return response.get_data(as_text=True)

    def posted(self, url, user, **data):
        """The page a form posted to `url` leads to, with its messages."""
        response = self.send('post', url, user, follow=True, **data)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def fund(self, brand, cents):
        self.funded += 1
        ledger.post_topup('seed:%d:%d' % (brand.id, self.funded), brand.id,
                          cents)
        db.session.commit()

    def campaign_form(self, **fields):
        today = utcnow().date()
        data = {
            'name': 'Spring launch', 'brief': BRIEF, 'budget': '200',
            'daily_cap': '50', 'starts_on': today.isoformat(),
            'ends_on': (today + timedelta(days=30)).isoformat(),
            'required_words': 'shoes', 'topics': ['fashion']}
        data.update(fields)
        return data

    def draft(self, brand=None, budget_cents=20000, **fields):
        """A draft campaign; `fields` replace what the service takes."""
        today = utcnow().date()
        data = {
            'name': 'Spring launch', 'brief': BRIEF, 'topics': ['fashion'],
            'budget_cents': budget_cents, 'daily_cap_cents': 5000,
            'starts_on': today.isoformat(),
            'ends_on': (today + timedelta(days=30)).isoformat(),
            'required_words': ['shoes']}
        data.update(fields)
        campaign = campaigns.create(brand or self.brand, data)
        db.session.commit()
        return campaign.id

    def launched(self, brand=None, budget_cents=20000, now=None, **fields):
        """A running campaign, funded to the exact budget. Returns its id."""
        brand = brand or self.brand
        self.fund(brand, budget_cents)
        campaign_id = self.draft(brand, budget_cents, **fields)
        campaigns.launch_campaign(brand, campaign_id, now)
        db.session.commit()
        return campaign_id

    def sent(self, campaign_id, creator=None):
        offer = offers.send(self.brand, campaign_id, (creator or self.cora).id)
        db.session.commit()
        return offer.id

    def accepted(self, campaign_id, creator=None):
        offer_id = self.sent(campaign_id, creator)
        offers.accept(creator or self.cora, offer_id)
        db.session.commit()
        return offer_id

    def in_review(self, offer_id, body=GOOD_POST):
        """Submit as the creator; with no Gemini key the post waits for an
        admin."""
        offers.submit(self.cora, offer_id, body)
        db.session.commit()

    def submitted(self, offer_id, body=GOOD_POST):
        """Submit and let an admin pass the post on to the brand."""
        self.in_review(offer_id, body)
        review.decide(self.root, offer_id, True)
        db.session.commit()

    def offer(self, offer_id):
        db.session.expire_all()
        return db.session.get(Offer, offer_id)

    def campaign(self, campaign_id):
        db.session.expire_all()
        return db.session.get(Campaign, campaign_id)

    def count(self, model):
        return db.session.scalar(sa.select(sa.func.count()).select_from(model))


class BrandPageTests(WebCase):
    def test_a_visitor_is_sent_to_sign_in(self):
        response = self.send('get', '/brand')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_a_user_applies_and_the_page_says_it_waits(self):
        self.assertIn('data-testid="brand-apply-form"',
                      self.page('/brand', self.plain))
        html = self.posted('/brand/apply', self.plain, brand_name='Plainco')
        self.assertIn('Your application was sent.', html)
        self.assertIn('data-testid="brand-pending"', html)
        self.assertIn('Plainco', html)
        self.assertEqual(self.plain.brand_status, 'pending')

    def test_applying_again_while_pending_is_refused_with_a_message(self):
        self.posted('/brand/apply', self.plain, brand_name='Plainco')
        html = self.posted('/brand/apply', self.plain, brand_name='Plainco')
        self.assertIn('already pending', html)

    def test_a_blank_brand_name_is_refused(self):
        html = self.posted('/brand/apply', self.plain, brand_name='   ')
        self.assertIn('The brand name is 1 to 80 characters.', html)
        self.assertEqual(self.plain.brand_status, 'none')

    def test_a_brand_that_is_not_approved_cannot_open_the_brand_pages(self):
        self.posted('/brand/apply', self.plain, brand_name='Plainco')
        for url in ('/brand/campaigns/new', '/brand/creators'):
            for user in (self.plain, self.cora):
                response = self.send('get', url, user)
                self.assertEqual(response.status_code, 403, url)
                self.assertIn('data-testid="sponsor-denied"',
                              response.get_data(as_text=True))
        response = self.send('post', '/brand/campaigns', self.plain,
                             **self.campaign_form())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.count(Campaign), 0)

    def test_an_admin_approves_an_application(self):
        self.posted('/brand/apply', self.plain, brand_name='Plainco')
        self.assertIn('data-testid="application-%d"' % self.plain.id,
                      self.page('/admin/brands', self.root))
        html = self.posted('/admin/brands/%d/approve' % self.plain.id,
                           self.root)
        self.assertIn('Plainco was approved.', html)
        self.assertIn('data-testid="application-empty"', html)
        self.assertEqual(self.plain.brand_status, 'approved')
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Notice).where(
                Notice.user_id == self.plain.id,
                Notice.kind == 'brand_approved')), 1)
        self.assertIn('data-testid="topup-form"',
                      self.page('/brand', self.plain))

    def test_an_admin_rejects_an_application_and_the_user_may_apply_again(
            self):
        self.posted('/brand/apply', self.plain, brand_name='Plainco')
        html = self.posted('/admin/brands/%d/reject' % self.plain.id,
                           self.root)
        self.assertIn('Plainco was rejected.', html)
        html = self.page('/brand', self.plain)
        self.assertIn('data-testid="brand-rejected"', html)
        self.assertIn('data-testid="brand-apply-form"', html)

    def test_deciding_an_application_twice_says_so(self):
        self.posted('/brand/apply', self.plain, brand_name='Plainco')
        self.posted('/admin/brands/%d/approve' % self.plain.id, self.root)
        html = self.posted('/admin/brands/%d/approve' % self.plain.id,
                           self.root)
        self.assertIn('not waiting for a decision', html)

    def test_only_an_admin_decides_applications(self):
        self.posted('/brand/apply', self.plain, brand_name='Plainco')
        for user in (self.plain, self.brand, self.cora):
            self.assertEqual(
                self.send('get', '/admin/brands', user).status_code, 403)
            self.assertEqual(self.send(
                'post', '/admin/brands/%d/approve' % self.plain.id,
                user).status_code, 403)
        self.assertEqual(self.plain.brand_status, 'pending')

    def test_the_brand_page_of_an_approved_brand_shows_its_state(self):
        html = self.page('/brand', self.brand)
        self.assertIn('data-testid="brand-balance">$0.00<', html)
        self.assertIn('data-testid="campaign-empty"', html)
        campaign_id = self.draft()
        html = self.page('/brand', self.brand)
        self.assertIn('data-testid="campaign-%d"' % campaign_id, html)
        self.assertIn('data-testid="campaign-status-%d">Draft<'
                      % campaign_id, html)
        self.assertIn('data-testid="campaign-budget-%d">$200.00<'
                      % campaign_id, html)
        self.assertNotIn('data-testid="campaign-%d"' % campaign_id,
                         self.page('/brand', self.rival))


class TopUpTests(WebCase):
    def topup(self, user=None, **fields):
        data = {'amount': '250', 'card_number': GOOD_CARD, 'exp_month': '12',
                'exp_year': '2099', 'cvc': '123', 'key': 'key-1'}
        data.update(fields)
        return self.posted('/brand/topup', user or self.brand, **data)

    def test_a_test_card_credits_the_balance(self):
        html = self.topup()
        self.assertIn('Added $250.00. Your balance is $250.00.', html)
        self.assertIn('data-testid="brand-balance">$250.00<', html)
        self.assertEqual(budget.balance(self.brand), 25000)
        card = db.session.scalars(sa.select(PaymentMethod)).one()
        self.assertEqual(card.last4, '4242')

    def test_a_declined_card_credits_nothing(self):
        html = self.topup(card_number=DECLINED_CARD)
        self.assertIn('Your card was declined.', html)
        self.assertEqual(budget.balance(self.brand), 0)
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_a_form_that_is_wrong_credits_nothing(self):
        cases = [
            ({'card_number': UNKNOWN_CARD},
             'That card number is not accepted.'),
            ({'amount': '0.5'}, 'A top-up is from $1.00 to $50,000.00.'),
            ({'amount': '50001'}, 'A top-up is from $1.00 to $50,000.00.'),
            ({'amount': 'lots'},
             'A top-up is an amount in dollars, like 250 or 250.50.'),
            ({'exp_month': 'May'}, 'The expiry month is a whole number.'),
            ({'exp_year': '2001'}, 'That card has expired.'),
            ({'key': ''}, KEY_MESSAGE),
            ({'key': 'not a key!'}, KEY_MESSAGE),
            ({'key': 'k' * 500}, KEY_MESSAGE),
        ]
        for fields, message in cases:
            self.assertIn(message, self.topup(**fields), fields)
        self.assertEqual(budget.balance(self.brand), 0)

    def test_a_blank_or_changed_key_is_not_worded_as_an_api_header(self):
        for key in ('', ' ', 'a b', 'k' * 500):
            html = self.topup(key=key)
            self.assertIn(KEY_MESSAGE, html, key)
            self.assertNotIn('Idempotency-Key', html, key)
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_only_an_approved_brand_may_top_up(self):
        response = self.send('post', '/brand/topup', self.plain,
                             amount='10', card_number=GOOD_CARD,
                             exp_month='12', exp_year='2099', cvc='123',
                             key='key-2')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_the_same_form_twice_is_one_charge_and_one_card(self):
        self.assertIn('Added $250.00. Your balance is $250.00.', self.topup())
        html = self.topup()
        self.assertIn('That top-up was already added. Your balance is '
                      '$250.00.', html)
        self.assertNotIn('Added $250.00', html)
        self.assertNotIn('already used for something else', html)
        self.assertEqual(budget.balance(self.brand), 25000)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_the_same_key_with_another_amount_is_refused_before_the_card(
            self):
        self.topup()
        with mock.patch('app.payments.cards.add_card',
                        wraps=cards.add_card) as add_card:
            html = self.topup(amount='300')
        add_card.assert_not_called()
        self.assertIn('That form was already used for a top-up of a '
                      'different amount. Reload the page to get a new '
                      'form.', html)
        self.assertNotIn('already used for something else', html)
        self.assertNotIn('already added', html)
        self.assertEqual(budget.balance(self.brand), 25000)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_a_submit_that_races_the_first_is_told_it_was_already_added(
            self):
        self.topup()
        real = provider.payment_for
        looked = []

        def first_look_finds_nothing(key):
            looked.append(key)
            return None if len(looked) == 1 else real(key)
        with mock.patch('app.payments.provider.payment_for',
                        side_effect=first_look_finds_nothing):
            html = self.topup()
        self.assertGreaterEqual(len(looked), 3)
        self.assertIn('That top-up was already added. Your balance is '
                      '$250.00.', html)
        self.assertNotIn('already used for something else', html)
        self.assertEqual(budget.balance(self.brand), 25000)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_a_submit_that_races_a_first_of_another_amount_is_refused(self):
        self.topup()
        real = provider.payment_for
        looked = []

        def first_look_finds_nothing(key):
            looked.append(key)
            return None if len(looked) == 1 else real(key)
        with mock.patch('app.payments.provider.payment_for',
                        side_effect=first_look_finds_nothing):
            html = self.topup(amount='300')
        self.assertIn('a top-up of a different amount', html)
        self.assertNotIn('already used for something else', html)
        self.assertEqual(budget.balance(self.brand), 25000)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_only_a_top_up_of_this_brand_counts_as_already_added(self):
        key = 'topup:%d:odd' % self.brand.id
        for number, (kind, owner) in enumerate((
                ('tip', self.brand), ('topup', self.rival)), 1):
            card = PaymentMethod(user_id=owner.id, token='tok_x%d' % number,
                                 last4='4242')
            db.session.add(card)
            db.session.flush()
            db.session.add(Payment(
                user_id=owner.id, kind=kind, status='succeeded',
                amount_cents=25000, idem_key='%s%d' % (key, number),
                payment_method_id=card.id, provider_ref='ch_x%d' % number))
            db.session.commit()
            html = self.topup(key='odd%d' % number)
            self.assertNotIn('already added', html, kind)
            self.assertIn('already used for something else', html, kind)
            self.assertEqual(budget.balance(self.brand), 0, kind)
        self.assertEqual(self.count(PaymentMethod), 2)

    def test_a_new_key_is_a_new_top_up(self):
        self.topup()
        html = self.topup(key='key-2')
        self.assertIn('Added $250.00. Your balance is $500.00.', html)
        self.assertEqual(self.count(Payment), 2)
        self.assertEqual(self.count(PaymentMethod), 2)

    def test_a_declined_try_does_not_spend_the_key(self):
        self.assertIn('Your card was declined.',
                      self.topup(card_number=DECLINED_CARD))
        self.assertIn('Added $250.00.', self.topup())
        self.assertEqual(budget.balance(self.brand), 25000)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_dollars_are_read_as_whole_cents_not_as_floats(self):
        cases = (('10.10', 1010), ('1.15', 115), ('19.99', 1999),
                 ('250', 25000), (' 3.5 ', 350), ('1', 100), ('0007.50', 750),
                 ('4.35', 435), ('8.2', 820))
        for number, (amount, cents) in enumerate(cases, 1):
            before = budget.balance(self.brand)
            self.topup(amount=amount, key='money-%d' % number)
            self.assertEqual(budget.balance(self.brand) - before, cents,
                             amount)

    def test_the_edges_of_the_top_up_range(self):
        self.assertIn('Added $50,000.00.', self.topup(amount='50000',
                                                      key='top'))
        self.assertEqual(budget.balance(self.brand), 5000000)
        for number, amount in enumerate(
                ('50000.01', '999999999', '0.99', '0.1', '0.01', '0', '00'),
                1):
            html = self.topup(amount=amount, key='refused-%d' % number)
            self.assertIn('A top-up is from $1.00 to $50,000.00.', html,
                          amount)
        self.assertEqual(budget.balance(self.brand), 5000000)
        self.assertEqual(self.count(Payment), 1)

    def test_an_amount_that_is_not_plain_dollars_is_refused(self):
        for number, amount in enumerate((
                '1e3', '-5', '+5', 'NaN', 'inf', '1,000', '10.', '.5',
                '1.234', '0x10', '1_000', '1 000', '\uff12\uff15\uff10',
                '99999999999999999999', ''), 1):
            html = self.topup(amount=amount, key='bad-%d' % number)
            self.assertIn(
                'A top-up is an amount in dollars, like 250 or 250.50.',
                html, repr(amount))
        self.assertEqual(budget.balance(self.brand), 0)
        self.assertEqual(self.count(Payment), 0)
        self.assertEqual(self.count(PaymentMethod), 0)


class CampaignPageTests(WebCase):
    def test_a_campaign_is_saved_as_a_draft(self):
        response = self.send('post', '/brand/campaigns', self.brand,
                             **self.campaign_form())
        self.assertEqual(response.status_code, 302)
        campaign = db.session.scalars(sa.select(Campaign)).one()
        self.assertTrue(response.headers['Location'].endswith(
            '/brand/campaigns/%d' % campaign.id))
        self.assertEqual(
            (campaign.status, campaign.budget_cents,
             campaign.daily_cap_cents, campaign.brand_id),
            ('draft', 20000, 5000, self.brand.id))
        self.assertEqual(json.loads(campaign.topics_json), ['fashion'])
        self.assertEqual(json.loads(campaign.required_words_json), ['shoes'])
        html = self.page('/brand/campaigns/%d' % campaign.id, self.brand)
        self.assertIn('data-testid="campaign-name-%d">Spring launch<'
                      % campaign.id, html)
        self.assertIn('data-testid="campaign-launch-%d"' % campaign.id, html)

    def test_a_blank_name_gets_the_default_name(self):
        self.send('post', '/brand/campaigns', self.brand,
                  **self.campaign_form(name=''))
        self.assertEqual(db.session.scalars(sa.select(Campaign)).one().name,
                         'Untitled campaign')

    def test_the_form_states_every_limit(self):
        html = self.page('/brand/campaigns/new', self.brand)
        for text in ('maxlength="2000"', 'At most 2,000 characters',
                     'From $100 to $50,000.', 'At most 60 days after the start',
                     'Pick up to 5.', 'Up to 10 words of 40 characters each',
                     'The most promoted views may spend in one day'):
            self.assertIn(text, html)
        for name in TOPICS:
            self.assertIn('data-testid="campaign-topic-%s"' % name, html)
        for field in ('campaign-name', 'campaign-brief', 'campaign-budget',
                      'campaign-daily-cap', 'campaign-starts-on',
                      'campaign-ends-on', 'campaign-words'):
            self.assertIn('<label class="form-label" for="%s">' % field, html)

    def test_a_form_that_breaks_a_limit_is_shown_again_with_the_reason(self):
        today = utcnow().date()
        cases = [
            ({'budget': '50'}, 'The total budget is from $100.00 to '
             '$50,000.00.'),
            ({'budget': '60000'}, 'The total budget is from $100.00 to '
             '$50,000.00.'),
            ({'daily_cap': '300'}, 'The daily cap is from $0.01 to $200.00.'),
            ({'brief': 'x' * 2001}, 'The brief is 1 to 2000 characters.'),
            ({'ends_on': (today + timedelta(days=90)).isoformat()},
             'The start and end dates are at most 60 days apart.'),
            ({'topics': list(TOPICS[:6])}, 'Pick at most 5 topics.'),
            ({'required_words': ', '.join('w%d' % n for n in range(11))},
             'Give at most 10 required words.'),
            ({'starts_on': 'soon'}, 'The start date is a date, YYYY-MM-DD.'),
        ]
        for fields, message in cases:
            response = self.send('post', '/brand/campaigns', self.brand,
                                 **self.campaign_form(**fields))
            self.assertEqual(response.status_code, 400, fields)
            html = response.get_data(as_text=True)
            self.assertIn(message, html)
            self.assertIn('value="Spring launch"', html)
        self.assertEqual(self.count(Campaign), 0)

    def test_dollars_in_the_campaign_form_are_whole_cents(self):
        cases = (('100.10', '19.99', 10010, 1999),
                 ('250.50', '0.1', 25050, 10),
                 ('100', '0.01', 10000, 1),
                 ('50000', '50000', 5000000, 5000000))
        for number, (budget_text, cap_text, budget_cents, cap_cents) in (
                enumerate(cases, 1)):
            response = self.send('post', '/brand/campaigns', self.brand,
                                 **self.campaign_form(
                                     name='c%d' % number, budget=budget_text,
                                     daily_cap=cap_text))
            self.assertEqual(response.status_code, 302, budget_text)
            campaign = db.session.scalars(sa.select(Campaign).where(
                Campaign.name == 'c%d' % number)).one()
            self.assertEqual(
                (campaign.budget_cents, campaign.daily_cap_cents),
                (budget_cents, cap_cents), budget_text)
        self.assertEqual(self.count(Campaign), len(cases))

    def test_odd_amounts_in_the_campaign_form_are_refused(self):
        odd = ('1e3', '-5', 'NaN', '1,000', '10.', '100.001',
               '99999999999999999999', '')
        for text in odd:
            for field, message in (
                    ('budget', 'The total budget is an amount in dollars, '
                     'like 250 or 250.50.'),
                    ('daily_cap', 'The daily cap is an amount in dollars, '
                     'like 250 or 250.50.')):
                response = self.send('post', '/brand/campaigns', self.brand,
                                     **self.campaign_form(**{field: text}))
                self.assertEqual(response.status_code, 400, (field, text))
                self.assertIn(message, response.get_data(as_text=True))
        for fields, message in (
                ({'daily_cap': '0'}, 'The daily cap is from $0.01 to '
                 '$200.00.'),
                ({'budget': '99.99'}, 'The total budget is from $100.00 to '
                 '$50,000.00.')):
            response = self.send('post', '/brand/campaigns', self.brand,
                                 **self.campaign_form(**fields))
            self.assertEqual(response.status_code, 400, fields)
            self.assertIn(message, response.get_data(as_text=True))
        self.assertEqual(self.count(Campaign), 0)

    def test_a_draft_can_be_edited_and_a_launched_campaign_cannot(self):
        campaign_id = self.draft()
        html = self.page('/brand/campaigns/%d/edit' % campaign_id, self.brand)
        self.assertIn('value="Spring launch"', html)
        self.assertIn('value="200.00"', html)
        response = self.send(
            'post', '/brand/campaigns/%d/edit' % campaign_id, self.brand,
            **self.campaign_form(name='Autumn push', budget='300',
                                 daily_cap='60'))
        self.assertEqual(response.status_code, 302)
        campaign = self.campaign(campaign_id)
        self.assertEqual((campaign.name, campaign.budget_cents),
                         ('Autumn push', 30000))
        self.fund(self.brand, 30000)
        self.posted('/brand/campaigns/%d/launch' % campaign_id, self.brand)
        response = self.send('get', '/brand/campaigns/%d/edit' % campaign_id,
                             self.brand, follow=True)
        self.assertIn('Only a draft can be edited',
                      response.get_data(as_text=True))

    def test_launching_needs_the_balance(self):
        campaign_id = self.draft()
        html = self.posted('/brand/campaigns/%d/launch' % campaign_id,
                           self.brand)
        self.assertIn('Your balance is $200.00 short of the budget. Top up '
                      'and launch again.', html)
        self.assertEqual(self.campaign(campaign_id).status, 'draft')

    def test_a_campaign_moves_through_its_states(self):
        self.fund(self.brand, 20000)
        campaign_id = self.draft()
        base = '/brand/campaigns/%d' % campaign_id
        html = self.page(base, self.brand)
        self.assertIn('data-testid="campaign-launch-%d"' % campaign_id, html)
        self.assertNotIn('data-testid="campaign-pause-%d"' % campaign_id,
                         html)

        html = self.posted(base + '/launch', self.brand)
        self.assertIn('The campaign is running.', html)
        self.assertEqual(self.campaign(campaign_id).status, 'running')
        self.assertEqual(budget.balance(self.brand), 0)
        self.assertIn('data-testid="campaign-pause-%d"' % campaign_id, html)
        self.assertNotIn('data-testid="campaign-launch-%d"' % campaign_id,
                         html)

        html = self.posted(base + '/pause', self.brand)
        self.assertIn('The campaign is paused.', html)
        self.assertIn('data-testid="campaign-resume-%d"' % campaign_id, html)

        html = self.posted(base + '/resume', self.brand)
        self.assertIn('The campaign is running again.', html)
        self.assertEqual(self.campaign(campaign_id).status, 'running')

        html = self.posted(base + '/cancel', self.brand)
        self.assertIn('The campaign was cancelled.', html)
        self.assertEqual(self.campaign(campaign_id).status, 'cancelled')
        self.assertEqual(budget.balance(self.brand), 20000)
        self.assertNotIn('data-testid="campaign-pause-%d"' % campaign_id,
                         html)
        self.assertNotIn('data-testid="campaign-cancel-%d"' % campaign_id,
                         html)

    def test_a_move_the_state_does_not_allow_is_refused(self):
        campaign_id = self.launched()
        html = self.posted('/brand/campaigns/%d/resume' % campaign_id,
                           self.brand)
        self.assertIn('This campaign is running and cannot be resumed.', html)

    def test_another_brands_campaign_is_a_404(self):
        campaign_id = self.launched()
        base = '/brand/campaigns/%d' % campaign_id
        self.assertEqual(self.send('get', base, self.rival).status_code, 404)
        self.assertEqual(
            self.send('get', base + '/edit', self.rival).status_code, 404)
        self.assertEqual(
            self.send('post', base + '/cancel', self.rival).status_code, 404)
        self.assertEqual(self.campaign(campaign_id).status, 'running')

    def test_the_dashboard_of_a_new_campaign_shows_its_budget(self):
        campaign_id = self.launched()
        html = self.page('/brand/campaigns/%d' % campaign_id, self.brand)
        for testid, shown in (('stats-spent', '$0.00'),
                              ('stats-remaining', '$200.00'),
                              ('stats-views', '0'), ('stats-clicks', '0'),
                              ('stats-cpc', 'No clicks yet')):
            self.assertIn('data-testid="%s-%d">%s<' % (
                testid, campaign_id, shown), html)
        self.assertIn('data-testid="stats-empty-%d"' % campaign_id, html)

    def test_the_dashboard_shows_the_figures_of_the_service(self):
        campaign_id = self.launched()
        figures = {
            'campaign_id': campaign_id, 'status': 'running',
            'budget_cents': 20000, 'daily_cap_cents': 5000,
            'spent_cents': 1234, 'remaining_cents': 18766, 'views': 5,
            'clicks': 4, 'cost_per_click_cents': 309,
            'spend_by_day': [{'day': '2099-06-10', 'spent_cents': 1234,
                              'views': 5}]}
        with mock.patch('app.sponsor.stats.campaign_stats',
                        return_value=figures):
            html = self.page('/brand/campaigns/%d' % campaign_id, self.brand)
        for testid, shown in (('stats-spent', '$12.34'),
                              ('stats-remaining', '$187.66'),
                              ('stats-views', '5'), ('stats-clicks', '4'),
                              ('stats-cpc', '$3.09')):
            self.assertIn('data-testid="%s-%d">%s<' % (
                testid, campaign_id, shown), html)
        self.assertIn('data-testid="stats-day-%d-2099-06-10"' % campaign_id,
                      html)


class CreatorsAndOffersTests(WebCase):
    def test_the_creators_page_lists_the_opted_in_creators_with_a_rate(self):
        self.add_user('quiet', is_creator=True)
        db.session.commit()
        campaign_id = self.launched()
        html = self.page('/brand/creators', self.brand)
        for creator in (self.cora, self.dan):
            self.assertIn('data-testid="creator-%d"' % creator.id, html)
            self.assertIn('data-testid="creator-rate-%d">$50.00 per post<'
                          % creator.id, html)
            self.assertIn('data-testid="offer-send-%d"' % creator.id, html)
        self.assertNotIn('quiet', html)
        self.assertIn('<option value="%d" selected>' % campaign_id, html)

    def test_the_creators_page_filters_by_topic(self):
        self.launched()
        html = self.page('/brand/creators?topic=music', self.brand)
        self.assertIn('data-testid="creator-%d"' % self.dan.id, html)
        self.assertNotIn('data-testid="creator-%d"' % self.cora.id, html)
        html = self.page('/brand/creators?topic=pets', self.brand)
        self.assertIn('data-testid="creators-empty"', html)

    def test_without_a_running_campaign_the_page_offers_no_send_button(self):
        self.draft()
        html = self.page('/brand/creators', self.brand)
        self.assertIn('data-testid="creators-no-campaign"', html)
        self.assertNotIn('data-testid="offer-send-', html)

    def test_a_creator_who_blocked_the_brand_is_not_listed(self):
        self.launched()
        db.session.add(UserBlock(blocker_id=self.cora.id,
                                 blocked_id=self.brand.id))
        db.session.commit()
        html = self.page('/brand/creators', self.brand)
        self.assertNotIn('data-testid="creator-%d"' % self.cora.id, html)
        self.assertIn('data-testid="creator-%d"' % self.dan.id, html)

    def test_a_brand_sends_an_offer_and_the_creator_sees_it(self):
        campaign_id = self.launched()
        html = self.posted('/brand/offers', self.brand,
                           campaign_id=campaign_id, creator_id=self.cora.id)
        self.assertIn('Your offer was sent.', html)
        offer = db.session.scalars(sa.select(Offer)).one()
        self.assertEqual((offer.rate_cents, offer.status), (RATE, 'sent'))
        self.assertIn('data-testid="offer-status-%d">Sent<' % offer.id, html)
        self.assertIn('@cora at $50.00', html)
        html = self.page('/brand/creators?campaign=%d' % campaign_id,
                         self.brand)
        self.assertIn('data-testid="creator-open-%d"' % self.cora.id, html)
        self.assertNotIn('data-testid="offer-send-%d"' % self.cora.id, html)
        html = self.page('/offers', self.cora)
        self.assertIn('data-testid="offer-%d"' % offer.id, html)
        self.assertIn('from Brandy at $50.00', html)
        self.assertIn('data-testid="offer-accept-%d"' % offer.id, html)
        self.assertIn('data-testid="offer-decline-%d"' % offer.id, html)

    def test_a_second_open_offer_to_the_same_creator_is_refused(self):
        campaign_id = self.launched()
        self.sent(campaign_id)
        html = self.posted('/brand/offers', self.brand,
                           campaign_id=campaign_id, creator_id=self.cora.id)
        self.assertIn('already has an open offer', html)
        self.assertEqual(self.count(Offer), 1)

    def test_an_offer_above_what_the_campaign_has_left_is_refused(self):
        campaign_id = self.launched()
        rich = self.add_creator('rich', rate=30000)
        html = self.posted('/brand/offers', self.brand,
                           campaign_id=campaign_id, creator_id=rich.id)
        self.assertIn('has $200.00 left to promise', html)
        self.assertEqual(self.count(Offer), 0)

    def test_an_offer_for_a_campaign_that_is_not_running_is_refused(self):
        campaign_id = self.draft()
        html = self.posted('/brand/offers', self.brand,
                           campaign_id=campaign_id, creator_id=self.cora.id)
        self.assertIn('only a running campaign takes offers', html)

    def test_a_creator_accepts_an_offer_and_the_form_names_the_rules(self):
        offer_id = self.sent(self.launched())
        html = self.posted('/offers/%d/accept' % offer_id, self.cora)
        self.assertIn('You accepted the offer.', html)
        self.assertIn('data-testid="offer-status-%d">Accepted<' % offer_id,
                      html)
        html = self.page('/offers/%d' % offer_id, self.cora)
        self.assertIn('data-testid="offer-submit-form-%d"' % offer_id, html)
        self.assertIn('Your post must contain: shoes.', html)
        self.assertIn(BRIEF, html)
        self.assertIn('maxlength="140"', html)
        self.assertIn('<label class="form-label" for="offer-body">', html)

    def test_a_creator_declines_an_offer(self):
        campaign_id = self.launched()
        offer_id = self.sent(campaign_id)
        html = self.posted('/offers/%d/decline' % offer_id, self.cora)
        self.assertIn('You declined the offer.', html)
        self.assertEqual(self.offer(offer_id).status, 'declined')
        html = self.page('/brand/campaigns/%d' % campaign_id, self.brand)
        self.assertIn('data-testid="offer-status-%d">Declined<' % offer_id,
                      html)

    def test_a_post_that_misses_a_required_word_stays_in_the_form(self):
        offer_id = self.accepted(self.launched())
        response = self.send('post', '/offers/%d/submit' % offer_id,
                             self.cora, body='A nice day out')
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('The post must contain: shoes.', html)
        self.assertIn('A nice day out', html)
        self.assertEqual(self.offer(offer_id).status, 'accepted')
        self.assertEqual(self.count(SponsorReview), 0)

    def test_a_post_the_check_could_not_run_waits_for_an_admin(self):
        campaign_id = self.launched()
        offer_id = self.accepted(campaign_id)
        html = self.posted('/offers/%d/submit' % offer_id, self.cora,
                           body=GOOD_POST)
        self.assertIn('Your post is waiting for an admin to read it first.',
                      html)
        self.assertIn('data-testid="offer-status-%d">In review<' % offer_id,
                      html)
        html = self.page('/brand/campaigns/%d' % campaign_id, self.brand)
        self.assertNotIn(GOOD_POST, html)
        self.assertIn('data-testid="offer-status-%d">Accepted<' % offer_id,
                      html)
        self.assertNotIn('data-testid="offer-approve-%d"' % offer_id, html)

    def test_the_whole_way_from_offer_to_a_live_sponsored_post(self):
        campaign_id = self.launched()
        offer_id = self.accepted(campaign_id)
        self.posted('/offers/%d/submit' % offer_id, self.cora, body=GOOD_POST)
        html = self.page('/admin/sponsor-review', self.root)
        self.assertIn('data-testid="review-%d"' % offer_id, html)
        self.assertIn('AI check unavailable', html)
        self.assertIn(GOOD_POST, html)
        html = self.posted('/admin/sponsor-review/%d/pass' % offer_id,
                           self.root)
        self.assertIn('The post was passed on to the brand.', html)
        self.assertIn('data-testid="review-empty"', html)

        base = '/brand/campaigns/%d' % campaign_id
        html = self.page(base, self.brand)
        self.assertIn('data-testid="offer-body-%d">%s<' % (
            offer_id, GOOD_POST), html)
        html = self.posted('/brand/offers/%d/changes' % offer_id, self.brand,
                           note='Mention the colours')
        self.assertIn('The creator was asked for changes.', html)
        html = self.page('/offers/%d' % offer_id, self.cora)
        self.assertIn('The brand asked for changes: Mention the colours',
                      html)

        self.in_review(offer_id, 'New red shoes from Brandy!')
        review.decide(self.root, offer_id, True)
        db.session.commit()
        html = self.posted('/brand/offers/%d/approve' % offer_id, self.brand)
        self.assertIn('The post is live and the creator was paid.', html)
        offer = self.offer(offer_id)
        self.assertEqual(offer.status, 'posted')
        post = db.session.get(Post, offer.post_id)
        self.assertEqual((post.body, post.sponsor_offer_id),
                         ('New red shoes from Brandy!', offer_id))
        self.assertGreater(ledger.balance(ledger.user_account(self.cora.id)),
                           0)
        html = self.page('/post/%d' % post.id, self.plain)
        self.assertIn('Sponsored by @brandy', html)
        self.assertIn('data-testid="offer-status-%d">Live<' % offer_id,
                      self.page(base, self.brand))

    def test_a_brand_may_ask_for_changes_twice_and_then_must_approve(self):
        campaign_id = self.launched()
        offer_id = self.accepted(campaign_id)
        base = '/brand/campaigns/%d' % campaign_id
        for round_number in (1, 2):
            self.submitted(offer_id, 'Round %d shoes' % round_number)
            html = self.page(base, self.brand)
            self.assertIn('data-testid="offer-changes-%d"' % offer_id, html)
            self.posted('/brand/offers/%d/changes' % offer_id, self.brand,
                        note='Round %d note' % round_number)
        self.submitted(offer_id, 'Last shoes')
        html = self.page(base, self.brand)
        self.assertNotIn('data-testid="offer-changes-%d"' % offer_id, html)
        self.assertIn('data-testid="offer-rounds-used-%d"' % offer_id, html)
        self.assertIn('data-testid="offer-approve-%d"' % offer_id, html)
        html = self.posted('/brand/offers/%d/changes' % offer_id, self.brand,
                           note='One more')
        self.assertIn('Approve the post as it is.', html)
        self.assertEqual(self.offer(offer_id).change_rounds, 2)

    def test_a_brand_withdraws_an_offer(self):
        campaign_id = self.launched()
        offer_id = self.sent(campaign_id)
        html = self.posted('/brand/offers/%d/withdraw' % offer_id, self.brand)
        self.assertIn('The offer was withdrawn.', html)
        self.assertIn('data-testid="offer-status-%d">Withdrawn<' % offer_id,
                      html)
        self.assertNotIn('data-testid="offer-withdraw-%d"' % offer_id, html)

    def test_another_users_offer_is_a_404(self):
        campaign_id = self.launched()
        offer_id = self.sent(campaign_id)
        for method, url, user in (
                ('get', '/offers/%d' % offer_id, self.dan),
                ('post', '/offers/%d/accept' % offer_id, self.dan),
                ('post', '/offers/%d/submit' % offer_id, self.dan),
                ('post', '/brand/offers/%d/withdraw' % offer_id, self.rival),
                ('post', '/brand/offers/%d/approve' % offer_id, self.rival)):
            self.assertEqual(self.send(method, url, user).status_code, 404,
                             url)
        self.assertEqual(self.offer(offer_id).status, 'sent')

    def test_the_offers_inbox_is_for_creators(self):
        for user in (self.plain, self.brand):
            response = self.send('get', '/offers', user)
            self.assertEqual(response.status_code, 403)
            self.assertIn('Turn on Creator mode',
                          response.get_data(as_text=True))
        self.assertIn('data-testid="offers-empty"',
                      self.page('/offers', self.cora))

    def test_an_id_out_of_range_is_a_404(self):
        for method, url, user in (
                ('get', '/offers/%d' % BIG_ID, self.cora),
                ('get', '/offers/0', self.cora),
                ('post', '/offers/%d/accept' % BIG_ID, self.cora),
                ('post', '/offers/%d/submit' % BIG_ID, self.cora),
                ('post', '/brand/offers/%d/approve' % BIG_ID, self.brand),
                ('post', '/brand/offers/%d/changes' % BIG_ID, self.brand),
                ('get', '/brand/campaigns/%d' % BIG_ID, self.brand),
                ('get', '/brand/campaigns/%d/edit' % BIG_ID, self.brand),
                ('post', '/brand/campaigns/%d/launch' % BIG_ID, self.brand),
                ('post', '/admin/sponsor-review/%d/pass' % BIG_ID, self.root),
                ('post', '/admin/brands/%d/approve' % BIG_ID, self.root)):
            self.assertEqual(self.send(method, url, user).status_code, 404,
                             url)
        for name in ('campaign_id', 'creator_id'):
            data = {'campaign_id': '1', 'creator_id': '1'}
            data[name] = str(BIG_ID)
            response = self.send('post', '/brand/offers', self.brand, **data)
            self.assertEqual(response.status_code, 404, name)
        response = self.send('post', '/brand/offers', self.brand,
                             campaign_id='x', creator_id='1')
        self.assertEqual(response.status_code, 400)


class ReviewPageTests(WebCase):
    def waiting(self):
        offer_id = self.accepted(self.launched())
        self.in_review(offer_id)
        return offer_id

    def test_only_an_admin_opens_the_review_queue(self):
        offer_id = self.waiting()
        for user in (self.plain, self.brand, self.cora):
            self.assertEqual(
                self.send('get', '/admin/sponsor-review', user).status_code,
                403)
            self.assertEqual(self.send(
                'post', '/admin/sponsor-review/%d/pass' % offer_id,
                user).status_code, 403)
        self.assertEqual(self.offer(offer_id).status, 'in_review')

    def test_a_post_without_a_verdict_says_the_check_is_unavailable(self):
        offer_id = self.waiting()
        html = self.page('/admin/sponsor-review', self.root)
        self.assertIn('data-testid="review-unavailable-%d">AI check '
                      'unavailable<' % offer_id, html)
        self.assertIn('data-testid="review-pass-%d"' % offer_id, html)
        self.assertIn('data-testid="review-reject-%d"' % offer_id, html)

    def test_a_post_with_a_verdict_shows_it(self):
        offer_id = self.waiting()
        item = db.session.scalars(sa.select(SponsorReview)).one()
        item.check_json = json.dumps({
            'risky': True, 'fits_brief': False, 'reason': 'Makes a claim.'})
        db.session.commit()
        html = self.page('/admin/sponsor-review', self.root)
        self.assertNotIn('AI check unavailable', html)
        self.assertIn('>Risky<', html)
        self.assertIn('>Off brief<', html)
        self.assertIn('data-testid="review-reason-%d">Makes a claim.<'
                      % offer_id, html)

    def test_an_admin_rejects_a_post_and_the_creator_may_write_again(self):
        offer_id = self.waiting()
        html = self.posted('/admin/sponsor-review/%d/reject' % offer_id,
                           self.root, note='Too bold')
        self.assertIn('The post was returned to the creator.', html)
        offer = self.offer(offer_id)
        self.assertEqual((offer.status, offer.change_rounds),
                         ('accepted', 0))
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Notice).where(
                Notice.user_id == self.cora.id,
                Notice.kind == 'offer_returned')), 1)
        self.assertIn('data-testid="offer-submit-form-%d"' % offer_id,
                      self.page('/offers/%d' % offer_id, self.cora))
        html = self.page('/admin/sponsor-review?status=rejected', self.root)
        self.assertIn('data-testid="review-decided-%d"' % offer_id, html)
        self.assertIn('Too bold', html)

    def test_an_unknown_status_is_a_404(self):
        self.assertEqual(
            self.send('get', '/admin/sponsor-review?status=bogus',
                      self.root).status_code, 404)

    def test_an_empty_queue_says_so(self):
        html = self.page('/admin/sponsor-review', self.root)
        self.assertIn('data-testid="review-empty"', html)


class SettingsPageTests(WebCase):
    def test_the_topics_page_saves_the_topics_a_user_follows(self):
        html = self.page('/settings/topics', self.plain)
        for name in TOPICS:
            self.assertIn('data-testid="topic-%s"' % name, html)
        html = self.posted('/settings/topics', self.plain,
                           topics=['music', 'fashion'])
        self.assertIn('The topics you follow were saved.', html)
        self.assertEqual(sponsor_topics.user_topics(self.plain),
                         ['fashion', 'music'])
        self.assertIn('data-testid="topic-fashion" checked', html)
        self.assertNotIn('data-testid="topic-pets" checked', html)
        self.posted('/settings/topics', self.plain)
        self.assertEqual(sponsor_topics.user_topics(self.plain), [])

    def test_a_topic_that_is_not_on_the_list_is_refused(self):
        html = self.posted('/settings/topics', self.plain,
                           topics=['fashion', 'astrology'])
        self.assertIn('Pick topics from the list.', html)
        self.assertEqual(self.count(UserTopic), 0)

    def test_the_settings_page_links_to_the_sponsored_settings(self):
        html = self.page('/settings', self.plain)
        self.assertIn('data-testid="settings-topics-link"', html)
        self.assertNotIn('data-testid="settings-marketplace-link"', html)
        self.assertIn('data-testid="settings-marketplace-link"',
                      self.page('/settings', self.cora))

    def test_a_creator_opts_in_with_a_rate_and_topics(self):
        erin = self.add_user('erin', is_creator=True)
        db.session.commit()
        html = self.posted('/settings/marketplace', erin, enabled='y',
                           rate='25', topics=['music', 'art'])
        self.assertIn('Your marketplace profile was saved.', html)
        profile = market.profile_of(erin)
        self.assertEqual((profile.enabled, profile.rate_cents),
                         (True, 2500))
        self.assertEqual(market.profile_topics(profile), ['music', 'art'])
        self.assertIn('value="25.00"', html)
        self.assertIn('data-testid="marketplace-topic-art" checked', html)
        creators = [user.username for user in db.session.scalars(
            market.creators_query())]
        self.assertIn('erin', creators)

    def test_a_creator_opts_out(self):
        self.posted('/settings/marketplace', self.cora, rate='50')
        profile = market.profile_of(self.cora)
        self.assertEqual((profile.enabled, profile.rate_cents),
                         (False, 5000))

    def test_the_rate_and_the_topics_are_limited(self):
        cases = [
            ({'enabled': 'y', 'rate': '5'},
             'Your rate per post is from $10.00 to $5,000.00.'),
            ({'enabled': 'y', 'rate': '5001'},
             'Your rate per post is from $10.00 to $5,000.00.'),
            ({'enabled': 'y', 'rate': 'lots'},
             'Your rate per post is an amount in dollars'),
            ({'enabled': 'y', 'rate': '20', 'topics': list(TOPICS[:6])},
             'Pick at most 5 topics.'),
        ]
        erin = self.add_user('erin', is_creator=True)
        db.session.commit()
        for fields, message in cases:
            response = self.send('post', '/settings/marketplace', erin,
                                 **fields)
            self.assertEqual(response.status_code, 400, fields)
            self.assertIn(message, response.get_data(as_text=True))
        response = self.send('post', '/settings/marketplace', erin,
                             enabled='y')
        self.assertEqual(response.status_code, 400)
        self.assertIn('Set a rate to opt in.', response.get_data(as_text=True))
        self.assertIsNone(market.profile_of(erin))

    def test_a_rate_is_read_as_whole_cents_and_odd_amounts_are_refused(self):
        erin = self.add_user('erin', is_creator=True)
        db.session.commit()
        for rate, cents in (('10.10', 1010), ('19.99', 1999),
                            ('5000', 500000), ('10', 1000)):
            response = self.send('post', '/settings/marketplace', erin,
                                 enabled='y', rate=rate)
            self.assertEqual(response.status_code, 302, rate)
            self.assertEqual(market.profile_of(erin).rate_cents, cents, rate)
        for rate in ('1e3', '-5', 'NaN', '1,000', '10.', '12.345', '5000.01',
                     '9.99'):
            response = self.send('post', '/settings/marketplace', erin,
                                 enabled='y', rate=rate)
            self.assertEqual(response.status_code, 400, rate)
        self.assertEqual(market.profile_of(erin).rate_cents, 1000)

    def test_the_marketplace_page_is_for_creators(self):
        response = self.send('get', '/settings/marketplace', self.plain)
        self.assertEqual(response.status_code, 403)
        self.assertIn('data-testid="sponsor-denied"',
                      response.get_data(as_text=True))


class PromotedItemTests(WebCase):
    """The home timeline's promoted item: the same setup as the pacing
    tests, a running campaign, its posted offer and a viewer who follows the
    topic, with the clock held inside the hours that serve views."""

    def setUp(self):
        super().setUp()
        day = utcnow().date()
        self.at = lambda hour: datetime.combine(day, time(hour))
        self.campaign_id = self.launched(now=self.at(9))
        campaign = db.session.get(Campaign, self.campaign_id)
        offer = Offer(
            campaign_id=self.campaign_id, brand_id=self.brand.id,
            creator_id=self.cora.id, rate_cents=1000, status='posted',
            expires_at=utcnow() + timedelta(days=3), settled_at=utcnow())
        db.session.add(offer)
        db.session.flush()
        self.post = Post(body='Try our new shoes', user_id=self.cora.id,
                         sponsor_offer_id=offer.id)
        self.fan = self.add_user('fan')
        db.session.add(UserTopic(user_id=self.fan.id, topic='fashion'))
        db.session.add(self.post)
        for number in range(10):
            db.session.add(Post(
                body='fan post %d' % number, user_id=self.fan.id,
                timestamp=utcnow() - timedelta(minutes=10 - number)))
        db.session.commit()
        self.assertEqual(campaign.status, 'running')
        pacing.sponsor_pacing_job(self.at(9))
        clock = mock.patch('app.sponsor.promote.utcnow',
                           return_value=self.at(12))
        clock.start()
        self.addCleanup(clock.stop)

    def test_the_promoted_item_is_captioned_and_carries_the_label(self):
        html = self.page('/index', self.fan)
        self.assertIn('data-testid="promoted-item-%d"' % self.post.id, html)
        self.assertIn('data-testid="promoted-caption-%d">Promoted<'
                      % self.post.id, html)
        self.assertIn('data-testid="sponsored-label-%d"' % self.post.id, html)
        self.assertIn('Sponsored by @brandy', html)

    def test_a_brand_the_viewer_blocked_is_never_promoted(self):
        db.session.add(UserBlock(blocker_id=self.fan.id,
                                 blocked_id=self.brand.id))
        db.session.commit()
        self.assertNotIn('promoted-item-', self.page('/index', self.fan))



class AccessibleNameTests(WebCase):
    """A button that repeats down a list names the record it acts on, and the
    name starts with the words the button shows."""

    def named(self, html, testid, visible, expected):
        tag = tag_of(html, testid)
        self.assertIsNotNone(tag, testid)
        match = re.search(r'aria-label="([^"]*)"', tag)
        self.assertIsNotNone(match, tag)
        label = unescape(match.group(1))
        self.assertEqual(label, expected)
        self.assertTrue(label.startswith(visible), label)

    def test_the_offers_inbox_names_each_offer_on_its_buttons(self):
        mine = self.sent(self.launched(self.brand))
        rivals = offers.send(self.rival, self.launched(self.rival),
                             self.cora.id).id
        db.session.commit()
        html = self.page('/offers', self.cora)
        for offer_id, brand in ((mine, 'Brandy'), (rivals, 'Rival')):
            self.named(html, 'offer-accept-%d' % offer_id, 'Accept',
                       'Accept the offer from %s for Spring launch' % brand)
            self.named(html, 'offer-decline-%d' % offer_id, 'Decline',
                       'Decline the offer from %s for Spring launch' % brand)

    def test_the_creators_page_names_the_creator_on_each_send_button(self):
        self.launched()
        html = self.page('/brand/creators', self.brand)
        for creator in (self.cora, self.dan):
            self.named(html, 'offer-send-%d' % creator.id, 'Send offer',
                       'Send offer to @%s' % creator.username)

    def test_the_campaign_page_names_the_creator_on_each_offer_button(self):
        campaign_id = self.launched()
        waiting = self.accepted(campaign_id, self.cora)
        self.submitted(waiting)
        sent = self.sent(campaign_id, self.dan)
        html = self.page('/brand/campaigns/%d' % campaign_id, self.brand)
        self.named(html, 'offer-approve-%d' % waiting, 'Approve and pay',
                   'Approve and pay $50.00 to @cora')
        self.named(html, 'offer-changes-%d' % waiting, 'Ask for changes',
                   'Ask for changes to the post by @cora')
        self.named(html, 'offer-withdraw-%d' % sent, 'Withdraw the offer',
                   'Withdraw the offer to @dan')
        self.assertIn('What should change in the post by @cora?', html)

    def test_the_review_page_names_the_creator_on_both_buttons(self):
        offer_id = self.accepted(self.launched())
        self.in_review(offer_id)
        html = self.page('/admin/sponsor-review', self.root)
        self.named(html, 'review-pass-%d' % offer_id, 'Pass to the brand',
                   'Pass to the brand the post by @cora')
        self.named(html, 'review-reject-%d' % offer_id,
                   'Send back to the creator',
                   'Send back to the creator the post by @cora')

    def test_the_applications_page_names_the_brand_on_both_buttons(self):
        self.posted('/brand/apply', self.plain, brand_name='Plainco')
        html = self.page('/admin/brands', self.root)
        self.named(html, 'application-approve-%d' % self.plain.id, 'Approve',
                   'Approve the application of Plainco')
        self.named(html, 'application-reject-%d' % self.plain.id, 'Reject',
                   'Reject the application of Plainco')
        self.assertEqual(
            len(re.findall(r'<form[^>]*data-submit-once', html)), 2)
        self.assertIn('submit_once.js', html)

    def test_the_card_fields_say_what_they_are_for(self):
        html = self.page('/brand', self.brand)
        for testid, token in (('topup-card', 'cc-number'),
                              ('topup-month', 'cc-exp-month'),
                              ('topup-year', 'cc-exp-year'),
                              ('topup-cvc', 'cc-csc')):
            self.assertIn('autocomplete="%s"' % token,
                          tag_of(html, testid), testid)
        self.assertNotIn('autocomplete', tag_of(html, 'topup-form'))


class CardPrivacyTests(WebCase):
    """The card number goes to the provider and nowhere else: not into a page,
    a message, the session or a table, whether the charge worked or not."""

    def database_text(self):
        return '\n'.join(
            repr(db.session.execute(sa.select(table)).all())
            for table in db.metadata.sorted_tables)

    def shapes(self, number):
        digits = re.sub(r'\D', '', number)
        groups = [digits[start:start + 4] for start in range(0, 16, 4)]
        return {number, digits, ' '.join(groups), '-'.join(groups)}

    def submit(self, **fields):
        data = {'amount': '250', 'card_number': GOOD_CARD, 'exp_month': '12',
                'exp_year': '2099', 'cvc': '123', 'key': 'card-key'}
        data.update(fields)
        response = self.send('post', '/brand/topup', self.brand, **data)
        client = self.client_for(self.brand)
        with client.session_transaction() as session:
            held = repr(dict(session))
            messages = [message for _category, message
                        in session.get('_flashes', [])]
        landed = self.page('/brand', self.brand)
        return response.get_data(as_text=True), held, messages, landed

    def check(self, number, message, **fields):
        body, held, messages, landed = self.submit(
            card_number=number, **fields)
        self.assertTrue(any(message in text for text in messages),
                        (message, messages))
        for shape in self.shapes(number):
            for where, text in (('response', body), ('session', held),
                                ('messages', '\n'.join(messages)),
                                ('page', landed),
                                ('database', self.database_text())):
                self.assertNotIn(shape, text, where)

    def test_a_declined_card_leaves_no_trace(self):
        self.check(DECLINED_CARD, 'Your card was declined.')
        self.check('4000 0000 0000 0002', 'declined',
                   key='card-key-spaced')

    def test_a_card_the_provider_does_not_know_leaves_no_trace(self):
        self.check(UNKNOWN_CARD, 'That card number is not accepted.')

    def test_a_form_that_is_wrong_elsewhere_leaves_no_trace_of_the_card(self):
        self.check(GOOD_CARD, 'That card has expired.', exp_year='2001')
        self.check(GOOD_CARD, 'is an amount in dollars', amount='lots')
        self.check(GOOD_CARD, KEY_MESSAGE, key='')
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_a_card_that_worked_keeps_only_its_last_four_digits(self):
        self.check(GOOD_CARD, 'Added $250.00.')
        card = db.session.scalars(sa.select(PaymentMethod)).one()
        self.assertEqual(card.last4, '4242')


class EscapingTests(WebCase):
    """Text a person typed reaches other people's pages, so every page shows
    it as text."""

    PAYLOADS = (SCRIPT, IMAGE)

    def assert_escaped(self, html, payload, exact=True):
        self.assertNotIn(payload, html)
        self.assertNotIn('<img src=x onerror', html)
        self.assertNotIn('<script>alert(1)', html)
        if exact:
            self.assertIn(str(escape(payload)), html)

    def test_a_brand_name_is_escaped_wherever_it_is_shown(self):
        for number, payload in enumerate(self.PAYLOADS):
            brand = self.add_user('shop%d' % number)
            db.session.commit()
            self.assert_escaped(self.posted(
                '/brand/apply', brand, brand_name=payload), payload)
            self.assert_escaped(self.page('/admin/brands', self.root),
                                payload)
            self.assert_escaped(self.posted(
                '/admin/brands/%d/approve' % brand.id, self.root), payload)
            self.assert_escaped(self.page('/brand', brand), payload)
            campaign_id = self.launched(brand=brand)
            offer_id = offers.send(brand, campaign_id, self.cora.id).id
            db.session.commit()
            self.assert_escaped(self.page('/offers', self.cora), payload)
            self.assert_escaped(self.page('/offers/%d' % offer_id,
                                          self.cora), payload)
            self.assert_escaped(self.page('/inbox', self.cora), payload)

    def test_the_text_of_a_campaign_is_escaped_wherever_it_is_shown(self):
        for payload in self.PAYLOADS:
            draft_id = self.draft(name=payload, brief=payload,
                                  required_words=[payload])
            self.assert_escaped(self.page(
                '/brand/campaigns/%d/edit' % draft_id, self.brand), payload)
            campaign_id = self.launched(name=payload, brief=payload,
                                        required_words=[payload])
            offer_id = self.accepted(campaign_id)
            for url, user in (
                    ('/brand', self.brand),
                    ('/brand/campaigns/%d' % campaign_id, self.brand),
                    ('/brand/creators?campaign=%d' % campaign_id, self.brand),
                    ('/offers', self.cora),
                    ('/offers/%d' % offer_id, self.cora),
                    ('/inbox', self.cora)):
                self.assert_escaped(self.page(url, user), payload)
            self.in_review(offer_id, 'Try ' + payload)
            self.assert_escaped(self.page('/admin/sponsor-review', self.root),
                                payload)

    def test_the_form_to_make_a_campaign_gives_back_what_was_typed_as_text(
            self):
        for payload in self.PAYLOADS:
            response = self.send(
                'post', '/brand/campaigns', self.brand,
                **self.campaign_form(name=payload, brief=payload,
                                     required_words=payload, budget='1'))
            self.assertEqual(response.status_code, 400)
            self.assert_escaped(response.get_data(as_text=True), payload)

    def test_what_a_creator_writes_is_escaped_for_the_admin_and_the_brand(
            self):
        for payload in self.PAYLOADS:
            campaign_id = self.launched()
            offer_id = self.accepted(campaign_id)
            body = 'shoes ' + payload
            self.in_review(offer_id, body)
            self.assert_escaped(self.page('/admin/sponsor-review', self.root),
                                body)
            review.decide(self.root, offer_id, True)
            db.session.commit()
            base = '/brand/campaigns/%d' % campaign_id
            self.assert_escaped(self.page(base, self.brand), body)
            html = self.posted('/brand/offers/%d/changes' % offer_id,
                               self.brand, note=payload)
            self.assert_escaped(html, payload)
            html = self.page('/offers/%d' % offer_id, self.cora)
            self.assert_escaped(html, payload)
            self.assertIn('The brand asked for changes: ' + str(
                escape(payload)), html)

    def test_a_sponsored_post_shows_its_text_as_text(self):
        for payload in self.PAYLOADS:
            campaign_id = self.launched()
            offer_id = self.accepted(campaign_id)
            self.submitted(offer_id, 'shoes ' + payload)
            self.posted('/brand/offers/%d/approve' % offer_id, self.brand)
            post_id = self.offer(offer_id).post_id
            html = self.page('/post/%d' % post_id, self.plain)
            self.assert_escaped(html, payload, exact=False)
            self.assertIn('&lt;', html)
            self.assertIn('Sponsored by @brandy', html)


class ScopeTests(WebCase):
    def test_a_brand_cannot_send_an_offer_for_another_brands_campaign(self):
        rival_campaign = self.launched(brand=self.rival)
        html = self.posted('/brand/offers', self.brand,
                           campaign_id=rival_campaign,
                           creator_id=self.cora.id)
        self.assertIn('Campaign not found.', html)
        self.assertEqual(self.count(Offer), 0)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Notice)
            .where(Notice.kind == 'offer_received')), 0)
        self.assertEqual(self.campaign(rival_campaign).status, 'running')
        own = self.launched()
        html = self.page('/brand/creators?campaign=%d' % rival_campaign,
                         self.brand)
        self.assertIn('<option value="%d" selected>' % own, html)
        self.assertNotIn('<option value="%d"' % rival_campaign, html)

    def test_an_offer_goes_only_to_an_opted_in_creator(self):
        campaign_id = self.launched()
        for creator_id in (self.plain.id, self.brand.id, 99999):
            html = self.posted('/brand/offers', self.brand,
                               campaign_id=campaign_id,
                               creator_id=creator_id)
            self.assertIn('Creator not found.', html, creator_id)
        self.assertEqual(self.count(Offer), 0)

    def test_a_creator_sees_only_their_own_offers_and_no_budget(self):
        campaign_id = self.launched(budget_cents=31234,
                                    daily_cap_cents=4321)
        mine = self.sent(campaign_id, self.cora)
        theirs = self.sent(campaign_id, self.dan)
        for page, shown in (('/offers', 'offer-%d' % mine),
                            ('/offers/%d' % mine, 'offer-terms-%d' % mine)):
            html = self.page(page, self.cora)
            self.assertIn('data-testid="%s"' % shown, html)
            self.assertNotIn('data-testid="offer-%d"' % theirs, html)
            self.assertNotIn('data-testid="offer-terms-%d"' % theirs, html)
            for text in ('312.34', '43.21', 'total budget', 'daily cap'):
                self.assertNotIn(text, html.lower(), (page, text))
        html = self.page('/offers', self.dan)
        self.assertIn('data-testid="offer-%d"' % theirs, html)
        self.assertNotIn('data-testid="offer-%d"' % mine, html)
        self.assertEqual(
            self.send('get', '/offers/%d' % theirs, self.cora).status_code,
            404)

    def test_the_brand_sees_the_budget_the_creator_does_not(self):
        campaign_id = self.launched(budget_cents=31234)
        html = self.page('/brand/campaigns/%d' % campaign_id, self.brand)
        self.assertIn('$312.34', html)


class PagingTests(WebCase):
    def link(self, html, label):
        match = re.search(
            r'<a class="page-link" href="([^"]*)">\s*'
            r'(?:<span[^>]*>[^<]*</span>)?\s*%s' % label, html)
        return urlsplit(unescape(match.group(1))) if match else None

    def test_a_list_page_ignores_query_keys_url_for_would_read(self):
        self.app.config['POSTS_PER_PAGE'] = 1
        self.launched()
        for query in ('_scheme=https', '_anchor=a&_anchor=b', '_external=1',
                      '_method=POST', 'x=1&y=2', 'page=1&_scheme=https'):
            html = self.page('/brand/creators?' + query, self.brand)
            link = self.link(html, 'Older creators')
            self.assertIsNotNone(link, query)
            self.assertEqual((link.path, parse_qs(link.query)),
                             ('/brand/creators', {'page': ['2']}), query)

    def test_a_list_page_keeps_its_own_keys_from_page_to_page(self):
        self.app.config['POSTS_PER_PAGE'] = 1
        campaign_id = self.launched()
        html = self.page(
            '/brand/creators?topic=fashion&topic=music&campaign=%d&x=1'
            % campaign_id, self.brand)
        link = self.link(html, 'Older creators')
        self.assertEqual(
            parse_qs(link.query),
            {'topic': ['fashion', 'music'], 'campaign': [str(campaign_id)],
             'page': ['2']})
        html = self.page(link.path + '?' + link.query, self.brand)
        link = self.link(html, 'Newer creators')
        self.assertEqual(parse_qs(link.query)['page'], ['1'])

    def test_every_list_page_answers_odd_keys(self):
        self.app.config['POSTS_PER_PAGE'] = 1
        for _number in range(2):
            self.in_review(self.accepted(self.launched()))
        for url, user in (('/brand', self.brand), ('/offers', self.cora),
                          ('/admin/sponsor-review', self.root),
                          ('/brand/creators', self.brand)):
            for query in ('_scheme=https', '_anchor=a&_anchor=b',
                          '_external=1'):
                self.page('%s?%s' % (url, query), user)

    def test_a_page_number_is_clamped(self):
        self.launched()
        for value in ('0', '-3', 'abc', '', '1.5'):
            html = self.page('/brand/creators?page=' + value, self.brand)
            self.assertIn('data-testid="creator-%d"' % self.cora.id, html,
                          value)
        for value in ('1000000', '1000001', '99999999999999999999999'):
            html = self.page('/brand/creators?page=' + value, self.brand)
            self.assertIn('data-testid="creators-empty"', html, value)
            link = self.link(html, 'Newer creators')
            self.assertEqual(parse_qs(link.query)['page'], ['999999'], value)

    def test_every_list_page_clamps_the_page_number(self):
        for url, user in (('/brand', self.brand), ('/offers', self.cora),
                          ('/admin/sponsor-review', self.root),
                          ('/brand/creators', self.brand)):
            for value in ('-1', '0', 'x', '99999999999999999999999'):
                self.page('%s?page=%s' % (url, value), user)


class CsrfTests(WebCase):
    """With the form tokens on, every POST of the sponsored pages refuses a
    request that carries none and changes nothing."""

    def setUp(self):
        super().setUp()
        self.campaign_id = self.launched()
        self.offer_id = self.sent(self.campaign_id, self.cora)
        self.draft_id = self.draft()
        for user in (self.plain, self.brand, self.root, self.cora):
            self.client_for(user)

    def posts(self):
        offer = '/brand/offers/%d/' % self.offer_id
        mine = '/offers/%d/' % self.offer_id
        review_url = '/admin/sponsor-review/%d/' % self.offer_id
        move = '/brand/campaigns/%d/' % self.draft_id
        return [
            ('main.brand_apply', '/brand/apply', self.plain,
             {'brand_name': 'Plainco'}),
            ('main.brand_topup', '/brand/topup', self.brand,
             {'amount': '10', 'card_number': GOOD_CARD, 'exp_month': '12',
              'exp_year': '2099', 'cvc': '123', 'key': 'csrf-key'}),
            ('main.admin_decide_brand',
             '/admin/brands/%d/approve' % self.plain.id, self.root, {}),
            ('main.admin_decide_brand',
             '/admin/brands/%d/reject' % self.plain.id, self.root, {}),
            ('main.campaign_create', '/brand/campaigns', self.brand,
             self.campaign_form(name='Created')),
            ('main.campaign_edit', move + 'edit', self.brand,
             self.campaign_form(name='Changed')),
            ('main.campaign_move', move + 'launch', self.brand, {}),
            ('main.campaign_move', move + 'pause', self.brand, {}),
            ('main.campaign_move', move + 'resume', self.brand, {}),
            ('main.campaign_move', move + 'cancel', self.brand, {}),
            ('main.offer_send', '/brand/offers', self.brand,
             {'campaign_id': self.campaign_id, 'creator_id': self.dan.id}),
            ('main.brand_offer_action', offer + 'approve', self.brand, {}),
            ('main.brand_offer_action', offer + 'changes', self.brand,
             {'note': 'Shorter'}),
            ('main.brand_offer_action', offer + 'withdraw', self.brand, {}),
            ('main.creator_offer_answer', mine + 'accept', self.cora, {}),
            ('main.creator_offer_answer', mine + 'decline', self.cora, {}),
            ('main.creator_offer_submit', mine + 'submit', self.cora,
             {'body': GOOD_POST}),
            ('main.admin_sponsor_decide', review_url + 'pass', self.root,
             {}),
            ('main.admin_sponsor_decide', review_url + 'reject', self.root,
             {}),
            ('main.settings_topics', '/settings/topics', self.plain,
             {'topics': ['fashion']}),
            ('main.settings_marketplace', '/settings/marketplace', self.cora,
             {'enabled': 'y', 'rate': '12'})]

    def snapshot(self):
        db.session.expire_all()
        return (
            [(c.id, c.name, c.status, c.budget_cents) for c in
             db.session.scalars(sa.select(Campaign).order_by(Campaign.id))],
            [(o.id, o.status, o.change_rounds) for o in
             db.session.scalars(sa.select(Offer).order_by(Offer.id))],
            [(u.id, u.brand_status, u.brand_name) for u in
             db.session.scalars(sa.select(User).order_by(User.id))],
            [(p.user_id, p.enabled, p.rate_cents) for p in
             db.session.scalars(sa.select(MarketplaceProfile)
                                .order_by(MarketplaceProfile.user_id))],
            budget.balance(self.brand), self.count(PaymentMethod),
            self.count(Payment), self.count(UserTopic),
            self.count(Notice), self.count(Post))

    def test_the_table_holds_every_post_route_of_the_pages(self):
        found = {rule.endpoint for rule in self.app.url_map.iter_rules()
                 if 'POST' in rule.methods
                 and self.app.view_functions[rule.endpoint].__module__
                 .startswith('app.main.sponsor_')}
        self.assertEqual(found, {endpoint for endpoint, *_ in self.posts()})

    def test_a_post_without_a_token_is_refused_and_changes_nothing(self):
        posts = self.posts()
        before = self.snapshot()
        self.app.config['WTF_CSRF_ENABLED'] = True
        for endpoint, url, user, data in posts:
            response = self.send('post', url, user, follow=True, **data)
            self.assertEqual(response.status_code, 400, url)
            html = response.get_data(as_text=True)
            self.assertIn('data-testid="csrf-error"', html, (endpoint, url))
            self.assertIn('The form has expired.', html, (endpoint, url))
        self.assertEqual(self.snapshot(), before)

    def test_a_post_with_a_token_goes_through(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        token = csrf_token_of(self.page('/settings/topics', self.plain))
        html = self.posted('/settings/topics', self.plain,
                           topics=['fashion'], csrf_token=token)
        self.assertIn('The topics you follow were saved.', html)
        self.assertNotIn('The form has expired.', html)
        self.assertEqual(sponsor_topics.user_topics(self.plain), ['fashion'])
        self.fund(self.brand, 20000)
        token = csrf_token_of(self.page('/brand', self.brand))
        html = self.posted(
            '/brand/campaigns/%d/launch' % self.draft_id, self.brand,
            csrf_token=token)
        self.assertIn('The campaign is running.', html)
        self.assertEqual(self.campaign(self.draft_id).status, 'running')

    def test_a_token_of_another_session_is_refused(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        token = csrf_token_of(self.page('/settings/topics', self.cora))
        response = self.send('post', '/settings/topics', self.plain,
                             follow=True, topics=['fashion'],
                             csrf_token=token)
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn('The form has expired.', html)
        self.assertEqual(self.count(UserTopic), 0)


class InboxQueryTests(WebCase):
    def selects(self, url, user):
        statements = []

        def count(connection, cursor, statement, parameters, context,
                  executemany):
            if statement.lstrip().upper().startswith('SELECT'):
                statements.append(statement)
        event.listen(db.engine, 'before_cursor_execute', count)
        try:
            html = self.page(url, user)
        finally:
            event.remove(db.engine, 'before_cursor_execute', count)
        return len(statements), html

    def test_the_inbox_reads_the_same_rows_for_one_offer_or_for_many(self):
        self.sent(self.launched())
        self.client_for(self.cora)
        self.page('/offers', self.cora)
        one, html = self.selects('/offers', self.cora)
        self.assertEqual(html.count('data-testid="offer-open-'), 1)
        for brand in (self.brand, self.rival, self.brand, self.rival):
            offers.send(brand, self.launched(brand=brand), self.cora.id)
            db.session.commit()
        many, html = self.selects('/offers', self.cora)
        self.assertEqual(html.count('data-testid="offer-open-'), 5)
        self.assertEqual(many, one)


class StaleListTests(WebCase):
    """A list that is out of date is a message on the page the person comes
    back to, not an error page."""

    def test_a_creator_who_opted_out_is_a_message_on_the_creators_page(self):
        campaign_id = self.launched()
        market.profile_of(self.cora).enabled = False
        db.session.commit()
        response = self.send('post', '/brand/offers', self.brand,
                             campaign_id=campaign_id,
                             creator_id=self.cora.id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/brand/creators', response.headers['Location'])
        html = self.posted('/brand/offers', self.brand,
                           campaign_id=campaign_id, creator_id=self.cora.id)
        self.assertIn('Creator not found.', html)
        self.assertIn('data-testid="creators-filter"', html)
        self.assertEqual(self.count(Offer), 0)

    def test_an_application_or_a_review_that_is_gone_is_a_message(self):
        html = self.posted('/admin/brands/99999/approve', self.root)
        self.assertIn('User not found.', html)
        self.assertIn('data-testid="application-empty"', html)
        html = self.posted('/admin/sponsor-review/99999/pass', self.root)
        self.assertIn('not found', html)
        self.assertIn('data-testid="review-empty"', html)

    def test_a_page_whose_own_id_is_not_there_is_still_a_404(self):
        for method, url, user in (
                ('get', '/brand/campaigns/99999', self.brand),
                ('post', '/brand/campaigns/99999/launch', self.brand),
                ('get', '/offers/99999', self.cora),
                ('post', '/offers/99999/accept', self.cora),
                ('post', '/brand/offers/99999/approve', self.brand)):
            self.assertEqual(self.send(method, url, user).status_code, 404,
                             url)


class NoticeLinkTests(WebCase):
    def urls(self, user, kind):
        return [json.loads(notice.data_json)['url'] for notice in
                db.session.scalars(sa.select(Notice).where(
                    Notice.user_id == user.id, Notice.kind == kind))]

    def test_the_notices_a_creator_gets_lead_to_the_offers_inbox(self):
        campaign_id = self.launched()
        offer_id = self.accepted(campaign_id)
        self.in_review(offer_id)
        review.decide(self.root, offer_id, False, 'Be kinder')
        db.session.commit()
        self.submitted(offer_id)
        offers.request_changes(self.brand, offer_id, 'Shorter')
        db.session.commit()
        self.submitted(offer_id)
        offers.approve(self.brand, offer_id)
        db.session.commit()
        for kind in ('offer_received', 'offer_returned',
                     'offer_changes_requested', 'offer_settled'):
            urls = self.urls(self.cora, kind)
            self.assertTrue(urls, kind)
            self.assertEqual(set(urls), {'/offers'}, kind)

    def test_the_link_of_an_offer_received_opens_the_inbox(self):
        self.sent(self.launched())
        url = self.urls(self.cora, 'offer_received')[0]
        self.assertIn('data-testid="offer-list"', self.page(url, self.cora))


if __name__ == '__main__':
    unittest.main(verbosity=2)
