#!/usr/bin/env python
from datetime import datetime, timedelta
import importlib
import os
import tempfile
import unittest
from unittest import mock
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask_migrate import upgrade, downgrade
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
import config
from app import create_app, db
from app.messaging import MessagingError, rules
from app.models import (
    User, Message, Conversation, ConversationParticipant, DirectMessage,
    DirectMessageImage, UserBlock, MessageReport, MessageDecision)
from app.moderation import ModerationError
from config import Config

MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations')
MODERATION_HEAD = 'b4e7c1d92f58'
PREVIOUS_HEAD = 'c2f6a9d83e15'
DM_HEAD = 'e8a4d1f6b392'
AI_HEAD = 'f3b8c2e47a19'
FEED_HEAD = 'a5c9e2b73d18'
CREATOR_HEAD = 'b6d1f3a89c24'
NEW_TABLES = ('conversation', 'conversation_participant', 'direct_message',
              'direct_message_image', 'user_block', 'message_report',
              'message_decision')
NOON = datetime(2026, 1, 1, 12, 0, 0)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class ModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = User(username='alice', email='alice@example.com')
        self.bob = User(username='bob', email='bob@example.com')
        self.carol = User(username='carol', email='carol@example.com')
        db.session.add_all([self.alice, self.bob, self.carol])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def make_conversation(self, a, b, members=None):
        low, high = Conversation.pair_ids(a.id, b.id)
        conversation = Conversation(user_low_id=low, user_high_id=high,
                                    created_by_id=a.id)
        for member in (members if members is not None else (a, b)):
            conversation.participants.append(
                ConversationParticipant(user_id=member.id))
        db.session.add(conversation)
        db.session.commit()
        return conversation

    def send(self, conversation, sender, body='hi', **fields):
        message = DirectMessage(conversation=conversation, sender=sender,
                                body=body, **fields)
        db.session.add(message)
        db.session.commit()
        return message

    def refused(self, *objects):
        db.session.add_all(objects)
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def refused_insert(self, model, **values):
        with self.assertRaises(IntegrityError):
            db.session.execute(sa.insert(model), values)
        db.session.rollback()

    def test_pair_ids_puts_the_lower_id_first(self):
        self.assertEqual(Conversation.pair_ids(5, 3), (3, 5))
        self.assertEqual(Conversation.pair_ids(3, 5), (3, 5))

    def test_pair_ids_refuses_one_user_twice(self):
        with self.assertRaises(ValueError):
            Conversation.pair_ids(4, 4)

    def test_other_user_is_the_participant_who_is_not_the_viewer(self):
        conversation = self.make_conversation(self.alice, self.bob)
        self.assertEqual(conversation.other_user(self.alice), self.bob)
        self.assertEqual(conversation.other_user(self.bob), self.alice)
        with self.assertRaises(ValueError):
            conversation.other_user(self.carol)

    def test_a_pair_of_users_has_one_conversation(self):
        self.make_conversation(self.alice, self.bob)
        self.refused(Conversation(user_low_id=self.alice.id,
                                  user_high_id=self.bob.id,
                                  created_by_id=self.bob.id))

    def test_the_pair_must_be_in_order_and_two_different_users(self):
        for low, high in ((self.bob.id, self.alice.id),
                          (self.alice.id, self.alice.id)):
            with self.subTest(low=low, high=high):
                self.refused(Conversation(user_low_id=low, user_high_id=high,
                                          created_by_id=self.alice.id))

    def test_a_user_joins_a_conversation_once(self):
        conversation = self.make_conversation(self.alice, self.bob)
        self.refused_insert(ConversationParticipant,
                            conversation_id=conversation.id,
                            user_id=self.alice.id)

    def test_a_new_conversation_has_no_last_message_and_nothing_cleared(self):
        conversation = self.make_conversation(self.alice, self.bob)
        self.assertIsNone(conversation.last_message_at)
        self.assertIsNotNone(conversation.created_at)
        self.assertEqual(len(conversation.participants), 2)
        self.assertTrue(all(p.cleared_at is None
                            for p in conversation.participants))

    def test_a_message_starts_empty_unseen_and_not_deleted(self):
        conversation = self.make_conversation(self.alice, self.bob)
        message = DirectMessage(conversation=conversation, sender=self.alice)
        db.session.add(message)
        db.session.commit()
        self.assertEqual(message.body, '')
        self.assertIsNone(message.gif_url)
        self.assertIsNone(message.seen_at)
        self.assertIsNone(message.deleted_at)
        self.assertIsNone(message.deleted_by_id)
        self.assertIsNotNone(message.created_at)
        self.assertEqual(message.sender, self.alice)
        self.assertEqual(message.conversation, conversation)
        self.assertIsNone(message.image)

    def test_an_image_belongs_to_one_message_and_goes_with_it(self):
        conversation = self.make_conversation(self.alice, self.bob)
        message = self.send(conversation, self.alice)
        message.image = DirectMessageImage(mime='image/png', width=3,
                                           height=2, data=b'png bytes')
        db.session.commit()
        self.assertEqual(message.image.message, message)
        self.assertEqual(message.image.data, b'png bytes')
        db.session.delete(message)
        db.session.commit()
        count = db.session.scalar(
            sa.select(sa.func.count()).select_from(DirectMessageImage))
        self.assertEqual(count, 0)

    def test_a_user_can_block_another_user_once(self):
        block = UserBlock(blocker=self.alice, blocked=self.bob)
        db.session.add(block)
        db.session.commit()
        self.assertEqual((block.blocker, block.blocked),
                         (self.alice, self.bob))
        self.assertIsNotNone(block.created_at)
        db.session.add(UserBlock(blocker=self.bob, blocked=self.alice))
        db.session.commit()
        self.refused_insert(UserBlock, blocker_id=self.alice.id,
                            blocked_id=self.bob.id)

    def test_a_report_starts_open_and_a_reporter_reports_a_message_once(self):
        conversation = self.make_conversation(self.alice, self.bob)
        message = self.send(conversation, self.alice)
        report = MessageReport(message=message, reporter=self.bob,
                               reason='spam')
        db.session.add(report)
        db.session.commit()
        self.assertEqual(report.status, 'open')
        self.assertIsNone(report.decided_at)
        self.assertIsNone(report.decision)
        self.assertIsNotNone(report.created_at)
        self.refused(MessageReport(message=message, reporter=self.bob,
                                   reason='other'))
        db.session.add(MessageReport(message=message, reporter=self.carol,
                                     reason='spam'))
        db.session.commit()

    def test_a_decision_and_a_report_survive_the_message_being_purged(self):
        conversation = self.make_conversation(self.alice, self.bob)
        message = self.send(conversation, self.alice)
        decision = MessageDecision(message=message, moderator=self.carol,
                                   action='remove', reason='spam')
        report = MessageReport(message=message, reporter=self.bob,
                               reason='spam', decision=decision)
        db.session.add_all([decision, report])
        db.session.commit()
        self.assertEqual(report.decision, decision)
        self.assertEqual(decision.moderator, self.carol)
        decision.message_id = None
        report.message_id = None
        db.session.commit()
        db.session.delete(message)
        db.session.commit()
        self.assertIsNone(db.session.get(MessageDecision, decision.id).message)
        self.assertIsNone(db.session.get(MessageReport, report.id).message)

    def test_message_privacy_defaults_to_follow_back(self):
        self.assertEqual(self.alice.message_privacy, 'follow_back')
        self.assertIn(self.alice.message_privacy, rules.PRIVACY_CHOICES)

    def test_message_privacy_is_not_in_the_user_dict(self):
        with self.app.test_request_context():
            data = self.alice.to_dict(include_email=True)
        self.assertNotIn('message_privacy', data)

    def test_unread_count_counts_incoming_unseen_messages_everywhere(self):
        with_bob = self.make_conversation(self.alice, self.bob)
        with_carol = self.make_conversation(self.carol, self.alice)
        self.send(with_bob, self.bob)
        self.send(with_bob, self.bob)
        self.send(with_carol, self.carol)
        self.send(with_bob, self.alice)
        self.assertEqual(self.alice.unread_message_count(), 3)
        self.assertEqual(self.bob.unread_message_count(), 1)
        self.assertEqual(self.carol.unread_message_count(), 0)

    def test_unread_count_skips_seen_and_deleted_messages(self):
        conversation = self.make_conversation(self.alice, self.bob)
        self.send(conversation, self.bob)
        self.send(conversation, self.bob, seen_at=NOON)
        self.send(conversation, self.bob, deleted_at=NOON,
                  deleted_by_id=self.bob.id)
        self.assertEqual(self.alice.unread_message_count(), 1)

    def test_unread_count_skips_what_the_participant_cleared(self):
        conversation = self.make_conversation(self.alice, self.bob)
        mine = db.session.get(ConversationParticipant,
                              (conversation.id, self.alice.id))
        mine.cleared_at = NOON
        db.session.commit()
        self.send(conversation, self.bob, created_at=NOON - timedelta(hours=1))
        self.send(conversation, self.bob, created_at=NOON)
        self.send(conversation, self.bob, created_at=NOON + timedelta(hours=1))
        self.assertEqual(self.alice.unread_message_count(), 1)
        self.assertEqual(self.bob.unread_message_count(), 0)

    def test_unread_count_needs_a_participant_row(self):
        conversation = self.make_conversation(self.alice, self.bob,
                                              members=[self.bob])
        self.send(conversation, self.bob)
        elsewhere = self.make_conversation(self.bob, self.carol)
        self.send(elsewhere, self.bob)
        self.assertEqual(self.alice.unread_message_count(), 0)
        self.assertEqual(self.carol.unread_message_count(), 1)

    def test_unread_count_hides_a_conversation_the_user_blocked(self):
        with_bob = self.make_conversation(self.alice, self.bob)
        with_carol = self.make_conversation(self.alice, self.carol)
        self.send(with_bob, self.bob)
        self.send(with_carol, self.carol)
        db.session.add(UserBlock(blocker=self.alice, blocked=self.bob))
        db.session.commit()
        self.assertEqual(self.alice.unread_message_count(), 1)
        self.assertEqual(self.bob.unread_message_count(), 0)

    def test_unread_count_ignores_a_block_the_other_user_made(self):
        conversation = self.make_conversation(self.alice, self.bob)
        self.send(conversation, self.bob)
        db.session.add(UserBlock(blocker=self.bob, blocked=self.alice))
        db.session.commit()
        self.assertEqual(self.alice.unread_message_count(), 1)

    def test_unread_count_no_longer_counts_legacy_messages(self):
        db.session.add(Message(author=self.bob, recipient=self.alice,
                               body='old private message'))
        db.session.commit()
        self.assertEqual(self.alice.unread_message_count(), 0)
        conversation = self.make_conversation(self.alice, self.bob)
        self.send(conversation, self.bob)
        self.assertEqual(self.alice.unread_message_count(), 1)


class MessagingErrorCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.request_context = self.app.test_request_context()
        self.request_context.push()

    def tearDown(self):
        self.request_context.pop()

    def test_the_error_carries_status_message_and_retry_after(self):
        error = MessagingError(429, rules.SLOW_DOWN, retry_after=12)
        self.assertIsInstance(error, ModerationError)
        self.assertEqual(error.status, 429)
        self.assertEqual(str(error.message), 'Slow down')
        self.assertEqual(error.retry_after, 12)

    def test_retry_after_is_none_unless_given(self):
        error = MessagingError(403, rules.GENERIC_REFUSAL)
        self.assertEqual(error.status, 403)
        self.assertEqual(str(error.message), "You can't message this user.")
        self.assertIsNone(error.retry_after)

    def test_the_error_can_be_raised_and_caught_as_a_moderation_error(self):
        with self.assertRaises(ModerationError) as caught:
            raise MessagingError(413, 'too large')
        self.assertEqual(caught.exception.status, 413)
        self.assertEqual(str(caught.exception), 'too large')

    def test_the_rules_keep_their_frozen_names_and_values(self):
        self.assertEqual(
            (rules.BODY_MAX, rules.UNSEND_WINDOW_MINUTES, rules.RATE_MESSAGES,
             rules.RATE_MESSAGES_WINDOW_SECONDS, rules.RATE_CONVERSATIONS,
             rules.RATE_CONVERSATIONS_WINDOW_HOURS, rules.IMAGE_MAX_BYTES,
             rules.IMAGE_MAX_SIDE, rules.IMAGE_FORMATS, rules.PURGE_AGE_DAYS,
             rules.PRIVACY_CHOICES, rules.MESSAGE_REPORT_REASONS),
            (1000, 10, 30, 60, 10, 24, 5 * 1024 * 1024, 1600,
             ('JPEG', 'PNG'), 30, ('follow_back', 'nobody'),
             ('spam', 'harassment', 'other')))


