#!/usr/bin/env python
from datetime import timedelta
import json
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    AuditLog, Campaign, LedgerAccount, LedgerEntry, MarketplaceProfile,
    Notice, Offer, Payment, PaymentMethod, User, UserBlock, UserTopic)
from app.moderation import utcnow
from app.payments import PaymentError, cards, ledger, provider
from app.sponsor import (
    SponsorError, brands, budget, campaigns, market, rules, text, topics)
from config import Config

OK_CARD = '4242 4242 4242 4242'
DECLINED_CARD = '4000 0000 0000 0002'
CVC = '123'
BIG_ID = 2 ** 63
# Text the services refuse: a NUL, other control characters, a bidirectional
# override and a lone surrogate, which is not UTF-8.
REFUSED_TEXT = ('a\x00b', 'a\x07b', 'a\x1bb', 'a\x7fb', 'a\x85b',
                'a\u202eb', 'a\u2066b', 'a\ud800b', 'a\r\nb')


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class SponsorCase(unittest.TestCase):
    """Services and the API against in-memory SQLite, in one app context."""

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.funded = 0
        self.root = self.add_user('root', is_admin=True)
        self.brand = self.add_user('brandy', brand_status='approved',
                                   brand_name='Brandy')
        self.rival = self.add_user('rival', brand_status='approved',
                                   brand_name='Rival')
        self.plain = self.add_user('plain')
        self.cora = self.add_user('cora', is_creator=True)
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

    def call(self, method, url, user=None, body=None, **headers):
        if user is not None:
            headers['Authorization'] = 'Bearer ' + user.get_token()
            db.session.commit()
        return getattr(self.client, method)(url, json=body, headers=headers)

    def fund(self, brand, cents):
        """Credit `brand` as a top-up would, without a card."""
        self.funded += 1
        ledger.post_topup('seed:%d:%d' % (brand.id, self.funded), brand.id,
                          cents)
        db.session.commit()

    def balance(self, user):
        return ledger.balance(ledger.user_account(user.id))

    def campaign_balance(self, campaign_id):
        return ledger.balance(ledger.campaign_account(campaign_id))

    def rows(self, kind):
        return db.session.scalars(
            sa.select(LedgerEntry).where(LedgerEntry.type == kind)).all()

    def count(self, model):
        return db.session.scalar(sa.select(sa.func.count()).select_from(model))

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

    def campaign_body(self, **fields):
        today = utcnow().date()
        body = {
            'name': 'Spring launch', 'brief': 'Show our new shoes.',
            'topics': ['fashion'], 'budget_cents': 20000,
            'daily_cap_cents': 5000, 'starts_on': today.isoformat(),
            'ends_on': (today + timedelta(days=30)).isoformat(),
            'required_words': ['shoes']}
        body.update(fields)
        return body

    def create(self, body=None, user=None):
        return self.call('post', '/api/brand/campaigns', user or self.brand,
                         self.campaign_body() if body is None else body)

    def new_campaign(self, user=None, **fields):
        response = self.create(self.campaign_body(**fields), user)
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()['id']

    def launched(self, **fields):
        """A running campaign of the brand, funded to the exact budget plus
        10,000 cents more. Returns its id."""
        self.fund(self.brand, fields.get('budget_cents', 20000) + 10000)
        campaign_id = self.new_campaign(**fields)
        self.move(campaign_id, 'launch')
        return campaign_id

    def move(self, campaign_id, action):
        if action == 'complete':
            campaigns.complete(db.session.get(Campaign, campaign_id))
            db.session.commit()
            return None
        response = self.call(
            'post', f'/api/brand/campaigns/{campaign_id}/{action}',
            self.brand)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def stored(self, campaign_id):
        db.session.expire_all()
        return db.session.get(Campaign, campaign_id)

    def assertSponsorError(self, status, function, *args, **kwargs):
        """The call raises a SponsorError of `status` whose message is still
        lazy: nothing outside a request may turn it into text."""
        with self.assertRaises(SponsorError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        self.assertNotIsInstance(caught.exception.message, str)
        return caught.exception


class BrandTests(SponsorCase):
    def test_a_brand_applies_and_an_admin_approves(self):
        response = self.call('post', '/api/brand/apply', self.plain,
                             {'brand_name': ' Acme '})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['brand_status'], 'pending')
        self.assertEqual(response.get_json()['brand_name'], 'Acme')
        response = self.call(
            'post', f'/api/admin/brands/{self.plain.id}/approve', self.root)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['brand_status'], 'approved')
        shown = self.call('get', '/api/brand', self.plain).get_json()
        self.assertEqual(shown['brand_status'], 'approved')
        self.assertEqual(shown['balance_cents'], 0)
        kinds = {notice.kind for notice in db.session.scalars(
            sa.select(Notice).where(Notice.user_id == self.plain.id))}
        self.assertEqual(kinds, {'brand_approved'})
        actions = [log.action for log in db.session.scalars(
            sa.select(AuditLog).order_by(AuditLog.id))]
        self.assertEqual(actions, ['brand_applied', 'brand_approved'])

    def test_an_admin_rejects_and_the_user_may_apply_again(self):
        self.call('post', '/api/brand/apply', self.plain,
                  {'brand_name': 'Acme'})
        response = self.call(
            'post', f'/api/admin/brands/{self.plain.id}/reject', self.root)
        self.assertEqual(response.get_json()['brand_status'], 'rejected')
        self.assertEqual(
            db.session.scalar(sa.select(Notice.kind).where(
                Notice.user_id == self.plain.id)), 'brand_rejected')
        response = self.call('post', '/api/brand/apply', self.plain,
                             {'brand_name': 'Acme 2'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['brand_status'], 'pending')

    def test_only_a_pending_application_can_be_decided(self):
        for status in ('none', 'approved', 'rejected'):
            user = self.add_user('u_' + status, brand_status=status)
            db.session.commit()
            for action in ('approve', 'reject'):
                with self.subTest(status=status, action=action):
                    response = self.call(
                        'post', f'/api/admin/brands/{user.id}/{action}',
                        self.root)
                    self.assertEqual(response.status_code, 409)
                    self.assertIn(status, response.get_json()['message'])

    def test_a_pending_or_approved_brand_cannot_apply_again(self):
        for user in (self.brand, self.plain):
            if user is self.plain:
                self.call('post', '/api/brand/apply', user,
                          {'brand_name': 'Acme'})
            response = self.call('post', '/api/brand/apply', user,
                                 {'brand_name': 'Again'})
            self.assertEqual(response.status_code, 409)
        self.assertEqual(self.brand.brand_name, 'Brandy')

    def test_the_brand_name_is_checked(self):
        for name in (None, '', '   ', 'x' * 81, 5, *REFUSED_TEXT, 'a\nb',
                     'a\tb'):
            with self.subTest(name=name):
                response = self.call('post', '/api/brand/apply', self.plain,
                                     {'brand_name': name})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.plain.brand_status, 'none')
        response = self.call('post', '/api/brand/apply', self.plain,
                             {'brand_name': 'x' * 80})
        self.assertEqual(response.status_code, 200)

    def test_only_an_admin_decides_and_a_token_is_needed(self):
        self.call('post', '/api/brand/apply', self.plain,
                  {'brand_name': 'Acme'})
        url = f'/api/admin/brands/{self.plain.id}/approve'
        self.assertEqual(self.call('post', url, self.brand).status_code, 403)
        self.assertEqual(self.call('post', url).status_code, 401)
        self.assertEqual(self.call('post', '/api/brand/apply').status_code,
                         401)
        self.assertEqual(self.plain.brand_status, 'pending')

    def test_an_id_that_is_too_big_or_unknown_is_a_404(self):
        for too_big in (0, BIG_ID, 99999):
            with self.subTest(id=too_big):
                response = self.call(
                    'post', f'/api/admin/brands/{too_big}/approve', self.root)
                self.assertEqual(response.status_code, 404)

    def test_the_service_errors_are_lazy(self):
        self.assertSponsorError(400, brands.apply, self.plain, '')
        self.assertSponsorError(409, brands.apply, self.brand, 'Again')
        self.assertSponsorError(409, brands.approve, self.root, self.plain.id)
        self.assertSponsorError(404, brands.approve, self.root, 99999)
        self.assertSponsorError(403, brands.require_approved, self.plain)


