#!/usr/bin/env python
from collections import Counter
from datetime import timedelta
import json
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    User, Post, Report, Decision, Warning, Notice, AuditLog)
from app.moderation import ModerationError, utcnow
from app.moderation.decisions import decide_reports
from app.moderation.reports import QueueRow, queue_rows, report_post
from app.moderation.rules import (
    AUTO_HIDE_REPORTS, BLOCK_DAYS, REPORT_NOTE_MAX, TARGET_HOURS,
    WARN_WINDOW_DAYS)
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class ModerationServiceCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.author = self.make_user('author')
        self.moderator = self.make_user('moderator', is_moderator=True)
        self.admin = self.make_user('admin', is_admin=True)
        self.post = self.make_post(self.author)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def make_user(self, username, **flags):
        user = User(username=username, email=username + '@example.com',
                    **flags)
        db.session.add(user)
        db.session.commit()
        return user

    def new_reporter(self):
        known = db.session.scalar(
            sa.select(sa.func.count()).select_from(User))
        return self.make_user('reporter%d' % known)

    def make_post(self, author, **fields):
        post = Post(body='a post by ' + author.username, author=author,
                    **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def file_report(self, post, reason='spam', hours_old=0, **fields):
        report = Report(post=post, reporter=self.new_reporter(),
                        reason=reason,
                        created_at=utcnow() - timedelta(hours=hours_old),
                        **fields)
        db.session.add(report)
        db.session.commit()
        return report

    def reported_post(self, count=3, author=None, **fields):
        post = self.make_post(author or self.author, **fields)
        reports = [self.file_report(post, hours_old=count - i)
                   for i in range(count)]
        return post, [report.reporter for report in reports]

    def count(self, model, *conditions):
        query = sa.select(sa.func.count()).select_from(model)
        if conditions:
            query = query.where(*conditions)
        return db.session.scalar(query)

    def statuses(self, post):
        return db.session.scalars(
            sa.select(Report.status).where(Report.post_id == post.id)).all()

    def notices_for(self, user):
        return db.session.scalars(
            sa.select(Notice).where(Notice.user_id == user.id)
            .order_by(Notice.id)).all()

    def kinds_for(self, user):
        return [notice.kind for notice in self.notices_for(user)]

    def audit(self, action):
        return db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)
            .order_by(AuditLog.id)).all()

    def indexed_posts(self, add_to_index):
        return [call.args[1] for call in add_to_index.call_args_list
                if call.args[0] == 'post']

    def assertRefused(self, status, function, *args, **kwargs):
        with self.assertRaises(ModerationError) as context:
            function(*args, **kwargs)
        self.assertEqual(context.exception.status, status)


