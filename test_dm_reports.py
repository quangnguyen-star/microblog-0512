#!/usr/bin/env python
from collections import Counter
from datetime import timedelta
import html
import json
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.main.notice_routes import notice_text
from app.messaging import MessagingError, rules as messaging_rules
from app.messaging.reports import (
    MessageQueueRow, admin_message_view, can_handle_message_reports,
    decide_message_reports, message_queue_rows, report_message)
from app.messaging.service import send_message
from app.models import (
    AuditLog, Conversation, ConversationParticipant, DirectMessage,
    DirectMessageImage, MessageDecision, MessageReport, Notice, User,
    Warning)
from app.moderation import ModerationError, utcnow
from app.moderation.rules import (
    AUDIT_ACTIONS, BLOCK_DAYS, NOTICE_KINDS, REPORT_NOTE_MAX,
    WARN_WINDOW_DAYS)
from config import Config

NO_OPEN_REPORTS = 'This message has no open reports to decide on.'
FORM_EXPIRED = 'The form has expired. Reload the page and try again.'
OUT_OF_RANGE_IDS = (0, 2 ** 63, 2 ** 63 - 1)
ALREADY_REPORTED = 'You have already reported this message.'
SENDER = 'zq_sender'
REPORTERS = ('zq_reporter_ann', 'zq_reporter_ben', 'zq_reporter_cy')
NEW_NOTICE_KINDS = ('message_removed', 'message_warned',
                    'message_report_actioned', 'message_report_dismissed')
NEW_AUDIT_ACTIONS = ('message_report_filed', 'message_decision_dismiss',
                     'message_decision_remove', 'message_decision_warn')


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class MessageReportFixtures:
    """Users, conversations, messages and reports, for both test cases."""

    def make_user(self, username, **flags):
        user = User(username=username, email=username + '@example.com',
                    **flags)
        user.set_password('cat')
        db.session.add(user)
        db.session.commit()
        return user

    def user(self, username):
        return db.session.scalar(
            sa.select(User).where(User.username == username))

    def conversation_between(self, a, b):
        low, high = Conversation.pair_ids(a.id, b.id)
        conversation = db.session.scalar(sa.select(Conversation).where(
            Conversation.user_low_id == low,
            Conversation.user_high_id == high))
        if conversation is None:
            conversation = Conversation(user_low_id=low, user_high_id=high,
                                        created_by_id=a.id)
            for member in (a, b):
                conversation.participants.append(
                    ConversationParticipant(user_id=member.id))
            db.session.add(conversation)
            db.session.commit()
        return conversation

    def send(self, sender, recipient, body='hello', **fields):
        message = DirectMessage(
            conversation=self.conversation_between(sender, recipient),
            sender=sender, body=body, **fields)
        db.session.add(message)
        db.session.commit()
        return message

    def add_report(self, message, reporter, reason='spam', note=None,
                   hours=0):
        """A report written straight to the table, so one message can carry
        reports from users who are not in its conversation."""
        report = MessageReport(message=message, reporter=reporter,
                               reason=reason, note=note,
                               created_at=utcnow() - timedelta(hours=hours))
        db.session.add(report)
        db.session.commit()
        return report

    def count(self, model, *conditions):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model).where(*conditions))

    def notice_kinds(self, user):
        return sorted(db.session.scalars(
            sa.select(Notice.kind).where(Notice.user_id == user.id)))

    def audit(self, action):
        return db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)
            .order_by(AuditLog.id)).all()


