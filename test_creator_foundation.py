#!/usr/bin/env python
from datetime import date, datetime, timedelta
import os
import tempfile
import unittest
from unittest import mock
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask_login import AnonymousUserMixin, login_user
from flask_migrate import upgrade, downgrade
import sqlalchemy as sa
from werkzeug.exceptions import Forbidden
from app import create_app, db, roles
from app.api.errors import handle_retryable_error
from app.models import (
    AnalyticsEvent, AnalyticsExport, AudioRoom, AudioRoomChat,
    AudioRoomInterest, AudioRoomMember, AudioRoomRecap, AudioRoomSignal,
    AudioRoomToken, AuditLog, Bookmark, Campaign, Collection, CollectionFollow,
    CollectionItem, ContentReport, LedgerAccount, LedgerEntry, ListFollow,
    ListMember, Notice, Offer, PacingSlot, Payment, PaymentMethod, Post,
    PromotedView, RollupDirty, RollupPostDay, StoredFile, Subscription,
    SubscriptionPeriod, Tier, Tip, User, UserList)
from app.moderation import utcnow
from app.moderation.rules import AUDIT_ACTIONS, NOTICE_KINDS
from app.analytics import AnalyticsError
from app.creator import CreatorError
from app.lists import ListError
from app.payments import PaymentError
from app.feed.serialize import post_dicts
from app.post_view import post_json, post_view
from app.rooms import RoomError
from app.services import RetryableError
from app.sponsor import SponsorError
from config import Config

MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations')
FEED_HEAD = 'a5c9e2b73d18'
CREATOR_HEAD = 'b6d1f3a89c24'
GIF = 'https://media.giphy.com/media/x/giphy.gif'
LOCKED_TEXT = 'Subscribe to see this post'
GENERIC = 'You have a new notification.'

NEW_TABLES = (
    'stored_file', 'ledger_entry', 'payment_method', 'payment',
    'analytics_event', 'user_topic', 'audio_room', 'audio_room_member',
    'audio_room_chat', 'audio_room_interest', 'audio_room_signal',
    'audio_room_token', 'audio_room_recap', 'tier', 'subscription',
    'subscription_period', 'tip', 'marketplace_profile', 'campaign', 'offer',
    'sponsor_review', 'pacing_slot', 'promoted_view', 'rollup_day',
    'rollup_post_day', 'analytics_export', 'insight_week', 'user_list',
    'list_member', 'list_follow', 'collection', 'collection_item',
    'collection_follow', 'content_report', 'ledger_account', 'rollup_dirty')
USER_COLUMNS = ('is_creator', 'creator_terms_at', 'brand_status',
                'brand_name', 'created_at', 'email_insights')
POST_COLUMNS = ('required_tier_id', 'sponsor_offer_id')
RESTRICTED = {'fk_post_required_tier_id_tier': 'tier',
              'fk_post_sponsor_offer_id_offer': 'offer'}
# Business time: a service sets these, so the database has no default for them
# and an insert that forgets one fails instead of getting now().
BUSINESS_TIMES = (
    ('audio_room', 'starts_at'), ('subscription', 'current_period_start'),
    ('subscription', 'current_period_end'),
    ('subscription_period', 'period_start'),
    ('subscription_period', 'period_end'), ('offer', 'expires_at'))
# Money that accumulates, which a 32-bit column cannot hold on PostgreSQL.
BIG_COLUMNS = (
    ('ledger_entry', 'amount_cents'), ('ledger_entry', 'balance_after'),
    ('ledger_account', 'balance_cents'), ('payment', 'amount_cents'),
    ('payment', 'refunded_cents'), ('campaign', 'reserved_cents'),
    ('campaign', 'spent_cents'), ('campaign', 'settled_cents'),
    ('campaign', 'returned_cents'), ('rollup_day', 'earnings_cents'))
BIG_AMOUNT = 5 * 2 ** 31
TEXT_COLUMNS = (
    ('payment', 'error'), ('audio_room_recap', 'error'),
    ('audio_room_recap', 'summary'), ('audio_room_signal', 'payload'),
    ('analytics_export', 'error'), ('offer', 'change_note'),
    ('sponsor_review', 'note'), ('campaign', 'brief'),
    ('insight_week', 'insights_json'))
# Columns the app filters by or deletes through and PostgreSQL does not index
# on its own: a foreign key is not an index there, and none of these leads a
# primary key or a unique constraint.
NEW_INDEXES = (
    ('stored_file', 'ix_stored_file_owner_id', ['owner_id']),
    ('payment_method', 'ix_payment_method_user_id', ['user_id']),
    ('payment', 'ix_payment_user_id', ['user_id']),
    ('payment', 'ix_payment_payment_method_id', ['payment_method_id']),
    ('ledger_entry', 'ix_ledger_entry_user_id', ['user_id']),
    ('analytics_event', 'ix_analytics_event_post_id', ['post_id']),
    ('analytics_event', 'ix_analytics_event_actor_id', ['actor_id']),
    ('audio_room', 'ix_audio_room_host_id', ['host_id']),
    ('audio_room_member', 'ix_audio_room_member_user_id', ['user_id']),
    ('audio_room_chat', 'ix_audio_room_chat_room_id_id', ['room_id', 'id']),
    ('audio_room_interest', 'ix_audio_room_interest_user_id', ['user_id']),
    ('audio_room_signal', 'ix_audio_room_signal_to_user_id', ['to_user_id']),
    ('audio_room_token', 'ix_audio_room_token_user_id', ['user_id']),
    ('audio_room_recap', 'ix_audio_room_recap_post_id', ['post_id']),
    ('tier', 'ix_tier_creator_id', ['creator_id']),
    ('subscription', 'ix_subscription_subscriber_id', ['subscriber_id']),
    ('subscription', 'ix_subscription_creator_id', ['creator_id']),
    ('subscription', 'ix_subscription_tier_id', ['tier_id']),
    ('subscription_period', 'ix_subscription_period_payment_id',
     ['payment_id']),
    ('tip', 'ix_tip_post_id', ['post_id']),
    ('tip', 'ix_tip_creator_id', ['creator_id']),
    ('tip', 'ix_tip_payment_id', ['payment_id']),
    ('campaign', 'ix_campaign_brand_id', ['brand_id']),
    ('offer', 'ix_offer_campaign_id', ['campaign_id']),
    ('offer', 'ix_offer_brand_id', ['brand_id']),
    ('offer', 'ix_offer_post_id', ['post_id']),
    ('sponsor_review', 'ix_sponsor_review_offer_id', ['offer_id']),
    ('promoted_view', 'ix_promoted_view_user_id', ['user_id']),
    ('rollup_post_day', 'ix_rollup_post_day_creator_id_day',
     ['creator_id', 'day']),
    ('analytics_export', 'ix_analytics_export_file_id', ['file_id']),
    ('user_list', 'ix_user_list_owner_id', ['owner_id']),
    ('list_member', 'ix_list_member_user_id', ['user_id']),
    ('list_follow', 'ix_list_follow_list_id', ['list_id']),
    ('collection', 'ix_collection_owner_id', ['owner_id']),
    ('collection_item', 'ix_collection_item_post_id', ['post_id']),
    ('collection_follow', 'ix_collection_follow_collection_id',
     ['collection_id']),
    ('post', 'ix_post_required_tier_id', ['required_tier_id']),
    ('post', 'ix_post_sponsor_offer_id', ['sponsor_offer_id']),
    ('ledger_entry', 'ix_ledger_entry_account_created_at',
     ['account', 'created_at']),
    ('audio_room_signal', 'ix_audio_room_signal_created_at',
     ['created_at']),
    ('audio_room_chat', 'ix_audio_room_chat_deleted_by_id',
     ['deleted_by_id']),
    ('subscription', 'ix_subscription_payment_method_id',
     ['payment_method_id']),
    ('subscription', 'ix_subscription_pending_tier_id',
     ['pending_tier_id']),
    ('sponsor_review', 'ix_sponsor_review_reviewer_id', ['reviewer_id']),
    ('content_report', 'ix_content_report_decided_by_id',
     ['decided_by_id']))
OPEN_OFFER_STATUSES = ('sent', 'accepted', 'submitted', 'in_review',
                       'changes_requested')
CLOSED_OFFER_STATUSES = ('declined', 'expired', 'approved', 'posted',
                         'cancelled')
NEW_NOTICE_KINDS = (
    'room_started', 'room_cancelled', 'room_invite', 'room_removed',
    'room_recap_ready', 'sub_new', 'sub_cancelled', 'sub_past_due',
    'sub_ended', 'payment_tip_received', 'payment_refunded',
    'payment_payout_paid', 'brand_approved', 'brand_rejected',
    'brand_campaign_ended', 'offer_received', 'offer_accepted',
    'offer_declined', 'offer_expired', 'offer_submitted', 'offer_approved',
    'offer_changes_requested', 'offer_returned', 'offer_posted',
    'offer_settled', 'list_added', 'list_removed', 'list_collection_removed',
    'export_ready', 'export_failed')
NEW_AUDIT_ACTIONS = (
    'room_started', 'room_ended', 'room_cancelled', 'room_role_changed',
    'room_muted', 'room_unmuted', 'room_member_removed', 'room_chat_deleted',
    'sub_created', 'sub_cancelled', 'sub_tier_changed', 'sub_past_due',
    'payment_refunded', 'payment_payout_paid', 'brand_applied',
    'brand_approved', 'brand_rejected', 'brand_topup',
    'brand_campaign_launched', 'brand_campaign_ended', 'offer_sent',
    'offer_accepted', 'offer_declined', 'offer_expired', 'offer_submitted',
    'offer_approved', 'offer_changes_requested', 'offer_review_passed',
    'offer_review_rejected', 'offer_settled', 'list_report_filed',
    'list_decision_remove', 'list_decision_dismiss', 'export_requested',
    'export_ready', 'export_failed')
FAMILIES = ('room_', 'sub_', 'payment_', 'brand_', 'offer_', 'list_',
            'export_')
WEB_STUBS = (('get', '/live'), ('get', '/creator'), ('get', '/brand'),
             ('get', '/creator/analytics'), ('get', '/lists'),
             ('get', '/moderation/lists'), ('get', '/out/1/1'))