class ReportPostCase(ModerationServiceCase):
    def test_a_report_is_stored_open_with_an_audit_entry(self):
        reporter = self.new_reporter()
        report = report_post(reporter, self.post, 'harassment', 'rude')
        self.assertEqual(report.status, 'open')
        self.assertEqual(report.reason, 'harassment')
        self.assertEqual(report.note, 'rude')
        self.assertEqual(report.reporter, reporter)
        self.assertEqual(report.post, self.post)
        self.assertFalse(self.post.hidden)
        self.assertEqual(self.post.moderation_status, 'visible')
        entry, = self.audit('report_filed')
        self.assertEqual(entry.actor, reporter)
        self.assertEqual(entry.post, self.post)
        self.assertEqual((entry.target_type, entry.target_id),
                         ('report', report.id))
        self.assertEqual(json.loads(entry.detail_json),
                         {'reason': 'harassment'})

    def test_a_blank_note_is_stored_as_none(self):
        for note in (None, '', '   ', '\n'):
            post = self.make_post(self.author)
            report = report_post(self.new_reporter(), post, 'spam', note)
            self.assertIsNone(report.note)

    def test_a_note_is_stripped(self):
        report = report_post(self.new_reporter(), self.post, 'spam',
                             '  rude \n')
        self.assertEqual(report.note, 'rude')

    def test_the_third_open_report_hides_the_post_at_once(self):
        for reporter in [self.new_reporter() for n in range(2)]:
            report_post(reporter, self.post, 'spam')
        self.assertFalse(self.post.hidden)
        self.assertEqual(self.post.moderation_status, 'visible')
        self.assertEqual(self.audit('post_auto_hidden'), [])

        report_post(self.new_reporter(), self.post, 'other')
        self.assertEqual(AUTO_HIDE_REPORTS, 3)
        self.assertTrue(self.post.hidden)
        self.assertEqual(self.post.moderation_status, 'hidden_pending')
        entry, = self.audit('post_auto_hidden')
        self.assertIsNone(entry.actor)
        self.assertEqual(entry.post, self.post)

    def test_only_open_reports_count_toward_the_threshold(self):
        for n in range(2):
            self.file_report(self.post, status='dismissed')
        for reporter in [self.new_reporter() for n in range(2)]:
            report_post(reporter, self.post, 'spam')
        self.assertFalse(self.post.hidden)
        self.assertEqual(self.post.moderation_status, 'visible')

    def test_the_auto_hide_reaches_the_search_index(self):
        for reporter in [self.new_reporter() for n in range(2)]:
            report_post(reporter, self.post, 'spam')
        with mock.patch('app.models.add_to_index') as add_to_index:
            report_post(self.new_reporter(), self.post, 'spam')
        self.assertIn(self.post, self.indexed_posts(add_to_index))
        self.assertTrue(self.post.hidden)

    def test_reporting_your_own_post_is_403(self):
        self.assertRefused(403, report_post, self.author, self.post, 'spam')
        self.assertEqual(self.count(Report), 0)

    def test_reporting_the_same_post_twice_is_409(self):
        reporter = self.new_reporter()
        report_post(reporter, self.post, 'spam')
        self.assertRefused(409, report_post, reporter, self.post, 'other')
        self.assertEqual(self.count(Report), 1)

    def test_the_unique_constraint_backstops_a_racing_duplicate(self):
        reporter = self.new_reporter()
        report_post(reporter, self.post, 'spam')
        with mock.patch('app.moderation.reports.already_reported',
                        return_value=False):
            self.assertRefused(409, report_post, reporter, self.post, 'other')
        self.assertEqual(self.count(Report), 1)
        self.assertEqual(self.count(AuditLog), 1)

    def test_a_post_that_is_not_visible_is_404(self):
        cases = [
            {'hidden': True},
            {'hidden': True, 'moderation_status': 'hidden_pending'},
            {'hidden': True, 'moderation_status': 'removed'},
            {'hidden': False, 'moderation_status': 'removed'},
            {'hidden': False, 'moderation_status': 'hidden_pending'},
        ]
        for fields in cases:
            post = self.make_post(self.author, **fields)
            self.assertRefused(404, report_post, self.new_reporter(), post,
                               'spam')
        self.assertEqual(self.count(Report), 0)

    def test_a_restored_post_can_be_reported_again(self):
        post = self.make_post(self.author, moderation_status='restored')
        report = report_post(self.new_reporter(), post, 'spam')
        self.assertEqual(report.status, 'open')

    def test_a_reason_outside_the_list_is_400(self):
        for reason in ('bogus', 'SPAM', '', None):
            self.assertRefused(400, report_post, self.new_reporter(),
                               self.post, reason)
        self.assertEqual(self.count(Report), 0)

    def test_a_note_over_the_limit_is_400(self):
        self.assertRefused(400, report_post, self.new_reporter(), self.post,
                           'spam', 'x' * (REPORT_NOTE_MAX + 1))
        self.assertRefused(400, report_post, self.new_reporter(), self.post,
                           'spam', 42)
        self.assertEqual(self.count(Report), 0)

    def test_a_note_at_the_limit_is_kept(self):
        note = 'x' * REPORT_NOTE_MAX
        report = report_post(self.new_reporter(), self.post, 'spam', note)
        self.assertEqual(report.note, note)

    def test_report_post_commits_exactly_once(self):
        commits = []

        def count_commit(session):
            commits.append(session)

        reporter = self.new_reporter()
        db.event.listen(db.session, 'after_commit', count_commit)
        try:
            report_post(reporter, self.post, 'spam')
        finally:
            db.event.remove(db.session, 'after_commit', count_commit)
        self.assertEqual(len(commits), 1)


