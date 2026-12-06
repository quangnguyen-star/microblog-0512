#!/usr/bin/env python
from datetime import datetime, timedelta
from threading import Event
import json
import unittest
from unittest import mock
from flask import has_app_context
import sqlalchemy as sa
from app import create_app, db
from app.models import AuditLog, Notice, Post, Report, User
from app.moderation import rules, sweep, utcnow
from config import Config

NOW = datetime(2026, 3, 10, 12, 0, 0)
ZEROS = {'unblocked': 0, 'overdue_posts': 0, 'escalated_reports': 0}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def hours_ago(hours, now=NOW):
    return now - timedelta(hours=hours)


class SweepCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.admin_a = self.add_user('admin-a', is_admin=True)
        self.admin_b = self.add_user('admin-b', is_admin=True)
        self.moderator = self.add_user('moderator', is_moderator=True)
        self.author = self.add_user('author')
        self.reporters = [self.add_user(f'reporter-{n}') for n in range(4)]

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, **fields):
        user = User(username=username, email=f'{username}@example.com',
                    **fields)
        db.session.add(user)
        db.session.commit()
        return user

    def add_post(self):
        post = Post(body='reported', author=self.author)
        db.session.add(post)
        db.session.commit()
        return post

    def add_report(self, post, reporter, hours, status='open', now=NOW,
                   **fields):
        report = Report(post=post, reporter=reporter, reason='spam',
                        created_at=hours_ago(hours, now), status=status,
                        **fields)
        db.session.add(report)
        db.session.commit()
        return report

    def sweep_once(self):
        return sweep.run_sweep(NOW)

    def stale_rows(self):
        """The rows a run that started before another one finished would
        still see as due."""
        return db.session.execute(
            sa.select(Report.id, Report.post_id).order_by(Report.id)).all()

    def notices(self, kind):
        return db.session.scalars(
            sa.select(Notice).where(Notice.kind == kind)
            .order_by(Notice.id)).all()

    def audits(self, action):
        return db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)
            .order_by(AuditLog.id)).all()


class UnblockTests(SweepCase):
    def test_expired_block_clears_with_one_notice_and_one_audit_row(self):
        blocked = self.add_user('blocked',
                                posting_blocked_until=hours_ago(1))
        self.assertEqual(self.sweep_once(), {**ZEROS, 'unblocked': 1})
        self.assertEqual(self.sweep_once(), ZEROS)
        self.assertIsNone(blocked.posting_blocked_until)
        notices = self.notices('posting_unblocked')
        self.assertEqual([notice.user_id for notice in notices], [blocked.id])
        self.assertIsNone(notices[0].post_id)
        self.assertEqual(json.loads(notices[0].data_json), {})
        audits = self.audits('posting_unblocked')
        self.assertEqual(len(audits), 1)
        self.assertIsNone(audits[0].actor_id)
        self.assertEqual(audits[0].target_type, 'user')
        self.assertEqual(audits[0].target_id, blocked.id)

    def test_a_block_ending_exactly_now_clears_and_a_running_one_stays(self):
        ending = self.add_user('ending', posting_blocked_until=NOW)
        running = self.add_user(
            'running', posting_blocked_until=NOW + timedelta(hours=1))
        self.add_user('never-blocked')
        self.assertEqual(self.sweep_once(), {**ZEROS, 'unblocked': 1})
        self.assertIsNone(ending.posting_blocked_until)
        self.assertEqual(running.posting_blocked_until,
                         NOW + timedelta(hours=1))
        self.assertEqual([notice.user_id
                          for notice in self.notices('posting_unblocked')],
                         [ending.id])
        self.assertEqual(len(self.audits('posting_unblocked')), 1)

    def test_a_block_another_run_already_cleared_is_not_reported_again(self):
        blocked = self.add_user('blocked',
                                posting_blocked_until=hours_ago(1))
        self.sweep_once()
        with mock.patch('app.moderation.sweep.expired_blocks',
                        return_value=[blocked.id]):
            self.assertEqual(self.sweep_once(), ZEROS)
        self.assertEqual(len(self.notices('posting_unblocked')), 1)
        self.assertEqual(len(self.audits('posting_unblocked')), 1)

    def test_a_block_set_again_while_the_sweep_ran_is_kept(self):
        blocked = self.add_user('blocked',
                                posting_blocked_until=NOW + timedelta(days=7))
        with mock.patch('app.moderation.sweep.expired_blocks',
                        return_value=[blocked.id]):
            self.assertEqual(self.sweep_once(), ZEROS)
        self.assertEqual(blocked.posting_blocked_until,
                         NOW + timedelta(days=7))
        self.assertEqual(self.notices('posting_unblocked'), [])