API_STUBS = (
    ('post', '/api/payments/cards'), ('get', '/api/audio-rooms'),
    ('get', '/api/audio-rooms/1'), ('post', '/api/audio-rooms/1/interest'),
    ('get', '/api/audio-rooms/1/chat'), ('get', '/api/audio-rooms/1/signal'),
    ('get', '/api/me/tiers'), ('post', '/api/me/tiers/help'),
    ('get', '/api/subscriptions'), ('post', '/api/subscriptions/1/retry'),
    ('get', '/api/me/earnings'), ('post', '/api/brand/apply'),
    ('get', '/api/offers'), ('get', '/api/brand/campaigns/1/stats'),
    ('get', '/api/me/analytics'), ('get', '/api/me/exports'),
    ('get', '/api/lists'), ('get', '/api/collections'),
    ('post', '/api/lists/1/suggestions'))
STUB_MODULES = (
    'app.storage', 'app.rooms.service', 'app.rooms.rules', 'app.rooms.jobs',
    'app.rooms.chat', 'app.rooms.signal', 'app.rooms.recap',
    'app.payments.provider', 'app.payments.ledger', 'app.payments.errors',
    'app.creator.profile', 'app.creator.tiers', 'app.creator.helper',
    'app.creator.gating', 'app.creator.subscriptions', 'app.creator.jobs',
    'app.creator.tips', 'app.creator.refunds', 'app.creator.payouts',
    'app.creator.earnings', 'app.sponsor.brands', 'app.sponsor.campaigns',
    'app.sponsor.budget', 'app.sponsor.market', 'app.sponsor.topics',
    'app.sponsor.rules', 'app.sponsor.offers', 'app.sponsor.checks',
    'app.sponsor.review', 'app.sponsor.settlement',
    'app.sponsor.offer_jobs', 'app.sponsor.pacing', 'app.sponsor.promote',
    'app.sponsor.stats', 'app.analytics.events', 'app.analytics.rollup',
    'app.analytics.jobs', 'app.analytics.hooks', 'app.analytics.dashboard',
    'app.analytics.audience', 'app.analytics.ranges',
    'app.analytics.exports', 'app.analytics.insights', 'app.lists.lists',
    'app.lists.members', 'app.lists.timeline', 'app.lists.share',
    'app.lists.csvio', 'app.lists.collections', 'app.lists.order',
    'app.lists.suggest', 'app.lists.reports', 'app.main.room_routes',
    'app.main.creator_routes', 'app.main.sponsor_routes',
    'app.main.creator_analytics_routes', 'app.main.list_routes',
    'app.main.list_report_routes', 'app.main.out_routes',
    'app.api.payments', 'app.api.audio_rooms', 'app.api.room_chat',
    'app.api.room_signal', 'app.api.creator', 'app.api.subscriptions',
    'app.api.earnings', 'app.api.sponsor_brand', 'app.api.sponsor_offers',
    'app.api.sponsor_stats', 'app.api.analytics',
    'app.api.analytics_exports', 'app.api.lists', 'app.api.collections',
    'app.api.list_suggest')
# The job entry points the platform registers (app/jobs.py), each in the
# module that will own it.
JOB_FUNCTIONS = (
    ('app.rooms.jobs', 'rooms_tick'), ('app.rooms.recap', 'room_recaps_job'),
    ('app.rooms.chat', 'chat_purge_job'),
    ('app.creator.jobs', 'renewals_job'),
    ('app.creator.payouts', 'payouts_job'),
    ('app.sponsor.offer_jobs', 'sponsor_offers_job'),
    ('app.sponsor.pacing', 'sponsor_pacing_job'),
    ('app.analytics.rollup', 'rollup_job'),
    ('app.analytics.jobs', 'purge_job'),
    ('app.analytics.exports', 'exports_job'),
    ('app.analytics.insights', 'insights_job'))
JOB_KEYS = (
    ('ROOMS_TICK_JOB_SECONDS', 60), ('ROOM_RECAPS_JOB_SECONDS', 60),
    ('CHAT_PURGE_JOB_SECONDS', 86400), ('RENEWALS_JOB_SECONDS', 3600),
    ('PAYOUTS_JOB_SECONDS', 300), ('SPONSOR_OFFERS_JOB_SECONDS', 300),
    ('SPONSOR_PACING_JOB_SECONDS', 300),
    ('ANALYTICS_ROLLUP_JOB_SECONDS', 900),
    ('ANALYTICS_PURGE_JOB_SECONDS', 86400),
    ('ANALYTICS_EXPORTS_JOB_SECONDS', 60),
    ('ANALYTICS_INSIGHTS_JOB_SECONDS', 3600))
ROOT = os.path.dirname(os.path.abspath(__file__))


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    POSTS_PER_PAGE = 100


class ModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        self.prepare_engine()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def prepare_engine(self):
        """Runs once the engine exists and before its first connection."""

    def add_user(self, username, **fields):
        user = User(username=username, email=username + '@example.com',
                    **fields)
        user.set_password('cat')
        db.session.add(user)
        return user

    def add_post(self, author, body, **fields):
        post = Post(body=body, author=author, **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def add_tier(self, creator, name='Gold', price_cents=500):
        tier = Tier(creator_id=creator.id, name=name, price_cents=price_cents)
        db.session.add(tier)
        db.session.commit()
        return tier

    def add_subscription(self, subscriber, creator, tier, **fields):
        now = utcnow()
        fields.setdefault('current_period_start', now)
        fields.setdefault('current_period_end', now + timedelta(days=30))
        subscription = Subscription(
            subscriber_id=subscriber.id, creator_id=creator.id,
            tier_id=tier.id, price_cents=tier.price_cents, **fields)
        db.session.add(subscription)
        db.session.commit()
        return subscription

    def add_offer(self, brand, creator, **fields):
        campaign = Campaign(
            brand_id=brand.id, name='Spring', brief='Say hello',
            budget_cents=10000, daily_cap_cents=1000,
            starts_on=date(2026, 12, 7), ends_on=date(2027, 1, 7))
        db.session.add(campaign)
        db.session.flush()
        offer = Offer(campaign_id=campaign.id, brand_id=brand.id,
                      creator_id=creator.id, rate_cents=500,
                      expires_at=utcnow() + timedelta(hours=72), **fields)
        db.session.add(offer)
        db.session.commit()
        return offer


class SchemaTests(ModelCase):
    def test_every_new_table_is_a_model(self):
        for name in NEW_TABLES:
            self.assertIn(name, db.metadata.tables)

    def test_new_user_columns_default_to_the_quiet_values(self):
        self.assertFalse(self.alice.is_creator)
        self.assertIsNone(self.alice.creator_terms_at)
        self.assertEqual(self.alice.brand_status, 'none')
        self.assertIsNone(self.alice.brand_name)
        self.assertFalse(self.alice.email_insights)
        self.assertIsInstance(self.alice.created_at, datetime)
        self.assertLess(abs(utcnow() - self.alice.created_at),
                        timedelta(minutes=5))

    def test_new_post_columns_default_to_none(self):
        post = self.add_post(self.alice, 'hello')
        self.assertIsNone(post.required_tier_id)
        self.assertIsNone(post.sponsor_offer_id)

    def test_every_new_timestamp_has_a_database_default(self):
        for name in NEW_TABLES:
            for column in db.metadata.tables[name].columns:
                if isinstance(column.type, sa.DateTime) \
                        and not column.nullable \
                        and (name, column.name) not in BUSINESS_TIMES:
                    self.assertIsNotNone(column.server_default,
                                         (name, column.name))
        self.assertIsNotNone(
            db.metadata.tables['user'].columns['created_at'].server_default)

    def test_a_business_time_has_no_database_default(self):
        for name, column in BUSINESS_TIMES:
            column = db.metadata.tables[name].columns[column]
            self.assertFalse(column.nullable, column.name)
            self.assertIsNone(column.server_default, column.name)

    def test_a_raw_insert_that_forgets_a_business_time_fails(self):
        tier = self.add_tier(self.alice)
        subscription = self.add_subscription(self.bob, self.alice, tier)
        offer = self.add_offer(self.carol, self.alice)
        params = {'user_id': self.alice.id, 'other_id': self.carol.id,
                  'tier_id': tier.id, 'subscription_id': subscription.id,
                  'campaign_id': offer.campaign_id}
        for statement in (
                'INSERT INTO audio_room (host_id, title) '
                "VALUES (:user_id, 'Talk')",
                'INSERT INTO subscription (subscriber_id, creator_id, '
                'tier_id, price_cents) '
                'VALUES (:other_id, :user_id, :tier_id, 500)',
                'INSERT INTO subscription_period (subscription_id, '
                'amount_cents) VALUES (:subscription_id, 500)',
                'INSERT INTO offer (campaign_id, brand_id, creator_id, '
                'rate_cents) VALUES (:campaign_id, :other_id, :user_id, 500)'):
            with self.assertRaises(sa.exc.IntegrityError, msg=statement):
                db.session.execute(sa.text(statement), params)
            db.session.rollback()

    def test_money_that_accumulates_is_64_bit(self):
        for table, column in BIG_COLUMNS:
            kind = db.metadata.tables[table].columns[column].type
            self.assertIsInstance(kind, sa.BigInteger, (table, column))
        db.session.add_all([
            LedgerEntry(group_key='g', account='platform', type='fee',
                        amount_cents=BIG_AMOUNT, balance_after=BIG_AMOUNT,
                        idem_key='big:1'),
            LedgerAccount(account='platform', balance_cents=BIG_AMOUNT),
            Payment(kind='topup', amount_cents=BIG_AMOUNT,
                    refunded_cents=BIG_AMOUNT, idem_key='big:2')])
        db.session.commit()
        self.assertEqual(db.session.scalar(
            sa.select(LedgerEntry.balance_after)), BIG_AMOUNT)
        self.assertEqual(db.session.scalar(
            sa.select(LedgerAccount.balance_cents)), BIG_AMOUNT)
        self.assertEqual(db.session.scalar(
            sa.select(Payment.refunded_cents)), BIG_AMOUNT)

    def test_a_raw_insert_without_the_timestamps_gets_them(self):
        db.session.execute(sa.text(
            'INSERT INTO audio_room (host_id, title, starts_at) '
            "VALUES (:user_id, 'Talk', '2026-12-07 12:00:00.000000')"),
            {'user_id': self.alice.id})
        db.session.execute(sa.text(
            'INSERT INTO tier (creator_id, name, price_cents) '
            "VALUES (:user_id, 'Gold', 500)"), {'user_id': self.alice.id})
        db.session.commit()
        room = db.session.scalar(sa.select(AudioRoom))
        tier = db.session.scalar(sa.select(Tier))
        self.assertEqual(room.starts_at, datetime(2026, 12, 7, 12))
        self.assertIsInstance(room.created_at, datetime)
        self.assertEqual((room.audience, room.status),
                         ('public', 'scheduled'))
        self.assertEqual((tier.position, tier.perks_json), (0, '[]'))
        self.assertIsInstance(tier.updated_at, datetime)

    def test_the_long_messages_have_room_on_postgresql(self):
        for table, column in TEXT_COLUMNS:
            kind = db.metadata.tables[table].columns[column].type
            self.assertIsInstance(kind, sa.Text, (table, column))

    def test_the_lookups_postgresql_does_not_index_are_indexed(self):
        for table, name, columns in NEW_INDEXES:
            indexes = {i.name: [c.name for c in i.columns]
                       for i in db.metadata.tables[table].indexes}
            self.assertEqual(indexes.get(name), columns, (table, name))
            self.assertLessEqual(len(name), 63, name)

    def test_every_new_foreign_key_says_what_a_delete_does(self):
        for name in NEW_TABLES:
            for constraint in db.metadata.tables[name].foreign_key_constraints:
                if constraint.name == 'fk_subscription_tier_id_tier':
                    self.assertEqual(constraint.ondelete, 'RESTRICT')
                else:
                    self.assertIn(constraint.ondelete,
                                  ('CASCADE', 'SET NULL'), constraint.name)
                self.assertLessEqual(len(constraint.name), 63,
                                     constraint.name)
        tip = db.metadata.tables['tip']
        self.assertTrue(tip.columns['post_id'].nullable)
        self.assertEqual(
            {c.name: c.ondelete for c in tip.foreign_key_constraints}[
                'fk_tip_post_id_post'], 'SET NULL')
        post_keys = {c.name: c for c
                     in db.metadata.tables['post'].foreign_key_constraints}
        for name, table in RESTRICTED.items():
            self.assertEqual(post_keys[name].ondelete, 'RESTRICT', name)
            self.assertEqual(post_keys[name].referred_table.name, table)

    def test_the_new_notice_kinds_and_audit_actions_are_known(self):
        for kind in NEW_NOTICE_KINDS:
            self.assertIn(kind, NOTICE_KINDS)
        for action in NEW_AUDIT_ACTIONS:
            self.assertIn(action, AUDIT_ACTIONS)
        self.assertEqual(len(set(NOTICE_KINDS)), len(NOTICE_KINDS))
        self.assertEqual(len(set(AUDIT_ACTIONS)), len(AUDIT_ACTIONS))
        self.assertTrue(all(len(kind) <= 32 for kind in NOTICE_KINDS))
        self.assertTrue(all(len(action) <= 32 for action in AUDIT_ACTIONS))
        for kind in NEW_NOTICE_KINDS:
            self.assertTrue(kind.startswith(FAMILIES), kind)
        for action in NEW_AUDIT_ACTIONS:
            self.assertTrue(action.startswith(FAMILIES), action)

    def test_every_new_notice_kind_and_audit_action_is_accepted(self):
        for kind in NEW_NOTICE_KINDS:
            Notice.send(self.alice, kind, text='Hello', url='/lists')
        for action in NEW_AUDIT_ACTIONS:
            AuditLog.record(self.alice, action, reason='test')
        db.session.commit()
        notices = db.session.scalars(
            sa.select(Notice.kind).where(Notice.user_id == self.alice.id))
        self.assertEqual(sorted(notices), sorted(NEW_NOTICE_KINDS))
        count = db.session.scalar(
            sa.select(sa.func.count()).select_from(AuditLog))
        self.assertEqual(count, len(NEW_AUDIT_ACTIONS))


class ConstraintTests(ModelCase):
    def commit_fails(self):
        with self.assertRaises(sa.exc.IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_the_ledger_refuses_updates_and_deletes(self):
        entry = LedgerEntry(
            group_key='tip:1', account='platform', type='fee',
            amount_cents=10, balance_after=10, idem_key='tip:1:fee')
        db.session.add(entry)
        db.session.commit()
        entry.amount_cents = 11
        with self.assertRaises(ValueError):
            db.session.commit()
        db.session.rollback()
        db.session.delete(entry)
        with self.assertRaises(ValueError):
            db.session.commit()
        db.session.rollback()
        self.assertEqual(db.session.scalar(
            sa.select(LedgerEntry.amount_cents)), 10)

    def test_a_ledger_idem_key_is_kept_once(self):
        for _ in range(2):
            db.session.add(LedgerEntry(
                group_key='g', account='platform', type='fee',
                amount_cents=1, balance_after=1, idem_key='same'))
        self.commit_fails()

    def test_a_payment_idem_key_is_kept_once(self):
        for _ in range(2):
            db.session.add(Payment(kind='tip', amount_cents=100,
                                   idem_key='same'))
        self.commit_fails()

    def test_a_ledger_account_is_kept_once_and_starts_at_zero(self):
        db.session.add(LedgerAccount(account='platform'))
        db.session.commit()
        account = db.session.get(LedgerAccount, 'platform')
        self.assertEqual(account.balance_cents, 0)
        self.assertIsInstance(account.updated_at, datetime)
        db.session.add(LedgerAccount(account='platform'))
        self.commit_fails()

    def test_a_dirty_day_is_kept_once_per_creator(self):
        day = date(2026, 12, 7)
        db.session.add(RollupDirty(creator_id=self.alice.id, day=day))
        db.session.commit()
        marked = db.session.get(RollupDirty, (self.alice.id, day)).marked_at
        self.assertIsInstance(marked, datetime)
        db.session.add(RollupDirty(creator_id=self.alice.id, day=day))
        self.commit_fails()
        db.session.add(RollupDirty(creator_id=self.bob.id, day=day))
        db.session.add(RollupDirty(creator_id=self.alice.id,
                                   day=date(2026, 12, 8)))
        db.session.commit()

    def test_an_analytics_dedupe_key_is_unique_when_it_is_set(self):
        for _ in range(2):
            db.session.add(AnalyticsEvent(kind='post_view',
                                          creator_id=self.alice.id))
        db.session.commit()
        for _ in range(2):
            db.session.add(AnalyticsEvent(kind='post_view',
                                          creator_id=self.alice.id,
                                          dedupe_key='bob:1:2026-12-07T10'))
        self.commit_fails()

    def test_a_member_is_kept_once_per_room(self):
        room = AudioRoom(host_id=self.alice.id, title='Talk',
                         starts_at=utcnow())
        db.session.add(room)
        db.session.commit()
        for _ in range(2):
            db.session.add(AudioRoomMember(room_id=room.id,
                                           user_id=self.bob.id))
        self.commit_fails()

    def test_a_room_has_one_token_per_user_and_one_recap(self):
        room = AudioRoom(host_id=self.alice.id, title='Talk',
                         starts_at=utcnow())
        db.session.add(room)
        db.session.commit()
        for token in ('a', 'b'):
            db.session.add(AudioRoomToken(room_id=room.id,
                                          user_id=self.bob.id, token=token))
        self.commit_fails()
        for _ in range(2):
            db.session.add(AudioRoomRecap(room_id=room.id))
        self.commit_fails()

    def test_a_subscriber_has_one_live_subscription_per_creator(self):
        tier = self.add_tier(self.alice)
        first = self.add_subscription(self.bob, self.alice, tier)
        db.session.add(Subscription(
            subscriber_id=self.bob.id, creator_id=self.alice.id,
            tier_id=tier.id, price_cents=500,
            current_period_start=utcnow(), current_period_end=utcnow()))
        self.commit_fails()
        for status, ending in (('past_due', False), ('active', True),
                               ('past_due', True)):
            first.status = status
            first.cancel_at_period_end = ending
            db.session.commit()
            db.session.add(Subscription(
                subscriber_id=self.bob.id, creator_id=self.alice.id,
                tier_id=tier.id, price_cents=500,
                current_period_start=utcnow(),
                current_period_end=utcnow()))
            self.commit_fails()
            first = db.session.get(Subscription, first.id)

    def test_a_subscription_can_be_past_due_and_ending_at_once(self):
        tier = self.add_tier(self.alice)
        subscription = self.add_subscription(self.bob, self.alice, tier)
        self.assertFalse(subscription.cancel_at_period_end)
        self.assertIsNone(tier.pending_from)
        subscription.status = 'past_due'
        subscription.cancel_at_period_end = True
        tier.pending_price_cents = 700
        tier.pending_from = subscription.current_period_end
        db.session.commit()
        subscription = db.session.get(Subscription, subscription.id)
        self.assertEqual((subscription.status,
                          subscription.cancel_at_period_end),
                         ('past_due', True))
        self.assertEqual(tier.pending_from, subscription.current_period_end)

    def test_a_cancelled_subscription_does_not_block_a_new_one(self):
        tier = self.add_tier(self.alice)
        self.add_subscription(self.bob, self.alice, tier, status='cancelled')
        self.add_subscription(self.bob, self.alice, tier, status='cancelled')
        live = self.add_subscription(self.bob, self.alice, tier)
        self.assertEqual(live.status, 'active')
        other = self.add_subscription(self.carol, self.alice, tier)
        self.assertEqual(other.status, 'active')

    def test_a_period_is_kept_once_per_subscription_and_start(self):
        tier = self.add_tier(self.alice)
        subscription = self.add_subscription(self.bob, self.alice, tier)
        start = utcnow()
        for _ in range(2):
            db.session.add(SubscriptionPeriod(
                subscription_id=subscription.id, period_start=start,
                period_end=start + timedelta(days=30), amount_cents=500))
        self.commit_fails()

    def test_a_campaign_has_one_open_offer_per_creator(self):
        first = self.add_offer(self.carol, self.alice)

        def another(creator, status='sent'):
            db.session.add(Offer(
                campaign_id=first.campaign_id, brand_id=self.carol.id,
                creator_id=creator.id, rate_cents=500, status=status,
                expires_at=utcnow() + timedelta(hours=72)))

        for status in OPEN_OFFER_STATUSES:
            first.status = status
            db.session.commit()
            another(self.alice)
            self.commit_fails()
            first = db.session.get(Offer, first.id)
        another(self.bob)
        db.session.commit()
        first.status = 'declined'
        db.session.commit()
        for status in CLOSED_OFFER_STATUSES:
            another(self.alice, status)
        db.session.commit()
        another(self.alice)
        db.session.commit()
        another(self.alice)
        self.commit_fails()

    def test_a_campaign_starts_unpaused_and_uncancelled(self):
        offer = self.add_offer(self.carol, self.alice)
        campaign = db.session.get(Campaign, offer.campaign_id)
        self.assertIsNone(campaign.paused_at)
        self.assertIsNone(campaign.cancelled_at)
        campaign.paused_at = campaign.cancelled_at = utcnow()
        db.session.commit()

    def test_a_pacing_slot_and_a_promoted_view_are_kept_once(self):
        offer = self.add_offer(self.carol, self.alice)
        post = self.add_post(self.alice, 'sponsored')
        for _ in range(2):
            db.session.add(PacingSlot(
                campaign_id=offer.campaign_id, day=date(2026, 12, 8), hour=9,
                allowance_cents=100))
        self.commit_fails()
        for _ in range(2):
            db.session.add(PromotedView(
                post_id=post.id, user_id=self.bob.id,
                campaign_id=offer.campaign_id, day=date(2026, 12, 8),
                cost_cents=10))
        self.commit_fails()

    def test_a_slug_is_kept_once_for_lists_and_for_collections(self):
        db.session.add(UserList(owner_id=self.alice.id, name='Friends',
                                slug='friends'))
        db.session.add(Collection(owner_id=self.alice.id, name='Saved',
                                  slug='friends'))
        db.session.commit()
        db.session.add(UserList(owner_id=self.bob.id, name='Friends again',
                                slug='friends'))
        self.commit_fails()
        db.session.add(Collection(owner_id=self.bob.id, name='Saved again',
                                  slug='friends'))
        self.commit_fails()

    def test_a_recap_keeps_its_topics_without_a_summary(self):
        room = AudioRoom(host_id=self.alice.id, title='Talk',
                         starts_at=utcnow())
        db.session.add(room)
        db.session.commit()
        recap = AudioRoomRecap(room_id=room.id)
        db.session.add(recap)
        db.session.commit()
        self.assertEqual(recap.topics_json, '[]')
        recap.topics_json = '["pricing"]'
        db.session.commit()
        self.assertIsNone(recap.summary)

    def test_a_collection_holds_a_post_once(self):
        post = self.add_post(self.alice, 'saved')
        collection = Collection(owner_id=self.bob.id, name='Saved',
                                slug='saved')
        db.session.add(collection)
        db.session.commit()
        for position in (0, 1):
            db.session.add(CollectionItem(collection_id=collection.id,
                                          post_id=post.id,
                                          position=position))
        self.commit_fails()

    def test_a_report_of_one_target_is_kept_once_per_reporter(self):
        for _ in range(2):
            db.session.add(ContentReport(
                reporter_id=self.bob.id, target_type='list', target_id=1,
                reason='spam'))
        self.commit_fails()
        db.session.add(ContentReport(
            reporter_id=self.bob.id, target_type='collection', target_id=1,
            reason='spam'))
        db.session.commit()

    def test_a_list_member_row_keeps_its_tombstone(self):
        user_list = UserList(owner_id=self.alice.id, name='Friends',
                             slug='friends', is_public=True)
        db.session.add(user_list)
        db.session.commit()
        member = ListMember(list_id=user_list.id, user_id=self.bob.id,
                            notified_at=utcnow(), left_by_self_at=utcnow())
        db.session.add(member)
        db.session.commit()
        row = db.session.get(ListMember, (user_list.id, self.bob.id))
        self.assertIsNotNone(row.left_by_self_at)
        self.assertIsNotNone(row.notified_at)
        self.assertIsNone(row.removed_at)
        self.assertEqual(user_list.moderation_status, 'visible')


class DeleteTests(ModelCase):
    """A hard DELETE of a user or a post with the foreign keys enforced, as
    PostgreSQL does always and SQLite does with PRAGMA foreign_keys=ON."""

    @staticmethod
    def enforce_foreign_keys(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.close()

    def prepare_engine(self):
        sa.event.listen(db.engine, 'connect', self.enforce_foreign_keys)

    def setUp(self):
        super().setUp()
        self.assertEqual(
            db.session.execute(sa.text('PRAGMA foreign_keys')).scalar(), 1)

    def tearDown(self):
        db.session.rollback()
        sa.event.remove(db.engine, 'connect', self.enforce_foreign_keys)
        with db.engine.connect() as connection:
            connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
        super().tearDown()

    def count(self, model):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model))

    def delete(self, model, *conditions):
        db.session.execute(sa.delete(model).where(*conditions))
        db.session.commit()

    def add_everything_about(self, creator):
        """A row in every table that points at `creator`, as host, owner,
        creator or subscriber, and at the post of someone else."""
        post = self.add_post(self.bob, 'bob post')
        method = PaymentMethod(user_id=creator.id, token='tok_1', last4='4242')
        room = AudioRoom(host_id=creator.id, title='Talk',
                         starts_at=utcnow())
        user_list = UserList(owner_id=creator.id, name='Friends',
                             slug='friends')
        collection = Collection(owner_id=creator.id, name='Saved',
                                slug='saved')
        tier = self.add_tier(creator)
        db.session.add_all([method, room, user_list, collection])
        db.session.flush()
        payment = Payment(user_id=creator.id, kind='tip', amount_cents=500,
                          idem_key='pay:1', payment_method_id=method.id)
        stored = StoredFile(kind='export', owner_id=creator.id,
                            filename='a.csv', content_type='text/csv',
                            size=1, data=b'x')
        db.session.add_all([payment, stored])
        db.session.flush()
        subscription = self.add_subscription(
            self.carol, creator, tier, payment_method_id=method.id)
        db.session.add_all([
            AudioRoomMember(room_id=room.id, user_id=creator.id,
                            role='host'),
            AudioRoomChat(room_id=room.id, user_id=creator.id, body='hi',
                          deleted_by_id=creator.id),
            AudioRoomInterest(room_id=room.id, user_id=creator.id),
            AudioRoomSignal(room_id=room.id, from_user_id=creator.id,
                            to_user_id=self.carol.id, kind='offer',
                            payload='{}'),
            AudioRoomToken(room_id=room.id, user_id=creator.id, token='t'),
            AudioRoomRecap(room_id=room.id, post_id=post.id),
            SubscriptionPeriod(subscription_id=subscription.id,
                               period_start=utcnow(), period_end=utcnow(),
                               amount_cents=500, payment_id=payment.id),
            Tip(post_id=post.id, tipper_id=creator.id,
                creator_id=self.bob.id, amount_cents=100,
                payment_id=payment.id),
            LedgerEntry(group_key='g', account='user:%d' % creator.id,
                        user_id=creator.id, type='tip', amount_cents=90,
                        balance_after=90, idem_key='g:1'),
            AnalyticsEvent(kind='follow', creator_id=creator.id,
                           post_id=post.id, actor_id=creator.id),
            AnalyticsExport(creator_id=creator.id, kind='daily',
                            format='csv', range_start=date(2026, 12, 1),
                            range_end=date(2026, 12, 7), file_id=stored.id),
            ListMember(list_id=user_list.id, user_id=creator.id),
            ListFollow(user_id=creator.id, list_id=user_list.id),
            CollectionItem(collection_id=collection.id, post_id=post.id),
            CollectionFollow(user_id=creator.id,
                             collection_id=collection.id),
            ContentReport(reporter_id=creator.id, target_type='list',
                          target_id=user_list.id, reason='spam'),
            ContentReport(reporter_id=self.bob.id, target_type='list',
                          target_id=user_list.id, reason='spam',
                          decided_by_id=creator.id),
            RollupPostDay(post_id=post.id, day=date(2026, 12, 7),
                          creator_id=creator.id),
            RollupDirty(creator_id=creator.id, day=date(2026, 12, 7)),
            LedgerAccount(account='user:%d' % creator.id,
                          balance_cents=90)])
        db.session.commit()
        return post

    def test_a_user_with_every_kind_of_row_can_be_deleted(self):
        self.add_everything_about(self.alice)
        self.delete(User, User.id == self.alice.id)
        for model in (PaymentMethod, AudioRoom, AudioRoomMember,
                      AudioRoomChat, AudioRoomInterest, AudioRoomSignal,
                      AudioRoomToken, AudioRoomRecap, Tier, Subscription,
                      SubscriptionPeriod, StoredFile, AnalyticsExport,
                      UserList, ListMember, ListFollow, Collection,
                      CollectionItem, CollectionFollow, Tip, RollupPostDay,
                      RollupDirty):
            self.assertEqual(self.count(model), 0, model.__name__)
        self.assertEqual(self.count(LedgerAccount), 1)
        payment = db.session.scalar(sa.select(Payment))
        self.assertIsNone(payment.user_id)
        self.assertIsNone(payment.payment_method_id)
        ledger = db.session.scalar(sa.select(LedgerEntry))
        self.assertIsNone(ledger.user_id)
        self.assertEqual(ledger.amount_cents, 90)
        report = db.session.scalar(sa.select(ContentReport))
        self.assertEqual(self.count(ContentReport), 1)
        self.assertEqual(report.reporter_id, self.bob.id)
        self.assertIsNone(report.decided_by_id)

    def test_the_pointers_to_a_deleted_post_are_cleared_or_removed(self):
        post = self.add_everything_about(self.alice)
        self.delete(Post, Post.id == post.id)
        self.assertEqual(self.count(AnalyticsEvent), 1)
        self.assertIsNone(db.session.scalar(sa.select(AnalyticsEvent.post_id)))
        self.assertEqual(self.count(AudioRoomRecap), 1)
        self.assertIsNone(db.session.scalar(sa.select(AudioRoomRecap.post_id)))
        for model in (CollectionItem, RollupPostDay):
            self.assertEqual(self.count(model), 0, model.__name__)
        self.assertEqual(self.count(Tip), 1)
        tip = db.session.scalar(sa.select(Tip))
        self.assertIsNone(tip.post_id)
        self.assertEqual(tip.amount_cents, 100)

    def test_a_tier_a_post_still_uses_cannot_be_deleted(self):
        tier = self.add_tier(self.alice)
        self.add_post(self.alice, 'for gold', required_tier_id=tier.id)
        with self.assertRaises(sa.exc.IntegrityError):
            self.delete(Tier, Tier.id == tier.id)
        db.session.rollback()
        self.assertEqual(self.count(Tier), 1)

    def test_a_tier_a_subscription_still_holds_cannot_be_deleted(self):
        tier = self.add_tier(self.alice)
        subscription = self.add_subscription(self.bob, self.alice, tier)
        db.session.add(SubscriptionPeriod(
            subscription_id=subscription.id, period_start=utcnow(),
            period_end=utcnow(), amount_cents=500))
        db.session.commit()
        with self.assertRaises(sa.exc.IntegrityError):
            self.delete(Tier, Tier.id == tier.id)
        db.session.rollback()
        self.assertEqual(self.count(Tier), 1)
        self.assertEqual(self.count(Subscription), 1)
        self.assertEqual(self.count(SubscriptionPeriod), 1)

    def test_an_offer_a_post_still_shows_cannot_be_deleted(self):
        offer = self.add_offer(self.carol, self.alice)
        self.add_post(self.alice, 'sponsored', sponsor_offer_id=offer.id)
        with self.assertRaises(sa.exc.IntegrityError):
            self.delete(Offer, Offer.id == offer.id)
        db.session.rollback()
        self.assertEqual(self.count(Offer), 1)


class TimezoneTests(ModelCase):
    def zone(self, **fields):
        count = db.session.scalar(sa.select(sa.func.count()).select_from(User))
        user = self.add_user('zed%d' % count, **fields)
        db.session.commit()
        return user.effective_timezone()

    def test_a_stored_zone_wins_over_the_country(self):
        self.assertEqual(
            self.zone(timezone='Asia/Ho_Chi_Minh', country='GB'),
            'Asia/Ho_Chi_Minh')

    def test_the_default_zone_gives_the_first_zone_of_the_country(self):
        self.assertEqual(self.zone(country='GB'), 'Europe/London')

    def test_the_default_zone_without_a_country_is_utc(self):
        self.assertEqual(self.zone(), 'UTC')

    def test_an_unknown_country_gives_utc(self):
        self.assertEqual(self.zone(country='ZZ'), 'UTC')

    def test_choosing_utc_with_a_country_gives_the_country_zone(self):
        self.assertEqual(self.zone(timezone='UTC', country='VN'),
                         'Asia/Ho_Chi_Minh')

    def test_a_stored_name_that_is_not_a_zone_is_treated_as_unset(self):
        self.assertEqual(self.zone(timezone='Mars/Olympus', country='GB'),
                         'Europe/London')
        self.assertEqual(self.zone(timezone='Mars/Olympus'), 'UTC')
        self.assertEqual(self.zone(timezone='Mars/Olympus', country='ZZ'),
                         'UTC')
        self.assertEqual(self.zone(timezone='europe/london', country='VN'),
                         'Asia/Ho_Chi_Minh')

    def test_a_user_not_yet_saved_reads_as_the_default(self):
        self.assertEqual(User(country='GB').effective_timezone(),
                         'Europe/London')
        self.assertEqual(User().effective_timezone(), 'UTC')


class RoleTests(ModelCase):
    def test_a_creator_is_a_signed_in_user_with_creator_mode_on(self):
        self.alice.is_creator = True
        self.assertTrue(roles.is_creator(self.alice))
        self.assertFalse(roles.is_creator(self.bob))
        self.assertFalse(roles.is_creator(AnonymousUserMixin()))
        self.assertFalse(roles.is_creator(None))

    def test_an_approved_brand_is_a_user_an_admin_approved(self):
        for status, approved in (('none', False), ('pending', False),
                                 ('rejected', False), ('approved', True)):
            self.alice.brand_status = status
            self.assertEqual(roles.is_approved_brand(self.alice), approved)
        self.assertFalse(roles.is_approved_brand(AnonymousUserMixin()))
        self.assertFalse(roles.is_approved_brand(None))

    def view(self, decorator):
        @decorator
        def probe():
            return 'ok'
        return probe

    def test_the_web_decorators_check_the_signed_in_user(self):
        self.alice.is_creator = True
        self.carol.brand_status = 'approved'
        db.session.commit()
        for decorator, allowed, denied in (
                (roles.creator_required, self.alice, self.bob),
                (roles.brand_required, self.carol, self.bob)):
            probe = self.view(decorator)
            with self.app.test_request_context('/explore'):
                login_user(allowed)
                self.assertEqual(probe(), 'ok')
            with self.app.test_request_context('/explore'):
                login_user(denied)
                with self.assertRaises(Forbidden):
                    probe()
            with self.app.test_request_context('/explore'):
                self.assertEqual(probe().status_code, 302)

    def test_the_api_decorators_check_the_token_user(self):
        self.alice.is_creator = True
        token = self.alice.get_token()
        other = self.bob.get_token()
        db.session.commit()
        probe = self.view(roles.creator_required)
        url = '/api/me/earnings'
        with self.app.test_request_context(
                url, headers={'Authorization': 'Bearer ' + token}):
            self.assertEqual(probe(), 'ok')
        with self.app.test_request_context(
                url, headers={'Authorization': 'Bearer ' + other}):
            with self.assertRaises(Forbidden):
                probe()
        with self.app.test_request_context(url):
            self.assertEqual(probe().status_code, 401)


class ErrorTests(ModelCase):
    def test_each_part_has_its_own_error_with_a_retry_after(self):
        for error in (RoomError, PaymentError, CreatorError, SponsorError,
                      AnalyticsError, ListError):
            self.assertTrue(issubclass(error, RetryableError), error)
            raised = error(429, 'Slow down', retry_after=5)
            self.assertEqual((raised.status, raised.message,
                              raised.retry_after), (429, 'Slow down', 5))
            self.assertIsNone(error(404, 'Not found').retry_after)

    def test_the_api_answers_the_error_with_a_retry_after_header(self):
        with self.app.test_request_context('/api/audio-rooms'):
            body, status, headers = handle_retryable_error(
                RoomError(429, 'Slow down', retry_after=5))
            self.assertEqual(status, 429)
            self.assertEqual(body['message'], 'Slow down')
            self.assertEqual(headers, {'Retry-After': '5'})
            body, status, headers = handle_retryable_error(
                RoomError(409, 'Wrong state'))
            self.assertEqual((status, headers), (409, {}))


class PostViewTests(ModelCase):
    JSON_KEYS = {'id', 'body', 'timestamp', 'language', 'gif_url', 'user_id',
                 'username'}

    def test_an_ordinary_post_shows_its_text_and_gif(self):
        post = self.add_post(self.alice, 'hello', gif_url=GIF)
        view = post_view(post, self.bob)
        self.assertEqual(
            (view.body, view.gif_url, view.locked, view.sponsored_by),
            ('hello', GIF, False, None))

    def test_a_locked_post_shows_neither_text_nor_gif(self):
        post = self.add_post(self.alice, 'secret', gif_url=GIF)
        with mock.patch('app.creator.gating.locked_for',
                        return_value=True) as locked, \
                self.app.test_request_context():
            view = post_view(post, self.bob)
            self.assertTrue(view.locked)
            self.assertEqual(str(view.body), LOCKED_TEXT)
            self.assertIsNone(view.gif_url)
            data = post_json(post, self.bob)
        locked.assert_called_with(post, self.bob)
        self.assertEqual(data['body'], LOCKED_TEXT)
        self.assertIsNone(data['gif_url'])
        self.assertNotIn('secret', str(data))

    def test_a_sponsored_post_names_its_brand(self):
        offer = self.add_offer(self.carol, self.alice)
        post = self.add_post(self.alice, 'ad', sponsor_offer_id=offer.id)
        self.assertEqual(post_view(post, self.bob).sponsored_by, 'carol')

    def test_post_json_keeps_the_key_set(self):
        post = self.add_post(self.alice, 'hello', gif_url=GIF, language='en')
        data = post_json(post, self.bob)
        self.assertEqual(set(data), self.JSON_KEYS)
        self.assertEqual(
            (data['id'], data['body'], data['gif_url'], data['user_id'],
             data['username'], data['language']),
            (post.id, 'hello', GIF, self.alice.id, 'alice', 'en'))
        self.assertTrue(data['timestamp'].endswith('+00:00'))

    def test_a_listing_serialises_through_post_view(self):
        post = self.add_post(self.alice, 'secret', gif_url=GIF)
        keys = set(post_dicts([post], self.bob)[0])
        self.assertEqual(
            keys, {'id', 'body', 'timestamp', 'language', 'gif_url',
                   'content_warning', 'user_id', 'username', 'tags',
                   'like_count', 'edited_at', 'article_id', 'bot'})
        data, = post_dicts([post], self.bob)
        self.assertEqual((data['body'], data['gif_url']), ('secret', GIF))
        with mock.patch('app.creator.gating.locked_for',
                        return_value=True) as locked, \
                self.app.test_request_context():
            data, = post_dicts([post], self.bob)
        locked.assert_called_with(post, self.bob)
        self.assertEqual(set(data), keys)
        self.assertEqual(data['body'], LOCKED_TEXT)
        self.assertIsNone(data['gif_url'])
        self.assertNotIn('secret', str(data))

    def test_a_bookmark_serialises_through_post_json(self):
        post = self.add_post(self.alice, 'hello', gif_url=GIF)
        self.bob.add_bookmark(post)
        db.session.commit()
        bookmark = db.session.get(Bookmark, (self.bob.id, post.id))
        data = bookmark.to_dict()
        self.assertEqual(set(data), {'post_id', 'bookmarked_at', 'post'})
        self.assertEqual(set(data['post']), self.JSON_KEYS)
        with mock.patch('app.creator.gating.locked_for',
                        return_value=True), self.app.test_request_context():
            self.assertEqual(bookmark.to_dict()['post']['body'], LOCKED_TEXT)


class SearchTests(ModelCase):
    def test_search_drops_the_posts_the_viewer_cannot_read(self):
        shown = self.add_post(self.alice, 'shown post')
        locked = self.add_post(self.alice, 'locked post')

        def locked_for(post, viewer):
            self.assertIs(viewer, self.bob)
            return post.id == locked.id

        with mock.patch('app.models.query_index',
                        return_value=([locked.id, shown.id], 2)), \
                mock.patch('app.creator.gating.locked_for', locked_for):
            posts, total = Post.search('post', 1, 10, viewer=self.bob)
        self.assertEqual([post.id for post in posts], [shown.id])
        self.assertEqual(total, 2)

    def test_search_without_a_viewer_still_asks_the_gate(self):
        post = self.add_post(self.alice, 'a post')
        with mock.patch('app.models.query_index',
                        return_value=([post.id], 1)), \
                mock.patch('app.creator.gating.locked_for',
                           return_value=True) as locked:
            posts, total = Post.search('post', 1, 10)
        self.assertEqual(posts, [])
        locked.assert_called_once_with(post, None)


class AnalyticsHookTests(ModelCase):
    def test_follow_and_unfollow_record_an_event_once_each(self):
        with mock.patch('app.analytics.events.record_event') as record:
            self.alice.follow(self.bob)
            self.alice.follow(self.bob)
            db.session.commit()
            record.assert_called_once_with('follow', self.bob.id,
                                           actor_id=self.alice.id)
            record.reset_mock()
            self.alice.unfollow(self.bob)
            self.alice.unfollow(self.bob)
            db.session.commit()
            record.assert_called_once_with('unfollow', self.bob.id,
                                           actor_id=self.alice.id)

    def test_the_stub_records_nothing_and_raises_nothing(self):
        from app.analytics import events
        self.assertIsNone(events.record_event('follow', self.alice.id))
        self.alice.follow(self.bob)
        db.session.commit()
        self.assertTrue(self.alice.is_following(self.bob))
        self.assertIn('post_view', events.EVENT_KINDS)
        self.assertIn('subscriber_new', events.EVENT_KINDS)


class WebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            for name, flags in (('alice', {}), ('bob', {}),
                                ('root', {'is_admin': True})):
                user = User(username=name, email=name + '@example.com',
                            **flags)
                user.set_password('cat')
                db.session.add(user)
            db.session.commit()
            self.alice_id = self.user_id('alice')
            self.bob_id = self.user_id('bob')
        self.client = self.sign_in('alice')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    @staticmethod
    def user_id(username):
        return db.session.scalar(
            sa.select(User.id).where(User.username == username))

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def get_html(self, url, client=None):
        response = (client or self.client).get(url)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def add_post(self, body, user_id=None, **fields):
        with self.app.app_context():
            post = Post(body=body, user_id=user_id or self.bob_id, **fields)
            db.session.add(post)
            db.session.commit()
            return post.id


class PermalinkTests(WebCase):
    def test_a_visible_post_has_a_page(self):
        post_id = self.add_post('bob says hello', gif_url=GIF)
        html = self.get_html('/post/%d' % post_id)
        self.assertIn('<span id="post%d">bob says hello</span>' % post_id,
                      html)
        self.assertIn('data-testid="post-gif-%d"' % post_id, html)

    def test_a_hidden_post_is_404_for_everyone_but_an_admin(self):
        post_id = self.add_post('bob hides this', hidden=True)
        self.assertEqual(
            self.client.get('/post/%d' % post_id).status_code, 404)
        html = self.get_html('/post/%d' % post_id, self.sign_in('root'))
        self.assertIn('bob hides this', html)

    def test_a_missing_or_oversize_id_is_404(self):
        for post_id in (999, 2 ** 63, 0):
            self.assertEqual(
                self.client.get('/post/%d' % post_id).status_code, 404,
                post_id)

    def test_a_signed_out_visitor_is_sent_to_login(self):
        post_id = self.add_post('bob says hello')
        response = self.app.test_client().get('/post/%d' % post_id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_a_locked_post_shows_the_lock_text_and_nothing_else(self):
        post_id = self.add_post('the secret body', gif_url=GIF)
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            html = self.get_html('/post/%d' % post_id)
        self.assertIn(LOCKED_TEXT, html)
        self.assertNotIn('the secret body', html)
        self.assertNotIn('post-gif-', html)

    def test_the_report_page_hides_the_body_of_a_locked_post(self):
        post_id = self.add_post('the secret body')
        html = self.get_html('/post/%d/report' % post_id)
        self.assertIn('the secret body', html)
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            html = self.get_html('/post/%d/report' % post_id)
        self.assertIn(LOCKED_TEXT, html)
        self.assertNotIn('the secret body', html)

    def test_the_report_page_is_not_a_view_of_the_post(self):
        post_id = self.add_post('bob says hello')
        with mock.patch('app.analytics.events.record_event') as record:
            self.get_html('/post/%d/report' % post_id)
        viewed = [call for call in record.call_args_list
                  if call.args[0] == 'post_view']
        self.assertEqual(viewed, [])

    def test_a_post_listing_tells_the_analytics_about_each_post(self):
        first = self.add_post('first post')
        second = self.add_post('second post')
        with mock.patch('app.analytics.events.record_event') as record:
            self.get_html('/explore')
        viewed = {call.kwargs['post_id'] for call in record.call_args_list
                  if call.args[0] == 'post_view'}
        self.assertEqual(viewed, {first, second})
        for call in record.call_args_list:
            self.assertEqual(call.args[1], self.bob_id)
            self.assertEqual(call.kwargs['actor_id'], self.alice_id)


class StubRouteTests(WebCase):
    def test_every_web_stub_answers_501(self):
        for method, url in WEB_STUBS:
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 501, url)

    def test_every_api_stub_answers_a_json_501(self):
        client = self.app.test_client()
        for method, url in API_STUBS:
            response = getattr(client, method)(url)
            self.assertEqual(response.status_code, 501, url)
            self.assertEqual(response.get_json(),
                             {'error': 'Not Implemented'}, url)

    def test_an_oversize_id_is_a_404_before_the_stub_answers(self):
        client = self.app.test_client()
        for method, url in API_STUBS + WEB_STUBS:
            if '/1/' not in url and not url.endswith('/1'):
                continue
            for too_big in (2 ** 63, 0):
                response = getattr(client, method)(
                    url.replace('/1/', '/%d/' % too_big)
                    if '/1/' in url else url[:-1] + str(too_big))
                self.assertEqual(response.status_code, 404, url)

    def test_the_stub_modules_import(self):
        import importlib
        for name in STUB_MODULES:
            importlib.import_module(name)

    def test_a_stub_function_raises_until_its_card_fills_it(self):
        import importlib
        for module, name in JOB_FUNCTIONS:
            function = getattr(importlib.import_module(module), name)
            with self.assertRaises(NotImplementedError, msg=name):
                function()
        from app.creator import gating
        self.assertFalse(gating.locked_for(None, None))


class NavTests(WebCase):
    def test_the_links_come_once_after_practice(self):
        html = self.get_html('/explore')
        order = [html.index('data-testid="%s"' % name) for name in (
            'nav-practice', 'nav-live', 'nav-creator', 'nav-brand',
            'nav-lists', 'nav-transparency')]
        self.assertEqual(order, sorted(order))
        for name in ('nav-live', 'nav-creator', 'nav-brand', 'nav-lists'):
            self.assertEqual(html.count('data-testid="%s"' % name), 1, name)
        for href in ('/live', '/creator', '/brand', '/lists'):
            self.assertIn('href="%s"' % href, html)
        self.assertNotIn('nav-analytics', html)

    def test_analytics_shows_for_a_creator_only(self):
        self.assertNotIn('nav-analytics', self.get_html('/explore'))
        with self.app.app_context():
            user = db.session.get(User, self.alice_id)
            user.is_creator = True
            db.session.commit()
        html = self.get_html('/explore')
        self.assertEqual(html.count('data-testid="nav-analytics"'), 1)
        self.assertIn('href="/creator/analytics"', html)

    def test_an_admin_who_is_not_a_creator_has_no_analytics_link(self):
        html = self.get_html('/explore', self.sign_in('root'))
        self.assertNotIn('nav-analytics', html)

    def test_a_signed_out_visitor_sees_none_of_the_new_links(self):
        html = self.app.test_client().get('/auth/login').get_data(
            as_text=True)
        for name in ('nav-live', 'nav-creator', 'nav-brand', 'nav-analytics',
                     'nav-lists'):
            self.assertNotIn(name, html)

    def test_the_home_page_links_lists(self):
        html = self.get_html('/index')
        self.assertIn('data-testid="tab-lists"', html)
        self.assertIn('href="/lists"', html)

    def test_the_slot_fragments_exist(self):
        templates = os.path.join(ROOT, 'app', 'templates')
        for name in ('post/badges/_sponsored.html', '_promoted_item.html',
                     '_post_box_tier.html', 'post_page.html'):
            self.assertTrue(os.path.exists(os.path.join(templates, name)),
                            name)


class InboxTests(WebCase):
    def send(self, kind, **data):
        with self.app.app_context():
            Notice.send(db.session.get(User, self.alice_id), kind, **data)
            db.session.commit()

    def test_a_notice_shows_its_text_and_links_its_url(self):
        self.send('list_added', text='Bob added you to Friends.',
                  url='/lists')
        html = self.get_html('/inbox')
        self.assertIn('Bob added you to Friends.', html)
        self.assertIn('href="/lists"', html)
        self.assertIn('data-testid="notice-link-', html)

    def test_every_new_kind_renders_without_data(self):
        for kind in NEW_NOTICE_KINDS:
            self.send(kind)
        html = self.get_html('/inbox')
        self.assertEqual(html.count(GENERIC), len(NEW_NOTICE_KINDS))
        self.assertNotIn('data-testid="notice-link-', html)

    def test_a_url_that_leaves_the_site_is_not_linked(self):
        for url in ('https://evil.example.com/', '//evil.example.com/',
                    'javascript:alert(1)', '/a\\b', 7):
            self.send('offer_received', text='An offer arrived.', url=url)
        html = self.get_html('/inbox')
        self.assertEqual(html.count('An offer arrived.'), 5)
        self.assertNotIn('evil.example.com', html)
        self.assertNotIn('javascript:', html)
        self.assertNotIn('data-testid="notice-link-', html)

    def test_a_text_that_is_not_usable_gives_the_generic_line(self):
        for text in ('', '   ', 'x' * 201, 5, ['a']):
            self.send('sub_new', text=text)
        html = self.get_html('/inbox')
        self.assertEqual(html.count(GENERIC), 5)

    def test_a_text_is_escaped(self):
        self.send('export_ready', text='<script>alert(1)</script>')
        html = self.get_html('/inbox')
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertIn('&lt;script&gt;', html)

    def test_another_family_ignores_text_and_url(self):
        self.send('agent_paused', text='Injected', url='/lists')
        html = self.get_html('/inbox')
        self.assertIn('One of your agents was paused.', html)
        self.assertNotIn('Injected', html)
        self.assertNotIn('data-testid="notice-link-', html)


class PostBoxTests(WebCase):
    def make_creator(self, username):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            user.is_creator = True
            tier = Tier(creator_id=user.id, name='Gold', price_cents=500)
            db.session.add(tier)
            db.session.commit()
            return tier.id

    def test_a_user_without_tiers_sees_no_tier_select(self):
        self.assertNotIn('post-tier-select', self.get_html('/index'))

    def test_a_creator_with_tiers_sees_the_tier_select(self):
        self.make_creator('alice')
        html = self.get_html('/index')
        self.assertIn('data-testid="post-tier-select"', html)
        self.assertIn('Everyone', html)
        self.assertIn('Gold', html)

    def test_a_post_can_be_limited_to_one_of_the_creators_tiers(self):
        tier_id = self.make_creator('alice')
        response = self.client.post('/index', data={
            'post': 'for gold only', 'required_tier_id': str(tier_id)})
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            post = db.session.scalar(sa.select(Post))
            self.assertEqual(post.required_tier_id, tier_id)

    def test_a_post_without_a_tier_is_open_to_everyone(self):
        self.make_creator('alice')
        for data in ({'post': 'one'}, {'post': 'two',
                                       'required_tier_id': ''}):
            self.assertEqual(self.client.post('/index', data=data)
                             .status_code, 302)
        with self.app.app_context():
            tiers = set(db.session.scalars(sa.select(Post.required_tier_id)))
        self.assertEqual(tiers, {None})

    def test_another_creators_tier_is_refused(self):
        bobs_tier = self.make_creator('bob')
        response = self.client.post('/index', data={
            'post': 'sneaky', 'required_tier_id': str(bobs_tier)})
        self.assertEqual(response.status_code, 200)
        self.assertIn('That tier cannot be used.',
                      response.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(db.session.scalar(
                sa.select(sa.func.count()).select_from(Post)), 0)

    def test_a_tier_that_is_not_a_number_is_refused(self):
        self.make_creator('alice')
        response = self.client.post('/index', data={
            'post': 'odd', 'required_tier_id': 'gold'})
        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            self.assertEqual(db.session.scalar(
                sa.select(sa.func.count()).select_from(Post)), 0)


class ConfigTests(unittest.TestCase):
    def test_the_job_intervals_default_and_are_documented(self):
        for key, default in JOB_KEYS:
            self.assertEqual(getattr(Config, key), default, key)
        names = {key for key, _ in JOB_KEYS}
        for text in ('.env.example', 'README.md',
                     os.path.join('docs', 'environments.md'),
                     os.path.join('docs', 'architecture.md')):
            with open(os.path.join(ROOT, text), encoding='utf-8') as handle:
                content = handle.read()
            for key in names:
                self.assertIn(key, content, (text, key))


class MigrationCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        uri = 'sqlite:///' + os.path.join(self.directory.name, 'migration.db')

        class MigrationConfig(TestConfig):
            SQLALCHEMY_DATABASE_URI = uri

        self.app = create_app(MigrationConfig)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.directory.cleanup()

    def migrate_to(self, revision):
        with self.app.app_context():
            db.engine.dispose()
            upgrade(directory=MIGRATIONS, revision=revision)

    def migrate_down_to(self, revision):
        with self.app.app_context():
            db.engine.dispose()
            downgrade(directory=MIGRATIONS, revision=revision)

    def run_sql(self, *statements):
        with self.app.app_context():
            db.engine.dispose()
            with db.engine.begin() as conn:
                for statement in statements:
                    conn.execute(sa.text(statement))

    def select_rows(self, statement):
        with self.app.app_context():
            db.engine.dispose()
            with db.engine.begin() as conn:
                return [tuple(row)
                        for row in conn.execute(sa.text(statement))]

    def inspect(self):
        with self.app.app_context():
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            tables = set(inspector.get_table_names())
            columns = {name: {c['name']: c
                              for c in inspector.get_columns(name)}
                       for name in tables}
            indexes = {name: {i['name']: (i['column_names'],
                                          bool(i['unique']))
                              for i in inspector.get_indexes(name)}
                       for name in tables}
            uniques = {name: {u['name']: u['column_names']
                              for u in inspector.get_unique_constraints(name)}
                       for name in tables}
            foreign_keys = {
                name: {f['name']: (f['constrained_columns'],
                                   f['referred_table'])
                       for f in inspector.get_foreign_keys(name)}
                for name in tables}
            return tables, columns, indexes, uniques, foreign_keys

    def foreign_key_actions(self):
        with self.app.app_context():
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            return {name: {f['name']: f['options'].get('ondelete')
                           for f in inspector.get_foreign_keys(name)}
                    for name in inspector.get_table_names()}

    def index_sql(self, name):
        rows = self.select_rows(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = '%s'" % name)
        return rows[0][0]

    def test_there_is_a_single_head_on_top_of_the_feed_revision(self):
        config = AlembicConfig()
        config.set_main_option('script_location', MIGRATIONS)
        script = ScriptDirectory.from_config(config)
        self.assertEqual(script.get_heads(), [CREATOR_HEAD])
        self.assertEqual(script.get_revision(CREATOR_HEAD).down_revision,
                         FEED_HEAD)

    def test_upgrade_creates_every_table_and_column(self):
        self.migrate_to(FEED_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertNotIn(name, tables)
        for name in USER_COLUMNS:
            self.assertNotIn(name, columns['user'])
        self.migrate_to(CREATOR_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertIn(name, tables)
            self.assertEqual(set(columns[name]),
                             set(db.metadata.tables[name].columns.keys()),
                             name)
        for name in USER_COLUMNS:
            self.assertIn(name, columns['user'])
        for name in POST_COLUMNS:
            self.assertIn(name, columns['post'])

    def test_the_migrated_columns_match_the_model(self):
        self.migrate_to(CREATOR_HEAD)
        _, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            for column in db.metadata.tables[name].columns:
                found = columns[name][column.name]
                where = (name, column.name)
                self.assertEqual(found['nullable'], column.nullable, where)
                self.assertEqual(found['default'] is None,
                                 column.server_default is None, where)
                self.assertEqual(isinstance(found['type'], sa.BigInteger),
                                 isinstance(column.type, sa.BigInteger),
                                 where)

    def test_the_money_columns_are_64_bit_once_migrated(self):
        self.migrate_to(CREATOR_HEAD)
        _, columns, _, _, _ = self.inspect()
        for table, column in BIG_COLUMNS:
            self.assertIsInstance(columns[table][column]['type'],
                                  sa.BigInteger, (table, column))
        self.run_sql(
            "INSERT INTO ledger_entry (group_key, account, type, "
            "amount_cents, balance_after, idem_key) VALUES "
            "('g', 'platform', 'fee', %d, %d, 'k1')" % (BIG_AMOUNT,
                                                         BIG_AMOUNT),
            "INSERT INTO ledger_account (account, balance_cents) "
            "VALUES ('platform', %d)" % BIG_AMOUNT)
        self.assertEqual(self.select_rows(
            'SELECT amount_cents, balance_after FROM ledger_entry'),
            [(BIG_AMOUNT, BIG_AMOUNT)])

    def test_the_delete_rules_are_the_models_once_migrated(self):
        self.migrate_to(CREATOR_HEAD)
        actions = self.foreign_key_actions()
        for name in NEW_TABLES:
            for constraint in db.metadata.tables[name].foreign_key_constraints:
                self.assertEqual(actions[name][constraint.name],
                                 constraint.ondelete, constraint.name)
        self.assertEqual(
            actions['subscription']['fk_subscription_tier_id_tier'],
            'RESTRICT')
        self.assertEqual(actions['tip']['fk_tip_post_id_post'], 'SET NULL')
        self.assertEqual(
            actions['rollup_dirty']['fk_rollup_dirty_creator_id_user'],
            'CASCADE')
        self.assertEqual(actions['post']['fk_post_required_tier_id_tier'],
                         'RESTRICT')
        self.assertEqual(actions['post']['fk_post_sponsor_offer_id_offer'],
                         'RESTRICT')

    def test_a_business_time_cannot_be_left_out_once_migrated(self):
        self.migrate_to(CREATOR_HEAD)
        self.run_sql(
            "INSERT INTO \"user\" (id, username, email) VALUES "
            "(1, 'alice', 'alice@example.com')")
        with self.assertRaises(sa.exc.IntegrityError):
            self.run_sql(
                "INSERT INTO audio_room (host_id, title) VALUES (1, 'Talk')")

    def test_a_campaign_has_one_open_offer_per_creator_once_migrated(self):
        self.migrate_to(CREATOR_HEAD)
        self.run_sql(
            "INSERT INTO \"user\" (id, username, email) VALUES "
            "(1, 'brand', 'b@example.com'), (2, 'alice', 'a@example.com')",
            "INSERT INTO campaign (id, brand_id, name, brief, budget_cents, "
            "daily_cap_cents, starts_on, ends_on) VALUES "
            "(1, 1, 'c', 'b', 100, 10, '2026-12-07', '2027-01-07')")
        sql = self.index_sql('uq_offer_campaign_id_creator_id_open')
        self.assertIn('UNIQUE', sql)
        self.assertIn('WHERE', sql)
        insert = ("INSERT INTO offer (campaign_id, brand_id, creator_id, "
                  "rate_cents, status, expires_at) VALUES "
                  "(1, 1, 2, 500, '%s', '2026-12-10 00:00:00.000000')")
        for status in CLOSED_OFFER_STATUSES:
            self.run_sql(insert % status)
        self.run_sql(insert % 'sent')
        for status in OPEN_OFFER_STATUSES:
            with self.assertRaises(sa.exc.IntegrityError, msg=status):
                self.run_sql(insert % status)

    def test_a_slug_is_unique_once_migrated(self):
        self.migrate_to(CREATOR_HEAD)
        _, columns, _, uniques, _ = self.inspect()
        self.assertEqual(uniques['user_list'],
                         {'uq_user_list_slug': ['slug']})
        self.assertEqual(uniques['collection'],
                         {'uq_collection_slug': ['slug']})
        self.assertFalse(columns['user_list']['slug']['nullable'])
        self.assertFalse(columns['collection']['slug']['nullable'])
        self.run_sql(
            "INSERT INTO \"user\" (id, username, email) VALUES "
            "(1, 'alice', 'alice@example.com')",
            "INSERT INTO user_list (owner_id, name, slug) "
            "VALUES (1, 'Friends', 'friends')",
            "INSERT INTO collection (owner_id, name, slug) "
            "VALUES (1, 'Saved', 'friends')")
        with self.assertRaises(sa.exc.IntegrityError):
            self.run_sql("INSERT INTO user_list (owner_id, name, slug) "
                         "VALUES (1, 'Again', 'friends')")
        with self.assertRaises(sa.exc.IntegrityError):
            self.run_sql("INSERT INTO collection (owner_id, name, slug) "
                         "VALUES (1, 'Again', 'friends')")

    def test_the_constraints_indexes_and_foreign_keys_are_named(self):
        self.migrate_to(CREATOR_HEAD)
        _, _, indexes, uniques, foreign_keys = self.inspect()
        self.assertEqual(uniques['payment'], {'uq_payment_idem_key':
                                              ['idem_key']})
        self.assertEqual(uniques['ledger_entry'],
                         {'uq_ledger_entry_idem_key': ['idem_key']})
        self.assertEqual(uniques['analytics_event'],
                         {'uq_analytics_event_dedupe_key': ['dedupe_key']})
        self.assertEqual(uniques['audio_room_member'], {
            'uq_audio_room_member_room_id_user_id': ['room_id', 'user_id']})
        self.assertEqual(uniques['audio_room_recap'],
                         {'uq_audio_room_recap_room_id': ['room_id']})
        self.assertEqual(uniques['subscription_period'], {
            'uq_subscription_period_subscription_id_period_start':
                ['subscription_id', 'period_start']})
        self.assertEqual(uniques['pacing_slot'], {
            'uq_pacing_slot_campaign_id_day_hour':
                ['campaign_id', 'day', 'hour']})
        self.assertEqual(uniques['promoted_view'], {
            'uq_promoted_view_post_id_user_id_day':
                ['post_id', 'user_id', 'day']})
        self.assertEqual(uniques['insight_week'], {
            'uq_insight_week_creator_id_iso_week':
                ['creator_id', 'iso_week']})
        self.assertEqual(
            indexes['offer']['uq_offer_campaign_id_creator_id_open'],
            (['campaign_id', 'creator_id'], True))
        self.assertIn('uq_subscription_subscriber_id_creator_id_live',
                      indexes['subscription'])
        self.assertEqual(
            indexes['subscription'][
                'uq_subscription_subscriber_id_creator_id_live'],
            (['subscriber_id', 'creator_id'], True))
        for table, name, columns in NEW_INDEXES:
            self.assertEqual(indexes[table].get(name), (columns, False),
                             (table, name))
        self.assertEqual(
            foreign_keys['post']['fk_post_required_tier_id_tier'],
            (['required_tier_id'], 'tier'))
        self.assertEqual(
            foreign_keys['post']['fk_post_sponsor_offer_id_offer'],
            (['sponsor_offer_id'], 'offer'))
        self.assertEqual(
            foreign_keys['tip']['fk_tip_post_id_post'], (['post_id'], 'post'))

    def test_the_server_defaults_match_the_model(self):
        self.migrate_to(CREATOR_HEAD)
        self.run_sql(
            "INSERT INTO \"user\" (id, username, email) VALUES "
            "(1, 'alice', 'alice@example.com'), "
            "(2, 'bob', 'bob@example.com')",
            "INSERT INTO audio_room (id, host_id, title, starts_at) VALUES "
            "(1, 1, 'Talk', '2026-12-07 12:00:00.000000')",
            "INSERT INTO audio_room_recap (room_id) VALUES (1)",
            "INSERT INTO tier (id, creator_id, name, price_cents) "
            "VALUES (1, 1, 'Gold', 500)",
            "INSERT INTO subscription (subscriber_id, creator_id, tier_id, "
            "price_cents, current_period_start, current_period_end) VALUES "
            "(2, 1, 1, 500, '2026-12-07 12:00:00.000000', "
            "'2027-01-06 12:00:00.000000')",
            "INSERT INTO ledger_account (account) VALUES ('platform')",
            "INSERT INTO rollup_dirty (creator_id, day) "
            "VALUES (1, '2026-12-07')",
            "INSERT INTO payment (kind, amount_cents, idem_key) "
            "VALUES ('tip', 100, 'k1')",
            "INSERT INTO campaign (brand_id, name, brief, budget_cents, "
            "daily_cap_cents, starts_on, ends_on) VALUES "
            "(1, 'c', 'b', 100, 10, '2026-12-07', '2027-01-07')",
            "INSERT INTO user_list (owner_id, name, slug) "
            "VALUES (1, 'Friends', 'friends')",
            "INSERT INTO collection (owner_id, name, slug) "
            "VALUES (1, 'Saved', 'saved')")
        self.assertEqual(self.select_rows(
            'SELECT is_creator, brand_status, email_insights, '
            'created_at IS NOT NULL FROM "user" ORDER BY id'),
            [(0, 'none', 0, 1)] * 2)
        self.assertEqual(self.select_rows(
            'SELECT audience, status, tags_json, starts_at IS NOT NULL '
            'FROM audio_room'), [('public', 'scheduled', '[]', 1)])
        self.assertEqual(self.select_rows(
            'SELECT status, topics_json FROM audio_room_recap'),
            [('pending', '[]')])
        self.assertEqual(self.select_rows(
            'SELECT status, cancel_at_period_end FROM subscription'),
            [('active', 0)])
        self.assertEqual(self.select_rows(
            'SELECT balance_cents, updated_at IS NOT NULL '
            'FROM ledger_account'), [(0, 1)])
        self.assertEqual(self.select_rows(
            'SELECT marked_at IS NOT NULL FROM rollup_dirty'), [(1,)])
        self.assertEqual(self.select_rows(
            'SELECT position, perks_json FROM tier'), [(0, '[]')])
        self.assertEqual(self.select_rows(
            'SELECT status, refunded_cents FROM payment'),
            [('pending', 0)])
        self.assertEqual(self.select_rows(
            'SELECT status, reserved_cents, spent_cents, settled_cents, '
            'returned_cents, topics_json FROM campaign'),
            [('draft', 0, 0, 0, 0, '[]')])
        self.assertEqual(self.select_rows(
            'SELECT is_public, moderation_status FROM user_list'),
            [(0, 'visible')])
        self.assertEqual(self.select_rows(
            'SELECT is_public, moderation_status FROM collection'),
            [(0, 'visible')])

    def test_created_at_comes_from_the_first_post_else_the_migration(self):
        self.migrate_to(FEED_HEAD)
        self.run_sql(
            "INSERT INTO \"user\" (id, username, email) VALUES "
            "(1, 'poster', 'p@example.com'), (2, 'quiet', 'q@example.com')",
            "INSERT INTO post (id, body, timestamp, user_id) VALUES "
            "(1, 'later', '2026-03-02 10:00:00.000000', 1), "
            "(2, 'first', '2026-01-05 08:30:00.000000', 1)")
        self.migrate_to(CREATOR_HEAD)
        rows = dict(self.select_rows(
            'SELECT id, created_at FROM "user" ORDER BY id'))
        self.assertTrue(rows[1].startswith('2026-01-05 08:30:00'), rows[1])
        migrated = datetime.fromisoformat(rows[2])
        self.assertLess(abs(utcnow() - migrated), timedelta(minutes=5))

    def test_downgrade_drops_what_the_revision_created(self):
        self.migrate_to(CREATOR_HEAD)
        self.run_sql(
            "INSERT INTO \"user\" (id, username, email) "
            "VALUES (1, 'alice', 'alice@example.com')",
            "INSERT INTO post (id, body, timestamp, user_id) "
            "VALUES (1, 'kept', '2026-03-02 10:00:00.000000', 1)")
        self.migrate_down_to(FEED_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertNotIn(name, tables)
        for name in USER_COLUMNS:
            self.assertNotIn(name, columns['user'])
        for name in POST_COLUMNS:
            self.assertNotIn(name, columns['post'])
        self.assertEqual(self.select_rows('SELECT username FROM "user"'),
                         [('alice',)])
        self.assertEqual(self.select_rows('SELECT body FROM post'),
                         [('kept',)])
        self.migrate_to(CREATOR_HEAD)
        tables, _, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertIn(name, tables)


if __name__ == '__main__':
    unittest.main(verbosity=2)
