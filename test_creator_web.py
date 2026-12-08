#!/usr/bin/env python
from datetime import timedelta
import html as htmllib
import os
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db, gemini, usage
from app.analytics import hooks as analytics_hooks
from app.creator import (
    CreatorError, earnings, jobs, subscriptions, tiers, tips)
from app.main import subscription_routes, tip_routes
from app.models import (
    Article, Payment, PaymentMethod, Post, Subscription, Tier, Tip, User)
from app.moderation import utcnow
from app.payments import cards
from config import Config

OK_CARD = '4242 4242 4242 4242'
DECLINED_CARD = '4000 0000 0000 0002'
RENEWAL_CARD = '4000 0000 0000 0341'
CVC = '123'
TOO_BIG = 2 ** 63
ALERT = re.compile(r'<div class="alert alert-info" role="alert">(.*?)</div>',
                   re.DOTALL)
FORMS = re.compile(
    r'<form\b[^>]*data-testid="(?:tier-form|subscribe-form|retry-form|'
    r'tip-form)[^"]*"[^>]*>.*?</form>', re.DOTALL)
CONTROL = re.compile(r'<(?:input|select|textarea)\b([^>]*)>')


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = None


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


def card_fields(number=OK_CARD):
    """The new-card fields of a payment form."""
    return {'card_number': number, 'exp_month': '12',
            'exp_year': str(utcnow().year + 2), 'cvc': CVC}


def alerts(page):
    """The messages shown above a page, as text."""
    return [htmllib.unescape(message.strip())
            for message in ALERT.findall(page)]


def unlabelled(page):
    """The controls of the payment and tier forms on `page` that have no
    <label for> tied to their id."""
    labelled = set(re.findall(r'<label\b[^>]*\bfor="([^"]+)"', page))
    missing = []
    for form in FORMS.findall(page):
        for attributes in CONTROL.findall(form):
            kind = re.search(r'\btype="([^"]+)"', attributes)
            if kind and kind.group(1) in ('hidden', 'submit', 'button'):
                continue
            ident = re.search(r'\bid="([^"]+)"', attributes)
            if ident is None or ident.group(1) not in labelled:
                missing.append(attributes.strip()[:80])
    return missing


class WebCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
        self.cora = self.make_user('cora', is_creator=True)
        self.dana = self.make_user('dana', is_creator=True)
        self.fan = self.make_user('fan')
        self.other = self.make_user('other')
        self.gold = self.add_tier(self.cora, 'Gold', 5)
        self.post = self.add_post(self.cora, 'a post from cora')
        self.clients = {}

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_user(self, username, **fields):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com',
                        **fields)
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            return user.id

    def add_post(self, user_id, body, **fields):
        with self.app.app_context():
            post = Post(body=body, user_id=user_id, language='en', **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def add_tier(self, creator_id, name, price, **fields):
        with self.app.app_context():
            tier = tiers.create_tier(db.session.get(User, creator_id), name,
                                     price, **fields)
            return tier.id

    def add_card(self, user_id, number=OK_CARD):
        with self.app.app_context():
            card = cards.add_card(db.session.get(User, user_id), number, 12,
                                  utcnow().year + 2, CVC)
            db.session.commit()
            return card.token

    def subscribe(self, subscriber_id, creator_id, tier_id, number=OK_CARD):
        token = self.add_card(subscriber_id, number)
        with self.app.app_context():
            return subscriptions.subscribe(
                db.session.get(User, subscriber_id), creator_id, tier_id,
                token).id

    def subscribe_data(self, tier_id, number=OK_CARD, **fields):
        """The fields of the subscribe form: the tier, the price the page
        shows for it, and a new card unless `number` is None."""
        with self.app.app_context():
            price = tiers.price_for_new_subscriber(
                db.session.get(Tier, tier_id), utcnow())
        data = {} if number is None else card_fields(number)
        data.update({'tier_id': str(tier_id),
                     'price_%d' % tier_id: str(price)})
        data.update(fields)
        return data

    def change_data(self, tier_id, **fields):
        """The fields of the change tier form: the tier and the monthly price
        the page shows for it."""
        with self.app.app_context():
            price = tiers.price_for_new_subscriber(
                db.session.get(Tier, tier_id), utcnow())
        data = {'tier_id': str(tier_id), 'price_%d' % tier_id: str(price)}
        data.update(fields)
        return data

    def edit_price_in_the_open_transaction(self, tier_id, cents):
        """Change what a new subscriber pays inside the transaction of the
        request that is running, the way an edit that committed a moment
        earlier would show: the Tier the request has already loaded stays as
        it was, and only a read that goes back to the database sees it."""
        db.session.execute(
            sa.update(Tier.__table__).where(Tier.id == tier_id)
            .values(pending_price_cents=cents,
                    pending_from=utcnow() - timedelta(days=1)))

    def set_new_price(self, tier_id, cents):
        """Make `cents` what someone who subscribes to the tier pays now."""
        with self.app.app_context():
            tier = db.session.get(Tier, tier_id)
            tier.pending_price_cents = cents
            tier.pending_from = utcnow() - timedelta(days=1)
            db.session.commit()

    def make_past_due(self, subscriber_id, creator_id, tier_id):
        """A subscription whose first renewal was declined."""
        sub_id = self.subscribe(subscriber_id, creator_id, tier_id,
                                RENEWAL_CARD)
        with self.app.app_context():
            sub = db.session.get(Subscription, sub_id)
            due = sub.current_period_end + timedelta(hours=1)
            self.assertEqual(jobs.renewals_job(due)['past_due'], 1)
            self.assertEqual(db.session.get(Subscription, sub_id).status,
                             'past_due')
        return sub_id

    def tip(self, tipper_id, post_id, amount=5, key='key-1'):
        token = self.add_card(tipper_id)
        with self.app.app_context():
            tip, _ = tips.tip_post(
                db.session.get(User, tipper_id), db.session.get(Post, post_id),
                amount, card_token=token, key=key)
            return tip.id, tip.payment_id

    def client_for(self, username):
        if username not in self.clients:
            client = self.app.test_client()
            response = client.post('/auth/login', data={
                'username': username, 'password': 'cat'})
            self.assertEqual(response.status_code, 302, username)
            self.clients[username] = client
        return self.clients[username]

    def page(self, username, url):
        response = self.client_for(username).get(url)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def send(self, username, url, data=None, **kwargs):
        """POST as `username` and follow the redirect to the page that
        answers."""
        return self.client_for(username).post(
            url, data=data, follow_redirects=True, **kwargs)

    def messages(self, username, url, data=None):
        response = self.send(username, url, data)
        self.assertEqual(response.status_code, 200, url)
        return alerts(response.get_data(as_text=True))

    def count(self, model, *conditions):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model)
                .where(*conditions))

    def row(self, model, row_id):
        with self.app.app_context():
            row = db.session.get(model, row_id)
            db.session.expunge(row)
            return row

    def user_row(self, user_id):
        return self.row(User, user_id)