class TopicTests(SponsorCase):
    def get_topics(self, user):
        response = self.call('get', '/api/me/topics', user)
        self.assertEqual(response.status_code, 200)
        return response.get_json()['topics']

    def put_topics(self, user, topics):
        return self.call('put', '/api/me/topics', user, {'topics': topics})

    def test_there_are_twenty_topics(self):
        self.assertEqual(len(rules.TOPICS), 20)
        self.assertEqual(len(set(rules.TOPICS)), 20)
        response = self.call('get', '/api/me/topics', self.plain)
        self.assertEqual(response.get_json()['available'],
                         list(rules.TOPICS))

    def test_a_user_picks_the_topics_they_follow(self):
        self.assertEqual(self.get_topics(self.plain), [])
        response = self.put_topics(self.plain, ['music', 'art', 'music'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['topics'], ['music', 'art'])
        self.assertEqual(self.get_topics(self.plain), ['music', 'art'])
        self.assertEqual(self.get_topics(self.cora), [])

    def test_a_new_list_replaces_the_old_one(self):
        self.put_topics(self.plain, ['music', 'art', 'pets'])
        self.put_topics(self.plain, ['pets', 'food'])
        self.assertEqual(self.get_topics(self.plain), ['food', 'pets'])
        self.put_topics(self.plain, [])
        self.assertEqual(self.get_topics(self.plain), [])
        self.assertEqual(self.count(UserTopic), 0)

    def test_every_topic_may_be_followed(self):
        response = self.put_topics(self.plain, list(rules.TOPICS))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.get_topics(self.plain)), 20)

    def test_a_bad_list_is_a_400_and_changes_nothing(self):
        self.put_topics(self.plain, ['music'])
        for bad in (['music', 'nonsense'], 'music', None, [1], [['music']]):
            with self.subTest(bad=bad):
                self.assertEqual(self.put_topics(self.plain, bad).status_code,
                                 400)
        self.assertEqual(self.get_topics(self.plain), ['music'])

    def test_a_token_is_needed(self):
        self.assertEqual(self.call('get', '/api/me/topics').status_code, 401)
        self.assertEqual(self.call('put', '/api/me/topics').status_code, 401)

    def test_a_long_list_is_refused_before_repeats_are_dropped(self):
        limit = rules.LIST_ITEMS_MAX
        self.assertEqual(
            self.put_topics(self.plain, ['art'] * limit).status_code, 200)
        self.assertEqual(self.get_topics(self.plain), ['art'])
        for count in (limit + 1, 100000):
            with self.subTest(count=count):
                self.assertEqual(
                    self.put_topics(self.plain, ['art'] * count).status_code,
                    400)
        self.assertEqual(self.get_topics(self.plain), ['art'])
        self.assertSponsorError(400, topics.clean_topics,
                                ['art'] * (limit + 1))
        self.assertSponsorError(400, topics.clean_topics,
                                ['art'] * (limit + 1), 5)

    def test_a_topic_another_request_inserted_meanwhile_is_already_held(self):
        db.session.execute(sa.insert(UserTopic).values(
            user_id=self.plain.id, topic='music'))
        db.session.commit()
        with mock.patch.object(topics, 'user_topics', return_value=[]):
            chosen = topics.set_user_topics(self.plain, ['music', 'art'])
        db.session.commit()
        self.assertEqual(chosen, ['music', 'art'])
        self.assertEqual(self.get_topics(self.plain), ['music', 'art'])
        self.assertEqual(self.count(UserTopic), 2)


class MarketplaceTests(SponsorCase):
    def put(self, body, user=None):
        return self.call('put', '/api/me/marketplace', user or self.cora, body)

    def test_a_profile_not_saved_yet_is_off(self):
        response = self.call('get', '/api/me/marketplace', self.cora)
        self.assertEqual(response.get_json(), {
            'enabled': False, 'rate_cents': None, 'topics': []})

    def test_a_creator_opts_in_with_a_rate_and_topics(self):
        response = self.put({'enabled': True, 'rate_cents': 2500,
                             'topics': ['art', 'fashion']})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'enabled': True, 'rate_cents': 2500,
            'topics': ['fashion', 'art']})
        shown = self.call('get', '/api/me/marketplace', self.cora)
        self.assertEqual(shown.get_json()['rate_cents'], 2500)

    def test_the_rate_is_10_to_5000_dollars(self):
        for rate, status in ((999, 400), (1000, 200), (500000, 200),
                             (500001, 400), (0, 400), (-1000, 400),
                             (True, 400), (1500.5, 400), ('2000', 400)):
            with self.subTest(rate=rate):
                response = self.put({'enabled': True, 'rate_cents': rate})
                self.assertEqual(response.status_code, status)

    def test_at_most_5_topics(self):
        topics = list(rules.TOPICS)
        for chosen, status in ((topics[:5], 200), (topics[:6], 400),
                               (topics[:5] + topics[:5], 200),
                               (['nonsense'], 400), ('art', 400),
                               ([], 200)):
            with self.subTest(chosen=chosen):
                response = self.put({'enabled': True, 'rate_cents': 2000,
                                     'topics': chosen})
                self.assertEqual(response.status_code, status)

    def test_opting_in_needs_a_rate(self):
        self.assertEqual(self.put({'enabled': True}).status_code, 400)
        self.assertEqual(self.put({'enabled': 'yes'}).status_code, 400)
        shown = self.call('get', '/api/me/marketplace', self.cora)
        self.assertFalse(shown.get_json()['enabled'])
        self.assertEqual(self.count(MarketplaceProfile), 0)

    def test_a_refused_save_changes_nothing(self):
        self.put({'enabled': True, 'rate_cents': 2000, 'topics': ['art']})
        response = self.put({'rate_cents': 3000, 'topics': ['nonsense']})
        self.assertEqual(response.status_code, 400)
        shown = self.call('get', '/api/me/marketplace', self.cora)
        self.assertEqual(shown.get_json(), {
            'enabled': True, 'rate_cents': 2000, 'topics': ['art']})

    def test_a_field_left_out_keeps_its_value(self):
        self.put({'enabled': True, 'rate_cents': 2000, 'topics': ['art']})
        self.assertEqual(self.put({'rate_cents': 3000}).get_json(), {
            'enabled': True, 'rate_cents': 3000, 'topics': ['art']})
        self.assertEqual(self.put({'enabled': False}).get_json(), {
            'enabled': False, 'rate_cents': 3000, 'topics': ['art']})

    def test_only_a_creator_and_only_with_a_token(self):
        self.assertEqual(self.call('get', '/api/me/marketplace',
                                   self.plain).status_code, 403)
        self.assertEqual(self.put({'enabled': False}, self.plain).status_code,
                         403)
        self.assertEqual(self.call('get', '/api/me/marketplace').status_code,
                         401)
        self.assertEqual(self.count(MarketplaceProfile), 0)

    def test_the_service_errors_are_lazy(self):
        self.assertSponsorError(400, market.save_profile, self.cora,
                                {'enabled': True})
        self.assertSponsorError(400, market.clean_rate, 5)
        self.assertSponsorError(400, market.save_profile, self.cora,
                                {'topics': list(rules.TOPICS)})