class QueueRowsCase(ModerationServiceCase):
    def test_rows_are_oldest_first_and_overdue_past_the_target(self):
        newer = self.make_post(self.author)
        older = self.make_post(self.author)
        middle = self.make_post(self.author)
        self.file_report(newer, hours_old=1)
        self.file_report(older, hours_old=TARGET_HOURS + 12)
        self.file_report(middle, hours_old=TARGET_HOURS - 1)
        rows = queue_rows(self.moderator)
        self.assertEqual([row.post for row in rows], [older, middle, newer])
        self.assertEqual([row.overdue for row in rows], [True, False, False])
        self.assertTrue(all(isinstance(row, QueueRow) for row in rows))

    def test_a_row_is_one_post_with_all_its_open_reports(self):
        post = self.make_post(self.author)
        self.file_report(post, 'spam', hours_old=50)
        self.file_report(post, 'spam', hours_old=3)
        self.file_report(post, 'other', hours_old=1)
        row, = queue_rows(self.moderator)
        self.assertEqual(row.post, post)
        self.assertEqual(row.author, self.author)
        self.assertEqual(row.count, 3)
        self.assertEqual(row.reasons, Counter({'spam': 2, 'other': 1}))
        self.assertTrue(row.overdue)
        self.assertFalse(row.escalated)
        self.assertLess(utcnow() - row.oldest_report_at,
                        timedelta(hours=51))
        self.assertGreater(utcnow() - row.oldest_report_at,
                           timedelta(hours=49))

    def test_age_hours_is_a_float_with_one_decimal(self):
        self.file_report(self.post, hours_old=2.5)
        row, = queue_rows(self.moderator)
        self.assertIsInstance(row.age_hours, float)
        self.assertEqual(row.age_hours, 2.5)

    def test_closed_reports_are_left_out(self):
        closed = self.make_post(self.author)
        self.file_report(closed, status='dismissed')
        self.file_report(closed, status='actioned')
        mixed = self.make_post(self.author)
        self.file_report(mixed, status='dismissed')
        self.file_report(mixed)
        row, = queue_rows(self.moderator)
        self.assertEqual(row.post, mixed)
        self.assertEqual(row.count, 1)

    def test_the_viewers_own_posts_are_left_out(self):
        own = self.make_post(self.moderator)
        admins = self.make_post(self.admin)
        self.file_report(own)
        self.file_report(admins)
        self.file_report(self.post)
        self.assertEqual([row.post for row in queue_rows(self.moderator)],
                         [admins, self.post])
        self.assertEqual([row.post for row in queue_rows(self.admin)],
                         [own, self.post])

    def test_escalated_rows_are_for_admins_only(self):
        escalated = self.make_post(self.author)
        self.file_report(escalated, hours_old=5)
        self.file_report(escalated, hours_old=4, escalated_at=utcnow())
        self.file_report(self.post, hours_old=1)
        self.assertEqual([row.post for row in queue_rows(self.moderator)],
                         [self.post])
        rows = queue_rows(self.admin)
        self.assertEqual([row.post for row in rows], [escalated, self.post])
        self.assertEqual([row.escalated for row in rows], [True, False])

    def test_an_empty_queue_is_an_empty_list(self):
        self.assertEqual(queue_rows(self.moderator), [])

    def test_a_user_who_cannot_moderate_gets_403(self):
        self.file_report(self.post)
        self.assertRefused(403, queue_rows, self.author)