class AnonymousTests(WebCase):
    def test_every_page_asks_to_sign_in(self):
        client = self.app.test_client()
        for url in ('/creator', '/subscriptions', '/earnings',
                    '/earnings.csv', '/user/cora/subscribe'):
            response = client.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn('/auth/login', response.headers['Location'], url)

    def test_every_form_asks_to_sign_in(self):
        client = self.app.test_client()
        for url in ('/creator/mode', '/creator/tiers',
                    '/creator/tiers/%d' % self.gold,
                    '/creator/tiers/%d/delete' % self.gold,
                    '/creator/tiers/help', '/user/cora/subscribe',
                    '/subscriptions/1/cancel', '/subscriptions/1/tier',
                    '/subscriptions/1/retry',
                    '/post/%d/tip' % self.post, '/payments/1/refund'):
            response = client.post(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn('/auth/login', response.headers['Location'], url)
        self.assertEqual(self.count(Tip), 0)


class CreatorModeTests(WebCase):
    def test_the_page_asks_for_the_terms_before_the_mode_is_on(self):
        page = self.page('fan', '/creator')
        self.assertIn('data-testid="creator-terms"', page)
        self.assertIn('data-testid="creator-terms-accept"', page)
        self.assertIn('for="creator-terms-accept"', page)
        self.assertIn('data-testid="creator-turn-on"', page)
        self.assertNotIn('data-testid="tier-form-new"', page)

    def test_the_mode_does_not_turn_on_without_the_terms(self):
        messages = self.messages('fan', '/creator/mode', {'mode': 'on'})
        self.assertIn('Accept the creator terms to turn on Creator mode.',
                      messages)
        user = self.user_row(self.fan)
        self.assertFalse(user.is_creator)
        self.assertIsNone(user.creator_terms_at)

    def test_accepting_the_terms_turns_the_mode_on(self):
        messages = self.messages(
            'fan', '/creator/mode', {'mode': 'on', 'accept_terms': '1'})
        self.assertIn('Creator mode is on.', messages)
        user = self.user_row(self.fan)
        self.assertTrue(user.is_creator)
        self.assertIsNotNone(user.creator_terms_at)
        page = self.page('fan', '/creator')
        self.assertIn('data-testid="creator-status"', page)
        self.assertIn('data-testid="tiers-empty"', page)
        self.assertIn('data-testid="tier-form-new"', page)
        self.assertIn('data-testid="creator-turn-off"', page)

    def test_turning_it_off_keeps_the_terms_and_back_on_needs_no_checkbox(
            self):
        self.send('fan', '/creator/mode',
                  {'mode': 'on', 'accept_terms': '1'})
        messages = self.messages('fan', '/creator/mode', {'mode': 'off'})
        self.assertIn('Creator mode is off. Your tiers and subscriptions '
                      'stay as they are.', messages)
        self.assertFalse(self.user_row(self.fan).is_creator)
        page = self.page('fan', '/creator')
        self.assertNotIn('creator-terms-accept', page)
        self.assertIn('You accepted the creator terms on', page)
        self.send('fan', '/creator/mode', {'mode': 'on'})
        self.assertTrue(self.user_row(self.fan).is_creator)

    def test_a_form_that_names_no_mode_changes_nothing(self):
        for data in ({}, {'mode': 'maybe'}):
            messages = self.messages('fan', '/creator/mode', data)
            self.assertIn(
                'Choose whether to turn Creator mode on or off.', messages)
        self.assertFalse(self.user_row(self.fan).is_creator)

    def test_the_page_links_the_creator_tools(self):
        page = self.page('cora', '/creator')
        for name in ('creator-earnings-link', 'creator-subscriptions-link',
                     'creator-analytics-link'):
            self.assertIn('data-testid="%s"' % name, page)


class CsrfTests(WebCase):
    config = CsrfConfig

    def client_for(self, username):
        if username not in self.clients:
            user_id = self.user_ids[username]
            client = self.app.test_client()
            with client.session_transaction() as session:
                session['_user_id'] = str(user_id)
                session['_fresh'] = True
            self.clients[username] = client
        return self.clients[username]

    def setUp(self):
        super().setUp()
        self.user_ids = {'fan': self.fan, 'cora': self.cora,
                         'dana': self.dana}

    def token_of(self, username):
        """The token a creator's page hands to the tier help script."""
        page = self.page(username, '/creator')
        return re.search(r'data-csrf-token="([^"]+)"', page).group(1)

    def test_a_form_carries_a_token_and_one_without_is_refused(self):
        page = self.page('fan', '/creator')
        self.assertIn('name="csrf_token"', page)
        response = self.send(
            'fan', '/creator/mode', {'mode': 'on', 'accept_terms': '1'})
        self.assertEqual(response.status_code, 400)
        body = response.get_data(as_text=True)
        self.assertIn('data-testid="csrf-error"', body)
        self.assertIn('The form has expired. Reload the page and try again.',
                      body)
        self.assertFalse(self.user_row(self.fan).is_creator)

    def test_a_payment_form_without_a_token_charges_nothing(self):
        data = dict(card_fields(), tier_id=str(self.gold))
        response = self.send('fan', '/user/cora/subscribe', data)
        self.assertEqual(response.status_code, 400)
        body = response.get_data(as_text=True)
        self.assertIn('data-testid="csrf-error"', body)
        self.assertIn('The form has expired. Reload the page and try again.',
                      body)
        self.assertEqual(self.count(Subscription), 0)
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_the_tier_help_needs_the_token_of_the_page(self):
        url = '/creator/tiers/help'
        answer = {'name': 'Inner circle', 'description': 'Behind the scenes'}
        token = self.token_of('cora')
        others = self.token_of('dana')
        client = self.client_for('cora')
        with mock.patch.object(gemini, 'gemini_enabled', return_value=True), \
                mock.patch.object(gemini, 'generate_json',
                                  return_value=answer) as generate:
            refused = [
                client.post(url, json={'perks': ['badge']}),
                client.post(url, json={'perks': ['badge']},
                            headers={'X-CSRFToken': 'forged'}),
                client.post(url, json={'perks': ['badge']},
                            headers={'X-CSRFToken': others})]
            for response in refused:
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.get_json(),
                    {'error': 'The form has expired. Reload the page and '
                              'try again.', 'reload': True})
            generate.assert_not_called()
            response = client.post(url, json={'perks': ['badge']},
                                   headers={'X-CSRFToken': token})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(), answer)
            generate.assert_called_once()