class CreatorSearchTests(SponsorCase):
    def setUp(self):
        super().setUp()
        self.dan = self.add_user('dan', is_creator=True)
        self.eve = self.add_user('eve', is_creator=True)
        self.fay = self.add_user('fay', is_creator=True)
        self.gus = self.add_user('gus')
        for user, enabled, rate, topics in (
                (self.cora, True, 2000, ['fashion', 'art']),
                (self.dan, True, 5000, ['music']),
                (self.eve, False, 3000, ['art']),
                (self.fay, True, None, ['art']),
                (self.gus, True, 4000, ['art'])):
            db.session.add(MarketplaceProfile(
                user_id=user.id, enabled=enabled, rate_cents=rate,
                topics_json=json.dumps(topics)))
        db.session.commit()

    def names(self, query=''):
        response = self.call('get', '/api/brand/creators' + query, self.brand)
        self.assertEqual(response.status_code, 200, response.get_json())
        return [item['username'] for item in response.get_json()['items']]

    def test_the_opted_in_creators_are_listed_by_name(self):
        self.assertEqual(self.names(), ['cora', 'dan'])
        response = self.call('get', '/api/brand/creators', self.brand)
        item = response.get_json()['items'][0]
        self.assertEqual(item, {'id': self.cora.id, 'username': 'cora',
                                'rate_cents': 2000,
                                'topics': ['fashion', 'art']})

    def test_a_topic_filters(self):
        self.assertEqual(self.names('?topic=art'), ['cora'])
        self.assertEqual(self.names('?topic=music'), ['dan'])
        self.assertEqual(self.names('?topic=music&topic=art'),
                         ['cora', 'dan'])
        self.assertEqual(self.names('?topic=art,music'), ['cora', 'dan'])
        self.assertEqual(self.names('?topic=pets'), [])

    def test_an_unknown_topic_is_a_400(self):
        response = self.call('get', '/api/brand/creators?topic=nonsense',
                             self.brand)
        self.assertEqual(response.status_code, 400)

    def test_the_results_are_paged(self):
        response = self.call('get', '/api/brand/creators?per_page=1',
                             self.brand)
        body = response.get_json()
        self.assertEqual(len(body['items']), 1)
        self.assertEqual(body['_meta']['total_items'], 2)
        self.assertEqual(body['_meta']['total_pages'], 2)
        self.assertIsNotNone(body['_links']['next'])
        follow = self.client.get(
            body['_links']['next'],
            headers={'Authorization': 'Bearer ' + self.brand.token})
        self.assertEqual(follow.get_json()['items'][0]['username'], 'dan')

    def test_a_creator_who_is_also_the_brand_is_not_listed_to_themselves(self):
        self.cora.brand_status = 'approved'
        db.session.commit()
        response = self.call('get', '/api/brand/creators', self.cora)
        self.assertEqual(
            [item['username'] for item in response.get_json()['items']],
            ['dan'])

    def test_only_an_approved_brand_may_look(self):
        self.assertEqual(self.call('get', '/api/brand/creators',
                                   self.cora).status_code, 403)
        self.assertEqual(self.call('get', '/api/brand/creators').status_code,
                         401)

    def test_a_block_either_way_hides_the_creator_from_the_brand(self):
        db.session.add(UserBlock(blocker_id=self.cora.id,
                                 blocked_id=self.brand.id))
        db.session.commit()
        self.assertEqual(self.names(), ['dan'])
        self.assertEqual(self.names('?topic=art'), [])
        db.session.add(UserBlock(blocker_id=self.brand.id,
                                 blocked_id=self.dan.id))
        db.session.commit()
        self.assertEqual(self.names(), [])
        body = self.call('get', '/api/brand/creators', self.brand).get_json()
        self.assertEqual(body['_meta']['total_items'], 0)

    def test_a_block_between_other_users_hides_nobody(self):
        db.session.add_all([
            UserBlock(blocker_id=self.cora.id, blocked_id=self.dan.id),
            UserBlock(blocker_id=self.rival.id, blocked_id=self.cora.id),
            UserBlock(blocker_id=self.dan.id, blocked_id=self.plain.id)])
        db.session.commit()
        self.assertEqual(self.names(), ['cora', 'dan'])
        rival = self.call('get', '/api/brand/creators', self.rival)
        self.assertEqual(
            [item['username'] for item in rival.get_json()['items']], ['dan'])

    def test_the_listing_runs_the_same_queries_whatever_its_size(self):
        headers = {'Authorization': 'Bearer ' + self.brand.get_token()}
        db.session.commit()

        def listing():
            seen = []

            def record(conn, cursor, statement, *args):
                seen.append(statement)
            db.event.listen(db.engine, 'before_cursor_execute', record)
            try:
                response = self.client.get(
                    '/api/brand/creators?per_page=100', headers=headers)
            finally:
                db.event.remove(db.engine, 'before_cursor_execute', record)
            self.assertEqual(response.status_code, 200)
            return len(response.get_json()['items']), seen
        few, few_statements = listing()
        for number in range(8):
            creator = self.add_user('extra%d' % number, is_creator=True)
            db.session.add(MarketplaceProfile(
                user_id=creator.id, enabled=True, rate_cents=1500,
                topics_json=json.dumps(['art'])))
            db.session.add(UserBlock(blocker_id=creator.id,
                                     blocked_id=self.plain.id))
        db.session.commit()
        many, many_statements = listing()
        self.assertEqual((few, many), (2, 10))
        self.assertEqual(len(few_statements), len(many_statements),
                         many_statements)