class OverdueTests(SweepCase):
    def test_two_sweeps_notify_every_admin_once_per_post(self):
        post = self.add_post()
        first = self.add_report(post, self.reporters[0], 50)
        second = self.add_report(post, self.reporters[1], 60)
        self.assertEqual(self.sweep_once(), {**ZEROS, 'overdue_posts': 1})
        self.assertEqual(self.sweep_once(), ZEROS)
        notices = self.notices('report_overdue')
        self.assertEqual(sorted(notice.user_id for notice in notices),
                         sorted([self.admin_a.id, self.admin_b.id]))
        self.assertEqual({notice.post_id for notice in notices}, {post.id})
        self.assertEqual(first.overdue_flagged_at, NOW)
        self.assertEqual(second.overdue_flagged_at, NOW)
        self.assertIsNone(first.escalated_at)

    def test_each_overdue_post_notifies_the_admins(self):
        posts = [self.add_post(), self.add_post()]
        for post, reporter in zip(posts, self.reporters):
            self.add_report(post, reporter, 49)
        self.assertEqual(self.sweep_once(), {**ZEROS, 'overdue_posts': 2})
        notices = self.notices('report_overdue')
        self.assertEqual(len(notices), 4)
        self.assertEqual({(notice.user_id, notice.post_id)
                          for notice in notices},
                         {(admin.id, post.id)
                          for admin in (self.admin_a, self.admin_b)
                          for post in posts})

    def test_only_admins_are_notified(self):
        self.add_report(self.add_post(), self.reporters[0], 50)
        self.sweep_once()
        notified = {notice.user_id
                    for notice in self.notices('report_overdue')}
        self.assertEqual(notified, {self.admin_a.id, self.admin_b.id})

    def test_reports_under_the_target_are_untouched(self):
        young = self.add_report(self.add_post(), self.reporters[0],
                                rules.TARGET_HOURS - 1)
        self.assertEqual(self.sweep_once(), ZEROS)
        self.assertIsNone(young.overdue_flagged_at)
        self.assertEqual(self.notices('report_overdue'), [])

    def test_decided_reports_are_untouched(self):
        post = self.add_post()
        reports = [
            self.add_report(post, self.reporters[0], 200, status='dismissed'),
            self.add_report(post, self.reporters[1], 200, status='actioned')]
        self.assertEqual(self.sweep_once(), ZEROS)
        for report in reports:
            self.assertIsNone(report.overdue_flagged_at)
            self.assertIsNone(report.escalated_at)
        self.assertEqual(self.notices('report_overdue'), [])
        self.assertEqual(self.audits('report_escalated'), [])

    def test_a_later_report_on_an_already_flagged_post_does_not_notify(self):
        post = self.add_post()
        flagged_at = hours_ago(10)
        earlier = self.add_report(post, self.reporters[0], 60,
                                  overdue_flagged_at=flagged_at)
        later = self.add_report(post, self.reporters[1], 50)
        self.assertEqual(self.sweep_once(), ZEROS)
        self.assertEqual(later.overdue_flagged_at, NOW)
        self.assertEqual(earlier.overdue_flagged_at, flagged_at)
        self.assertEqual(self.notices('report_overdue'), [])

    def test_a_flag_on_a_decided_report_does_not_hide_a_new_cycle(self):
        post = self.add_post()
        self.add_report(post, self.reporters[0], 100, status='dismissed',
                        overdue_flagged_at=hours_ago(50))
        self.add_report(post, self.reporters[1], 50)
        self.assertEqual(self.sweep_once(), {**ZEROS, 'overdue_posts': 1})
        self.assertEqual(len(self.notices('report_overdue')), 2)

    def test_a_post_notifies_again_when_a_new_cycle_goes_overdue(self):
        post = self.add_post()
        first = self.add_report(post, self.reporters[0], 50)
        self.sweep_once()
        first.status = 'dismissed'
        db.session.commit()
        self.add_report(post, self.reporters[1], 49)
        self.assertEqual(self.sweep_once(), {**ZEROS, 'overdue_posts': 1})
        self.assertEqual(len(self.notices('report_overdue')), 4)

    def test_a_run_that_saw_stale_rows_changes_and_notifies_nothing(self):
        self.add_report(self.add_post(), self.reporters[0], 100)
        stale = self.stale_rows()
        self.assertEqual(self.sweep_once(), {
            **ZEROS, 'overdue_posts': 1, 'escalated_reports': 1})
        with mock.patch('app.moderation.sweep.unstamped_reports',
                        return_value=stale):
            self.assertEqual(self.sweep_once(), ZEROS)
        self.assertEqual(len(self.notices('report_overdue')), 2)
        self.assertEqual(len(self.audits('report_escalated')), 1)

    def test_a_report_decided_while_the_sweep_ran_is_left_alone(self):
        report = self.add_report(self.add_post(), self.reporters[0], 100)
        stale = self.stale_rows()
        report.status = 'dismissed'
        db.session.commit()
        with mock.patch('app.moderation.sweep.unstamped_reports',
                        return_value=stale):
            self.assertEqual(self.sweep_once(), ZEROS)
        self.assertIsNone(report.overdue_flagged_at)
        self.assertIsNone(report.escalated_at)
        self.assertEqual(self.notices('report_overdue'), [])
        self.assertEqual(self.audits('report_escalated'), [])