class TierEditorTests(WebCase):
    def tier_row(self, tier_id):
        return self.row(Tier, tier_id)

    def test_the_page_lists_each_tier_by_its_id(self):
        page = self.page('cora', '/creator')
        self.assertIn('data-testid="tier-%d"' % self.gold, page)
        self.assertIn('data-testid="tier-form-%d"' % self.gold, page)
        self.assertIn('data-testid="tier-form-new"', page)
        self.assertEqual(unlabelled(page), [])
        self.assertIn('src="/static/tiers.js"', page)
        response = self.client_for('cora').get('/static/tiers.js')
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_a_tier_is_added_with_its_perks(self):
        messages = self.messages('cora', '/creator/tiers', {
            'name': 'Platinum', 'price': '10',
            'description': 'Everything', 'perks': ['subscriber_posts',
                                                  'badge']})
        self.assertIn('The tier was added.', messages)
        with self.app.app_context():
            tier = db.session.scalar(
                sa.select(Tier).where(Tier.name == 'Platinum'))
            tier_id = tier.id
            self.assertEqual(tier.price_cents, 1000)
            self.assertEqual(tier.description, 'Everything')
            self.assertEqual(tiers.tier_perks(tier),
                             ['subscriber_posts', 'badge'])
        page = self.page('cora', '/creator')
        self.assertIn('data-testid="tier-%d"' % tier_id, page)
        self.assertEqual(page.count('value="badge" checked'), 1)

    def test_the_fourth_tier_is_refused_and_the_form_is_gone(self):
        self.add_tier(self.cora, 'Silver', 8)
        self.add_tier(self.cora, 'Bronze', 3)
        page = self.page('cora', '/creator')
        self.assertIn('data-testid="tiers-full"', page)
        self.assertNotIn('data-testid="tier-form-new"', page)
        messages = self.messages(
            'cora', '/creator/tiers', {'name': 'Extra', 'price': '9'})
        self.assertIn('You can have at most 3 tiers.', messages)
        self.assertEqual(self.count(Tier), 3)

    def test_a_price_that_is_not_whole_dollars_is_refused(self):
        whole = 'The price must be a whole number of dollars.'
        in_range = 'The price must be from 1 to 100 dollars.'
        for price, message in (
                ('5.5', whole), ('five', whole), ('', whole), ('1e3', whole),
                ('-5', whole), ('NaN', whole), ('1,000', whole),
                ('0', in_range), ('101', in_range)):
            messages = self.messages(
                'cora', '/creator/tiers', {'name': 'Odd', 'price': price})
            self.assertIn(message, messages, price)
            self.assertNotIn('The tier was added.', messages, price)
        self.assertEqual(self.count(Tier), 1)

    def test_a_tier_is_saved_with_every_field(self):
        messages = self.messages('cora', '/creator/tiers/%d' % self.gold, {
            'name': 'Golden', 'price': '6', 'description': 'More',
            'perks': ['dms_open']})
        self.assertIn('The tier was saved.', messages)
        tier = self.tier_row(self.gold)
        self.assertEqual((tier.name, tier.price_cents, tier.description),
                         ('Golden', 600, 'More'))
        with self.app.app_context():
            self.assertEqual(
                tiers.tier_perks(db.session.get(Tier, self.gold)),
                ['dms_open'])

    def test_a_pending_price_fills_the_form_and_survives_a_save(self):
        self.subscribe(self.fan, self.cora, self.gold)
        url = '/creator/tiers/%d' % self.gold
        self.send('cora', url, {'name': 'Gold', 'price': '8'})
        tier = self.tier_row(self.gold)
        self.assertEqual((tier.price_cents, tier.pending_price_cents),
                         (500, 800))
        page = self.page('cora', '/creator')
        note = re.search(
            r'data-testid="tier-pending-%d">(.*?)</div>' % self.gold, page)
        self.assertIsNotNone(note)
        self.assertIn('$5.00', note.group(1))
        self.assertIn('$8.00', note.group(1))
        self.assertIn('value="8" required data-testid="tier-price-%d"'
                      % self.gold, page)
        self.send('cora', url, {'name': 'Gold', 'price': '8',
                                'description': 'A new description'})
        tier = self.tier_row(self.gold)
        self.assertEqual((tier.pending_price_cents, tier.description),
                         (800, 'A new description'))

    def test_a_form_sent_twice_adds_one_tier(self):
        data = {'name': 'Platinum', 'price': '10', 'description': 'All',
                'perks': ['badge']}
        self.assertEqual(self.messages('cora', '/creator/tiers', data),
                         ['The tier was added.'])
        self.assertEqual(self.messages('cora', '/creator/tiers', data),
                         ['That tier was already added.'])
        self.assertEqual(self.count(Tier, Tier.creator_id == self.cora), 2)
        messages = self.messages(
            'cora', '/creator/tiers', dict(data, price='20'))
        self.assertIn('You already have a tier with that name.', messages)
        self.assertEqual(self.count(Tier, Tier.creator_id == self.cora), 2)

    def test_a_form_sent_twice_at_the_cap_is_still_a_repeat(self):
        self.add_tier(self.cora, 'Silver', 8)
        data = {'name': 'Bronze', 'price': '3'}
        self.assertEqual(self.messages('cora', '/creator/tiers', data),
                         ['The tier was added.'])
        self.assertEqual(self.count(Tier), 3)
        self.assertEqual(self.messages('cora', '/creator/tiers', data),
                         ['That tier was already added.'])
        messages = self.messages(
            'cora', '/creator/tiers', {'name': 'Extra', 'price': '9'})
        self.assertEqual(messages, ['You can have at most 3 tiers.'])
        self.assertEqual(self.count(Tier), 3)

    def test_a_delete_sent_twice_says_it_was_already_done(self):
        silver = self.add_tier(self.cora, 'Silver', 8)
        url = '/creator/tiers/%d/delete' % silver
        self.assertEqual(self.messages('cora', url), ['The tier was deleted.'])
        self.assertEqual(
            self.messages('cora', url),
            ['You have no such tier. It may already have been deleted.'])
        self.assertEqual(self.count(Tier, Tier.id == self.gold), 1)

    def test_a_delete_of_no_tier_and_of_another_creators_is_answered_alike(
            self):
        url = '/creator/tiers/%d/delete'
        answers = [self.messages('dana', url % tier_id)
                   for tier_id in (99999, self.gold)]
        self.assertEqual(
            answers,
            [['You have no such tier. It may already have been deleted.']] * 2)
        self.assertEqual(self.tier_row(self.gold).name, 'Gold')

    def test_each_button_names_its_tier_and_each_form_sends_once(self):
        page = self.page('cora', '/creator')
        for label in ('Save tier Gold', 'Delete tier Gold',
                      'Help me write the name and description of Gold',
                      'Help me write the name and description of the new '
                      'tier'):
            self.assertIn('aria-label="%s"' % label, page)
        self.assertEqual(page.count('data-submit-once'), 4)
        self.assertIn('src="/static/submit_once.js"', page)

    def test_the_creator_mode_forms_send_once(self):
        for username in ('fan', 'cora'):
            page = self.page(username, '/creator')
            self.assertRegex(
                page, r'<form method="post" action="/creator/mode"[^>]*'
                r'data-submit-once>')
            self.assertEqual(page.count('src="/static/submit_once.js"'), 1,
                             username)

    def test_a_tier_name_is_escaped_everywhere_it_is_printed(self):
        hostile = ('<script>alert(1)</script>', '"><i>x</i>')
        ids = [self.add_tier(self.cora, name, 7 + number)
               for number, name in enumerate(hostile)]
        self.subscribe(self.fan, self.cora, ids[0])
        pages = [self.page('cora', '/creator'),
                 self.page('other', '/user/cora/subscribe'),
                 self.page('fan', '/subscriptions')]
        for page in pages:
            for name in hostile:
                self.assertNotIn(name, page)
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)
        self.assertIn(
            'aria-label="Delete tier &#34;&gt;&lt;i&gt;x&lt;/i&gt;"', pages[0])
        self.assertIn('&#34;&gt;&lt;i&gt;x&lt;/i&gt;', pages[1])

    def test_an_unused_tier_is_deleted_and_one_with_subscribers_is_not(self):
        silver = self.add_tier(self.cora, 'Silver', 8)
        messages = self.messages(
            'cora', '/creator/tiers/%d/delete' % silver)
        self.assertIn('The tier was deleted.', messages)
        self.assertEqual(self.count(Tier, Tier.id == silver), 0)
        self.subscribe(self.fan, self.cora, self.gold)
        messages = self.messages(
            'cora', '/creator/tiers/%d/delete' % self.gold)
        self.assertIn(
            'A tier with subscribers or posts cannot be deleted.', messages)
        self.assertEqual(self.count(Tier, Tier.id == self.gold), 1)

    def test_a_user_without_the_mode_is_sent_to_the_page_that_turns_it_on(
            self):
        client = self.client_for('fan')
        response = client.post('/creator/tiers', data={
            'name': 'Mine', 'price': '5'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/creator'))
        self.assertEqual(self.count(Tier, Tier.creator_id == self.fan), 0)
        messages = self.messages('fan', '/creator/tiers',
                                 {'name': 'Mine', 'price': '5'})
        self.assertIn('Turn on Creator mode to use this page.', messages)

    def test_another_creators_tier_and_oversize_ids_are_a_404(self):
        for tier_id, suffix in ((self.gold, ''), (TOO_BIG, ''), (0, ''),
                                (TOO_BIG, '/delete'), (0, '/delete')):
            response = self.client_for('dana').post(
                '/creator/tiers/%d%s' % (tier_id, suffix),
                data={'name': 'x', 'price': '5'})
            self.assertEqual(response.status_code, 404, (tier_id, suffix))
        self.assertEqual(self.tier_row(self.gold).name, 'Gold')


class TierHelpTests(WebCase):
    URL = '/creator/tiers/help'

    def test_without_a_key_it_says_so_and_a_tier_still_saves(self):
        response = self.client_for('cora').post(
            self.URL, json={'perks': ['badge']})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(),
                         {'error': 'Writing help unavailable'})
        messages = self.messages('cora', '/creator/tiers',
                                 {'name': 'By hand', 'price': '4'})
        self.assertIn('The tier was added.', messages)

    def test_the_answer_is_a_name_and_a_description_and_saves_nothing(self):
        answer = {'name': 'Inner circle', 'description': 'Behind the scenes',
                  'price': 99}
        with mock.patch.object(gemini, 'gemini_enabled', return_value=True), \
                mock.patch.object(gemini, 'generate_json',
                                  return_value=answer) as generate:
            response = self.client_for('cora').post(
                self.URL, json={'perks': ['badge'],
                                'bullets': ['early access']})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'name': 'Inner circle',
                          'description': 'Behind the scenes'})
        generate.assert_called_once()
        self.assertEqual(self.count(Tier), 1)

    def test_a_request_with_nothing_to_go_on_is_a_400(self):
        with mock.patch.object(gemini, 'gemini_enabled', return_value=True):
            response = self.client_for('cora').post(self.URL, json={})
        self.assertEqual(response.status_code, 400)
        self.assertIn('error', response.get_json())

    def test_a_body_that_is_not_json_is_a_400(self):
        response = self.client_for('cora').post(self.URL, data='perks')
        self.assertEqual(response.status_code, 400)

    def test_only_a_creator_may_ask(self):
        response = self.client_for('fan').post(
            self.URL, json={'perks': ['badge']})
        self.assertEqual(response.status_code, 403)
        self.assertIn('error', response.get_json())

    def test_each_tier_form_has_the_button_the_script_drives(self):
        page = self.page('cora', '/creator')
        for key in (self.gold, 'new'):
            self.assertIn('data-testid="tier-help-%s"' % key, page)
            self.assertIn('data-testid="tier-help-error-%s"' % key, page)
        self.assertIn('data-help-url="/creator/tiers/help"', page)
        self.assertIn('data-unavailable="Writing help unavailable"', page)
        self.assertIn('data-csrf-token=""', page)

    def test_the_script_sends_the_token_of_the_page(self):
        response = self.client_for('cora').get('/static/tiers.js')
        source = response.get_data(as_text=True)
        response.close()
        self.assertIn('dataset.csrfToken', source)
        self.assertIn("'X-CSRFToken'", source)


class SubscribePageTests(WebCase):
    def test_the_profile_of_a_creator_links_to_the_page(self):
        self.assertIn('data-testid="subscribe-link"',
                      self.page('fan', '/user/cora'))
        self.assertNotIn('data-testid="subscribe-link"',
                         self.page('cora', '/user/cora'))
        self.assertNotIn('data-testid="subscribe-link"',
                         self.page('cora', '/user/fan'))

    def test_the_page_offers_the_tiers_with_their_prices(self):
        silver = self.add_tier(self.cora, 'Silver', 8,
                               description='Extra posts',
                               perks=['subscriber_posts'])
        page = self.page('fan', '/user/cora/subscribe')
        for tier_id, price in ((self.gold, '$5.00'), (silver, '$8.00')):
            self.assertIn('data-testid="subscribe-tier-%d"' % tier_id, page)
            self.assertRegex(
                page, r'data-testid="subscribe-price-%d">%s a month<'
                % (tier_id, re.escape(price)))
            self.assertIn('for="subscribe-tier-input-%d"' % tier_id, page)
        self.assertIn('Extra posts', page)
        self.assertIn('Posts that only subscribers can read', page)
        self.assertEqual(unlabelled(page), [])
        self.assertNotIn('4242 4242', page)

    def test_the_tier_in_the_link_is_the_one_chosen(self):
        silver = self.add_tier(self.cora, 'Silver', 8)
        page = self.page('fan', '/user/cora/subscribe?tier=%d' % silver)
        self.assertRegex(
            page, r'value="%d" checked' % silver)
        self.assertNotRegex(page, r'value="%d" checked' % self.gold)
        page = self.page('fan', '/user/cora/subscribe?tier=junk')
        self.assertRegex(page, r'value="%d" checked' % self.gold)

    def test_a_creator_without_tiers_a_user_without_the_mode_and_own_page(
            self):
        self.assertIn('data-testid="subscribe-empty"',
                      self.page('fan', '/user/dana/subscribe'))
        self.assertIn('data-testid="subscribe-empty"',
                      self.page('cora', '/user/other/subscribe'))
        page = self.page('cora', '/user/cora/subscribe')
        self.assertIn('data-testid="subscribe-own-page"', page)
        self.assertNotIn('data-testid="subscribe-form"', page)

    def test_a_subscriber_is_pointed_at_the_subscription(self):
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        page = self.page('fan', '/user/cora/subscribe')
        self.assertIn('data-testid="subscribe-already"', page)
        self.assertIn('/subscriptions#subscription-%d' % sub_id, page)
        self.assertNotIn('data-testid="subscribe-form"', page)

    def test_an_unknown_user_is_a_404(self):
        response = self.client_for('fan').get('/user/nobody/subscribe')
        self.assertEqual(response.status_code, 404)

    def test_a_saved_card_is_offered(self):
        token = self.add_card(self.fan)
        page = self.page('fan', '/user/cora/subscribe')
        self.assertIn('value="%s"' % token, page)
        self.assertIn('Card ending 4242', page)
        self.assertEqual(unlabelled(page), [])