class MigrationCase(unittest.TestCase):
    USERS = (
        {'id': 1, 'name': 'alice', 'read': '2026-01-01 12:00:00'},
        {'id': 2, 'name': 'bob', 'read': None},
        {'id': 3, 'name': 'carol', 'read': None},
    )
    LEGACY = (
        {'id': 1, 'sender': 1, 'recipient': 2, 'body': 'hi bob',
         'at': '2026-01-01 10:00:00'},
        {'id': 2, 'sender': 2, 'recipient': 1, 'body': 'hi alice',
         'at': '2026-01-01 11:00:00'},
        {'id': 3, 'sender': 1, 'recipient': 2, 'body': 'again',
         'at': '2026-01-02 09:00:00'},
        {'id': 4, 'sender': 1, 'recipient': 1, 'body': 'note to self',
         'at': '2026-01-02 10:00:00'},
        {'id': 5, 'sender': 3, 'recipient': 1, 'body': 'from carol',
         'at': '2026-01-03 08:00:00'},
        {'id': 6, 'sender': 2, 'recipient': 1, 'body': 'on the dot',
         'at': '2026-01-01 12:00:00'},
    )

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
            uniques = {name: {u['name']: u['column_names']
                              for u in inspector.get_unique_constraints(name)}
                       for name in tables & set(NEW_TABLES)}
            checks = {name: {c['name']: c['sqltext']
                             for c in inspector.get_check_constraints(name)}
                      for name in tables & set(NEW_TABLES)}
            return tables, columns, indexes, uniques, checks

    def seed_legacy(self):
        with self.app.app_context():
            for user in self.USERS:
                db.session.execute(sa.text(
                    'INSERT INTO "user" (id, username, email, '
                    'last_message_read_time) VALUES '
                    '(:id, :name, :name || \'@example.com\', :read)'), user)
            for message in self.LEGACY:
                db.session.execute(sa.text(
                    'INSERT INTO message (id, sender_id, recipient_id, body, '
                    'timestamp) VALUES '
                    '(:id, :sender, :recipient, :body, :at)'), message)
            db.session.commit()

    def migrate_the_legacy_data(self):
        self.migrate_to(PREVIOUS_HEAD)
        self.seed_legacy()
        self.migrate_to(DM_HEAD)

    def read_back(self):
        with self.app.app_context():
            db.engine.dispose()
            conversations = db.session.scalars(
                sa.select(Conversation).order_by(Conversation.id)).all()
            pair_of = {c.id: (c.user_low_id, c.user_high_id)
                       for c in conversations}
            rows = {
                'conversations': [
                    (c.user_low_id, c.user_high_id, c.created_by_id,
                     c.created_at, c.last_message_at)
                    for c in conversations],
                'participants': sorted(
                    (pair_of[p.conversation_id], p.user_id, p.cleared_at)
                    for p in db.session.scalars(
                        sa.select(ConversationParticipant))),
                'messages': [
                    (pair_of[m.conversation_id], m.sender_id, m.body,
                     m.created_at, m.seen_at, m.deleted_at, m.gif_url)
                    for m in db.session.scalars(
                        sa.select(DirectMessage).order_by(DirectMessage.id))],
            }
            rows['unread'] = {
                user.id: user.unread_message_count()
                for user in db.session.scalars(sa.select(User))}
        return rows

    def test_there_is_a_single_head_on_top_of_the_events_revision(self):
        alembic_config = AlembicConfig()
        alembic_config.set_main_option('script_location', MIGRATIONS)
        script = ScriptDirectory.from_config(alembic_config)
        self.assertEqual(script.get_heads(), [CREATOR_HEAD])
        self.assertEqual(script.get_revision(CREATOR_HEAD).down_revision,
                         FEED_HEAD)
        self.assertEqual(script.get_revision(FEED_HEAD).down_revision,
                         AI_HEAD)
        self.assertEqual(script.get_revision(AI_HEAD).down_revision, DM_HEAD)
        self.assertEqual(script.get_revision(DM_HEAD).down_revision,
                         PREVIOUS_HEAD)
        self.assertEqual(script.get_revision(PREVIOUS_HEAD).down_revision,
                         MODERATION_HEAD)

    def test_upgrade_creates_the_tables_column_and_indexes(self):
        self.migrate_to(PREVIOUS_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertNotIn(name, tables)
        self.assertNotIn('message_privacy', columns['user'])
        self.migrate_to(DM_HEAD)
        tables, columns, indexes, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertIn(name, tables)
        self.assertIn('message_privacy', columns['user'])
        self.assertEqual(indexes['conversation'],
                         {'ix_conversation_last_message_at':
                              ['last_message_at']})
        self.assertEqual(
            indexes['direct_message'],
            {'ix_direct_message_conversation_id': ['conversation_id'],
             'ix_direct_message_conversation_id_created_at':
                 ['conversation_id', 'created_at'],
             'ix_direct_message_sender_id_created_at':
                 ['sender_id', 'created_at']})

    def test_the_pair_constraints_are_named_and_enforced(self):
        self.migrate_to(DM_HEAD)
        _, _, _, uniques, checks = self.inspect()
        self.assertEqual(
            uniques['conversation'],
            {'uq_conversation_user_low_id_user_high_id':
                 ['user_low_id', 'user_high_id']})
        self.assertEqual(list(checks['conversation']),
                         ['ck_conversation_user_low_id_lt_user_high_id'])
        self.assertEqual(
            uniques['message_report'],
            {'uq_message_report_reporter_id_message_id':
                 ['reporter_id', 'message_id']})
        insert = sa.text(
            'INSERT INTO conversation (user_low_id, user_high_id, '
            'created_by_id, created_at) VALUES (:low, :high, 1, '
            "'2026-01-01 00:00:00')")
        with self.app.app_context():
            db.session.execute(insert, {'low': 1, 'high': 2})
            db.session.commit()
            for pair in ({'low': 1, 'high': 2}, {'low': 3, 'high': 2},
                         {'low': 2, 'high': 2}):
                with self.subTest(pair=pair):
                    with self.assertRaises(IntegrityError):
                        db.session.execute(insert, pair)
                    db.session.rollback()

    def test_the_migrated_tables_match_the_models(self):
        self.migrate_to(DM_HEAD)
        _, columns, indexes, _, _ = self.inspect()
        for name in NEW_TABLES:
            table = db.metadata.tables[name]
            with self.subTest(table=name):
                self.assertEqual(
                    {c.name: c.nullable for c in table.columns},
                    {n: c['nullable'] for n, c in columns[name].items()})
                self.assertEqual({i.name for i in table.indexes},
                                 set(indexes[name]))
        privacy = columns['user']['message_privacy']
        self.assertFalse(privacy['nullable'])
        self.assertEqual(privacy['type'].length, 16)
        self.assertIn('follow_back', str(privacy['default']))

    def test_upgrade_on_an_empty_database_backfills_nothing(self):
        self.migrate_to(DM_HEAD)
        rows = self.read_back()
        self.assertEqual(rows['conversations'], [])
        self.assertEqual(rows['participants'], [])
        self.assertEqual(rows['messages'], [])

    def test_upgrade_with_only_self_messages_backfills_nothing(self):
        self.migrate_to(PREVIOUS_HEAD)
        with self.app.app_context():
            db.session.execute(sa.text(
                'INSERT INTO "user" (id, username, email) '
                "VALUES (1, 'alice', 'alice@example.com')"))
            db.session.execute(sa.text(
                'INSERT INTO message (sender_id, recipient_id, body, '
                'timestamp) VALUES (1, 1, \'me\', \'2026-01-01 10:00:00\')'))
            db.session.commit()
        self.migrate_to(DM_HEAD)
        rows = self.read_back()
        self.assertEqual(rows['conversations'], [])
        self.assertEqual(rows['messages'], [])

    def test_existing_users_get_follow_back(self):
        self.migrate_to(PREVIOUS_HEAD)
        self.seed_legacy()
        self.migrate_to(DM_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            privacy = set(db.session.scalars(
                sa.text('SELECT message_privacy FROM "user"')))
        self.assertEqual(privacy, {'follow_back'})

    def test_the_backfill_makes_one_conversation_per_pair(self):
        self.migrate_the_legacy_data()
        rows = self.read_back()
        self.assertEqual(rows['conversations'], [
            (1, 2, 1, datetime(2026, 1, 1, 10), datetime(2026, 1, 2, 9)),
            (1, 3, 3, datetime(2026, 1, 3, 8), datetime(2026, 1, 3, 8)),
        ])

    def test_the_backfill_adds_both_users_as_participants(self):
        self.migrate_the_legacy_data()
        rows = self.read_back()
        self.assertEqual(rows['participants'], [
            ((1, 2), 1, None), ((1, 2), 2, None),
            ((1, 3), 1, None), ((1, 3), 3, None)])

    def test_the_backfill_copies_messages_with_their_original_timestamps(self):
        self.migrate_the_legacy_data()
        rows = self.read_back()
        bodies = [(m[0], m[1], m[2], m[3]) for m in rows['messages']]
        self.assertEqual(bodies, [
            ((1, 2), 1, 'hi bob', datetime(2026, 1, 1, 10)),
            ((1, 2), 2, 'hi alice', datetime(2026, 1, 1, 11)),
            ((1, 2), 2, 'on the dot', datetime(2026, 1, 1, 12)),
            ((1, 2), 1, 'again', datetime(2026, 1, 2, 9)),
            ((1, 3), 3, 'from carol', datetime(2026, 1, 3, 8)),
        ])
        for message in rows['messages']:
            self.assertIsNone(message[5])
            self.assertIsNone(message[6])

    def test_a_message_is_unread_only_when_newer_than_the_read_time(self):
        self.migrate_the_legacy_data()
        rows = self.read_back()
        seen = {m[2]: m[4] for m in rows['messages']}
        self.assertEqual(seen, {
            'hi bob': None,
            'hi alice': NOON,
            'on the dot': NOON,
            'again': None,
            'from carol': None,
        })

    def test_the_backfilled_unread_counts_follow_the_old_read_time(self):
        self.migrate_the_legacy_data()
        self.assertEqual(self.read_back()['unread'], {1: 1, 2: 2, 3: 0})

    def test_downgrade_drops_what_it_added_and_keeps_the_legacy_rows(self):
        self.migrate_the_legacy_data()
        self.migrate_down_to(PREVIOUS_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertNotIn(name, tables)
        self.assertNotIn('message_privacy', columns['user'])
        self.assertIn('last_message_read_time', columns['user'])
        with self.app.app_context():
            db.engine.dispose()
            bodies = list(db.session.scalars(
                sa.text('SELECT body FROM message ORDER BY id')))
        self.assertEqual(bodies, [m['body'] for m in self.LEGACY])

    def test_upgrade_after_a_downgrade_backfills_again(self):
        self.migrate_the_legacy_data()
        first = self.read_back()
        self.migrate_down_to(PREVIOUS_HEAD)
        self.migrate_to(DM_HEAD)
        self.assertEqual(self.read_back(), first)


class ConfigCase(unittest.TestCase):
    KEYS = ('MESSAGE_PURGE_HOUR_UTC',)

    def setUp(self):
        self.addCleanup(importlib.reload, config)

    def reloaded(self, **values):
        with mock.patch.dict(os.environ):
            for key in self.KEYS:
                os.environ.pop(key, None)
            os.environ.update(values)
            return importlib.reload(config).Config

    def test_the_purge_hour_defaults_to_three(self):
        self.assertEqual(self.reloaded().MESSAGE_PURGE_HOUR_UTC, 3)

    def test_an_empty_purge_hour_falls_back_to_the_default(self):
        loaded = self.reloaded(MESSAGE_PURGE_HOUR_UTC='')
        self.assertEqual(loaded.MESSAGE_PURGE_HOUR_UTC, 3)

    def test_the_purge_hour_reads_the_environment(self):
        for text, hour in (('5', 5), ('0', 0), ('-1', -1)):
            with self.subTest(value=text):
                loaded = self.reloaded(MESSAGE_PURGE_HOUR_UTC=text)
                self.assertEqual(loaded.MESSAGE_PURGE_HOUR_UTC, hour)

    def test_uploads_are_capped_at_six_mebibytes(self):
        self.assertEqual(Config.MAX_CONTENT_LENGTH, 6 * 1024 * 1024)


if __name__ == '__main__':
    unittest.main(verbosity=2)