class CampaignWriteTests(SponsorCase):
    def test_an_approved_brand_creates_a_draft(self):
        response = self.create()
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(body['status'], 'draft')
        self.assertEqual(body['name'], 'Spring launch')
        self.assertEqual(body['topics'], ['fashion'])
        self.assertEqual(body['required_words'], ['shoes'])
        self.assertEqual(body['budget_cents'], 20000)
        self.assertEqual(body['reserved_cents'], 0)
        self.assertIn(f"/api/brand/campaigns/{body['id']}",
                      response.headers['Location'])
        self.assertEqual(self.balance(self.brand), 0)
        self.assertEqual(self.count(LedgerEntry), 0)

    def test_a_brand_not_approved_gets_a_403(self):
        pending = self.add_user('pending', brand_status='pending')
        rejected = self.add_user('rejected', brand_status='rejected')
        for user in (self.plain, pending, rejected):
            with self.subTest(user=user.username):
                self.assertEqual(self.create(user=user).status_code, 403)
        self.assertEqual(self.count(Campaign), 0)
        self.assertEqual(self.create(user=self.brand).status_code, 201)
        self.assertEqual(self.call('post', '/api/brand/campaigns',
                                   body={}).status_code, 401)
        self.assertSponsorError(403, campaigns.create, self.plain,
                                self.campaign_body())

    def test_the_name_is_optional(self):
        body = self.campaign_body()
        del body['name'], body['required_words']
        response = self.create(body)
        self.assertEqual(response.get_json()['name'],
                         rules.DEFAULT_CAMPAIGN_NAME)
        self.assertEqual(response.get_json()['required_words'], [])

    def test_a_missing_field_is_a_400_that_names_it(self):
        for field in campaigns.REQUIRED_FIELDS:
            with self.subTest(field=field):
                body = self.campaign_body()
                del body[field]
                response = self.create(body)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.get_json()['message'])

    def test_the_budget_is_100_to_50000_dollars(self):
        for cents, status in ((9999, 400), (10000, 201), (5000000, 201),
                              (5000001, 400), (0, 400), (-20000, 400),
                              (True, 400), (20000.5, 400), ('20000', 400)):
            with self.subTest(cents=cents):
                response = self.create(self.campaign_body(
                    budget_cents=cents, daily_cap_cents=5000))
                self.assertEqual(response.status_code, status)

    def test_the_daily_cap_is_above_zero_and_within_the_budget(self):
        for cap, status in ((0, 400), (-1, 400), (1, 201), (20000, 201),
                            (20001, 400), (True, 400), ('500', 400)):
            with self.subTest(cap=cap):
                response = self.create(self.campaign_body(
                    daily_cap_cents=cap))
                self.assertEqual(response.status_code, status)

    def test_the_brief_is_up_to_2000_characters(self):
        for brief, status in (('x' * 2000, 201), ('x' * 2001, 400),
                              ('', 400), ('   ', 400), (None, 400),
                              (5, 400), ('a\x00b', 400)):
            with self.subTest(brief=brief and len(str(brief))):
                response = self.create(self.campaign_body(brief=brief))
                self.assertEqual(response.status_code, status)

    def test_only_the_brief_keeps_a_newline_and_a_tab(self):
        brief = 'Line one\n\tLine two'
        response = self.create(self.campaign_body(brief=brief))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['brief'], brief)
        for field in ('name', 'required_words'):
            for value in ('a\nb', 'a\tb'):
                with self.subTest(field=field, value=value):
                    value = [value] if field == 'required_words' else value
                    response = self.create(self.campaign_body(
                        **{field: value}))
                    self.assertEqual(response.status_code, 400)

    def test_text_with_control_characters_or_a_lone_surrogate_is_a_400(self):
        for value in REFUSED_TEXT:
            for field in ('name', 'brief', 'required_words'):
                with self.subTest(field=field, value=value):
                    sent = [value] if field == 'required_words' else value
                    response = self.create(self.campaign_body(
                        **{field: sent}))
                    self.assertEqual(response.status_code, 400)
        self.assertEqual(self.count(Campaign), 0)
        campaign_id = self.new_campaign()
        for value in REFUSED_TEXT:
            with self.subTest(edit=value):
                response = self.call(
                    'put', f'/api/brand/campaigns/{campaign_id}', self.brand,
                    {'brief': value})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.stored(campaign_id).brief, 'Show our new shoes.')
        self.assertSponsorError(400, text.clean_text, 'a\ud800b', 'name', 80)
        self.assertSponsorError(400, text.clean_text, 'a\ud800b', 'brief',
                                80, line_breaks=True)
        letters = '\u00e9\u4e2d\U00010400'
        self.assertEqual(text.clean_text(' a%s ' % letters, 'name', 80),
                         'a' + letters)

    def test_a_name_of_null_is_a_400_and_a_name_left_out_is_kept(self):
        response = self.create(self.campaign_body(name=None))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.count(Campaign), 0)
        campaign_id = self.new_campaign(name='Kept')
        url = f'/api/brand/campaigns/{campaign_id}'
        response = self.call('put', url, self.brand, {'name': None})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.stored(campaign_id).name, 'Kept')
        response = self.call('put', url, self.brand, {'brief': 'New brief'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['name'], 'Kept')
        self.assertSponsorError(400, campaigns.update, self.brand,
                                campaign_id, {'name': None})

    def test_the_name_is_up_to_80_characters(self):
        for name, status in (('x' * 80, 201), ('x' * 81, 400), ('  ', 400)):
            with self.subTest(name=len(name)):
                response = self.create(self.campaign_body(name=name))
                self.assertEqual(response.status_code, status)

    def test_the_topics_come_from_the_list(self):
        topics = list(rules.TOPICS)
        for chosen, status in ((topics[:1], 201), (topics[:5], 201),
                               (topics[:6], 400), (['nonsense'], 400),
                               ('fashion', 400), (None, 400)):
            with self.subTest(chosen=chosen):
                response = self.create(self.campaign_body(topics=chosen))
                self.assertEqual(response.status_code, status)

    def test_a_campaign_that_ends_in_the_past_is_a_400(self):
        today = utcnow().date()
        yesterday = today - timedelta(days=1)
        for starts_on, ends_on, status in (
                (yesterday - timedelta(days=5), yesterday, 400),
                (today - timedelta(days=40), yesterday, 400),
                (yesterday, today, 201),
                (today, today, 201)):
            with self.subTest(starts_on=starts_on, ends_on=ends_on):
                response = self.create(self.campaign_body(
                    starts_on=starts_on.isoformat(),
                    ends_on=ends_on.isoformat()))
                self.assertEqual(response.status_code, status)
        self.assertEqual(self.count(Campaign), 2)
        self.assertSponsorError(400, campaigns.create, self.brand,
                                self.campaign_body(
                                    starts_on=yesterday.isoformat(),
                                    ends_on=yesterday.isoformat()))

    def test_the_dates_are_at_most_60_days_apart(self):
        today = utcnow().date()

        def ends_in(days):
            return (today + timedelta(days=days)).isoformat()
        for ends_on, status in ((ends_in(60), 201), (ends_in(61), 400),
                                (ends_in(0), 201), (ends_in(-1), 400),
                                ('2026/12/31', 400), ('2026-02-30', 400),
                                ('20261231', 400), (None, 400), (20261231,
                                                                 400)):
            with self.subTest(ends_on=ends_on):
                response = self.create(self.campaign_body(
                    starts_on=today.isoformat(), ends_on=ends_on))
                self.assertEqual(response.status_code, status)

    def test_the_required_words_are_limited(self):
        for words, status in (([], 201), (['a'] * 11, 201),
                              ([f'w{n}' for n in range(10)], 201),
                              ([f'w{n}' for n in range(11)], 400),
                              (['x' * 40], 201), (['x' * 41], 400),
                              ([''], 400), ([5], 400), ('shoes', 400),
                              (None, 400)):
            with self.subTest(words=str(words)[:30]):
                response = self.create(self.campaign_body(
                    required_words=words))
                self.assertEqual(response.status_code, status)

    def test_a_long_list_is_refused_before_repeats_are_dropped(self):
        limit = rules.LIST_ITEMS_MAX
        for field, repeated in (('required_words', 'shoes'),
                                ('topics', 'fashion')):
            for count, status in ((limit, 201), (limit + 1, 400),
                                  (100000, 400)):
                with self.subTest(field=field, count=count):
                    response = self.create(self.campaign_body(
                        **{field: [repeated] * count}))
                    self.assertEqual(response.status_code, status)
        self.assertSponsorError(400, campaigns.clean_words,
                                ['shoes'] * (limit + 1))

    def test_a_required_word_is_kept_once_whatever_its_case(self):
        response = self.create(self.campaign_body(
            required_words=['Shoes', ' shoes ', 'SHOES', 'laces']))
        self.assertEqual(response.get_json()['required_words'],
                         ['Shoes', 'laces'])

    def test_a_brand_reads_only_its_own_campaigns(self):
        mine = self.new_campaign()
        theirs = self.new_campaign(user=self.rival)
        shown = self.call('get', f'/api/brand/campaigns/{mine}', self.brand)
        self.assertEqual(shown.status_code, 200)
        self.assertEqual(shown.get_json()['id'], mine)
        self.assertEqual(self.call('get', f'/api/brand/campaigns/{theirs}',
                                   self.brand).status_code, 404)
        listed = self.call('get', '/api/brand/campaigns', self.brand)
        self.assertEqual([item['id'] for item in listed.get_json()['items']],
                         [mine])
        for method, path in (('put', ''), ('post', '/launch'),
                             ('post', '/pause'), ('post', '/resume'),
                             ('post', '/cancel')):
            with self.subTest(method=method, path=path):
                response = self.call(
                    method, f'/api/brand/campaigns/{theirs}{path}',
                    self.brand, {})
                self.assertEqual(response.status_code, 404)
        self.assertEqual(self.stored(theirs).status, 'draft')

    def test_the_list_is_newest_first_and_filters_by_state(self):
        first = self.new_campaign()
        second = self.new_campaign()
        self.fund(self.brand, 20000)
        self.move(first, 'launch')
        everything = self.call('get', '/api/brand/campaigns', self.brand)
        self.assertEqual(
            [item['id'] for item in everything.get_json()['items']],
            [second, first])
        running = self.call('get', '/api/brand/campaigns?status=running',
                            self.brand)
        self.assertEqual(
            [item['id'] for item in running.get_json()['items']], [first])
        bad = self.call('get', '/api/brand/campaigns?status=nonsense',
                        self.brand)
        self.assertEqual(bad.status_code, 400)

    def test_an_id_that_is_too_big_is_a_404(self):
        for too_big in (0, BIG_ID):
            for method, suffix in (('get', ''), ('put', ''), ('delete', ''),
                                   ('post', '/launch'), ('post', '/pause'),
                                   ('post', '/resume'), ('post', '/cancel')):
                with self.subTest(id=too_big, method=method, suffix=suffix):
                    response = self.call(
                        method, f'/api/brand/campaigns/{too_big}{suffix}',
                        self.brand, {})
                    self.assertEqual(response.status_code, 404)

    def test_a_draft_is_edited_as_a_whole(self):
        campaign_id = self.new_campaign(daily_cap_cents=15000)
        url = f'/api/brand/campaigns/{campaign_id}'
        response = self.call('put', url, self.brand, {'name': 'Renamed'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['name'], 'Renamed')
        self.assertEqual(response.get_json()['budget_cents'], 20000)
        low = self.call('put', url, self.brand, {'budget_cents': 10000})
        self.assertEqual(low.status_code, 400)
        self.assertEqual(self.stored(campaign_id).budget_cents, 20000)
        both = self.call('put', url, self.brand, {
            'budget_cents': 10000, 'daily_cap_cents': 1000,
            'topics': ['art', 'music'], 'required_words': []})
        self.assertEqual(both.status_code, 200)
        self.assertEqual(both.get_json()['topics'], ['music', 'art'])
        self.assertEqual(both.get_json()['required_words'], [])

    def test_an_edit_may_not_move_the_end_into_the_past(self):
        today = utcnow().date()
        campaign_id = self.new_campaign()
        url = f'/api/brand/campaigns/{campaign_id}'
        yesterday = (today - timedelta(days=1)).isoformat()
        response = self.call('put', url, self.brand, {
            'starts_on': yesterday, 'ends_on': yesterday})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.stored(campaign_id).ends_on,
                         today + timedelta(days=30))
        stale = self.stored(campaign_id)
        stale.starts_on = today - timedelta(days=10)
        stale.ends_on = today - timedelta(days=5)
        db.session.commit()
        response = self.call('put', url, self.brand, {'name': 'Renamed'})
        self.assertEqual(response.status_code, 200)

    def test_a_campaign_that_was_launched_cannot_be_edited(self):
        campaign_id = self.launched()
        response = self.call('put', f'/api/brand/campaigns/{campaign_id}',
                             self.brand, {'name': 'Renamed'})
        self.assertEqual(response.status_code, 409)
        self.assertIn('running', response.get_json()['message'])
        self.assertEqual(self.stored(campaign_id).name, 'Spring launch')

    def test_a_draft_can_be_deleted(self):
        campaign_id = self.new_campaign()
        other_id = self.new_campaign()
        url = f'/api/brand/campaigns/{campaign_id}'
        response = self.call('delete', url, self.brand)
        self.assertEqual(response.status_code, 204)
        self.assertIsNone(self.stored(campaign_id))
        self.assertIsNotNone(self.stored(other_id))
        self.assertEqual(self.call('get', url, self.brand).status_code, 404)
        self.assertEqual(self.call('delete', url, self.brand).status_code,
                         404)
        self.assertEqual(self.count(LedgerEntry), 0)
        log = db.session.scalars(sa.select(AuditLog).where(
            AuditLog.target_type == 'campaign')).one()
        self.assertEqual(
            (log.action, log.target_id, log.actor_id, json.loads(
                log.detail_json)),
            ('brand_campaign_ended', campaign_id, self.brand.id,
             {'outcome': 'deleted', 'returned_cents': 0}))

    def test_a_campaign_that_was_launched_cannot_be_deleted(self):
        campaign_id = self.launched()
        url = f'/api/brand/campaigns/{campaign_id}'
        for state in ('running', 'paused', 'cancelled'):
            if state == 'paused':
                self.move(campaign_id, 'pause')
            elif state == 'cancelled':
                self.move(campaign_id, 'cancel')
            with self.subTest(state=state):
                response = self.call('delete', url, self.brand)
                self.assertEqual(response.status_code, 409)
                self.assertIn(state, response.get_json()['message'])
                self.assertEqual(self.stored(campaign_id).status, state)
        self.check_books()

    def test_only_the_brand_deletes_its_own_draft(self):
        theirs = self.new_campaign(user=self.rival)
        url = f'/api/brand/campaigns/{theirs}'
        self.assertEqual(self.call('delete', url, self.brand).status_code,
                         404)
        self.assertEqual(self.call('delete', url).status_code, 401)
        self.assertEqual(self.call('delete', url, self.plain).status_code,
                         403)
        self.assertIsNotNone(self.stored(theirs))
        for too_big in (0, BIG_ID):
            response = self.call(
                'delete', f'/api/brand/campaigns/{too_big}', self.brand)
            self.assertEqual(response.status_code, 404)
        self.assertSponsorError(404, campaigns.delete, self.brand, 999)
        self.assertSponsorError(404, campaigns.delete, self.brand, theirs)
        campaign_id = self.launched()
        self.assertSponsorError(409, campaigns.delete, self.brand,
                                campaign_id)

    def test_a_token_and_the_brand_role_are_needed(self):
        self.assertEqual(self.call('get', '/api/brand/campaigns').status_code,
                         401)
        for method in ('get', 'post'):
            self.assertEqual(self.call(
                method, '/api/brand/campaigns', self.plain,
                self.campaign_body()).status_code, 403)

    def test_the_service_errors_are_lazy(self):
        self.assertSponsorError(400, campaigns.create, self.brand, {})
        self.assertSponsorError(
            400, campaigns.create, self.brand,
            self.campaign_body(budget_cents=1))
        self.assertSponsorError(404, campaigns.get_for_brand, self.brand, 999)
        self.assertSponsorError(404, campaigns.update, self.brand, 999, {})
        self.assertSponsorError(400, campaigns.campaigns_query, self.brand,
                                'nonsense')


class LaunchAndMoveTests(SponsorCase):
    ALLOWED = {
        'draft': {'launch', 'cancel'},
        'running': {'pause', 'cancel', 'complete'},
        'paused': {'resume', 'cancel', 'complete'}, 'cancelled': set(),
        'completed': set()}
    PATH = {
        'draft': [], 'running': ['launch'], 'paused': ['launch', 'pause'],
        'cancelled': ['launch', 'cancel'],
        'completed': ['launch', 'complete']}

    def test_launch_reserves_the_budget_once(self):
        self.fund(self.brand, 30000)
        campaign_id = self.new_campaign()
        body = self.move(campaign_id, 'launch')
        self.assertEqual(body['status'], 'running')
        self.assertEqual(body['reserved_cents'], 20000)
        self.assertIsNotNone(body['launched_at'])
        self.assertEqual(self.balance(self.brand), 10000)
        self.assertEqual(self.campaign_balance(campaign_id), 20000)
        again = self.call('post', f'/api/brand/campaigns/{campaign_id}/launch',
                          self.brand)
        self.assertEqual(again.status_code, 409)
        self.assertIn('running', again.get_json()['message'])
        self.assertEqual(self.balance(self.brand), 10000)
        self.assertEqual(self.campaign_balance(campaign_id), 20000)
        self.assertEqual(len(self.rows('campaign_launch')), 2)
        self.assertEqual(self.stored(campaign_id).reserved_cents, 20000)
        self.check_books()

    def test_the_reserve_is_not_written_twice_when_asked_again(self):
        self.fund(self.brand, 50000)
        campaign_id = self.new_campaign()
        self.move(campaign_id, 'launch')
        budget.reserve(self.stored(campaign_id))
        db.session.commit()
        self.assertEqual(len(self.rows('campaign_launch')), 2)
        self.assertEqual(self.balance(self.brand), 30000)
        self.assertEqual(self.campaign_balance(campaign_id), 20000)

    def test_launch_is_refused_when_the_balance_is_short(self):
        self.fund(self.brand, 19999)
        campaign_id = self.new_campaign()
        response = self.call(
            'post', f'/api/brand/campaigns/{campaign_id}/launch', self.brand)
        self.assertEqual(response.status_code, 409)
        self.assertIn('0.01', response.get_json()['message'])
        campaign = self.stored(campaign_id)
        self.assertEqual(campaign.status, 'draft')
        self.assertEqual(campaign.reserved_cents, 0)
        self.assertIsNone(campaign.launched_at)
        self.assertEqual(self.balance(self.brand), 19999)
        self.assertEqual(self.campaign_balance(campaign_id), 0)
        self.assertEqual(self.rows('campaign_launch'), [])
        self.fund(self.brand, 1)
        self.move(campaign_id, 'launch')
        self.assertEqual(self.balance(self.brand), 0)
        self.check_books()

    def test_launch_locks_both_accounts_before_the_balance_is_read(self):
        self.fund(self.brand, 30000)
        campaign_id = self.new_campaign()
        calls = []
        real_lock, real_balance = ledger.lock_accounts, ledger.balance

        def lock(names):
            calls.append(('lock', set(names)))
            return real_lock(names)

        def read(account):
            calls.append(('balance', account))
            return real_balance(account)
        with mock.patch.object(ledger, 'lock_accounts', side_effect=lock):
            with mock.patch.object(ledger, 'balance', side_effect=read):
                budget.reserve(self.stored(campaign_id))
        db.session.commit()
        accounts = {ledger.campaign_account(campaign_id),
                    ledger.user_account(self.brand.id)}
        self.assertEqual(calls[0], ('lock', accounts))
        self.assertEqual(calls[1], ('balance', ledger.user_account(
            self.brand.id)))
        self.assertEqual(self.balance(self.brand), 10000)
        self.assertEqual(self.campaign_balance(campaign_id), 20000)

    def test_a_brand_with_no_money_cannot_launch(self):
        campaign_id = self.new_campaign()
        response = self.call(
            'post', f'/api/brand/campaigns/{campaign_id}/launch', self.brand)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.stored(campaign_id).status, 'draft')

    def test_another_campaign_does_not_share_the_reserve(self):
        self.fund(self.brand, 30000)
        first = self.new_campaign()
        second = self.new_campaign()
        self.move(first, 'launch')
        response = self.call(
            'post', f'/api/brand/campaigns/{second}/launch', self.brand)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.balance(self.brand), 10000)
        self.assertEqual(self.campaign_balance(second), 0)

    def test_only_an_approved_brand_launches(self):
        campaign_id = self.new_campaign()
        self.brand.brand_status = 'rejected'
        db.session.commit()
        response = self.call(
            'post', f'/api/brand/campaigns/{campaign_id}/launch', self.brand)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.stored(campaign_id).status, 'draft')

    def test_launch_is_refused_when_the_end_date_has_passed(self):
        self.fund(self.brand, 30000)
        campaign_id = self.new_campaign()
        in_forty_five_days = utcnow() + timedelta(days=45)
        self.assertSponsorError(
            400, campaigns.launch_campaign, self.brand, campaign_id,
            in_forty_five_days)
        db.session.rollback()
        campaign = self.stored(campaign_id)
        self.assertEqual(campaign.status, 'draft')
        self.assertEqual(campaign.reserved_cents, 0)
        self.assertEqual(self.balance(self.brand), 30000)
        self.assertEqual(self.rows('campaign_launch'), [])
        campaign.starts_on = utcnow().date() - timedelta(days=10)
        campaign.ends_on = utcnow().date() - timedelta(days=1)
        db.session.commit()
        response = self.call(
            'post', f'/api/brand/campaigns/{campaign_id}/launch', self.brand)
        self.assertEqual(response.status_code, 400)
        self.assertIn('past', response.get_json()['message'])
        self.assertEqual(self.stored(campaign_id).status, 'draft')
        self.assertEqual(self.balance(self.brand), 30000)
        campaign.ends_on = utcnow().date()
        db.session.commit()
        self.assertEqual(self.move(campaign_id, 'launch')['status'],
                         'running')

    def test_a_draft_can_be_cancelled_and_nothing_returns(self):
        self.fund(self.brand, 30000)
        campaign_id = self.new_campaign()
        body = self.move(campaign_id, 'cancel')
        self.assertEqual(body['status'], 'cancelled')
        self.assertIsNotNone(body['cancelled_at'])
        self.assertEqual(body['reserved_cents'], 0)
        self.assertEqual(body['returned_cents'], 0)
        self.assertEqual(self.balance(self.brand), 30000)
        self.assertEqual(self.campaign_balance(campaign_id), 0)
        self.assertEqual(self.rows('unspent_return'), [])
        self.assertEqual(self.rows('campaign_launch'), [])
        self.assertEqual(self.count(LedgerAccount), 2)
        log = db.session.scalars(sa.select(AuditLog).where(
            AuditLog.target_type == 'campaign')).one()
        self.assertEqual(json.loads(log.detail_json),
                         {'outcome': 'cancelled', 'returned_cents': 0})
        for action in ('launch', 'cancel', 'pause', 'resume'):
            with self.subTest(action=action):
                response = self.call(
                    'post', f'/api/brand/campaigns/{campaign_id}/{action}',
                    self.brand)
                self.assertEqual(response.status_code, 409)
                self.assertIn('cancelled', response.get_json()['message'])
        self.check_books()

    def test_pause_and_resume_move_no_money(self):
        campaign_id = self.launched()
        paused = self.move(campaign_id, 'pause')
        self.assertEqual(paused['status'], 'paused')
        self.assertIsNotNone(paused['paused_at'])
        resumed = self.move(campaign_id, 'resume')
        self.assertEqual(resumed['status'], 'running')
        self.assertIsNone(resumed['paused_at'])
        self.assertEqual(self.campaign_balance(campaign_id), 20000)
        self.assertEqual(self.count(LedgerEntry), 4)

    def test_every_move_follows_the_state_table(self):
        self.fund(self.brand, 2000000)
        for state, allowed in self.ALLOWED.items():
            for action in ('launch', 'pause', 'resume', 'cancel', 'complete'):
                with self.subTest(state=state, action=action):
                    campaign_id = self.new_campaign(
                        budget_cents=10000, daily_cap_cents=1000)
                    for step in self.PATH[state]:
                        self.move(campaign_id, step)
                    self.assertEqual(self.stored(campaign_id).status, state)
                    if action in allowed:
                        self.move(campaign_id, action)
                        self.assertNotEqual(
                            self.stored(campaign_id).status, state)
                    else:
                        self.assertIllegal(campaign_id, action, state)

    def assertIllegal(self, campaign_id, action, state):
        """The move is a 409 that names the state, and nothing changed."""
        entries = self.count(LedgerEntry)
        if action == 'complete':
            error = self.assertSponsorError(
                409, campaigns.complete,
                db.session.get(Campaign, campaign_id))
            self.assertIn(state, str(self.message(error)))
        else:
            response = self.call(
                'post', f'/api/brand/campaigns/{campaign_id}/{action}',
                self.brand)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.get_json()['error'], 'Conflict')
            self.assertIn(state, response.get_json()['message'])
        db.session.rollback()
        self.assertEqual(self.stored(campaign_id).status, state)
        self.assertEqual(self.count(LedgerEntry), entries)

    def message(self, error):
        with self.app.test_request_context():
            return str(error.message)

    def test_a_cancelled_campaign_cannot_be_restarted(self):
        campaign_id = self.launched()
        self.move(campaign_id, 'cancel')
        for action in ('launch', 'resume', 'pause', 'cancel'):
            with self.subTest(action=action):
                response = self.call(
                    'post', f'/api/brand/campaigns/{campaign_id}/{action}',
                    self.brand)
                self.assertEqual(response.status_code, 409)
                self.assertIn('cancelled', response.get_json()['message'])

    def test_an_action_that_is_not_a_move_is_a_404(self):
        campaign_id = self.new_campaign()
        for action in ('complete', 'delete', 'stop'):
            with self.subTest(action=action):
                response = self.call(
                    'post', f'/api/brand/campaigns/{campaign_id}/{action}',
                    self.brand)
                self.assertEqual(response.status_code, 404)

    def test_the_move_errors_are_lazy(self):
        campaign_id = self.new_campaign()
        db.session.commit()
        self.assertSponsorError(409, campaigns.pause, self.brand, campaign_id)
        self.assertSponsorError(409, campaigns.resume, self.brand,
                                campaign_id)
        self.assertSponsorError(404, campaigns.cancel, self.rival,
                                campaign_id)
        error = self.assertSponsorError(409, campaigns.pause, self.brand,
                                        campaign_id)
        self.assertIn('draft', self.message(error))
        self.assertIn('paused', self.message(error))
        campaigns.cancel(self.brand, campaign_id)
        db.session.commit()
        self.assertSponsorError(409, campaigns.cancel, self.brand,
                                campaign_id)
        self.assertSponsorError(409, campaigns.launch_campaign, self.brand,
                                campaign_id)