class SubscribeFormTests(WebCase):
    URL = '/user/cora/subscribe'

    def nothing_was_created(self):
        self.assertEqual(self.count(Subscription), 0)
        self.assertEqual(self.count(Payment), 0)
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_a_new_card_subscribes_and_is_kept_as_its_last_four(self):
        response = self.send('fan', self.URL, self.subscribe_data(self.gold))
        page = response.get_data(as_text=True)
        self.assertIn('You are subscribed to cora.', alerts(page))
        with self.app.app_context():
            sub = db.session.scalar(sa.select(Subscription))
            sub_id = sub.id
            self.assertEqual((sub.status, sub.price_cents, sub.tier_id,
                              sub.subscriber_id),
                             ('active', 500, self.gold, self.fan))
        self.assertIn('data-testid="subscription-%d"' % sub_id, page)
        self.assertIn('card ending 4242', page)
        with self.app.app_context():
            card = db.session.scalar(sa.select(PaymentMethod))
            self.assertEqual(card.last4, '4242')
            self.assertEqual(db.session.scalar(
                sa.select(Payment.amount_cents)), 500)
        self.assertNotIn('4242424242424242', page)

    def test_a_price_that_changed_since_the_page_was_drawn_charges_nothing(
            self):
        shown = self.page('fan', self.URL)
        self.assertIn('name="price_%d" value="500"' % self.gold, shown)
        self.set_new_price(self.gold, 1000)
        stale = self.subscribe_data(
            self.gold, **{'price_%d' % self.gold: '500'})
        messages = self.messages('fan', self.URL, stale)
        self.assertEqual(
            messages, ['The price of Gold is now $10.00 a month. Check it '
                       'and try again.'])
        self.nothing_was_created()
        page = self.page('fan', self.URL)
        self.assertIn('name="price_%d" value="1000"' % self.gold, page)
        self.assertRegex(page, r'data-testid="subscribe-price-%d">\$10\.00 a '
                         r'month<' % self.gold)
        messages = self.messages('fan', self.URL,
                                 self.subscribe_data(self.gold))
        self.assertIn('You are subscribed to cora.', messages)
        with self.app.app_context():
            self.assertEqual(db.session.scalar(
                sa.select(Subscription.price_cents)), 1000)
            self.assertEqual(db.session.scalar(
                sa.select(Payment.amount_cents)), 1000)

    def test_a_price_edit_between_the_check_and_the_charge_charges_nothing(
            self):
        real = subscription_routes.card_token_from_form

        def edit_then_read(user):
            self.edit_price_in_the_open_transaction(self.gold, 1000)
            return real(user)

        with mock.patch.object(subscription_routes, 'card_token_from_form',
                               side_effect=edit_then_read):
            messages = self.messages('fan', self.URL,
                                     self.subscribe_data(self.gold))
        self.assertEqual(
            messages, ['The price of Gold is now $10.00 a month. Check it '
                       'and try again.'])
        self.nothing_was_created()

    def test_a_form_without_a_usable_price_charges_nothing(self):
        field = 'price_%d' % self.gold
        missing = self.subscribe_data(self.gold)
        del missing[field]
        for data in (missing,
                     self.subscribe_data(self.gold, **{field: ''}),
                     self.subscribe_data(self.gold, **{field: 'cheap'}),
                     self.subscribe_data(self.gold, **{field: '5.00'})):
            messages = self.messages('fan', self.URL, data)
            self.assertEqual(
                messages, ['The price of Gold is now $5.00 a month. Check it '
                           'and try again.'])
        self.nothing_was_created()

    def test_a_saved_card_subscribes_without_adding_a_card(self):
        token = self.add_card(self.fan)
        messages = self.messages('fan', self.URL, self.subscribe_data(
            self.gold, number=None, card_token=token))
        self.assertIn('You are subscribed to cora.', messages)
        self.assertEqual(self.count(PaymentMethod), 1)
        self.assertEqual(self.count(Subscription), 1)

    def test_a_card_typed_in_wins_over_the_saved_one(self):
        token = self.add_card(self.fan)
        self.send('fan', self.URL, self.subscribe_data(
            self.gold, card_token=token))
        self.assertEqual(self.count(PaymentMethod), 2)

    def test_a_declined_card_shows_a_message_and_creates_nothing(self):
        response = self.send('fan', self.URL, self.subscribe_data(
            self.gold, number=DECLINED_CARD))
        page = response.get_data(as_text=True)
        self.assertIn('Your card was declined.', alerts(page))
        self.assertIn('data-testid="subscribe-form"', page)
        self.nothing_was_created()
        self.assertNotIn('4000000000000002', page.replace(' ', ''))

    def test_a_number_the_provider_does_not_know_creates_nothing(self):
        for number, message in (
                ('4111 1111 1111 1111', 'That card number is not accepted. '
                 'Use one of the test cards.'),
                ('abcd', 'Enter a valid card number.'),
                ('12', 'Enter a valid card number.')):
            messages = self.messages('fan', self.URL, self.subscribe_data(
                self.gold, number=number))
            self.assertIn(message, messages, number)
        self.nothing_was_created()

    def test_an_expired_card_creates_nothing(self):
        data = self.subscribe_data(self.gold, exp_year='2020')
        messages = self.messages('fan', self.URL, data)
        self.assertIn('That card has expired.', messages)
        self.nothing_was_created()

    def test_no_tier_or_no_card_creates_nothing(self):
        messages = self.messages('fan', self.URL, card_fields())
        self.assertIn('Choose a tier.', messages)
        messages = self.messages('fan', self.URL, self.subscribe_data(
            self.gold, number=None))
        self.assertIn('Choose a saved card or enter a new one.', messages)
        self.nothing_was_created()

    def test_a_second_subscription_to_the_same_creator_is_refused(self):
        self.send('fan', self.URL, self.subscribe_data(self.gold))
        messages = self.messages('fan', self.URL, self.subscribe_data(
            self.gold))
        self.assertIn('You already subscribe to this creator.', messages)
        self.assertEqual(self.count(Subscription), 1)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_a_creator_cannot_subscribe_to_themselves(self):
        messages = self.messages('cora', self.URL, self.subscribe_data(
            self.gold))
        self.assertIn('You cannot subscribe to yourself.', messages)
        self.nothing_was_created()

    def test_another_creators_tier_and_oversize_ids_are_a_404(self):
        dana_tier = self.add_tier(self.dana, 'Dana tier', 4)
        client = self.client_for('fan')
        for tier_id in (dana_tier, TOO_BIG, 0, 99999):
            response = client.post(self.URL, data=dict(
                card_fields(), tier_id=str(tier_id)))
            self.assertEqual(response.status_code, 404, tier_id)
        self.nothing_was_created()

    def test_a_user_that_is_not_a_creator_cannot_be_subscribed_to(self):
        response = self.client_for('fan').post(
            '/user/other/subscribe', data=dict(
                card_fields(), tier_id=str(self.gold)))
        self.assertEqual(response.status_code, 404)
        self.nothing_was_created()