class DecideReportsCase(ModerationServiceCase):
    def test_a_user_who_cannot_moderate_gets_403(self):
        post, reporters = self.reported_post()
        self.assertRefused(403, decide_reports, self.author, post, 'dismiss')
        self.assertRefused(403, decide_reports, reporters[0], post,
                           'dismiss')
        self.assertEqual(self.statuses(post), ['open'] * 3)
        self.assertEqual(self.count(Decision), 0)

    def test_deciding_on_your_own_post_is_403(self):
        for moderator in (self.moderator, self.admin):
            post, reporters = self.reported_post(author=moderator)
            self.assertRefused(403, decide_reports, moderator, post,
                               'dismiss')
            self.assertEqual(self.statuses(post), ['open'] * 3)
        self.assertEqual(self.count(Decision), 0)

    def test_a_moderator_cannot_decide_an_escalated_post_but_an_admin_can(
            self):
        post = self.make_post(self.author)
        self.file_report(post)
        self.file_report(post, escalated_at=utcnow())
        self.assertRefused(403, decide_reports, self.moderator, post,
                           'dismiss')
        self.assertEqual(self.statuses(post), ['open'] * 2)
        decision = decide_reports(self.admin, post, 'dismiss')
        self.assertEqual(decision.moderator, self.admin)
        self.assertEqual(self.statuses(post), ['dismissed'] * 2)

    def test_a_bad_action_reason_or_note_is_400(self):
        post, reporters = self.reported_post()
        too_long = 'x' * (REPORT_NOTE_MAX + 1)
        for args, kwargs in [
                (('ban',), {}),
                ((None,), {}),
                (('remove',), {}),
                (('remove',), {'reason': 'bogus'}),
                (('remove',), {'reason': ''}),
                (('remove',), {'reason': 'spam', 'note': too_long}),
                (('dismiss',), {'note': too_long}),
                (('warn',), {'note': too_long})]:
            self.assertRefused(400, decide_reports, self.moderator, post,
                               *args, **kwargs)
        self.assertEqual(self.statuses(post), ['open'] * 3)
        self.assertEqual(self.count(Decision), 0)
        self.assertEqual(self.count(Notice), 0)

    def test_a_post_with_no_open_reports_is_409(self):
        untouched = self.make_post(self.author)
        self.assertRefused(409, decide_reports, self.moderator, untouched,
                           'dismiss')
        closed = self.make_post(self.author)
        self.file_report(closed, status='dismissed')
        self.assertRefused(409, decide_reports, self.moderator, closed,
                           'warn')
        self.assertEqual(self.count(Decision), 0)

    def test_a_second_decision_is_409(self):
        post, reporters = self.reported_post()
        decide_reports(self.moderator, post, 'dismiss')
        self.assertRefused(409, decide_reports, self.admin, post, 'remove',
                           'spam')
        self.assertRefused(409, decide_reports, self.moderator, post, 'warn')
        self.assertEqual(self.count(Decision), 1)
        self.assertEqual(self.count(Warning), 0)
        self.assertEqual(post.moderation_status, 'visible')
        self.assertEqual(self.count(Notice), 3)

    def test_two_moderators_racing_cannot_both_decide(self):
        post, reporters = self.reported_post()
        decide_reports(self.admin, post, 'dismiss')
        # The second moderator's up-front check saw the reports still open.
        with mock.patch('app.moderation.decisions.open_report_counts',
                        return_value=(3, 0)):
            self.assertRefused(409, decide_reports, self.moderator, post,
                               'remove', 'spam')
        self.assertEqual(self.count(Decision), 1)
        self.assertEqual(self.count(Notice), 3)
        self.assertEqual(post.moderation_status, 'visible')
        self.assertFalse(post.hidden)
        self.assertEqual(self.statuses(post), ['dismissed'] * 3)

    def test_a_decision_closes_all_the_posts_open_reports_at_once(self):
        post, reporters = self.reported_post(count=4)
        other, others = self.reported_post(count=2)
        decision = decide_reports(self.moderator, post, 'warn')
        reports = db.session.scalars(
            sa.select(Report).where(Report.post_id == post.id)).all()
        self.assertEqual(len(reports), 4)
        for report in reports:
            self.assertEqual(report.status, 'actioned')
            self.assertEqual(report.decision_id, decision.id)
            self.assertIsNotNone(report.decided_at)
        self.assertEqual(self.statuses(other), ['open'] * 2)

    def test_dismiss_shows_a_hidden_pending_post_again(self):
        post, reporters = self.reported_post(
            hidden=True, moderation_status='hidden_pending')
        decision = decide_reports(self.moderator, post, 'dismiss',
                                  reason='spam', note='fine')
        self.assertEqual(decision.action, 'dismiss')
        self.assertEqual(decision.moderator, self.moderator)
        self.assertEqual(decision.post, post)
        self.assertIsNone(decision.reason)
        self.assertIsNone(decision.note)
        self.assertFalse(post.hidden)
        self.assertEqual(post.moderation_status, 'visible')
        self.assertEqual(self.statuses(post), ['dismissed'] * 3)
        for reporter in reporters:
            self.assertEqual(self.kinds_for(reporter), ['report_dismissed'])
        self.assertEqual(self.notices_for(self.author), [])
        self.assertEqual(self.count(Warning), 0)

    def test_dismiss_leaves_a_post_an_admin_hid_hidden(self):
        post, reporters = self.reported_post(hidden=True)
        decide_reports(self.moderator, post, 'dismiss')
        self.assertTrue(post.hidden)
        self.assertEqual(post.moderation_status, 'visible')

    def test_remove_hides_the_post_for_good_and_tells_the_author_why(self):
        post, reporters = self.reported_post()
        decision = decide_reports(self.moderator, post, 'remove',
                                  'harassment', ' rude ')
        self.assertEqual((decision.reason, decision.note),
                         ('harassment', 'rude'))
        self.assertEqual(post.moderation_status, 'removed')
        self.assertTrue(post.hidden)
        self.assertEqual(post.removal_decision_id, decision.id)
        self.assertEqual(self.statuses(post), ['actioned'] * 3)
        notice, = self.notices_for(self.author)
        self.assertEqual(notice.kind, 'post_removed')
        self.assertEqual(notice.post, post)
        self.assertEqual(json.loads(notice.data_json),
                         {'reason': 'harassment', 'note': 'rude'})
        for reporter in reporters:
            self.assertEqual(self.kinds_for(reporter), ['report_actioned'])
        self.assertEqual(self.count(Warning), 0)

    def test_remove_stores_a_blank_note_as_none(self):
        post, reporters = self.reported_post()
        decision = decide_reports(self.moderator, post, 'remove', 'spam',
                                  '   ')
        self.assertIsNone(decision.note)
        notice, = self.notices_for(self.author)
        self.assertEqual(json.loads(notice.data_json),
                         {'reason': 'spam', 'note': None})

    def test_warn_creates_a_warning_and_tells_the_author(self):
        post, reporters = self.reported_post()
        decision = decide_reports(self.moderator, post, 'warn',
                                  reason='spam', note='careful')
        self.assertIsNone(decision.reason)
        self.assertIsNone(decision.note)
        warning, = db.session.scalars(sa.select(Warning)).all()
        self.assertEqual(warning.user, self.author)
        self.assertEqual(warning.decision, decision)
        self.assertEqual(self.kinds_for(self.author), ['user_warned'])
        for reporter in reporters:
            self.assertEqual(self.kinds_for(reporter), ['report_actioned'])
        self.assertEqual(self.statuses(post), ['actioned'] * 3)
        self.assertFalse(post.hidden)
        self.assertEqual(post.moderation_status, 'visible')
        self.assertIsNone(post.removal_decision_id)

    def test_warn_returns_a_hidden_pending_post_to_visible(self):
        post, reporters = self.reported_post(
            hidden=True, moderation_status='hidden_pending')
        decide_reports(self.moderator, post, 'warn')
        self.assertFalse(post.hidden)
        self.assertEqual(post.moderation_status, 'visible')

    def test_only_warn_creates_a_warning(self):
        for action, reason in (('dismiss', None), ('remove', 'spam')):
            post, reporters = self.reported_post()
            decide_reports(self.moderator, post, action, reason)
        self.assertEqual(self.count(Warning), 0)
        post, reporters = self.reported_post()
        decide_reports(self.moderator, post, 'warn')
        self.assertEqual(self.count(Warning), 1)

    def test_reporters_only_get_the_outcome_and_never_a_name(self):
        outcomes = {}
        for action, reason, notice_kind in (
                ('dismiss', None, 'report_dismissed'),
                ('remove', 'spam', 'report_actioned'),
                ('warn', None, 'report_actioned')):
            post, reporters = self.reported_post()
            decide_reports(self.moderator, post, action, reason, 'a note')
            outcomes[notice_kind] = outcomes.get(notice_kind, []) + reporters
        for notice_kind, reporters in outcomes.items():
            for reporter in reporters:
                notices = self.notices_for(reporter)
                self.assertEqual([n.kind for n in notices], [notice_kind])
                self.assertEqual(notices[0].data_json, '{}')
        names = [reporter.username for reporters in outcomes.values()
                 for reporter in reporters]
        for notice in db.session.scalars(sa.select(Notice)):
            for name in names:
                self.assertNotIn(name, notice.data_json)

    def test_audit_entries_for_dismiss_and_remove(self):
        post, reporters = self.reported_post()
        dismissed = decide_reports(self.moderator, post, 'dismiss')
        entry, = self.audit('decision_dismiss')
        self.assertEqual(entry.actor, self.moderator)
        self.assertEqual(entry.post, post)
        self.assertEqual((entry.target_type, entry.target_id),
                         ('decision', dismissed.id))
        self.assertEqual(json.loads(entry.detail_json),
                         {'reason': None, 'note': None, 'reports_closed': 3})

        other, reporters = self.reported_post(count=2)
        removed = decide_reports(self.admin, other, 'remove', 'spam', 'ad')
        entry, = self.audit('decision_remove')
        self.assertEqual(entry.actor, self.admin)
        self.assertEqual(entry.target_id, removed.id)
        self.assertEqual(json.loads(entry.detail_json),
                         {'reason': 'spam', 'note': 'ad',
                          'reports_closed': 2})
        self.assertEqual(self.audit('warning_issued'), [])

    def test_audit_entries_for_warn(self):
        post, reporters = self.reported_post()
        decision = decide_reports(self.moderator, post, 'warn')
        warning, = db.session.scalars(sa.select(Warning)).all()
        entry, = self.audit('decision_warn')
        self.assertEqual((entry.target_type, entry.target_id),
                         ('decision', decision.id))
        self.assertEqual(json.loads(entry.detail_json),
                         {'reason': None, 'note': None, 'reports_closed': 3})
        entry, = self.audit('warning_issued')
        self.assertEqual(entry.actor, self.moderator)
        self.assertEqual(entry.post, post)
        self.assertEqual((entry.target_type, entry.target_id),
                         ('warning', warning.id))

    def test_a_change_to_the_post_reaches_the_search_index(self):
        hidden = dict(hidden=True, moderation_status='hidden_pending')
        for action, reason, still_hidden, fields in (
                ('dismiss', None, False, hidden),
                ('warn', None, False, hidden),
                ('remove', 'spam', True, {})):
            post, reporters = self.reported_post(**fields)
            with mock.patch('app.models.add_to_index') as add_to_index:
                decide_reports(self.moderator, post, action, reason)
            self.assertIn(post, self.indexed_posts(add_to_index))
            self.assertEqual(post.hidden, still_hidden)

    def test_decide_reports_commits_exactly_once(self):
        for action, reason in (('dismiss', None), ('remove', 'spam'),
                               ('warn', None)):
            post, reporters = self.reported_post()
            commits = []

            def count_commit(session):
                commits.append(session)

            db.event.listen(db.session, 'after_commit', count_commit)
            try:
                decide_reports(self.moderator, post, action, reason)
            finally:
                db.event.remove(db.session, 'after_commit', count_commit)
            self.assertEqual(len(commits), 1, action)