class ReturnTests(SponsorCase):
    def spend(self, campaign_id, views=700, settled=3000):
        """What the pacing and offers cards do to a running campaign: views
        are charged to the platform and a creator is paid, both from the
        campaign's account."""
        ledger.post_promoted_view('view:%d' % campaign_id, campaign_id, views)
        ledger.post_settlement('settle:%d' % campaign_id, campaign_id,
                               self.cora.id, settled)
        campaign = db.session.get(Campaign, campaign_id)
        campaign.spent_cents = views
        campaign.settled_cents = settled
        db.session.commit()

    def test_cancel_returns_what_is_left_once(self):
        campaign_id = self.launched()
        self.spend(campaign_id)
        body = self.move(campaign_id, 'cancel')
        self.assertEqual(body['status'], 'cancelled')
        self.assertEqual(body['returned_cents'], 16300)
        self.assertIsNotNone(body['cancelled_at'])
        self.assertEqual(self.campaign_balance(campaign_id), 0)
        self.assertEqual(self.balance(self.brand), 10000 + 16300)
        again = self.call(
            'post', f'/api/brand/campaigns/{campaign_id}/cancel', self.brand)
        self.assertEqual(again.status_code, 409)
        campaign = self.stored(campaign_id)
        self.assertEqual(budget.return_unspent(campaign), 0)
        db.session.commit()
        self.assertEqual(len(self.rows('unspent_return')), 2)
        self.assertEqual(self.stored(campaign_id).returned_cents, 16300)
        self.assertEqual(self.balance(self.brand), 26300)
        self.check_books()

    def test_completion_returns_what_is_left_once(self):
        campaign_id = self.launched()
        self.spend(campaign_id, views=1000, settled=2000)
        campaigns.complete(db.session.get(Campaign, campaign_id))
        db.session.commit()
        campaign = self.stored(campaign_id)
        self.assertEqual(campaign.status, 'completed')
        self.assertIsNotNone(campaign.completed_at)
        self.assertIsNone(campaign.cancelled_at)
        self.assertEqual(campaign.returned_cents, 17000)
        self.assertEqual(self.balance(self.brand), 10000 + 17000)
        self.assertSponsorError(409, campaigns.complete, campaign)
        self.assertSponsorError(409, campaigns.cancel, self.brand,
                                campaign_id)
        db.session.rollback()
        self.assertEqual(len(self.rows('unspent_return')), 2)
        self.check_books()

    def test_a_campaign_that_spent_everything_returns_nothing(self):
        campaign_id = self.launched(budget_cents=10000)
        self.spend(campaign_id, views=4000, settled=6000)
        body = self.move(campaign_id, 'cancel')
        self.assertEqual(body['returned_cents'], 0)
        self.assertEqual(self.rows('unspent_return'), [])
        self.assertEqual(self.balance(self.brand), 10000)

    def test_a_paused_campaign_can_be_cancelled_or_completed(self):
        for action in ('cancel', 'complete'):
            with self.subTest(action=action):
                before = self.balance(self.brand)
                campaign_id = self.launched(budget_cents=10000)
                self.move(campaign_id, 'pause')
                self.move(campaign_id, action)
                campaign = self.stored(campaign_id)
                self.assertEqual(campaign.returned_cents, 10000)
                self.assertIsNone(campaign.paused_at)
                self.assertEqual(self.balance(self.brand), before + 20000)
        self.check_books()

    def test_an_unlaunched_campaign_holds_nothing_to_return(self):
        campaign_id = self.new_campaign()
        self.assertEqual(budget.return_unspent(self.stored(campaign_id)), 0)
        self.assertEqual(self.count(LedgerEntry), 0)

    def offer(self, campaign_id, status, rate=2000, settled=False):
        """An offer of the brand to a new creator, in `status`."""
        creator = self.add_user('c_%s_%d' % (status, self.count(User)),
                                is_creator=True)
        offer = Offer(
            campaign_id=campaign_id, brand_id=self.brand.id,
            creator_id=creator.id, rate_cents=rate, status=status,
            expires_at=utcnow() + timedelta(days=7),
            settled_at=utcnow() if settled else None)
        db.session.add(offer)
        db.session.commit()
        return offer

    def returns(self):
        """The amounts of the unspent_return rows, campaign side first."""
        return [row.amount_cents for row in self.rows('unspent_return')]

    def test_ending_withdraws_the_open_offers_and_no_others(self):
        campaign_id = self.launched()
        other_id = self.new_campaign()
        names = ('sent', 'accepted', 'submitted', 'in_review',
                 'changes_requested', 'approved', 'posted', 'declined')
        offers = {name: self.offer(campaign_id, name) for name in names}
        elsewhere = self.offer(other_id, 'sent')
        self.move(campaign_id, 'cancel')
        db.session.expire_all()
        self.assertEqual(
            {name: offer.status for name, offer in offers.items()},
            {'sent': 'cancelled', 'accepted': 'cancelled',
             'submitted': 'cancelled', 'in_review': 'cancelled',
             'changes_requested': 'cancelled', 'approved': 'approved',
             'posted': 'posted', 'declined': 'declined'})
        self.assertEqual(elsewhere.status, 'sent')
        campaign = self.stored(campaign_id)
        self.assertEqual(campaign.returned_cents, 20000 - 2 * 2000)
        self.assertEqual(self.campaign_balance(campaign_id), 2 * 2000)
        self.assertEqual(self.balance(self.brand), 10000 + 16000)
        self.check_books()

    def test_cancelling_leaves_the_rate_of_an_approved_offer_in_the_campaign(
            self):
        campaign_id = self.launched(budget_cents=10000)
        self.offer(campaign_id, 'approved', rate=3000)
        body = self.move(campaign_id, 'cancel')
        self.assertEqual(body['status'], 'cancelled')
        self.assertEqual(body['returned_cents'], 7000)
        self.assertEqual(self.campaign_balance(campaign_id), 3000)
        self.assertEqual(self.balance(self.brand), 10000 + 7000)
        self.assertEqual(self.returns(), [-7000, 7000])
        ended = db.session.scalars(
            sa.select(AuditLog).where(
                AuditLog.action == 'brand_campaign_ended')).one()
        self.assertEqual(json.loads(ended.detail_json),
                         {'outcome': 'cancelled', 'returned_cents': 7000})
        self.check_books()

    def test_completing_leaves_the_rate_of_a_posted_unsettled_offer(self):
        campaign_id = self.launched(budget_cents=10000)
        self.spend(campaign_id, views=1000, settled=2000)
        self.offer(campaign_id, 'posted', rate=2500)
        campaigns.complete(db.session.get(Campaign, campaign_id))
        db.session.commit()
        campaign = self.stored(campaign_id)
        self.assertEqual(campaign.status, 'completed')
        self.assertEqual(campaign.returned_cents, 10000 - 1000 - 2000 - 2500)
        self.assertEqual(self.campaign_balance(campaign_id), 2500)
        self.assertEqual(self.balance(self.brand), 10000 + 4500)
        self.check_books()

    def test_an_offer_that_was_settled_is_not_owed_again(self):
        campaign_id = self.launched(budget_cents=10000)
        self.spend(campaign_id, views=500, settled=2000)
        self.offer(campaign_id, 'posted', rate=2000, settled=True)
        self.offer(campaign_id, 'approved', rate=1500, settled=True)
        body = self.move(campaign_id, 'cancel')
        self.assertEqual(body['returned_cents'], 10000 - 500 - 2000)
        self.assertEqual(self.campaign_balance(campaign_id), 0)
        self.check_books()

    def test_what_is_owed_is_never_more_than_the_account_holds(self):
        campaign_id = self.launched(budget_cents=10000)
        self.spend(campaign_id, views=4000, settled=4000)
        self.offer(campaign_id, 'approved', rate=5000)
        body = self.move(campaign_id, 'cancel')
        self.assertEqual(body['returned_cents'], 0)
        self.assertEqual(self.returns(), [])
        self.assertEqual(self.campaign_balance(campaign_id), 2000)
        self.assertEqual(self.balance(self.brand), 10000)
        self.check_books()

    def test_what_is_owed_is_not_returned_by_a_second_call(self):
        campaign_id = self.launched(budget_cents=10000)
        self.offer(campaign_id, 'approved', rate=3000)
        self.move(campaign_id, 'cancel')
        self.assertEqual(budget.return_unspent(self.stored(campaign_id)), 0)
        db.session.commit()
        self.assertEqual(self.returns(), [-7000, 7000])
        self.assertEqual(self.campaign_balance(campaign_id), 3000)
        self.assertEqual(self.stored(campaign_id).returned_cents, 7000)

    def test_open_offers_and_unsettled_approved_or_posted_ones_are_committed(
            self):
        campaign_id = self.launched()
        other_id = self.new_campaign()
        self.assertEqual(budget.committed_cents(self.stored(campaign_id)), 0)
        offers = {}
        for status, rate, settled in (
                ('sent', 100, False), ('accepted', 200, False),
                ('submitted', 300, False), ('in_review', 400, False),
                ('changes_requested', 500, False), ('declined', 600, False),
                ('expired', 700, False), ('cancelled', 800, False),
                ('approved', 1000, False), ('posted', 2000, False),
                ('approved', 4000, True), ('posted', 8000, True)):
            offers[status, settled] = self.offer(
                campaign_id, status, rate, settled)
        self.offer(other_id, 'approved', 16000)
        self.assertEqual(budget.committed_cents(self.stored(campaign_id)),
                         100 + 200 + 300 + 400 + 500 + 1000 + 2000)
        self.assertEqual(budget.committed_cents(self.stored(other_id)), 16000)
        self.assertEqual(
            budget.committed_cents(self.stored(campaign_id),
                                   excluding=offers['submitted', False].id),
            100 + 200 + 400 + 500 + 1000 + 2000)

    def test_the_brand_is_told_and_the_audit_log_keeps_the_events(self):
        campaign_id = self.launched()
        self.move(campaign_id, 'cancel')
        notice = db.session.scalar(sa.select(Notice).where(
            Notice.user_id == self.brand.id,
            Notice.kind == 'brand_campaign_ended'))
        data = json.loads(notice.data_json)
        self.assertEqual(data['campaign_id'], campaign_id)
        self.assertIn('cancelled', data['text'])
        self.assertEqual(data['url'], '/brand')
        actions = db.session.scalars(
            sa.select(AuditLog).where(AuditLog.target_type == 'campaign')
            .order_by(AuditLog.id)).all()
        self.assertEqual([log.action for log in actions],
                         ['brand_campaign_launched', 'brand_campaign_ended'])
        self.assertEqual({log.actor_id for log in actions}, {self.brand.id})
        self.assertEqual(json.loads(actions[1].detail_json),
                         {'outcome': 'cancelled', 'returned_cents': 20000})