class SubscriptionsPageTests(WebCase):
    def test_a_user_with_none_sees_what_to_do(self):
        page = self.page('fan', '/subscriptions')
        self.assertIn('data-testid="subscriptions-empty"', page)

    def test_an_active_subscription_shows_its_controls(self):
        silver = self.add_tier(self.cora, 'Silver', 8)
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        page = self.page('fan', '/subscriptions')
        block = re.search(
            r'<section[^>]*data-testid="subscription-%d".*?</section>'
            % sub_id, page, re.DOTALL).group(0)
        self.assertIn('data-status="active"', block)
        self.assertRegex(
            block, r'data-testid="subscription-status-%d">Active\. Renews '
            r'on \d{4}-\d\d-\d\d\.<' % sub_id)
        self.assertIn('$5.00 a month', block)
        self.assertIn('data-testid="change-tier-select-%d"' % sub_id, block)
        self.assertIn('value="%d"' % silver, block)
        self.assertNotIn('value="%d"' % self.gold, block)
        self.assertIn('data-testid="cancel-%d"' % sub_id, block)
        self.assertIn('for="change-tier-%d"' % sub_id, block)

    def test_blocks_are_keyed_to_their_subscription_not_their_place(self):
        dana_tier = self.add_tier(self.dana, 'Dana tier', 4)
        first = self.subscribe(self.fan, self.cora, self.gold)
        second = self.subscribe(self.fan, self.dana, dana_tier)
        page = self.page('fan', '/subscriptions')
        ids = re.findall(r'data-testid="subscription-(\d+)"', page)
        self.assertEqual(ids, [str(second), str(first)])
        dana_block = re.search(
            r'data-testid="subscription-%d".*?</section>' % second, page,
            re.DOTALL).group(0)
        self.assertIn('dana', dana_block)
        self.assertNotIn('cora', dana_block)

    def test_cancelling_ends_it_at_the_end_of_the_period(self):
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        response = self.send('fan', '/subscriptions/%d/cancel' % sub_id)
        page = response.get_data(as_text=True)
        self.assertTrue(any(
            message.startswith('Your subscription will end on ')
            for message in alerts(page)))
        sub = self.row(Subscription, sub_id)
        self.assertEqual((sub.status, sub.cancel_at_period_end),
                         ('active', True))
        self.assertIn('data-status="cancel_at_period_end"', page)
        self.assertRegex(
            page, r'data-testid="subscription-status-%d">Ending\. You keep '
            r'access until' % sub_id)
        self.assertNotIn('data-testid="cancel-%d"' % sub_id, page)
        self.assertNotIn('data-testid="change-tier-select-%d"' % sub_id, page)
        messages = self.messages('fan', '/subscriptions/%d/cancel' % sub_id)
        self.assertEqual(messages,
                         ['That subscription was already cancelled.'])
        self.assertEqual(self.count(Subscription), 1)

    def test_a_dearer_tier_starts_now_and_a_cheaper_one_at_the_renewal(self):
        platinum = self.add_tier(self.cora, 'Platinum', 10)
        bronze = self.add_tier(self.cora, 'Bronze', 3)
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        url = '/subscriptions/%d/tier' % sub_id
        messages = self.messages('fan', url, self.change_data(platinum))
        self.assertIn('You are now on Platinum.', messages)
        self.assertEqual(self.row(Subscription, sub_id).tier_id, platinum)
        messages = self.messages('fan', url, self.change_data(bronze))
        self.assertIn('You will move to Bronze at your next renewal.',
                      messages)
        sub = self.row(Subscription, sub_id)
        self.assertEqual((sub.tier_id, sub.pending_tier_id),
                         (platinum, bronze))
        page = self.page('fan', '/subscriptions')
        self.assertIn('data-testid="subscription-pending-%d"' % sub_id, page)

    def test_a_change_to_no_tier_or_another_creators_tier_is_refused(self):
        dana_tier = self.add_tier(self.dana, 'Dana tier', 4)
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        url = '/subscriptions/%d/tier' % sub_id
        self.assertIn('Choose a tier.', self.messages('fan', url, {}))
        response = self.client_for('fan').post(
            url, data={'tier_id': str(dana_tier)})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.row(Subscription, sub_id).tier_id, self.gold)
        response = self.client_for('fan').post(
            url, data={'tier_id': str(TOO_BIG)})
        self.assertEqual(response.status_code, 404)

    def test_a_past_due_subscription_can_be_paid_with_a_new_card(self):
        sub_id = self.make_past_due(self.fan, self.cora, self.gold)
        page = self.page('fan', '/subscriptions')
        self.assertIn('data-status="past_due"', page)
        self.assertIn('Past due. The last payment failed.', page)
        self.assertIn('data-testid="retry-form-%d"' % sub_id, page)
        self.assertEqual(unlabelled(page), [])
        self.assertNotIn('data-testid="change-tier-select-%d"' % sub_id, page)
        response = self.send('fan', '/subscriptions/%d/retry' % sub_id,
                             card_fields())
        page = response.get_data(as_text=True)
        self.assertIn('Your payment went through and your subscription is '
                      'active again.', alerts(page))
        self.assertEqual(self.row(Subscription, sub_id).status, 'active')
        self.assertIn('data-status="active"', page)

    def test_a_retry_sent_twice_with_a_new_card_is_one_payment(self):
        sub_id = self.make_past_due(self.fan, self.cora, self.gold)
        url = '/subscriptions/%d/retry' % sub_id
        messages = self.messages('fan', url, card_fields())
        self.assertIn('Your payment went through and your subscription is '
                      'active again.', messages)
        payments, saved = self.count(Payment), self.count(PaymentMethod)
        messages = self.messages('fan', url, card_fields())
        self.assertEqual(
            messages, ['That payment was already made: your subscription is '
                       'active.'])
        self.assertEqual((self.count(Payment), self.count(PaymentMethod)),
                         (payments, saved))

    def test_a_change_sent_twice_says_it_was_already_made(self):
        platinum = self.add_tier(self.cora, 'Platinum', 10)
        bronze = self.add_tier(self.cora, 'Bronze', 3)
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        url = '/subscriptions/%d/tier' % sub_id
        self.assertEqual(self.messages('fan', url, self.change_data(platinum)),
                         ['You are now on Platinum.'])
        payments = self.count(Payment)
        self.assertEqual(
            self.messages('fan', url, self.change_data(platinum)),
            ['That change was already made: you are on Platinum.'])
        self.assertEqual(self.count(Payment), payments)
        self.assertEqual(self.messages('fan', url, self.change_data(bronze)),
                         ['You will move to Bronze at your next renewal.'])
        self.assertEqual(
            self.messages('fan', url, self.change_data(bronze)),
            ['That change was already made: you move to Bronze at your next '
             'renewal.'])
        sub = self.row(Subscription, sub_id)
        self.assertEqual((sub.tier_id, sub.pending_tier_id),
                         (platinum, bronze))

    def test_the_change_select_prints_the_price_a_change_is_made_at(self):
        silver = self.add_tier(self.cora, 'Silver', 8)
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        self.set_new_price(silver, 1000)
        page = self.page('fan', '/subscriptions')
        self.assertIn('Silver, $10.00 a month, $5.00 charged now', page)
        self.assertNotIn('Silver, $8.00 a month', page)
        self.assertIn('name="price_%d" value="1000"' % silver, page)
        self.send('fan', '/subscriptions/%d/tier' % sub_id,
                  self.change_data(silver))
        sub = self.row(Subscription, sub_id)
        self.assertEqual((sub.tier_id, sub.price_cents), (silver, 1000))

    def test_each_button_names_its_subscription_and_each_form_sends_once(
            self):
        dana_tier = self.add_tier(self.dana, 'Dana tier', 4)
        self.make_past_due(self.fan, self.dana, dana_tier)
        self.add_tier(self.cora, 'Silver', 8)
        self.subscribe(self.fan, self.cora, self.gold)
        page = self.page('fan', '/subscriptions')
        for label in ('Change tier of your subscription to cora',
                      'Cancel subscription to cora',
                      'Cancel subscription to dana',
                      'Pay with this card for your subscription to dana'):
            self.assertEqual(page.count('aria-label="%s"' % label), 1, label)
        self.assertEqual(page.count('data-submit-once'), 4)
        self.assertEqual(page.count('src="/static/submit_once.js"'), 1)

    def test_two_copies_of_a_retry_answer_that_it_was_paid(self):
        sub_id = self.make_past_due(self.fan, self.cora, self.gold)
        url = '/subscriptions/%d/retry' % sub_id
        self.send('fan', url, card_fields())
        payments, saved = self.count(Payment), self.count(PaymentMethod)
        with mock.patch.object(subscription_routes, 'retry_already_made',
                               side_effect=[False, True]) as asked:
            messages = self.messages('fan', url, card_fields())
        self.assertEqual(
            messages, ['That payment was already made: your subscription is '
                       'active.'])
        self.assertEqual(asked.call_count, 2)
        self.assertEqual((self.count(Payment), self.count(PaymentMethod)),
                         (payments, saved))

    def test_a_card_declined_at_a_retry_stays_on_file(self):
        sub_id = self.make_past_due(self.fan, self.cora, self.gold)
        saved = self.count(PaymentMethod)
        messages = self.messages(
            'fan', '/subscriptions/%d/retry' % sub_id,
            card_fields(RENEWAL_CARD))
        self.assertEqual(messages, ['Your card was declined.'])
        self.assertEqual(self.count(PaymentMethod), saved + 1)
        self.assertEqual(self.row(Subscription, sub_id).status, 'past_due')

    def test_a_change_at_a_price_that_moved_or_with_none_changes_nothing(self):
        silver = self.add_tier(self.cora, 'Silver', 8)
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        url = '/subscriptions/%d/tier' % sub_id
        stale = self.change_data(silver)
        self.set_new_price(silver, 1000)
        moved = ['The price of Silver is now $10.00 a month. Check it and '
                 'try again.']
        self.assertEqual(self.messages('fan', url, stale), moved)
        self.assertEqual(
            self.messages('fan', url, {'tier_id': str(silver)}), moved)
        sub = self.row(Subscription, sub_id)
        self.assertEqual((sub.tier_id, sub.price_cents), (self.gold, 500))
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(
            self.messages('fan', url, self.change_data(silver)),
            ['You are now on Silver.'])

    def test_a_price_edit_between_the_check_and_the_change_changes_nothing(
            self):
        silver = self.add_tier(self.cora, 'Silver', 8)
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        data = self.change_data(silver)
        real = subscription_routes.change_already_made

        def ask_then_edit(sub, tier_id):
            answer = real(sub, tier_id)
            self.edit_price_in_the_open_transaction(silver, 1000)
            return answer

        with mock.patch.object(subscription_routes, 'change_already_made',
                               side_effect=ask_then_edit):
            messages = self.messages(
                'fan', '/subscriptions/%d/tier' % sub_id, data)
        self.assertEqual(
            messages, ['The price of Silver is now $10.00 a month. Check it '
                       'and try again.'])
        sub = self.row(Subscription, sub_id)
        self.assertEqual((sub.tier_id, sub.price_cents), (self.gold, 500))
        self.assertEqual(self.count(Payment), 1)

    def test_a_cheaper_tier_says_it_waits_for_the_renewal(self):
        bronze = self.add_tier(self.cora, 'Bronze', 3)
        self.subscribe(self.fan, self.cora, self.gold)
        page = self.page('fan', '/subscriptions')
        self.assertIn('Bronze, $3.00 a month, from your next renewal', page)
        self.assertNotIn('charged now', page)
        self.assertIn('name="price_%d" value="300"' % bronze, page)

    def test_a_declined_new_card_leaves_it_past_due_and_adds_no_card(self):
        sub_id = self.make_past_due(self.fan, self.cora, self.gold)
        cards_before = self.count(PaymentMethod)
        messages = self.messages(
            'fan', '/subscriptions/%d/retry' % sub_id,
            card_fields(DECLINED_CARD))
        self.assertIn('Your card was declined.', messages)
        self.assertEqual(self.row(Subscription, sub_id).status, 'past_due')
        self.assertEqual(self.count(PaymentMethod), cards_before)

    def test_a_retry_without_a_card_is_refused(self):
        sub_id = self.make_past_due(self.fan, self.cora, self.gold)
        messages = self.messages('fan', '/subscriptions/%d/retry' % sub_id)
        self.assertIn('Choose a saved card or enter a new one.', messages)

    def test_cancelling_a_past_due_subscription_ends_it_at_once(self):
        sub_id = self.make_past_due(self.fan, self.cora, self.gold)
        messages = self.messages('fan', '/subscriptions/%d/cancel' % sub_id)
        self.assertIn('Your subscription has ended.', messages)
        messages = self.messages('fan', '/subscriptions/%d/cancel' % sub_id)
        self.assertEqual(messages,
                         ['That subscription was already cancelled.'])
        page = self.page('fan', '/subscriptions')
        self.assertIn('data-status="cancelled"', page)
        self.assertRegex(
            page, r'data-testid="subscription-status-%d">Cancelled on '
            r'\d{4}-\d\d-\d\d\.<' % sub_id)
        self.assertIn('data-testid="resubscribe-%d"' % sub_id, page)
        self.assertIn('aria-label="Subscribe again to cora"', page)
        self.assertNotIn('data-testid="cancel-%d"' % sub_id, page)

    def test_a_cancelled_subscriber_can_subscribe_again(self):
        sub_id = self.make_past_due(self.fan, self.cora, self.gold)
        self.send('fan', '/subscriptions/%d/cancel' % sub_id)
        self.assertEqual(self.row(Subscription, sub_id).status, 'cancelled')
        page = self.page('fan', '/user/cora/subscribe')
        self.assertIn('data-testid="subscribe-form"', page)
        messages = self.messages('fan', '/user/cora/subscribe',
                                 self.subscribe_data(self.gold))
        self.assertIn('You are subscribed to cora.', messages)
        self.assertEqual(self.count(Subscription), 2)

    def test_another_users_subscription_and_oversize_ids_are_a_404(self):
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        client = self.client_for('other')
        for action in ('cancel', 'tier', 'retry'):
            response = client.post(
                '/subscriptions/%d/%s' % (sub_id, action),
                data=dict(card_fields(), tier_id=str(self.gold)))
            self.assertEqual(response.status_code, 404, action)
        for bad_id in (TOO_BIG, 0):
            for action in ('cancel', 'tier', 'retry'):
                response = self.client_for('fan').post(
                    '/subscriptions/%d/%s' % (bad_id, action),
                    data={'tier_id': str(self.gold)})
                self.assertEqual(response.status_code, 404, (bad_id, action))
        self.assertEqual(self.row(Subscription, sub_id).status, 'active')
        self.assertFalse(self.row(Subscription, sub_id).cancel_at_period_end)