class MessageReportServiceCase(MessageReportFixtures, unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.admin = self.make_user('admin', is_admin=True)
        self.moderator = self.make_user('moderator', is_moderator=True)
        self.sender = self.make_user(SENDER)
        self.reporter = self.make_user(REPORTERS[0])
        self.second = self.make_user(REPORTERS[1])
        self.outsider = self.make_user('zq_outsider')
        self.message = self.send(self.sender, self.reporter, 'a message')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def refused(self, status, function, *args, **kwargs):
        with self.assertRaises(MessagingError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def reported(self, message=None, reporter=None, reason='spam',
                 note=None):
        return report_message(reporter or self.reporter,
                              message or self.message, reason, note)

    def open_two_reports(self, hours=(5, 2)):
        """One message with two open reports, as a rule change or a second
        route to the report could produce."""
        self.add_report(self.message, self.reporter, 'spam', hours=hours[0])
        self.add_report(self.message, self.second, 'harassment',
                        'a note', hours=hours[1])

    def decide(self, action, reason=None, note=None, message=None):
        return decide_message_reports(
            self.admin, message or self.message, action, reason=reason,
            note=note)

    # rules and errors

    def test_the_new_notice_kinds_and_audit_actions_are_registered(self):
        for kind in NEW_NOTICE_KINDS:
            self.assertIn(kind, NOTICE_KINDS)
            self.assertLessEqual(len(kind), 32)
        for action in NEW_AUDIT_ACTIONS:
            self.assertIn(action, AUDIT_ACTIONS)
            self.assertLessEqual(len(action), 32)
        self.assertEqual(len(set(NOTICE_KINDS)), len(NOTICE_KINDS))
        self.assertEqual(len(set(AUDIT_ACTIONS)), len(AUDIT_ACTIONS))

    def test_a_messaging_error_is_a_moderation_error(self):
        error = self.refused(403, message_queue_rows, self.moderator)
        self.assertIsInstance(error, ModerationError)

    def test_only_an_admin_handles_message_reports(self):
        self.assertTrue(can_handle_message_reports(self.admin))
        self.assertFalse(can_handle_message_reports(self.moderator))
        self.assertFalse(can_handle_message_reports(self.sender))

    # filing a report

    def test_the_recipient_reports_a_message(self):
        report = self.reported(note='  rude  ')
        self.assertEqual(
            (report.message_id, report.reporter_id, report.reason,
             report.note, report.status),
            (self.message.id, self.reporter.id, 'spam', 'rude', 'open'))
        self.assertIsNone(report.decision_id)
        self.assertIsNone(self.message.deleted_at)
        self.assertEqual(self.count(Notice), 0)

    def test_a_blank_note_is_none_and_300_characters_are_allowed(self):
        self.assertIsNone(self.reported(note='   ').note)
        other = self.send(self.sender, self.reporter, 'another')
        full = 'x' * REPORT_NOTE_MAX
        self.assertEqual(self.reported(other, note=full).note, full)

    def test_filing_writes_one_audit_row_and_nothing_else(self):
        report = self.reported(reason='harassment')
        entries = self.audit('message_report_filed')
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.actor_id, self.reporter.id)
        self.assertEqual((entry.target_type, entry.target_id),
                         ('messagereport', report.id))
        self.assertEqual(json.loads(entry.detail_json),
                         {'reason': 'harassment'})
        self.assertEqual(self.count(AuditLog), 1)

    def test_a_message_is_never_hidden_by_reports(self):
        self.reported()
        self.assertIsNone(self.message.deleted_at)
        self.assertEqual(self.count(AuditLog, AuditLog.action
                                    != 'message_report_filed'), 0)

    def test_the_sender_cannot_report_their_own_message(self):
        self.refused(403, report_message, self.sender, self.message, 'spam')
        self.assertEqual(self.count(MessageReport), 0)

    def test_a_user_outside_the_conversation_gets_403(self):
        for user in (self.outsider, self.admin, self.moderator):
            with self.subTest(user=user.username):
                self.refused(403, report_message, user, self.message, 'spam')
        self.assertEqual(self.count(MessageReport), 0)

    def test_a_deleted_message_is_404_for_the_recipient_only(self):
        self.message.deleted_at = utcnow()
        db.session.commit()
        self.refused(404, report_message, self.reporter, self.message,
                     'spam')
        self.refused(403, report_message, self.outsider, self.message,
                     'spam')
        self.refused(403, report_message, self.sender, self.message, 'spam')
        self.assertEqual(self.count(MessageReport), 0)

    def test_the_reason_must_be_one_of_the_message_reasons(self):
        for reason in (None, '', 'false_information', 'nonsense', 7):
            with self.subTest(reason=reason):
                self.refused(400, report_message, self.reporter,
                             self.message, reason)
        for reason in messaging_rules.MESSAGE_REPORT_REASONS:
            other = self.send(self.sender, self.reporter, reason)
            self.assertEqual(self.reported(other, reason=reason).reason,
                             reason)

    def test_a_note_over_300_characters_is_a_400(self):
        self.refused(400, report_message, self.reporter, self.message,
                     'spam', 'x' * (REPORT_NOTE_MAX + 1))
        self.refused(400, report_message, self.reporter, self.message,
                     'spam', 12)
        self.assertEqual(self.count(MessageReport), 0)

    def test_a_second_report_by_the_same_user_is_a_409(self):
        self.reported()
        self.refused(409, report_message, self.reporter, self.message,
                     'other')
        self.assertEqual(self.count(MessageReport), 1)
        self.assertEqual(self.count(AuditLog), 1)

    def test_the_unique_constraint_backs_up_the_409_after_a_clean_rollback(
            self):
        self.reported()
        with mock.patch('app.messaging.reports.already_reported',
                        return_value=False):
            self.refused(409, report_message, self.reporter, self.message,
                         'other')
        self.assertEqual(self.count(MessageReport), 1)
        self.assertEqual(self.count(AuditLog), 1)
        other = self.send(self.sender, self.reporter, 'after the rollback')
        self.reported(other)
        self.assertEqual(self.count(MessageReport), 2)

    # the queue

    def test_only_an_admin_reads_the_queue(self):
        for user in (self.moderator, self.sender, self.reporter):
            with self.subTest(user=user.username):
                self.refused(403, message_queue_rows, user)

    def test_the_queue_has_one_row_per_message_oldest_report_first(self):
        newer = self.send(self.sender, self.reporter, 'newer')
        older = self.send(self.sender, self.second, 'older')
        self.add_report(newer, self.reporter, 'spam', hours=1)
        self.add_report(older, self.second, 'harassment', hours=9)
        self.add_report(older, self.reporter, 'harassment', hours=3)
        self.add_report(older, self.outsider, 'other', hours=5)
        rows = message_queue_rows(self.admin)
        self.assertEqual([row.message.id for row in rows],
                         [older.id, newer.id])
        first = rows[0]
        self.assertIsInstance(first, MessageQueueRow)
        self.assertEqual(first.sender.id, self.sender.id)
        self.assertEqual(first.count, 3)
        self.assertEqual(first.reasons,
                         Counter({'harassment': 2, 'other': 1}))
        self.assertLess(first.oldest_report_at,
                        utcnow() - timedelta(hours=8))
        self.assertAlmostEqual(first.age_hours, 9, delta=0.2)
        self.assertEqual(rows[1].count, 1)

    def test_the_queue_leaves_out_closed_reports_and_the_viewers_own(self):
        decided = self.send(self.sender, self.reporter, 'decided')
        self.add_report(decided, self.reporter)
        self.decide('dismiss', message=decided)
        mine = self.send(self.admin, self.reporter, 'written by the admin')
        self.add_report(mine, self.reporter)
        self.assertEqual(message_queue_rows(self.admin), [])
        other_admin = self.make_user('second_admin', is_admin=True)
        self.assertEqual([row.message.id
                          for row in message_queue_rows(other_admin)],
                         [mine.id])

    # deciding

    def test_a_moderator_who_is_not_an_admin_cannot_decide(self):
        self.reported()
        self.refused(403, decide_message_reports, self.moderator,
                     self.message, 'dismiss')
        self.refused(403, decide_message_reports, self.sender, self.message,
                     'dismiss')
        self.assertEqual(self.count(MessageDecision), 0)

    def test_an_admin_cannot_decide_on_their_own_message(self):
        mine = self.send(self.admin, self.reporter, 'written by the admin')
        self.add_report(mine, self.reporter)
        self.refused(403, decide_message_reports, self.admin, mine,
                     'dismiss')
        self.assertEqual(self.count(MessageDecision), 0)

    def test_bad_input_is_a_400_and_writes_nothing(self):
        self.reported()
        for action, reason, note in (
                (None, None, None), ('ban', None, None),
                ('remove', None, None), ('remove', '', None),
                ('remove', 'false_information', None),
                ('dismiss', None, 'x' * (REPORT_NOTE_MAX + 1)),
                ('remove', 'spam', 'x' * (REPORT_NOTE_MAX + 1))):
            with self.subTest(action=action, reason=reason):
                self.refused(400, decide_message_reports, self.admin,
                             self.message, action, reason=reason, note=note)
        self.assertEqual(self.count(MessageDecision), 0)
        self.assertEqual(self.count(MessageReport,
                                    MessageReport.status == 'open'), 1)
        self.assertEqual(self.count(Notice), 0)

    def test_a_message_with_no_open_reports_is_a_409(self):
        self.refused(409, decide_message_reports, self.admin, self.message,
                     'dismiss')
        self.assertEqual(self.count(MessageDecision), 0)

    def test_dismiss_closes_every_report_and_tells_the_reporters(self):
        self.open_two_reports()
        decision = self.decide('dismiss', reason='spam', note='ignored')
        reports = db.session.scalars(sa.select(MessageReport)).all()
        self.assertEqual({r.status for r in reports}, {'dismissed'})
        self.assertEqual({r.decision_id for r in reports}, {decision.id})
        self.assertTrue(all(r.decided_at is not None for r in reports))
        self.assertEqual(
            (decision.message_id, decision.moderator_id, decision.action,
             decision.reason, decision.note),
            (self.message.id, self.admin.id, 'dismiss', None, None))
        for reporter in (self.reporter, self.second):
            self.assertEqual(self.notice_kinds(reporter),
                             ['message_report_dismissed'])
        self.assertEqual(self.notice_kinds(self.sender), [])
        self.assertIsNone(self.message.deleted_at)
        entry, = self.audit('message_decision_dismiss')
        self.assertEqual(entry.actor_id, self.admin.id)
        self.assertEqual((entry.target_type, entry.target_id),
                         ('messagedecision', decision.id))
        self.assertEqual(json.loads(entry.detail_json),
                         {'reason': None, 'note': None, 'reports_closed': 2})

    def test_remove_marks_the_message_deleted_and_keeps_its_content(self):
        self.send(self.sender, self.reporter, 'the rest of the thread')
        self.open_two_reports()
        decision = self.decide('remove', reason='harassment', note='  nasty ')
        self.assertEqual(self.message.body, 'a message')
        self.assertIsNotNone(self.message.deleted_at)
        self.assertEqual(self.message.deleted_by_id, self.admin.id)
        self.assertEqual((decision.reason, decision.note),
                         ('harassment', 'nasty'))
        reports = db.session.scalars(sa.select(MessageReport)).all()
        self.assertEqual({r.status for r in reports}, {'actioned'})
        sent, = db.session.scalars(sa.select(Notice).where(
            Notice.user_id == self.sender.id)).all()
        self.assertEqual(sent.kind, 'message_removed')
        self.assertEqual(json.loads(sent.data_json),
                         {'reason': 'harassment', 'note': 'nasty'})
        for reporter in (self.reporter, self.second):
            self.assertEqual(self.notice_kinds(reporter),
                             ['message_report_actioned'])
        entry, = self.audit('message_decision_remove')
        self.assertEqual(json.loads(entry.detail_json),
                         {'reason': 'harassment', 'note': 'nasty',
                          'reports_closed': 2})
        self.assertEqual(self.audit('warning_issued'), [])

    def test_remove_keeps_who_unsent_a_message_already_deleted(self):
        when = utcnow() - timedelta(minutes=3)
        self.message.deleted_at = when
        self.message.deleted_by_id = self.sender.id
        db.session.commit()
        self.add_report(self.message, self.reporter)
        self.decide('remove', reason='spam')
        self.assertEqual(self.message.deleted_at, when)
        self.assertEqual(self.message.deleted_by_id, self.sender.id)

    def test_warn_records_a_warning_and_tells_both_sides(self):
        self.open_two_reports()
        decision = self.decide('warn')
        warning, = db.session.scalars(sa.select(Warning)).all()
        self.assertEqual(warning.user_id, self.sender.id)
        self.assertIsNone(warning.decision_id)
        self.assertEqual(self.notice_kinds(self.sender), ['message_warned'])
        for reporter in (self.reporter, self.second):
            self.assertEqual(self.notice_kinds(reporter),
                             ['message_report_actioned'])
        reports = db.session.scalars(sa.select(MessageReport)).all()
        self.assertEqual({r.status for r in reports}, {'actioned'})
        self.assertIsNone(self.message.deleted_at)
        entry, = self.audit('message_decision_warn')
        self.assertEqual(entry.target_id, decision.id)
        issued, = self.audit('warning_issued')
        self.assertEqual(issued.actor_id, self.admin.id)
        self.assertEqual((issued.target_type, issued.target_id),
                         ('warning', warning.id))
        self.assertFalse(self.sender.is_posting_blocked())

    def test_the_third_warning_in_30_days_blocks_posting_for_7_days(self):
        self.sender.follow(self.reporter)
        self.reporter.follow(self.sender)
        db.session.commit()
        for number in range(3):
            message = self.send(self.sender, self.reporter, 'm%d' % number)
            self.add_report(message, self.reporter)
            self.assertFalse(self.sender.is_posting_blocked())
            self.decide('warn', message=message)
        self.assertTrue(self.sender.is_posting_blocked())
        expected = utcnow() + timedelta(days=BLOCK_DAYS)
        self.assertLess(abs(self.sender.posting_blocked_until - expected),
                        timedelta(minutes=1))
        kinds = self.notice_kinds(self.sender)
        self.assertEqual(kinds.count('message_warned'), 3)
        self.assertEqual(kinds.count('posting_blocked'), 1)
        blocked, = self.audit('posting_blocked')
        self.assertIsNone(blocked.actor_id)
        self.assertEqual(self.count(Warning), 3)
        sent = send_message(self.sender, self.message.conversation, 'x')
        self.assertEqual((sent.sender_id, sent.body), (self.sender.id, 'x'))

    def test_warnings_older_than_the_window_do_not_count(self):
        old = utcnow() - timedelta(days=WARN_WINDOW_DAYS + 1)
        db.session.add_all([Warning(user=self.sender, created_at=old),
                            Warning(user=self.sender, created_at=old)])
        db.session.commit()
        self.add_report(self.message, self.reporter)
        self.decide('warn')
        self.assertFalse(self.sender.is_posting_blocked())
        self.assertNotIn('posting_blocked', self.notice_kinds(self.sender))

    def test_a_second_decision_is_a_409_and_changes_nothing(self):
        self.add_report(self.message, self.reporter)
        self.decide('warn')
        self.refused(409, decide_message_reports, self.admin, self.message,
                     'remove', reason='spam')
        self.assertEqual(self.count(MessageDecision), 1)
        self.assertEqual(self.notice_kinds(self.reporter),
                         ['message_report_actioned'])
        self.assertIsNone(self.message.deleted_at)

    def test_losing_the_race_to_close_the_reports_is_a_clean_409(self):
        report = self.add_report(self.message, self.reporter)
        db.session.execute(sa.update(MessageReport).values(
            status='dismissed'))
        db.session.commit()
        with mock.patch('app.messaging.reports.open_reports_of',
                        return_value=[report]):
            self.refused(409, decide_message_reports, self.admin,
                         self.message, 'remove', reason='spam')
        self.assertEqual(self.count(MessageDecision), 0)
        self.assertEqual(self.count(Notice), 0)
        self.assertEqual(self.count(AuditLog), 0)
        self.assertIsNone(self.message.deleted_at)

    def test_no_notice_or_audit_detail_names_a_reporter(self):
        self.open_two_reports()
        self.decide('remove', reason='spam', note='gone')
        texts = [n.data_json for n in db.session.scalars(sa.select(Notice))]
        texts += [e.detail_json for e in db.session.scalars(
            sa.select(AuditLog))]
        for text in texts:
            for name in REPORTERS:
                self.assertNotIn(name, text)

    # the admin's view of one message

    def test_the_admin_view_needs_an_admin_and_an_open_report(self):
        self.refused(403, admin_message_view, self.admin, self.message.id)
        self.add_report(self.message, self.reporter)
        for user in (self.moderator, self.sender, self.reporter):
            with self.subTest(user=user.username):
                self.refused(403, admin_message_view, user, self.message.id)
        shown = admin_message_view(self.admin, self.message.id)
        self.assertEqual(shown.id, self.message.id)
        self.assertEqual(shown.body, 'a message')

    def test_the_admin_view_closes_when_the_reports_are_decided(self):
        self.add_report(self.message, self.reporter)
        self.decide('dismiss')
        self.refused(403, admin_message_view, self.admin, self.message.id)

    def test_the_admin_view_of_a_missing_message_is_a_404(self):
        self.refused(404, admin_message_view, self.admin, 99999)

    def test_the_admin_view_of_an_id_no_row_can_have_is_a_404(self):
        for message_id in OUT_OF_RANGE_IDS:
            with self.subTest(message_id=message_id):
                self.refused(404, admin_message_view, self.admin,
                             message_id)

    def test_an_admin_who_is_the_recipient_reports_and_decides(self):
        message = self.send(self.sender, self.admin, 'to the admin')
        report = report_message(self.admin, message, 'harassment')
        self.assertEqual(report.reporter_id, self.admin.id)
        self.assertEqual(admin_message_view(self.admin, message.id).id,
                         message.id)
        decision = self.decide('dismiss', message=message)
        self.assertEqual(decision.moderator_id, self.admin.id)
        self.assertEqual(report.status, 'dismissed')
        self.assertEqual(self.notice_kinds(self.admin),
                         ['message_report_dismissed'])

    def test_a_removed_message_is_still_readable_while_a_report_is_open(self):
        self.add_report(self.message, self.reporter)
        self.message.deleted_at = utcnow()
        db.session.commit()
        self.assertEqual(admin_message_view(self.admin, self.message.id).body,
                         'a message')


class MessageReportWebCase(MessageReportFixtures, unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            self.make_user('ada', is_admin=True)
            self.make_user('mona', is_moderator=True)
            self.make_user(SENDER)
            self.make_user('zq_outsider')
            for name in REPORTERS:
                self.make_user(name)
        self.clients = {}

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def client_of(self, username):
        if username not in self.clients:
            client = self.app.test_client()
            response = client.post('/auth/login', data={
                'username': username, 'password': 'cat'})
            self.assertEqual(response.status_code, 302)
            self.clients[username] = client
        return self.clients[username]

    def get(self, username, url, status=200):
        response = self.client_of(username).get(url)
        self.assertEqual(response.status_code, status)
        return response.get_data(as_text=True)

    def make_message(self, body='ZQ-BODY', sender=SENDER,
                     recipient=REPORTERS[0], **fields):
        with self.app.app_context():
            message = self.send(self.user(sender), self.user(recipient),
                                body, **fields)
            return message.id, message.conversation_id

    def file_report(self, message_id, reporter=REPORTERS[0], reason='spam',
                    note=None, hours=0):
        with self.app.app_context():
            message = db.session.get(DirectMessage, message_id)
            report = report_message(self.user(reporter), message, reason,
                                    note)
            report.created_at = utcnow() - timedelta(hours=hours)
            db.session.commit()
            return report.id

    def extra_report(self, message_id, reporter, reason='other', note=None):
        with self.app.app_context():
            message = db.session.get(DirectMessage, message_id)
            self.add_report(message, self.user(reporter), reason, note)

    def reported_message(self, **kwargs):
        message_id, conversation_id = self.make_message(**kwargs)
        self.file_report(message_id)
        return message_id, conversation_id

    def post_report(self, username, message_id, **data):
        return self.client_of(username).post(
            '/messages/message/%d/report' % message_id, data=data)

    def decide(self, username, message_id, follow=True, **data):
        return self.client_of(username).post(
            '/moderation/message/%d' % message_id, data=data,
            follow_redirects=follow)

    def flashes(self, username):
        with self.clients[username].session_transaction() as session:
            return [message for category, message
                    in session.get('_flashes', [])]

    def rows(self, model, *columns, **conditions):
        with self.app.app_context():
            return db.session.execute(
                sa.select(*columns).select_from(model).filter_by(
                    **conditions)).all()

    def notice_kinds_of(self, username):
        with self.app.app_context():
            return self.notice_kinds(self.user(username))

    def assert_no_reporters(self, page):
        for name in REPORTERS:
            self.assertNotIn(name, page)


def testid_text(page, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>\s*([^<]*?)\s*<' % re.escape(testid), page)
    return match.group(1) if match else None


def options_of(page, name):
    select = re.search(r'<select[^>]*name="%s".*?</select>' % name, page,
                       re.S)
    assert select, 'no select named ' + name
    return [(value, html.unescape(label)) for value, label in re.findall(
        r'<option[^>]*value="([^"]*)"[^>]*>\s*([^<]*?)\s*</option>',
        select.group(0))]


def has_label(page, field_id, text):
    return re.search(r'<label[^>]*for="%s"[^>]*>\s*%s\s*</label>'
                     % (re.escape(field_id), re.escape(text)), page)


class ReportFormCase(MessageReportWebCase):
    def test_the_form_shows_only_the_reported_message(self):
        message_id, _ = self.make_message('ZQ-REPORTED')
        self.make_message('ZQ-OTHER-IN-THE-THREAD')
        page = self.get(REPORTERS[0], '/messages/message/%d/report'
                        % message_id)
        self.assertIn('ZQ-REPORTED', page)
        self.assertNotIn('ZQ-OTHER-IN-THE-THREAD', page)
        self.assertRegex(page, r'<h1>\s*Report a message\s*</h1>')

    def test_the_form_fields(self):
        message_id, _ = self.make_message()
        page = self.get(REPORTERS[0], '/messages/message/%d/report'
                        % message_id)
        self.assertTrue(has_label(page, 'reason', 'Reason'))
        self.assertEqual(options_of(page, 'reason'), [
            ('spam', 'Spam'), ('harassment', 'Harassment'),
            ('other', 'Other')])
        self.assertTrue(has_label(page, 'note', 'Note (optional)'))
        self.assertRegex(page, r'<textarea[^>]*maxlength="300"')
        self.assertEqual(testid_text(page, 'report-note-counter'), '0 / 300')
        self.assertIn('value="Send report"', page)

    def test_a_report_is_filed_and_the_reporter_goes_to_the_conversation(
            self):
        message_id, conversation_id = self.make_message()
        response = self.post_report(REPORTERS[0], message_id,
                                    reason='harassment', note='please look')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/messages/%d' % conversation_id))
        self.assertEqual(self.flashes(REPORTERS[0]),
                         ['Your report was sent. Thank you.'])
        (reason, note, status), = self.rows(
            MessageReport, MessageReport.reason, MessageReport.note,
            MessageReport.status, message_id=message_id)
        self.assertEqual((reason, note, status),
                         ('harassment', 'please look', 'open'))

    def test_a_bad_reason_or_long_note_is_said_on_the_form(self):
        message_id, _ = self.make_message()
        url = '/messages/message/%d/report' % message_id
        for data, text in (
                ({'reason': 'false_information'},
                 'Pick a reason for the report.'),
                ({'reason': 'spam', 'note': 'x' * 301},
                 'The note can be at most 300 characters.')):
            with self.subTest(data=data):
                response = self.client_of(REPORTERS[0]).post(
                    url, data=data, follow_redirects=True)
                self.assertEqual(response.status_code, 200)
                self.assertIn(text, response.get_data(as_text=True))
        self.assertEqual(self.rows(MessageReport, MessageReport.id), [])

    def test_a_second_report_is_said_on_the_form(self):
        message_id, _ = self.make_message()
        self.file_report(message_id)
        response = self.client_of(REPORTERS[0]).post(
            '/messages/message/%d/report' % message_id,
            data={'reason': 'spam'}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(ALREADY_REPORTED, response.get_data(as_text=True))
        self.assertEqual(len(self.rows(MessageReport, MessageReport.id)), 1)

    def test_the_sender_and_outsiders_get_403_on_get_and_post(self):
        message_id, _ = self.make_message()
        url = '/messages/message/%d/report' % message_id
        for name in (SENDER, 'zq_outsider', 'ada', 'mona'):
            with self.subTest(user=name):
                self.get(name, url, status=403)
                self.assertEqual(
                    self.post_report(name, message_id,
                                     reason='spam').status_code, 403)
        self.assertEqual(self.rows(MessageReport, MessageReport.id), [])

    def test_a_deleted_or_missing_message_is_a_404(self):
        message_id, _ = self.make_message(deleted_at=utcnow())
        url = '/messages/message/%d/report' % message_id
        self.get(REPORTERS[0], url, status=404)
        self.assertEqual(
            self.post_report(REPORTERS[0], message_id,
                             reason='spam').status_code, 404)
        self.get(REPORTERS[0], '/messages/message/99999/report', status=404)

    def test_an_id_no_row_can_have_is_a_404_not_a_500(self):
        for message_id in OUT_OF_RANGE_IDS:
            url = '/messages/message/%d/report' % message_id
            with self.subTest(message_id=message_id):
                self.get(REPORTERS[0], url, status=404)
                self.assertEqual(
                    self.post_report(REPORTERS[0], message_id,
                                     reason='spam').status_code, 404)

    def test_a_note_of_300_characters_with_line_breaks_is_filed(self):
        message_id, _ = self.make_message()
        note = 'xx\r\n' * 99 + 'xxx'
        response = self.post_report(REPORTERS[0], message_id, reason='spam',
                                    note=note)
        self.assertEqual(response.status_code, 302)
        (stored,), = self.rows(MessageReport, MessageReport.note,
                               message_id=message_id)
        self.assertEqual(stored, note.replace('\r\n', '\n'))
        self.assertEqual(len(stored), REPORT_NOTE_MAX)

    def test_the_message_body_wraps_long_words(self):
        message_id, _ = self.make_message()
        page = self.get(REPORTERS[0], '/messages/message/%d/report'
                        % message_id)
        self.assertRegex(
            page, r'class="[^"]*\btext-break\b[^"]*"[^>]*'
            r'data-testid="report-message-body"')

    def test_signing_in_is_required(self):
        message_id, _ = self.make_message()
        response = self.app.test_client().get(
            '/messages/message/%d/report' % message_id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


class AdminPagesCase(MessageReportWebCase):
    def test_a_moderator_who_is_not_an_admin_gets_403_on_both_pages(self):
        message_id, _ = self.reported_message()
        self.get('mona', '/moderation/messages', status=403)
        self.get('mona', '/moderation/message/%d' % message_id, status=403)
        self.assertEqual(
            self.decide('mona', message_id, follow=False,
                        action='dismiss').status_code, 403)
        for name in (SENDER, REPORTERS[0]):
            self.get(name, '/moderation/messages', status=403)
        self.assertEqual(
            self.rows(MessageReport, MessageReport.status,
                      message_id=message_id), [('open',)])

    def test_signing_in_is_required_for_both_pages(self):
        message_id, _ = self.reported_message()
        for url in ('/moderation/messages',
                    '/moderation/message/%d' % message_id):
            response = self.app.test_client().get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn('/auth/login', response.headers['Location'])

    def test_the_list_shows_a_row_per_reported_message(self):
        first, _ = self.make_message('ZQ-FIRST')
        second, _ = self.make_message('ZQ-SECOND', recipient=REPORTERS[1])
        self.file_report(first, REPORTERS[0], 'spam', hours=30)
        self.file_report(second, REPORTERS[1], 'harassment', hours=2)
        self.extra_report(first, REPORTERS[2], 'spam')
        page = self.get('ada', '/moderation/messages')
        self.assertRegex(page, r'<h1>\s*Message reports\s*</h1>')
        self.assertEqual(
            re.findall(r'data-testid="message-row-(\d+)"', page),
            [str(first), str(second)])
        self.assertEqual(testid_text(page, 'message-count-%d' % first), '2')
        self.assertEqual(testid_text(page, 'message-count-%d' % second), '1')
        self.assertEqual(testid_text(page, 'message-age-%d' % first), '30.0 h')
        self.assertIn('Spam (2)', page)
        self.assertIn('Harassment (1)', page)
        self.assertRegex(
            page, r'<a[^>]*href="/moderation/message/%d"[^>]*'
            r'data-testid="message-review-%d"[^>]*>\s*Review message\s*</a>'
            % (first, first))
        self.assertNotIn('data-testid="message-queue-empty"', page)
        self.assertIn(SENDER, page)
        self.assert_no_reporters(page)

    def test_the_list_does_not_show_message_text(self):
        self.reported_message(body='ZQ-PRIVATE-BODY')
        self.assertNotIn('ZQ-PRIVATE-BODY',
                         self.get('ada', '/moderation/messages'))

    def test_the_empty_list_says_so(self):
        page = self.get('ada', '/moderation/messages')
        self.assertEqual(testid_text(page, 'message-queue-empty'),
                         'No reported messages.')
        self.assertNotIn('data-testid="message-row-', page)

    def test_the_moderation_page_lists_them_for_an_admin_only(self):
        message_id, _ = self.reported_message()
        admin_page = self.get('ada', '/moderation')
        self.assertIn('data-testid="message-queue"', admin_page)
        self.assertRegex(admin_page, r'<h2[^>]*>\s*Message reports\s*</h2>')
        self.assertIn('data-testid="message-row-%d"' % message_id,
                      admin_page)
        self.assertIn('data-testid="message-review-%d"' % message_id,
                      admin_page)
        self.assertEqual(
            testid_text(admin_page, 'message-count-%d' % message_id), '1')
        self.assertIn('data-testid="queue-empty"', admin_page)
        self.assert_no_reporters(admin_page)
        moderator_page = self.get('mona', '/moderation')
        self.assertNotIn('data-testid="message-queue"', moderator_page)
        self.assertNotIn('Message reports', moderator_page)
        self.assertNotIn('data-testid="message-row-', moderator_page)
        self.assertEqual(testid_text(moderator_page, 'queue-empty'),
                         'No reported posts.')
        self.assertEqual(testid_text(moderator_page, 'appeals-empty'),
                         'No appeals to review.')

    def test_the_moderation_page_says_when_no_message_is_reported(self):
        page = self.get('ada', '/moderation')
        self.assertEqual(testid_text(page, 'message-queue-empty'),
                         'No reported messages.')

    def test_the_nav_link_is_for_admins_only(self):
        page = self.get('ada', '/index')
        self.assertRegex(
            page, r'<a class="nav-link" href="/moderation/messages" '
            r'data-testid="nav-message-reports">Message reports</a>')
        for name in ('mona', SENDER):
            self.assertNotIn('nav-message-reports',
                             self.get(name, '/index'))

    def test_the_message_page_shows_the_message_and_its_open_reports(self):
        message_id, _ = self.make_message('ZQ-REPORTED-BODY')
        self.file_report(message_id, REPORTERS[0], 'spam', 'ZQ-NOTE-ONE')
        self.extra_report(message_id, REPORTERS[1], 'harassment',
                          'ZQ-NOTE-TWO')
        self.make_message('ZQ-NEIGHBOUR')
        page = self.get('ada', '/moderation/message/%d' % message_id)
        self.assertRegex(page, r'<h1>\s*Reported message\s*</h1>')
        self.assertEqual(testid_text(page, 'reported-message-body'),
                         'ZQ-REPORTED-BODY')
        self.assertNotIn('ZQ-NEIGHBOUR', page)
        for text in ('ZQ-NOTE-ONE', 'ZQ-NOTE-TWO', 'Spam', 'Harassment'):
            self.assertIn(text, page)
        self.assertEqual(len(re.findall(
            r'data-testid="message-report-\d+"', page)), 2)
        self.assert_no_reporters(page)

    def test_the_decision_form_fields(self):
        message_id, _ = self.reported_message()
        page = self.get('ada', '/moderation/message/%d' % message_id)
        self.assertTrue(has_label(page, 'decision-action', 'Decision'))
        self.assertEqual(options_of(page, 'action'), [
            ('dismiss', 'Dismiss reports'), ('remove', 'Remove message'),
            ('warn', 'Warn sender')])
        self.assertTrue(has_label(page, 'decision-reason', 'Removal reason'))
        self.assertEqual(options_of(page, 'reason'), [
            ('', ''), ('spam', 'Spam'), ('harassment', 'Harassment'),
            ('other', 'Other')])
        self.assertTrue(has_label(page, 'decision-note',
                                  'Removal note (optional)'))
        self.assertRegex(page, r'<textarea[^>]*maxlength="300"')
        self.assertRegex(page, r'<button[^>]*>\s*Record decision\s*</button>')

    def test_the_image_link_exists_only_when_the_images_page_does(self):
        message_id, _ = self.make_message('ZQ-WITH-IMAGE')
        with self.app.app_context():
            db.session.add(DirectMessageImage(
                message_id=message_id, mime='image/png', width=1, height=1,
                data=b'x'))
            db.session.commit()
        self.file_report(message_id)
        page = self.get('ada', '/moderation/message/%d' % message_id)
        self.assertEqual('reported-message-image' in page,
                         'main.message_image' in self.app.view_functions)

    def test_the_message_page_wraps_long_words(self):
        message_id, _ = self.make_message()
        self.file_report(message_id, note='a note')
        page = self.get('ada', '/moderation/message/%d' % message_id)
        self.assertRegex(
            page, r'class="[^"]*\btext-break\b[^"]*"[^>]*'
            r'data-testid="reported-message-body"')
        self.assertIn('<div class="text-break">a note</div>', page)

    def test_the_message_page_is_closed_once_the_reports_are_decided(self):
        message_id, _ = self.reported_message()
        self.get('ada', '/moderation/message/%d' % message_id)
        self.decide('ada', message_id, action='dismiss')
        self.get('ada', '/moderation/message/%d' % message_id, status=403)

    def test_a_message_without_reports_and_a_missing_one(self):
        message_id, _ = self.make_message()
        self.get('ada', '/moderation/message/%d' % message_id, status=403)
        self.get('ada', '/moderation/message/99999', status=404)

    def test_an_id_no_row_can_have_is_a_404_not_a_500(self):
        for message_id in OUT_OF_RANGE_IDS:
            with self.subTest(message_id=message_id):
                self.get('ada', '/moderation/message/%d' % message_id,
                         status=404)
                self.assertEqual(
                    self.decide('ada', message_id, follow=False,
                                action='dismiss').status_code, 404)

    def test_an_admin_gets_403_on_the_page_of_their_own_message(self):
        message_id, _ = self.make_message(sender='ada')
        self.file_report(message_id)
        self.get('ada', '/moderation/message/%d' % message_id, status=403)
        self.assertEqual(
            self.decide('ada', message_id, follow=False,
                        action='dismiss').status_code, 403)
        self.assertNotIn('data-testid="message-row-%d"' % message_id,
                         self.get('ada', '/moderation/messages'))


class DecisionCase(MessageReportWebCase):
    def test_dismiss_records_and_returns_to_the_list(self):
        message_id, _ = self.reported_message()
        response = self.decide('ada', message_id, follow=False,
                               action='dismiss')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/moderation/messages'))
        self.assertEqual(self.flashes('ada'), ['Decision recorded.'])
        self.assertEqual(
            self.rows(MessageReport, MessageReport.status,
                      message_id=message_id), [('dismissed',)])
        self.assertEqual(self.notice_kinds_of(REPORTERS[0]),
                         ['message_report_dismissed'])
        self.assertEqual(self.notice_kinds_of(SENDER), [])

    def test_remove_deletes_the_message_and_tells_the_sender(self):
        message_id, _ = self.reported_message(body='ZQ-KEPT-CONTENT')
        response = self.decide('ada', message_id, action='remove',
                               reason='spam', note='no ads')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Decision recorded.', response.get_data(as_text=True))
        (body, deleted_at, deleted_by), = self.rows(
            DirectMessage, DirectMessage.body, DirectMessage.deleted_at,
            DirectMessage.deleted_by_id, id=message_id)
        self.assertEqual(body, 'ZQ-KEPT-CONTENT')
        self.assertIsNotNone(deleted_at)
        with self.app.app_context():
            self.assertEqual(deleted_by, self.user('ada').id)
        self.assertEqual(self.notice_kinds_of(SENDER), ['message_removed'])
        self.assertEqual(self.notice_kinds_of(REPORTERS[0]),
                         ['message_report_actioned'])

    def test_warn_warns_the_sender(self):
        message_id, _ = self.reported_message()
        self.decide('ada', message_id, action='warn')
        self.assertEqual(self.notice_kinds_of(SENDER), ['message_warned'])
        self.assertEqual(len(self.rows(Warning, Warning.id)), 1)

    def test_a_bad_decision_is_said_on_the_message_page(self):
        message_id, _ = self.reported_message()
        for data, text in (
                ({'action': 'remove', 'reason': ''},
                 'Pick a reason for the removal.'),
                ({'action': 'ban'}, 'Pick a decision.'),
                ({'action': 'dismiss', 'note': 'x' * 301},
                 'The note can be at most 300 characters.')):
            with self.subTest(data=data):
                response = self.decide('ada', message_id, **data)
                self.assertEqual(response.status_code, 200)
                page = response.get_data(as_text=True)
                self.assertIn(text, page)
                self.assertRegex(page, r'<h1>\s*Reported message\s*</h1>')
        self.assertEqual(self.rows(MessageDecision, MessageDecision.id), [])

    def test_a_second_decision_is_said_on_the_list(self):
        message_id, _ = self.reported_message()
        self.decide('ada', message_id, action='dismiss')
        response = self.decide('ada', message_id, action='warn')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn(NO_OPEN_REPORTS, page)
        self.assertRegex(page, r'<h1>\s*Message reports\s*</h1>')
        self.assertEqual(len(self.rows(MessageDecision, MessageDecision.id)),
                         1)
        self.assertEqual(self.rows(Warning, Warning.id), [])

    def test_a_decision_on_a_missing_message_is_a_404(self):
        self.assertEqual(
            self.decide('ada', 99999, follow=False,
                        action='dismiss').status_code, 404)

    def test_a_note_of_300_characters_with_line_breaks_is_recorded(self):
        message_id, _ = self.reported_message()
        note = 'xx\r\n' * 99 + 'xxx'
        response = self.decide('ada', message_id, action='remove',
                               reason='spam', note=note)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Decision recorded.', response.get_data(as_text=True))
        (stored,), = self.rows(MessageDecision, MessageDecision.note,
                               message_id=message_id)
        self.assertEqual(stored, note.replace('\r\n', '\n'))
        self.assertEqual(len(stored), REPORT_NOTE_MAX)

    def close_reports_as_another_admin(self, message_id):
        with self.app.app_context():
            self.make_user('ada_two', is_admin=True)
        self.client_of('ada_two')
        self.decide('ada_two', message_id, action='dismiss')

    def test_a_400_goes_to_the_queue_once_another_admin_closed_the_reports(
            self):
        message_id, _ = self.reported_message()
        response = self.decide('ada', message_id, action='ban')
        self.assertIn('Pick a decision.', response.get_data(as_text=True))
        self.assertRegex(response.get_data(as_text=True),
                         r'<h1>\s*Reported message\s*</h1>')
        self.close_reports_as_another_admin(message_id)
        response = self.decide('ada', message_id, action='ban')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('Pick a decision.', page)
        self.assertRegex(page, r'<h1>\s*Message reports\s*</h1>')

    def test_a_refused_decision_is_the_400_page_with_or_without_open_reports(
            self):
        message_id, _ = self.reported_message()
        self.client_of('ada')
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.decide('ada', message_id, action='dismiss')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            testid_text(response.get_data(as_text=True), 'csrf-error'),
            FORM_EXPIRED)
        self.assertEqual(self.rows(MessageDecision, MessageDecision.id), [])
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.close_reports_as_another_admin(message_id)
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.decide('ada', message_id, action='dismiss')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            testid_text(response.get_data(as_text=True), 'csrf-error'),
            FORM_EXPIRED)
        self.assertEqual(len(self.rows(MessageDecision, MessageDecision.id)),
                         1)

    def test_an_admin_who_is_the_recipient_reports_and_decides(self):
        message_id, conversation_id = self.make_message(recipient='ada')
        response = self.post_report('ada', message_id, reason='spam')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/messages/%d' % conversation_id))
        self.get('ada', '/moderation/message/%d' % message_id)
        response = self.decide('ada', message_id, action='dismiss')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Decision recorded.', response.get_data(as_text=True))
        self.assertEqual(
            self.rows(MessageReport, MessageReport.status,
                      message_id=message_id), [('dismissed',)])
        self.assertEqual(self.notice_kinds_of('ada'),
                         ['message_report_dismissed'])


class NoticeAndPrivacyCase(MessageReportWebCase):
    def notice_page(self, username):
        return self.get(username, '/inbox')

    def text_of(self, page):
        return [' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', body)).split())
                for body in re.findall(
                    r'<li[^>]*data-testid="notice-\d+"[^>]*>(.*?)</li>',
                    page, re.S)]

    def test_the_sentences_after_a_removal(self):
        message_id, _ = self.reported_message(body='ZQ-NEVER-REPEATED')
        self.decide('ada', message_id, action='remove', reason='harassment',
                    note='be kind')
        sender_notice, = self.text_of(self.notice_page(SENDER))
        self.assertIn('A message you sent was removed. Reason: Harassment. '
                      'Note: be kind', sender_notice)
        self.assertNotIn('ZQ-NEVER-REPEATED', sender_notice)
        reporter_notice, = self.text_of(self.notice_page(REPORTERS[0]))
        self.assertIn('Action was taken on a message you reported.',
                      reporter_notice)
        self.assertNotIn('ZQ-NEVER-REPEATED', reporter_notice)

    def test_a_removal_without_a_note_has_no_note_sentence(self):
        message_id, _ = self.reported_message()
        self.decide('ada', message_id, action='remove', reason='spam')
        notice, = self.text_of(self.notice_page(SENDER))
        self.assertIn('A message you sent was removed. Reason: Spam.', notice)
        self.assertNotIn('Note:', notice)

    def test_the_sentences_after_a_warning_and_a_dismissal(self):
        warned, _ = self.reported_message()
        dismissed, _ = self.reported_message(recipient=REPORTERS[0])
        self.decide('ada', warned, action='warn')
        notice, = self.text_of(self.notice_page(SENDER))
        self.assertIn('You received a warning about a message you sent.',
                      notice)
        self.decide('ada', dismissed, action='dismiss')
        notices = self.text_of(self.notice_page(REPORTERS[0]))
        self.assertEqual(len(notices), 2)
        self.assertTrue(any(
            'No action was taken on a message you reported.' in n
            for n in notices))
        self.assertTrue(any(
            'Action was taken on a message you reported.' in n
            and 'No action' not in n for n in notices))

    def test_unusable_data_gives_the_generic_sentence(self):
        with self.app.test_request_context():
            for kind, data in (
                    ('message_removed', {}),
                    ('message_removed', {'reason': 'nonsense'}),
                    ('message_removed', {'reason': 7}),
                    ('message_removed', 'not a dict')):
                with self.subTest(kind=kind, data=data):
                    notice = Notice(kind=kind, data_json=json.dumps(data))
                    self.assertEqual(str(notice_text(notice)),
                                     'You have a new notification.')
            broken = Notice(kind='message_removed', data_json='{broken')
            self.assertEqual(str(notice_text(broken)),
                             'You have a new notification.')

    def test_the_existing_post_sentences_are_unchanged(self):
        with self.app.test_request_context():
            warned = Notice(kind='user_warned', data_json='{}')
            self.assertEqual(str(notice_text(warned)),
                             'You received a warning about your post.')

    def test_no_page_or_flash_names_a_reporter(self):
        first, _ = self.make_message('ZQ-ONE', recipient=REPORTERS[0])
        second, _ = self.make_message('ZQ-TWO', recipient=REPORTERS[1])
        self.file_report(first, REPORTERS[0], 'spam', 'a reason')
        self.file_report(second, REPORTERS[1], 'other', 'another reason')
        self.extra_report(first, REPORTERS[2], 'harassment', 'third reason')
        pages = ['/moderation', '/moderation/messages',
                 '/moderation/message/%d' % first,
                 '/moderation/message/%d' % second, '/index']
        for url in pages:
            with self.subTest(page=url):
                self.assert_no_reporters(self.get('ada', url))
        responses = [
            self.decide('ada', first, action='remove', reason=''),
            self.decide('ada', first, action='warn'),
            self.decide('ada', first, action='dismiss'),
            self.decide('ada', second, action='remove', reason='other',
                        note='gone'),
        ]
        for response in responses:
            self.assert_no_reporters(response.get_data(as_text=True))
        self.assertIn(NO_OPEN_REPORTS,
                      responses[2].get_data(as_text=True))
        for name in ('ada', SENDER):
            with self.subTest(inbox=name):
                self.assert_no_reporters(self.notice_page(name))


if __name__ == '__main__':
    unittest.main(verbosity=2)