class EscalationTests(SweepCase):
    def test_escalation_and_its_audit_row_happen_once_per_post(self):
        busy = self.add_post()
        quiet = self.add_post()
        first = self.add_report(busy, self.reporters[0], 100)
        second = self.add_report(busy, self.reporters[1], 120)
        third = self.add_report(quiet, self.reporters[2], 97)
        self.assertEqual(self.sweep_once(), {
            **ZEROS, 'overdue_posts': 2, 'escalated_reports': 3})
        self.assertEqual(self.sweep_once(), ZEROS)
        for report in (first, second, third):
            self.assertEqual(report.escalated_at, NOW)
        audits = self.audits('report_escalated')
        self.assertEqual([audit.post_id for audit in audits],
                         [busy.id, quiet.id])
        for audit in audits:
            self.assertIsNone(audit.actor_id)
        self.assertEqual(json.loads(audits[0].detail_json),
                         {'report_ids': [first.id, second.id]})
        self.assertEqual(json.loads(audits[1].detail_json),
                         {'report_ids': [third.id]})

    def test_a_report_past_the_target_but_not_the_limit_goes_overdue(self):
        report = self.add_report(self.add_post(), self.reporters[0],
                                 rules.ESCALATE_HOURS - 1)
        self.assertEqual(self.sweep_once(), {**ZEROS, 'overdue_posts': 1})
        self.assertEqual(report.overdue_flagged_at, NOW)
        self.assertIsNone(report.escalated_at)
        self.assertEqual(self.audits('report_escalated'), [])

    def test_a_later_report_on_an_escalated_post_has_its_own_audit_row(self):
        post = self.add_post()
        escalated_at = hours_ago(5)
        earlier = self.add_report(post, self.reporters[0], 150,
                                  overdue_flagged_at=hours_ago(90),
                                  escalated_at=escalated_at)
        later = self.add_report(post, self.reporters[1], 100)
        self.assertEqual(self.sweep_once(), {**ZEROS, 'escalated_reports': 1})
        self.assertEqual(earlier.escalated_at, escalated_at)
        self.assertEqual(later.escalated_at, NOW)
        self.assertEqual(len(self.audits('report_escalated')), 1)


class RealClockTests(SweepCase):
    """The default `now` and the command both read the real clock."""

    def add_due_rows(self):
        now = utcnow()
        blocked = self.add_user('blocked',
                                posting_blocked_until=hours_ago(1, now))
        report = self.add_report(self.add_post(), self.reporters[0], 100,
                                 now=now)
        return blocked, report

    def test_now_defaults_to_the_current_time(self):
        blocked, report = self.add_due_rows()
        self.assertEqual(sweep.run_sweep(), {
            'unblocked': 1, 'overdue_posts': 1, 'escalated_reports': 1})
        self.assertIsNone(blocked.posting_blocked_until)
        self.assertLess(utcnow() - report.escalated_at, timedelta(minutes=1))

    def test_the_command_runs_the_sweep_and_prints_the_counts(self):
        self.add_due_rows()
        runner = self.app.test_cli_runner()
        first = runner.invoke(args=['moderation-sweep'])
        self.assertEqual(first.exit_code, 0, first.output)
        self.assertEqual(first.output.splitlines(), [
            'unblocked: 1', 'overdue_posts: 1', 'escalated_reports: 1'])
        second = runner.invoke(args=['moderation-sweep'])
        self.assertEqual(second.exit_code, 0, second.output)
        self.assertEqual(second.output.splitlines(), [
            'unblocked: 0', 'overdue_posts: 0', 'escalated_reports: 0'])
        self.assertEqual(len(self.notices('report_overdue')), 2)
        self.assertEqual(len(self.audits('report_escalated')), 1)


class SchedulerCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        started = mock.patch.object(sweep, '_scheduler_started', False)
        started.start()
        self.addCleanup(started.stop)

    def live_app(self, interval=900):
        app = create_app(TestConfig)
        app.config.update(TESTING=False, MODERATION_SWEEP_SECONDS=interval)
        return app


class StartSchedulerTests(SchedulerCase):
    def test_create_app_under_testing_starts_nothing(self):
        with mock.patch('app.moderation.sweep.Thread') as thread:
            create_app(TestConfig)
        thread.assert_not_called()

    def test_create_app_hands_the_app_to_start_scheduler(self):
        with mock.patch('app.moderation.sweep.start_scheduler') as start:
            app = create_app(TestConfig)
        start.assert_called_once_with(app)

    def test_nothing_starts_under_testing(self):
        self.app.config['MODERATION_SWEEP_SECONDS'] = 900
        with mock.patch('app.moderation.sweep.Thread') as thread:
            self.assertIsNone(sweep.start_scheduler(self.app))
        thread.assert_not_called()

    def test_nothing_starts_with_an_interval_of_zero_or_less(self):
        for interval in (0, -1):
            with self.subTest(interval=interval):
                with mock.patch('app.moderation.sweep.Thread') as thread:
                    result = sweep.start_scheduler(self.live_app(interval))
                self.assertIsNone(result)
                thread.assert_not_called()

    def test_a_daemon_thread_sweeps_at_the_configured_interval(self):
        app = self.live_app(30)
        with mock.patch('app.moderation.sweep.Thread') as thread:
            result = sweep.start_scheduler(app)
        thread.assert_called_once()
        kwargs = thread.call_args.kwargs
        self.assertIs(kwargs['target'], sweep.sweep_loop)
        self.assertTrue(kwargs['daemon'])
        loop_app, interval, stop = kwargs['args']
        self.assertIs(loop_app, app)
        self.assertEqual(interval, 30)
        self.assertIsInstance(stop, Event)
        thread.return_value.start.assert_called_once_with()
        self.assertIs(result, thread.return_value)

    def test_a_second_start_in_the_same_process_does_nothing(self):
        with mock.patch('app.moderation.sweep.Thread') as thread:
            self.assertIsNotNone(sweep.start_scheduler(self.live_app()))
            self.assertIsNone(sweep.start_scheduler(self.live_app()))
            self.assertIsNone(sweep.start_scheduler(self.live_app()))
        thread.assert_called_once()

    def test_a_thread_that_fails_to_start_does_not_claim_the_process(self):
        app = self.live_app()
        with mock.patch('app.moderation.sweep.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                sweep.start_scheduler(app)
            thread.return_value.start.side_effect = None
            self.assertIsNotNone(sweep.start_scheduler(app))


class ScriptedStop:
    """A stop event that lets the loop wait `rounds` times, then stops it."""

    def __init__(self, calls, rounds):
        self.calls = calls
        self.rounds = rounds

    def wait(self, interval):
        self.calls.append(('wait', interval))
        self.rounds -= 1
        return self.rounds < 0


class SweepLoopTests(SchedulerCase):
    def test_it_sleeps_first_and_sweeps_inside_an_app_context(self):
        calls = []

        def fake_sweep():
            calls.append(('sweep', has_app_context()))

        with mock.patch.object(sweep, 'run_sweep', side_effect=fake_sweep):
            sweep.sweep_loop(self.app, 7, ScriptedStop(calls, 2))
        self.assertEqual(calls, [('wait', 7), ('sweep', True), ('wait', 7),
                                 ('sweep', True), ('wait', 7)])

    def test_it_never_sweeps_once_stopped(self):
        stop = Event()
        stop.set()
        with mock.patch.object(sweep, 'run_sweep') as fake:
            sweep.sweep_loop(self.app, 60, stop)
        fake.assert_not_called()

    def test_a_failed_sweep_is_logged_by_class_name_and_the_loop_goes_on(self):
        outcomes = [RuntimeError('secret detail'), {}]

        def fake_sweep():
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch.object(sweep, 'run_sweep',
                               side_effect=fake_sweep) as fake:
            with self.assertLogs(self.app.logger, 'ERROR') as logs:
                sweep.sweep_loop(self.app, 1, ScriptedStop([], 2))
        self.assertEqual(fake.call_count, 2)
        output = '\n'.join(logs.output)
        self.assertIn('RuntimeError', output)
        self.assertNotIn('secret detail', output)
        self.assertNotIn('Traceback', output)


if __name__ == '__main__':
    unittest.main(verbosity=2)