class TipFormTests(WebCase):
    def url(self, post_id=None):
        return '/post/%d/tip' % (post_id or self.post)

    def form_data(self, **fields):
        data = dict(card_fields(), amount='5', key='key-a')
        data.update(fields)
        return data

    def nothing_was_created(self):
        self.assertEqual(self.count(Tip), 0)
        self.assertEqual(self.count(Payment), 0)

    def test_the_page_of_a_post_has_the_tip_form(self):
        page = self.page('fan', '/post/%d' % self.post)
        self.assertIn('data-testid="tip-form-%d"' % self.post, page)
        for amount in (1, 3, 5, 10):
            self.assertIn('for="tip-amount-%d-%d"' % (amount, self.post),
                          page)
        self.assertRegex(page, r'value="5" checked')
        self.assertIn('for="tip-amount-custom-%d"' % self.post, page)
        self.assertIn('for="tip-note-%d"' % self.post, page)
        self.assertRegex(page, r'id="tip-note-%d" name="note" maxlength="140"'
                         % self.post)
        self.assertRegex(page, r'name="key" value="[0-9a-f]{24}"')
        self.assertIn('data-testid="tip-count-%d">0 tips<' % self.post, page)
        self.assertEqual(unlabelled(page), [])

    def test_each_render_carries_a_key_of_its_own(self):
        keys = {re.search(r'name="key" value="([0-9a-f]+)"',
                          self.page('fan', '/post/%d' % self.post)).group(1)
                for _ in range(3)}
        self.assertEqual(len(keys), 3)

    def test_a_list_links_to_the_form_and_does_not_hold_it(self):
        page = self.page('fan', '/explore')
        self.assertIn('data-testid="tip-link-%d"' % self.post, page)
        self.assertIn('/post/%d#tip-%d' % (self.post, self.post), page)
        self.assertNotIn('data-testid="tip-form-', page)

    def test_there_is_no_form_on_an_own_post_or_a_post_of_a_non_creator(self):
        other_post = self.add_post(self.other, 'a post from other')
        page = self.page('cora', '/post/%d' % self.post)
        self.assertNotIn('data-testid="tip-form-', page)
        page = self.page('fan', '/post/%d' % other_post)
        self.assertNotIn('data-testid="tip-form-', page)
        self.assertNotIn('data-testid="tip-link-', page)
        self.assertNotIn('data-testid="tip-count-%d"' % other_post, page)

    def test_a_tip_is_charged_and_the_post_shows_a_count_only(self):
        response = self.send('fan', self.url(), self.form_data(
            note='Great post'))
        page = response.get_data(as_text=True)
        self.assertIn('Thank you, your tip was sent.', alerts(page))
        with self.app.app_context():
            tip = db.session.scalar(sa.select(Tip))
            self.assertEqual((tip.amount_cents, tip.note, tip.tipper_id,
                              tip.creator_id, tip.post_id),
                             (500, 'Great post', self.fan, self.cora,
                              self.post))
        self.assertIn('data-testid="tip-count-%d">1 tip<' % self.post, page)
        self.assertNotIn('Great post', page)
        other_page = self.page('other', '/post/%d' % self.post)
        self.assertIn('data-testid="tip-count-%d">1 tip<' % self.post,
                      other_page)
        self.assertNotIn('Great post', other_page)
        self.assertIn('data-testid="tip-count-%d">1 tip<' % self.post,
                      self.page('other', '/explore'))

    def test_a_custom_amount_is_used_when_other_is_chosen(self):
        self.send('fan', self.url(), self.form_data(
            amount='custom', custom_amount='37'))
        with self.app.app_context():
            self.assertEqual(db.session.scalar(
                sa.select(Tip.amount_cents)), 3700)

    def test_the_custom_amount_is_ignored_for_a_preset(self):
        self.send('fan', self.url(), self.form_data(
            amount='3', custom_amount='99'))
        with self.app.app_context():
            self.assertEqual(db.session.scalar(
                sa.select(Tip.amount_cents)), 300)

    def test_an_amount_out_of_range_or_not_whole_creates_nothing(self):
        for amount in ('0', '201', '-3', '2.5', 'ten', ''):
            messages = self.messages('fan', self.url(), self.form_data(
                amount='custom', custom_amount=amount))
            self.assertIn(
                'A tip is a whole number of dollars from 1 to 200.', messages,
                amount)
        self.nothing_was_created()
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_a_note_over_140_characters_creates_nothing(self):
        messages = self.messages('fan', self.url(), self.form_data(
            note='x' * 141))
        self.assertIn('The note can have up to 140 characters.', messages)
        self.nothing_was_created()
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_a_declined_card_shows_a_message_and_creates_nothing(self):
        response = self.send('fan', self.url(), self.form_data(
            card_number=DECLINED_CARD))
        page = response.get_data(as_text=True)
        self.assertIn('Your card was declined.', alerts(page))
        self.nothing_was_created()
        self.assertEqual(self.count(PaymentMethod), 0)
        self.assertNotIn('4000000000000002', page.replace(' ', ''))

    def test_the_same_key_with_a_saved_card_charges_once(self):
        token = self.add_card(self.fan)
        data = {'amount': '5', 'key': 'same-key', 'card_token': token}
        first = self.messages('fan', self.url(), data)
        second = self.messages('fan', self.url(), data)
        self.assertIn('Thank you, your tip was sent.', first)
        self.assertIn('That tip was already sent.', second)
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(Payment, Payment.kind == 'tip'), 1)

    def test_the_same_key_with_a_typed_card_answers_with_the_first_tip(self):
        self.send('fan', self.url(), self.form_data(key='same-key'))
        messages = self.messages('fan', self.url(), self.form_data(
            key='same-key'))
        self.assertEqual(messages, ['That tip was already sent.'])
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(Payment, Payment.kind == 'tip'), 1)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_the_same_key_with_another_amount_is_refused_and_adds_no_card(
            self):
        self.send('fan', self.url(), self.form_data(key='same-key'))
        messages = self.messages('fan', self.url(), self.form_data(
            key='same-key', amount='3'))
        self.assertEqual(
            messages,
            ['That request key was already used for something else.'])
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(Payment, Payment.kind == 'tip'), 1)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_two_copies_of_one_tip_answer_with_the_first_tip(self):
        self.send('fan', self.url(), self.form_data(key='same-key'))
        with mock.patch.object(tip_routes, 'tip_already_sent',
                               side_effect=[False, True]) as asked:
            messages = self.messages('fan', self.url(), self.form_data(
                key='same-key'))
        self.assertEqual(messages, ['That tip was already sent.'])
        self.assertEqual(asked.call_count, 2)
        self.assertEqual(self.count(Tip), 1)
        self.assertEqual(self.count(Payment, Payment.kind == 'tip'), 1)
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_a_refusal_that_is_not_a_repeat_keeps_its_own_message(self):
        other_post = self.add_post(self.other, 'a post from other')
        messages = self.messages('fan', self.url(other_post),
                                 self.form_data())
        self.assertEqual(messages, ['This author does not take tips.'])
        self.nothing_was_created()

    def test_a_form_without_a_key_charges_nothing(self):
        data = self.form_data()
        del data['key']
        messages = self.messages('fan', self.url(), data)
        self.assertTrue(any(message.startswith('An Idempotency-Key is required')
                            for message in messages), messages)
        self.nothing_was_created()

    def test_no_card_charges_nothing(self):
        messages = self.messages('fan', self.url(), {
            'amount': '5', 'key': 'key-a'})
        self.assertIn('Choose a saved card or enter a new one.', messages)
        self.nothing_was_created()

    def test_a_post_of_a_non_creator_takes_no_tips(self):
        other_post = self.add_post(self.other, 'a post from other')
        messages = self.messages('fan', self.url(other_post),
                                 self.form_data())
        self.assertIn('This author does not take tips.', messages)
        self.nothing_was_created()
        self.assertEqual(self.count(PaymentMethod), 0)

    def test_an_own_post_cannot_be_tipped(self):
        response = self.client_for('cora').post(
            self.url(), data=self.form_data())
        self.assertEqual(response.status_code, 403)
        self.nothing_was_created()

    def test_a_hidden_post_and_oversize_ids_are_a_404(self):
        with self.app.app_context():
            db.session.get(Post, self.post).hidden = True
            db.session.commit()
        client = self.client_for('fan')
        for post_id in (self.post, TOO_BIG, 0):
            response = client.post(self.url(post_id), data=self.form_data())
            self.assertEqual(response.status_code, 404, post_id)
        self.nothing_was_created()

    def test_an_unpublished_articles_post_cannot_be_tipped(self):
        with self.app.app_context():
            db.session.add(Article(
                author_id=self.cora, title='Draft', slug='draft',
                status='draft', companion_post_id=self.post))
            db.session.commit()
        client = self.client_for('fan')
        response = client.post(self.url(), data=self.form_data())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(client.get('/post/%d' % self.post).status_code, 404)
        self.nothing_was_created()
        self.assertEqual(self.count(PaymentMethod), 0)
        with self.app.app_context():
            db.session.scalar(sa.select(Article)).status = 'published'
            db.session.commit()
        messages = self.messages('fan', self.url(), self.form_data())
        self.assertIn('Thank you, your tip was sent.', messages)

    def test_a_typed_card_stays_on_file_when_the_daily_limit_refuses_a_tip(
            self):
        with self.app.app_context():
            for taken in range(tips.DAILY_CAP):
                self.assertTrue(usage.reserve(
                    tips.USAGE_SCOPE, self.fan, tips.DAILY_CAP, 'day'), taken)
        messages = self.messages('fan', self.url(), self.form_data())
        self.assertEqual(
            messages, ['You can tip up to 20 times a day. Try again '
                       'tomorrow.'])
        self.nothing_was_created()
        self.assertEqual(self.count(PaymentMethod), 1)

    def test_a_post_of_a_tier_is_viewed_once_by_a_subscriber(self):
        limited = self.add_post(self.cora, 'secret words',
                                required_tier_id=self.gold)
        self.subscribe(self.fan, self.cora, self.gold)
        with mock.patch.object(analytics_hooks, 'queue') as queued:
            page = self.page('fan', '/post/%d' % limited)
        self.assertIn('data-testid="tip-form-%d"' % limited, page)
        views = [call.args[0] for call in queued.call_args_list
                 if call.args[0][0] == 'post_view'
                 and call.args[0][2] == limited]
        self.assertEqual(len(views), 1)

    def test_a_locked_post_offers_to_subscribe_and_takes_no_tip(self):
        locked = self.add_post(self.cora, 'secret words',
                               required_tier_id=self.gold)
        page = self.page('fan', '/post/%d' % locked)
        self.assertIn('Subscribe to see this post', page)
        self.assertNotIn('secret words', page)
        self.assertNotIn('data-testid="tip-form-', page)
        self.assertNotIn('data-testid="tip-count-%d"' % locked, page)
        self.assertIn(
            'href="/user/cora/subscribe?tier=%d" data-testid='
            '"subscribe-link-%d"' % (self.gold, locked), page)
        response = self.client_for('fan').post(
            self.url(locked), data=self.form_data())
        self.assertEqual(response.status_code, 404)
        self.nothing_was_created()

    def test_a_subscriber_reads_the_post_and_may_tip_it(self):
        locked = self.add_post(self.cora, 'secret words',
                               required_tier_id=self.gold)
        self.subscribe(self.fan, self.cora, self.gold)
        page = self.page('fan', '/post/%d' % locked)
        self.assertIn('secret words', page)
        self.assertNotIn('subscribe-link-%d' % locked, page)
        self.assertIn('data-testid="tip-form-%d"' % locked, page)

    def test_a_refunded_tip_is_not_counted(self):
        tip_id, payment_id = self.tip(self.fan, self.post)
        self.assertIn('data-testid="tip-count-%d">1 tip<' % self.post,
                      self.page('other', '/post/%d' % self.post))
        self.send('cora', '/payments/%d/refund' % payment_id)
        self.assertIn('data-testid="tip-count-%d">0 tips<' % self.post,
                      self.page('other', '/post/%d' % self.post))


