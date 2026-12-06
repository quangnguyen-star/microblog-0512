#!/usr/bin/env python
from datetime import datetime, timedelta, timezone
import os
import tempfile
import unittest
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask_migrate import upgrade, downgrade
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import create_app, db
from app.models import (
    User, Post, Report, Decision, Warning, Appeal, Notice, AuditLog)
from app.moderation import ModerationError, rules, utcnow
from config import Config

MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations')
PREVIOUS_HEAD = 'd3f1a8b25c70'
MODERATION_HEAD = 'b4e7c1d92f58'
EVENTS_HEAD = 'c2f6a9d83e15'
DM_HEAD = 'e8a4d1f6b392'
AI_HEAD = 'f3b8c2e47a19'
FEED_HEAD = 'a5c9e2b73d18'
CREATOR_HEAD = 'b6d1f3a89c24'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class ModerationModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = User(username='alice', email='alice@example.com')
        self.bob = User(username='bob', email='bob@example.com')
        self.post = Post(body='hello', author=self.alice)
        db.session.add_all([self.alice, self.bob, self.post])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def make_decision(self, action='remove'):
        decision = Decision(post=self.post, moderator=self.bob, action=action)
        db.session.add(decision)
        db.session.commit()
        return decision

    def test_new_columns_default_to_the_quiet_values(self):
        self.assertFalse(self.alice.is_moderator)
        self.assertIsNone(self.alice.posting_blocked_until)
        self.assertEqual(self.post.moderation_status, 'visible')
        self.assertIsNone(self.post.removal_decision_id)
        self.assertFalse(self.post.hidden)

    def test_can_moderate_is_true_for_an_admin_or_a_moderator_only(self):
        self.assertFalse(self.alice.can_moderate())
        self.bob.is_moderator = True
        self.assertTrue(self.bob.can_moderate())
        self.alice.is_admin = True
        self.assertTrue(self.alice.can_moderate())

    def test_is_posting_blocked_follows_the_deadline(self):
        self.assertFalse(self.alice.is_posting_blocked())
        self.alice.posting_blocked_until = utcnow() + timedelta(days=1)
        self.assertTrue(self.alice.is_posting_blocked())
        self.alice.posting_blocked_until = utcnow() - timedelta(seconds=1)
        self.assertFalse(self.alice.is_posting_blocked())

    def test_unread_notice_count_counts_only_unread_rows_of_the_user(self):
        Notice.send(self.alice, 'user_warned')
        read = Notice.send(self.alice, 'post_restored', post=self.post)
        read.read_at = utcnow()
        Notice.send(self.bob, 'user_warned')
        db.session.commit()
        self.assertEqual(self.alice.unread_notice_count(), 1)
        self.assertEqual(self.bob.unread_notice_count(), 1)

    def test_a_reporter_can_report_a_post_once(self):
        db.session.add(Report(post=self.post, reporter=self.bob,
                              reason='spam'))
        db.session.commit()
        db.session.add(Report(post=self.post, reporter=self.bob,
                              reason='other'))
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_two_reporters_can_report_the_same_post(self):
        carol = User(username='carol', email='carol@example.com')
        db.session.add_all([
            carol,
            Report(post=self.post, reporter=self.bob, reason='spam'),
            Report(post=self.post, reporter=carol, reason='spam')])
        db.session.commit()
        count = db.session.scalar(
            sa.select(sa.func.count()).select_from(Report))
        self.assertEqual(count, 2)

    def test_report_starts_open(self):
        report = Report(post=self.post, reporter=self.bob, reason='spam')
        db.session.add(report)
        db.session.commit()
        self.assertEqual(report.status, 'open')
        self.assertIsNone(report.decided_at)
        self.assertIsNone(report.decision)
        self.assertIsNotNone(report.created_at)

    def test_a_post_can_be_appealed_once(self):
        decision = self.make_decision()
        db.session.add(Appeal(post=self.post, author=self.alice,
                              removal_decision=decision, note='please'))
        db.session.commit()
        db.session.add(Appeal(post=self.post, author=self.alice,
                              removal_decision=decision, note='again'))
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_appeal_relationships_name_every_user_it_points_at(self):
        decision = self.make_decision()
        appeal = Appeal(post=self.post, author=self.alice,
                        removal_decision=decision, decided_by=self.bob)
        db.session.add(appeal)
        db.session.commit()
        self.assertEqual(appeal.status, 'open')
        self.assertEqual(appeal.author, self.alice)
        self.assertEqual(appeal.decided_by, self.bob)
        self.assertEqual(appeal.removal_decision, decision)

    def test_a_decision_and_the_post_it_removes_point_at_each_other(self):
        decision = Decision(post=self.post, moderator=self.bob,
                            action='remove', reason='spam')
        self.post.removal_decision = decision
        self.post.moderation_status = 'removed'
        db.session.add(decision)
        db.session.commit()
        self.assertEqual(self.post.removal_decision_id, decision.id)
        self.assertEqual(decision.post, self.post)
        self.assertEqual(decision.moderator, self.bob)

    def test_warning_and_report_link_back_to_their_decision(self):
        decision = self.make_decision('warn')
        warning = Warning(user=self.alice, decision=decision)
        report = Report(post=self.post, reporter=self.bob, reason='spam',
                        decision=decision)
        db.session.add_all([warning, report])
        db.session.commit()
        self.assertEqual(warning.user, self.alice)
        self.assertEqual(warning.decision, decision)
        self.assertEqual(report.decision, decision)

    def test_audit_log_rows_cannot_be_updated(self):
        entry = AuditLog.record(self.bob, 'report_filed', post=self.post)
        db.session.commit()
        entry.action = 'decision_dismiss'
        with self.assertRaises(ValueError):
            db.session.commit()
        db.session.rollback()
        self.assertEqual(db.session.get(AuditLog, entry.id).action,
                         'report_filed')

    def test_audit_log_rows_cannot_be_deleted(self):
        entry = AuditLog.record(self.bob, 'report_filed', post=self.post)
        db.session.commit()
        db.session.delete(entry)
        with self.assertRaises(ValueError):
            db.session.commit()
        db.session.rollback()
        self.assertIsNotNone(db.session.get(AuditLog, entry.id))

    def test_audit_record_adds_without_committing(self):
        entry = AuditLog.record(None, 'post_auto_hidden', post=self.post,
                                reports=3)
        self.assertIn(entry, db.session.new)
        db.session.rollback()
        count = db.session.scalar(
            sa.select(sa.func.count()).select_from(AuditLog))
        self.assertEqual(count, 0)

    def test_audit_record_fills_the_target_and_the_detail(self):
        report = Report(post=self.post, reporter=self.bob, reason='spam')
        entry = AuditLog.record(self.bob, 'report_filed', post=self.post,
                                target=report, reason='spam')
        db.session.commit()
        self.assertIsNotNone(report.id)
        self.assertEqual(entry.target_type, 'report')
        self.assertEqual(entry.target_id, report.id)
        self.assertEqual(entry.actor, self.bob)
        self.assertEqual(entry.post, self.post)
        self.assertEqual(entry.detail_json, '{"reason": "spam"}')

    def test_audit_record_by_the_system_has_no_actor(self):
        entry = AuditLog.record(None, 'post_auto_hidden', post=self.post)
        db.session.commit()
        self.assertIsNone(entry.actor_id)
        self.assertIsNone(entry.target_type)
        self.assertIsNone(entry.target_id)
        self.assertEqual(entry.detail_json, '{}')

    def test_audit_record_refuses_an_unknown_action(self):
        with self.assertRaises(ValueError):
            AuditLog.record(self.bob, 'made_up')
        self.assertFalse(db.session.new)

    def test_every_audit_action_is_accepted(self):
        for action in rules.AUDIT_ACTIONS:
            AuditLog.record(self.bob, action)
        db.session.commit()
        count = db.session.scalar(
            sa.select(sa.func.count()).select_from(AuditLog))
        self.assertEqual(count, len(rules.AUDIT_ACTIONS))

    def test_notice_send_adds_without_committing(self):
        notice = Notice.send(self.alice, 'post_removed', post=self.post,
                             reason='spam', note='ads')
        self.assertIn(notice, db.session.new)
        db.session.rollback()
        count = db.session.scalar(
            sa.select(sa.func.count()).select_from(Notice))
        self.assertEqual(count, 0)

    def test_notice_send_refuses_an_unknown_kind(self):
        with self.assertRaises(ValueError):
            Notice.send(self.alice, 'made_up')
        self.assertFalse(db.session.new)

    def test_every_notice_kind_is_accepted(self):
        for kind in rules.NOTICE_KINDS:
            Notice.send(self.alice, kind)
        db.session.commit()
        self.assertEqual(self.alice.unread_notice_count(),
                         len(rules.NOTICE_KINDS))

    def test_notice_to_dict_has_exactly_the_documented_shape(self):
        notice = Notice.send(self.alice, 'post_removed', post=self.post,
                             reason='spam', note='ads')
        db.session.commit()
        data = notice.to_dict()
        self.assertEqual(set(data), {'id', 'kind', 'post_id', 'data',
                                     'created_at', 'read'})
        self.assertEqual(data['id'], notice.id)
        self.assertEqual(data['kind'], 'post_removed')
        self.assertEqual(data['post_id'], self.post.id)
        self.assertEqual(data['data'], {'reason': 'spam', 'note': 'ads'})
        self.assertFalse(data['read'])
        created = datetime.fromisoformat(data['created_at'])
        self.assertEqual(created.utcoffset(), timedelta(0))
        self.assertEqual(created.replace(tzinfo=None), notice.created_at)

    def test_notice_to_dict_reports_a_read_notice_and_no_post(self):
        notice = Notice.send(self.alice, 'user_warned')
        notice.read_at = utcnow()
        db.session.commit()
        data = notice.to_dict()
        self.assertTrue(data['read'])
        self.assertIsNone(data['post_id'])
        self.assertEqual(data['data'], {})


class ModerationErrorCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)

    def test_error_carries_its_status_and_message(self):
        error = ModerationError(409, 'already reported')
        self.assertEqual(error.status, 409)
        self.assertEqual(error.message, 'already reported')
        self.assertEqual(str(error), 'already reported')

    def test_utcnow_is_naive_and_in_utc(self):
        now = utcnow()
        self.assertIsNone(now.tzinfo)
        self.assertLess(abs(now - datetime.now(timezone.utc).replace(
            tzinfo=None)), timedelta(seconds=5))

    def test_rules_keep_their_frozen_names(self):
        self.assertEqual(rules.REPORT_REASONS,
                         ('spam', 'harassment', 'false_information', 'other'))
        self.assertEqual(set(rules.REASON_LABELS), set(rules.REPORT_REASONS))
        with self.app.test_request_context():
            self.assertEqual(str(rules.REASON_LABELS['false_information']),
                             'False information')
        self.assertEqual(rules.DECISION_ACTIONS,
                         ('dismiss', 'remove', 'warn'))
        self.assertEqual(rules.APPEAL_OUTCOMES, ('restore', 'uphold'))
        self.assertEqual(
            (rules.REPORT_NOTE_MAX, rules.APPEAL_NOTE_MAX,
             rules.AUTO_HIDE_REPORTS, rules.TARGET_HOURS,
             rules.ESCALATE_HOURS, rules.APPEAL_WINDOW_DAYS,
             rules.WARN_LIMIT, rules.WARN_WINDOW_DAYS, rules.BLOCK_DAYS),
            (300, 500, 3, 48, 96, 7, 3, 30, 7))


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

    def inspect(self):
        with self.app.app_context():
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            tables = set(inspector.get_table_names())
            columns = {name: {c['name']: c
                              for c in inspector.get_columns(name)}
                       for name in tables}
            indexes = {name: {i['name']: i['column_names']
                              for i in inspector.get_indexes(name)}
                       for name in tables}
            return tables, columns, indexes

    def test_there_is_a_single_head_on_top_of_the_country_revision(self):
        config = AlembicConfig()
        config.set_main_option('script_location', MIGRATIONS)
        script = ScriptDirectory.from_config(config)
        self.assertEqual(script.get_heads(), [CREATOR_HEAD])
        self.assertEqual(script.get_revision(CREATOR_HEAD).down_revision,
                         FEED_HEAD)
        self.assertEqual(script.get_revision(FEED_HEAD).down_revision,
                         AI_HEAD)
        self.assertEqual(script.get_revision(AI_HEAD).down_revision, DM_HEAD)
        self.assertEqual(script.get_revision(DM_HEAD).down_revision,
                         EVENTS_HEAD)
        self.assertEqual(script.get_revision(EVENTS_HEAD).down_revision,
                         MODERATION_HEAD)
        self.assertEqual(script.get_revision(MODERATION_HEAD).down_revision,
                         PREVIOUS_HEAD)

    def test_upgrade_creates_the_tables_columns_and_indexes(self):
        self.migrate_to(PREVIOUS_HEAD)
        self.migrate_to(MODERATION_HEAD)
        tables, columns, indexes = self.inspect()
        for name in ('report', 'decision', 'warning', 'appeal', 'notice',
                     'audit_log'):
            self.assertIn(name, tables)
        self.assertIn('is_moderator', columns['user'])
        self.assertIn('posting_blocked_until', columns['user'])
        self.assertIn('moderation_status', columns['post'])
        self.assertIn('removal_decision_id', columns['post'])
        self.assertEqual(indexes['report']['ix_report_post_id_status'],
                         ['post_id', 'status'])
        self.assertEqual(indexes['notice']['ix_notice_user_id_read_at'],
                         ['user_id', 'read_at'])
        self.assertEqual(indexes['audit_log']['ix_audit_log_created_at'],
                         ['created_at'])

    def test_existing_rows_get_the_quiet_defaults(self):
        self.migrate_to(PREVIOUS_HEAD)
        with self.app.app_context():
            db.session.execute(sa.text(
                'INSERT INTO "user" (id, username, email) '
                "VALUES (1, 'old', 'old@example.com')"))
            db.session.execute(sa.text(
                'INSERT INTO post (id, body, timestamp, user_id) '
                "VALUES (1, 'old post', '2026-01-01 00:00:00', 1)"))
            db.session.commit()
        self.migrate_to(MODERATION_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            moderator, blocked = db.session.execute(sa.text(
                'SELECT is_moderator, posting_blocked_until FROM "user" '
                'WHERE id = 1')).one()
            status, decision_id = db.session.execute(sa.text(
                'SELECT moderation_status, removal_decision_id FROM post '
                'WHERE id = 1')).one()
        self.assertFalse(moderator)
        self.assertIsNone(blocked)
        self.assertEqual(status, 'visible')
        self.assertIsNone(decision_id)

    def test_downgrade_drops_everything_it_added_and_keeps_rows(self):
        self.migrate_to(PREVIOUS_HEAD)
        with self.app.app_context():
            db.session.execute(sa.text(
                'INSERT INTO "user" (id, username, email) '
                "VALUES (1, 'old', 'old@example.com')"))
            db.session.execute(sa.text(
                'INSERT INTO post (id, body, timestamp, user_id) '
                "VALUES (1, 'old post', '2026-01-01 00:00:00', 1)"))
            db.session.commit()
        self.migrate_to(MODERATION_HEAD)
        self.migrate_down_to(PREVIOUS_HEAD)
        tables, columns, _ = self.inspect()
        for name in ('report', 'decision', 'warning', 'appeal', 'notice',
                     'audit_log'):
            self.assertNotIn(name, tables)
        self.assertNotIn('is_moderator', columns['user'])
        self.assertNotIn('posting_blocked_until', columns['user'])
        self.assertNotIn('moderation_status', columns['post'])
        self.assertNotIn('removal_decision_id', columns['post'])
        with self.app.app_context():
            db.engine.dispose()
            body = db.session.scalar(sa.text('SELECT body FROM post'))
        self.assertEqual(body, 'old post')

    def test_upgrade_after_a_downgrade_works_again(self):
        self.migrate_to(MODERATION_HEAD)
        self.migrate_down_to(PREVIOUS_HEAD)
        self.migrate_to(MODERATION_HEAD)
        tables, _, _ = self.inspect()
        self.assertIn('audit_log', tables)


if __name__ == '__main__':
    unittest.main(verbosity=2)