class TopupTests(SponsorCase):
    FRESH = object()
    keys = 0

    def card(self, user=None):
        card = cards.add_card(user or self.brand, OK_CARD, 12,
                              utcnow().year + 2, CVC)
        db.session.commit()
        return card.token

    def topup(self, cents, token, user=None, key=FRESH):
        """POST a top-up with a new Idempotency-Key, with `key` when it is
        given, or with none when `key` is None."""
        if key is self.FRESH:
            self.keys += 1
            key = 'click-%d' % self.keys
        headers = {'Idempotency-Key': key} if key is not None else {}
        return self.call(
            'post', '/api/brand/topup', user or self.brand,
            {'amount_cents': cents, 'card_token': token}, **headers)

    def assertNothingWritten(self):
        self.assertEqual(self.balance(self.brand), 0)
        self.assertEqual(self.count(Payment), 0)
        self.assertEqual(self.count(LedgerEntry), 0)
        self.assertEqual(self.count(AuditLog), 0)

    def test_a_top_up_charges_the_card_and_credits_the_balance(self):
        token = self.card()
        response = self.topup(25000, token)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json(), {
            'amount_cents': 25000, 'balance_cents': 25000})
        shown = self.call('get', '/api/brand', self.brand).get_json()
        self.assertEqual(shown['balance_cents'], 25000)
        self.assertEqual(self.balance(self.brand), 25000)
        self.assertEqual(ledger.balance(ledger.EXTERNAL), -25000)
        payment = db.session.scalar(sa.select(Payment))
        self.assertEqual((payment.kind, payment.amount_cents,
                          payment.status), ('topup', 25000, 'succeeded'))
        self.assertEqual(
            [log.action for log in db.session.scalars(sa.select(AuditLog))],
            ['brand_topup'])
        self.check_books()

    def test_a_top_up_needs_an_idempotency_key(self):
        token = self.card()
        for _ in range(2):
            response = self.topup(25000, token, key=None)
            self.assertEqual(response.status_code, 400)
            self.assertIn('Idempotency-Key', response.get_json()['message'])
        for key in ('', '   '):
            with self.subTest(key=key):
                self.assertEqual(
                    self.topup(25000, token, key=key).status_code, 400)
        self.assertNothingWritten()

    def test_a_key_in_the_body_stands_in_for_the_header(self):
        token = self.card()

        def send(key):
            return self.call(
                'post', '/api/brand/topup', self.brand,
                {'amount_cents': 25000, 'card_token': token,
                 'idempotency_key': key})
        self.assertEqual(send('body-1').status_code, 201)
        self.assertEqual(send('body-1').get_json()['balance_cents'], 25000)
        self.assertEqual(self.count(Payment), 1)
        for key in (None, '', 5, ['body-2'], 'a\x00b', 'a b'):
            with self.subTest(key=key):
                self.assertEqual(send(key).status_code, 400)
        self.assertEqual(self.balance(self.brand), 25000)
        self.assertEqual(self.count(Payment), 1)

    def test_a_second_top_up_adds_to_the_first(self):
        token = self.card()
        self.topup(25000, token, key='first')
        response = self.topup(5000, token, key='second')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['balance_cents'], 30000)
        self.assertEqual(self.count(Payment), 2)
        again = self.topup(5000, token, key='third')
        self.assertEqual(again.get_json()['balance_cents'], 35000)
        self.assertEqual(self.count(Payment), 3)
        self.check_books()

    def test_a_declined_card_is_a_402_and_writes_nothing(self):
        response = self.call(
            'post', '/api/payments/cards', self.brand,
            {'number': DECLINED_CARD, 'exp_month': 12,
             'exp_year': utcnow().year + 2, 'cvc': CVC})
        self.assertEqual(response.status_code, 402)
        self.assertEqual(self.count(PaymentMethod), 0)
        token = self.card()
        card = db.session.scalar(sa.select(PaymentMethod))
        card.deleted_at = utcnow()
        db.session.commit()
        self.assertEqual(self.topup(1000, token).status_code, 404)
        # The card was removed after it was looked up: the charge is
        # declined. The tests share one app context, so the rollback that
        # ends a failed request is done by hand.
        with mock.patch.object(cards, 'card_for', return_value=card):
            response = self.topup(25000, token, key='declined-1')
        self.assertEqual(response.status_code, 402)
        self.assertIn('declined', response.get_json()['message'])
        db.session.rollback()
        self.assertNothingWritten()
        self.assertEqual(self.count(Notice), 0)

    def test_a_request_that_lost_the_race_for_a_key_writes_no_audit_row(self):
        token = self.card()
        real_charge = provider.charge

        def charge_after_a_rival_posted(card_token, cents, key, kind):
            result = real_charge(card_token, cents, key, kind)
            ledger.post_topup(key, self.brand.id, cents,
                              provider_ref=result.provider_ref)
            AuditLog.record(self.brand, 'brand_topup', target=self.brand,
                            amount_cents=cents)
            return result
        with mock.patch.object(provider, 'charge',
                               side_effect=charge_after_a_rival_posted):
            response = self.topup(25000, token, key='click-1')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['balance_cents'], 25000)
        self.assertEqual(self.count(AuditLog), 1)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(len(self.rows('topup')), 2)
        self.check_books()

    def test_a_repeated_key_charges_once(self):
        token = self.card()
        first = self.topup(25000, token, key='click-1')
        again = self.topup(25000, token, key='click-1')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(again.status_code, 201)
        self.assertEqual(again.get_json()['balance_cents'], 25000)
        self.assertEqual(self.balance(self.brand), 25000)
        self.assertEqual(self.count(Payment), 1)
        self.assertEqual(len(self.rows('topup')), 2)
        self.assertEqual(self.count(AuditLog), 1)
        other = self.topup(25000, token, key='click-2')
        self.assertEqual(other.get_json()['balance_cents'], 50000)
        self.check_books()

    def test_a_key_reused_for_another_amount_is_a_409(self):
        token = self.card()
        self.topup(25000, token, key='click-1')
        response = self.topup(30000, token, key='click-1')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.balance(self.brand), 25000)

    def test_a_key_is_checked(self):
        token = self.card()
        for key in ('x' * 49, 'a b', 'a/b'):
            with self.subTest(key=key):
                self.assertEqual(self.topup(1000, token, key=key).status_code,
                                 400)
        self.assertEqual(self.topup(1000, token, key='x' * 48).status_code,
                         201)

    def test_the_amount_is_1_to_50000_dollars(self):
        token = self.card()
        for cents, status in ((99, 400), (100, 201), (5000000, 201),
                              (5000001, 400), (0, 400), (-100, 400),
                              (True, 400), (150.5, 400), ('500', 400),
                              (None, 400)):
            with self.subTest(cents=cents):
                self.assertEqual(self.topup(cents, token).status_code, status)

    def test_a_card_that_is_not_the_brands_is_a_404(self):
        theirs = self.card(self.rival)
        for token in (theirs, 'tok_ok_' + '0' * 24, 'nonsense', None, 5):
            with self.subTest(token=token):
                self.assertEqual(self.topup(1000, token).status_code, 404)
        self.assertEqual(self.balance(self.brand), 0)
        self.assertEqual(self.balance(self.rival), 0)
        self.assertEqual(self.count(Payment), 0)

    def test_only_an_approved_brand_tops_up(self):
        token = self.card(self.plain)
        self.assertEqual(self.topup(1000, token, self.plain).status_code, 403)
        self.assertEqual(self.call('post', '/api/brand/topup',
                                   body={}).status_code, 401)
        self.assertEqual(self.balance(self.plain), 0)

    def test_a_top_up_pays_for_a_launch(self):
        token = self.card()
        campaign_id = self.new_campaign()
        refused = self.call(
            'post', f'/api/brand/campaigns/{campaign_id}/launch', self.brand)
        self.assertEqual(refused.status_code, 409)
        self.topup(20000, token)
        self.move(campaign_id, 'launch')
        self.assertEqual(self.balance(self.brand), 0)
        self.assertEqual(self.campaign_balance(campaign_id), 20000)
        self.check_books()

    def test_no_card_number_is_kept(self):
        self.card()
        db.session.commit()
        for table in db.metadata.sorted_tables:
            for row in db.session.execute(sa.select(table)):
                self.assertNotIn('4242424242424242', repr(tuple(row)))

    def test_the_service_errors_are_lazy(self):
        token = self.card()
        self.assertSponsorError(400, budget.topup, self.brand, 1, token, 'k')
        for key in (None, '', 'a b', 'a\x00b', 'x' * 49, 5):
            self.assertSponsorError(400, budget.topup, self.brand, 1000,
                                    token, key)
        with self.assertRaises(PaymentError) as caught:
            budget.topup(self.brand, 1000, 'nope', 'k')
        self.assertEqual(caught.exception.status, 404)
        self.assertNotIsInstance(caught.exception.message, str)
        self.assertSponsorError(409, budget.reserve,
                                Campaign(id=1, brand_id=self.brand.id,
                                         budget_cents=1000))


if __name__ == '__main__':
    unittest.main(verbosity=2)