class EarningsTests(WebCase):
    def test_a_creator_with_no_earnings_sees_the_empty_states(self):
        page = self.page('cora', '/earnings')
        for name in ('pending', 'available', 'paid-out', 'earned'):
            self.assertRegex(
                page, r'data-testid="earnings-%s">\$0\.00<' % name)
        self.assertIn('data-testid="earnings-weeks-empty"', page)
        self.assertIn('data-testid="earnings-payments-empty"', page)
        self.assertIn('data-testid="earnings-next-payout"', page)
        self.assertIn('data-testid="earnings-csv"', page)

    def test_a_tip_shows_as_pending_less_the_fee_and_by_week(self):
        _, payment_id = self.tip(self.fan, self.post, amount=10)
        page = self.page('cora', '/earnings')
        self.assertRegex(page, r'data-testid="earnings-pending">\$9\.00<')
        self.assertRegex(page, r'data-testid="earnings-available">\$0\.00<')
        self.assertRegex(page, r'data-testid="earnings-paid-out">\$0\.00<')
        self.assertRegex(page, r'data-testid="earnings-earned">\$9\.00<')
        with self.app.app_context():
            label = earnings.week_label(utcnow())
        week = re.search(
            r'data-testid="earnings-week-%s".*?</tr>' % label, page,
            re.DOTALL)
        self.assertIsNotNone(week)
        self.assertIn('$9.00', week.group(0))
        row = re.search(
            r'data-testid="earnings-payment-%d".*?</tr>' % payment_id, page,
            re.DOTALL).group(0)
        self.assertIn('$10.00', row)
        self.assertIn('Tip', row)
        self.assertIn('data-testid="refund-%d"' % payment_id, row)

    def test_a_subscription_charge_is_listed_as_one(self):
        self.subscribe(self.fan, self.cora, self.gold)
        page = self.page('cora', '/earnings')
        with self.app.app_context():
            payment_id = db.session.scalar(
                sa.select(Payment.id).where(Payment.kind == 'initial'))
        row = re.search(
            r'data-testid="earnings-payment-%d".*?</tr>' % payment_id, page,
            re.DOTALL).group(0)
        self.assertIn('Subscription', row)
        self.assertIn('$5.00', row)

    def test_the_csv_downloads_the_weeks(self):
        self.tip(self.fan, self.post, amount=10)
        response = self.client_for('cora').get('/earnings.csv')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertEqual(response.headers['Content-Disposition'],
                         'attachment; filename="earnings.csv"')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        lines = response.get_data(as_text=True).splitlines()
        response.close()
        self.assertEqual(lines[0], ','.join(earnings.CSV_COLUMNS))
        with self.app.app_context():
            label = earnings.week_label(utcnow())
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith(label + ','), lines[1])
        self.assertTrue(lines[1].endswith(',900,0,0'), lines[1])

    def test_only_the_last_subscription_charge_has_a_refund_button(self):
        sub_id = self.subscribe(self.fan, self.cora, self.gold)
        with self.app.app_context():
            due = db.session.get(Subscription, sub_id).current_period_end \
                + timedelta(hours=1)
            self.assertEqual(jobs.renewals_job(due)['renewed'], 1)
            first, second = db.session.scalars(
                sa.select(Payment.id)
                .where(Payment.kind.in_(('initial', 'renewal')))
                .order_by(Payment.id)).all()
        page = self.page('cora', '/earnings')
        self.assertIn('data-testid="earnings-payment-%d"' % first, page)
        self.assertNotIn('data-testid="refund-%d"' % first, page)
        self.assertIn('data-testid="refund-%d"' % second, page)
        day = self.row(Payment, second).created_at.strftime('%Y-%m-%d')
        self.assertIn('aria-label="Refund the $5.00 subscription charge of '
                      '%s"' % day, page)
        messages = self.messages('cora', '/payments/%d/refund' % first)
        self.assertEqual(
            messages, ['Only the last subscription charge can be refunded.'])
        self.assertEqual(self.count(Payment, Payment.refunded_cents > 0), 0)

    def test_a_refund_button_names_its_charge_and_sends_once(self):
        _, payment_id = self.tip(self.fan, self.post, amount=10)
        page = self.page('cora', '/earnings')
        day = self.row(Payment, payment_id).created_at.strftime('%Y-%m-%d')
        self.assertIn('aria-label="Refund the $10.00 tip of %s"' % day, page)
        self.assertIn('<form method="post" action="/payments/%d/refund" '
                      'data-submit-once>' % payment_id, page)
        self.assertIn('src="/static/submit_once.js"', page)

    def test_a_charge_can_be_refunded_from_its_row(self):
        tip_id, payment_id = self.tip(self.fan, self.post, amount=10)
        response = self.send('cora', '/payments/%d/refund' % payment_id)
        page = response.get_data(as_text=True)
        self.assertIn('The payment was refunded.', alerts(page))
        self.assertEqual(self.row(Tip, tip_id).status, 'refunded')
        self.assertIn('data-testid="refunded-%d"' % payment_id, page)
        self.assertNotIn('data-testid="refund-%d"' % payment_id, page)
        self.assertRegex(page, r'data-testid="earnings-pending">\$0\.00<')
        self.assertRegex(page, r'data-testid="earnings-earned">\$0\.00<')
        messages = self.messages('cora', '/payments/%d/refund' % payment_id)
        self.assertEqual(
            messages, ['That payment was already refunded.'])

    def test_after_14_days_there_is_no_button_and_a_refund_is_refused(self):
        _, payment_id = self.tip(self.fan, self.post)
        with self.app.app_context():
            db.session.execute(
                sa.update(Payment.__table__)
                .where(Payment.id == payment_id)
                .values(created_at=utcnow() - timedelta(days=15)))
            db.session.commit()
        page = self.page('cora', '/earnings')
        self.assertIn('data-testid="earnings-payment-%d"' % payment_id, page)
        self.assertNotIn('data-testid="refund-%d"' % payment_id, page)
        messages = self.messages('cora', '/payments/%d/refund' % payment_id)
        self.assertEqual(
            messages, ['A payment can be refunded within 14 days.'])
        self.assertEqual(self.count(Tip, Tip.status == 'refunded'), 0)

    def test_only_the_creator_who_earned_it_may_refund(self):
        _, payment_id = self.tip(self.fan, self.post)
        for username in ('dana', 'fan', 'other'):
            response = self.client_for(username).post(
                '/payments/%d/refund' % payment_id)
            self.assertEqual(response.status_code, 404, username)
        self.assertEqual(self.count(Tip, Tip.status == 'refunded'), 0)

    def test_oversize_payment_ids_are_a_404(self):
        for payment_id in (2 ** 31, TOO_BIG, 0, 99999):
            response = self.client_for('cora').post(
                '/payments/%d/refund' % payment_id)
            self.assertEqual(response.status_code, 404, payment_id)

    def test_a_user_without_the_mode_is_sent_to_turn_it_on(self):
        for url in ('/earnings', '/earnings.csv'):
            response = self.client_for('fan').get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertTrue(response.headers['Location'].endswith('/creator'))
        messages = self.messages('fan', '/earnings')
        self.assertIn('Turn on Creator mode to use this page.', messages)