class PostingBlockCase(ModerationServiceCase):
    def warn(self):
        post, reporters = self.reported_post(count=1)
        return decide_reports(self.moderator, post, 'warn')

    def old_warning(self, days):
        db.session.add(Warning(user=self.author,
                               created_at=utcnow() - timedelta(days=days)))
        db.session.commit()

    def test_the_first_two_warnings_do_not_block(self):
        self.warn()
        self.warn()
        self.assertIsNone(self.author.posting_blocked_until)
        self.assertFalse(self.author.is_posting_blocked())
        self.assertNotIn('posting_blocked', self.kinds_for(self.author))
        self.assertEqual(self.audit('posting_blocked'), [])

    def test_the_third_warning_inside_the_window_blocks_for_a_week(self):
        self.warn()
        self.warn()
        self.warn()
        expected = utcnow() + timedelta(days=BLOCK_DAYS)
        self.assertLess(
            abs(self.author.posting_blocked_until - expected),
            timedelta(minutes=1))
        self.assertTrue(self.author.is_posting_blocked())
        self.assertEqual(self.kinds_for(self.author),
                         ['user_warned'] * 3 + ['posting_blocked'])
        notice = self.notices_for(self.author)[-1]
        self.assertEqual(
            json.loads(notice.data_json),
            {'until': self.author.posting_blocked_until.isoformat()})
        entry, = self.audit('posting_blocked')
        self.assertIsNone(entry.actor)

    def test_warnings_older_than_the_window_do_not_count(self):
        self.old_warning(WARN_WINDOW_DAYS + 1)
        self.old_warning(WARN_WINDOW_DAYS + 5)
        self.warn()
        self.assertIsNone(self.author.posting_blocked_until)

    def test_warnings_inside_the_window_do_count(self):
        self.old_warning(WARN_WINDOW_DAYS - 1)
        self.old_warning(10)
        self.warn()
        self.assertTrue(self.author.is_posting_blocked())

    def test_a_fourth_warning_does_not_move_the_block(self):
        for n in range(3):
            self.warn()
        blocked_until = self.author.posting_blocked_until
        self.warn()
        self.assertEqual(self.author.posting_blocked_until, blocked_until)
        self.assertEqual(self.count(Warning), 4)
        self.assertEqual(self.kinds_for(self.author).count('posting_blocked'),
                         1)
        self.assertEqual(len(self.audit('posting_blocked')), 1)

    def test_a_removal_is_not_a_warning(self):
        for n in range(3):
            post, reporters = self.reported_post(count=1)
            decide_reports(self.moderator, post, 'remove', 'spam')
        self.assertIsNone(self.author.posting_blocked_until)


if __name__ == '__main__':
    unittest.main(verbosity=2)