class ShownPriceTests(WebCase):
    def test_the_service_reads_the_tier_again_under_its_lock(self):
        token = self.add_card(self.fan)
        with self.app.app_context():
            fan = db.session.get(User, self.fan)
            db.session.get(Tier, self.gold)
            self.edit_price_in_the_open_transaction(self.gold, 1000)
            with self.assertRaises(CreatorError) as caught:
                subscriptions.subscribe(fan, self.cora, self.gold, token,
                                        expected_price=500)
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(
                str(caught.exception.message),
                'The price of Gold is now $10.00 a month. Check it and try '
                'again.')
            self.assertEqual(db.session.scalar(
                sa.select(sa.func.count()).select_from(Subscription)), 0)
            sub = subscriptions.subscribe(fan, self.cora, self.gold, token,
                                          expected_price=1000)
            self.assertEqual(sub.price_cents, 1000)

    def test_no_expected_price_asks_for_no_check(self):
        token = self.add_card(self.fan)
        self.set_new_price(self.gold, 1000)
        with self.app.app_context():
            sub = subscriptions.subscribe(
                db.session.get(User, self.fan), self.cora, self.gold, token)
            self.assertEqual(sub.price_cents, 1000)


class PagedConfig(TestConfig):
    POSTS_PER_PAGE = 2


class SubscriptionsPagingTests(WebCase):
    config = PagedConfig

    def setUp(self):
        super().setUp()
        erin = self.make_user('erin', is_creator=True)
        self.subs = [
            self.subscribe(self.fan, self.cora, self.gold),
            self.subscribe(self.fan, self.dana,
                           self.add_tier(self.dana, 'Dana tier', 4)),
            self.subscribe(self.fan, erin,
                           self.add_tier(erin, 'Erin tier', 6))]

    def ids_on(self, url):
        return re.findall(r'data-testid="subscription-(\d+)"',
                          self.page('fan', url))

    def test_each_page_holds_the_newest_first(self):
        newest = [str(sub_id) for sub_id in reversed(self.subs)]
        self.assertEqual(self.ids_on('/subscriptions'), newest[:2])
        self.assertEqual(self.ids_on('/subscriptions?page=2'), newest[2:])

    def test_a_page_past_the_last_goes_to_the_last(self):
        client = self.client_for('fan')
        for page in ('3', '99', '99999999999999999999'):
            response = client.get('/subscriptions?page=' + page)
            self.assertEqual(response.status_code, 302, page)
            self.assertTrue(response.headers['Location'].endswith(
                '/subscriptions?page=2'), page)

    def test_a_page_before_the_first_or_not_a_number_is_the_first(self):
        for page in ('0', '-5', 'abc', ''):
            self.assertEqual(
                len(self.ids_on('/subscriptions?page=' + page)), 2, page)


class SubscriberLinkTests(WebCase):
    def test_the_creator_page_links_a_subscriber_to_their_subscriptions(self):
        page = self.page('fan', '/creator')
        self.assertIn('<a href="/subscriptions" data-testid='
                      '"subscriptions-link">Your subscriptions</a>', page)
        self.assertNotIn('data-testid="tier-form-new"', page)

    def test_the_navigation_links_it_for_a_signed_in_user_only(self):
        page = self.page('fan', '/explore')
        self.assertEqual(page.count('data-testid="nav-subscriptions"'), 1)
        self.assertIn('href="/subscriptions" data-testid="nav-subscriptions"',
                      page)
        signed_out = self.app.test_client().get('/auth/login')
        self.assertNotIn('nav-subscriptions',
                         signed_out.get_data(as_text=True))


class ProxyTimeoutTests(unittest.TestCase):
    # A call to Gemini is allowed 60 seconds and the answer may be asked for
    # once more.
    WORST_CASE_SECONDS = 2 * 60
    ROOT = os.path.dirname(os.path.abspath(__file__))
    HELP_PATHS = ('/creator/tiers/help', '/api/me/tiers/help')
    QUICK_PATHS = ('/creator', '/creator/tiers', '/creator/tiers/12',
                   '/creator/tiers/12/delete', '/api/me/tiers',
                   '/subscriptions', '/post/12/tip', '/earnings')

    def read(self, *parts):
        with open(os.path.join(self.ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def waits_for(self, path):
        """The read timeouts of the nginx locations whose pattern holds
        `path`."""
        locations = re.findall(
            r'location ~ (\S+) \{[^}]*proxy_read_timeout (\d+)s;',
            self.read('deployment', 'nginx', 'microblog'))
        return [int(seconds) for pattern, seconds in locations
                if re.match(pattern, path)]

    def test_nginx_waits_for_the_writing_help_as_long_as_the_script_does(self):
        gives_up = re.search(r'TIER_HELP_ABORT_MS = (\d+);',
                             self.read('app', 'static', 'tiers.js'))
        self.assertIsNotNone(gives_up)
        for path in self.HELP_PATHS:
            waits = self.waits_for(path)
            self.assertEqual(len(waits), 1, path)
            self.assertGreaterEqual(waits[0], self.WORST_CASE_SECONDS, path)
            self.assertGreaterEqual(int(gives_up.group(1)),
                                    self.WORST_CASE_SECONDS * 1000)
            self.assertLessEqual(int(gives_up.group(1)), waits[0] * 1000)

    def test_the_longer_wait_is_for_the_help_alone(self):
        for path in self.QUICK_PATHS:
            self.assertEqual(self.waits_for(path), [], path)

    def test_gunicorn_waits_longer_than_nginx_does(self):
        seconds = self.waits_for(self.HELP_PATHS[0])[0]
        for parts in (('boot.sh',),
                      ('deployment', 'supervisor', 'microblog.conf')):
            found = re.search(r'--timeout (\d+)\b', self.read(*parts))
            self.assertIsNotNone(found, parts)
            self.assertGreater(int(found.group(1)), seconds, parts)


class TemplateTests(WebCase):
    def test_every_payment_form_ties_each_control_to_a_label(self):
        self.subscribe(self.fan, self.cora, self.gold)
        past_due = self.make_past_due(self.other, self.cora, self.gold)
        self.assertTrue(past_due)
        self.add_card(self.fan)
        pages = (('cora', '/creator'),
                 ('dana', '/user/cora/subscribe'),
                 ('other', '/subscriptions'),
                 ('fan', '/post/%d' % self.post))
        for username, url in pages:
            self.assertEqual(unlabelled(self.page(username, url)), [], url)

    def test_the_card_number_is_never_printed_back(self):
        self.send('fan', '/user/cora/subscribe', self.subscribe_data(
            self.gold, number=DECLINED_CARD))
        self.assertEqual(self.count(PaymentMethod), 0)
        for url in ('/user/cora/subscribe', '/subscriptions',
                    '/post/%d' % self.post):
            self.assertNotIn('4000000000000002',
                             self.page('fan', url).replace(' ', ''))

    def test_the_test_cards_are_in_the_docs_and_not_on_the_pages(self):
        self.add_card(self.fan)
        for url in ('/user/cora/subscribe', '/post/%d' % self.post):
            page = self.page('fan', url)
            self.assertNotIn('4242 4242', page, url)
            self.assertNotIn('4000 0000', page, url)
        docs_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 'docs', 'creator-payments.md')
        with open(docs_path) as handle:
            docs = handle.read()
        for number in ('4242 4242 4242 4242', '4000 0000 0000 0002',
                       '4000 0000 0000 0341'):
            self.assertIn(number, docs)


if __name__ == '__main__':
    unittest.main(verbosity=2)
