#!/usr/bin/env python
from datetime import datetime
import re
import unittest
from app import create_app, db
from app.models import User, Post, Report, Decision, Appeal
from app.moderation.stats import monthly_stats
from config import Config

REPORTER = 'leakcheck_reporter'
AUTHOR = 'leakcheck_author'
MODERATOR = 'leakcheck_moderator'
SECRETS = [REPORTER, AUTHOR, MODERATOR, 'LEAKCHECK-BODY', 'LEAKCHECK-NOTE']


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def at(day, hour=0, minute=0, month=1):
    return datetime(2026, month, day, hour, minute)


def figure(html, metric, month):
    match = re.search(
        r'data-testid="%s-%s"[^>]*>\s*([^<]*?)\s*<' % (metric, month), html)
    return match.group(1) if match else None


class TransparencyCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.posts = 0

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def seed_people(self):
        self.reporter = User(username=REPORTER,
                             email=REPORTER + '@example.com')
        self.author = User(username=AUTHOR, email=AUTHOR + '@example.com')
        self.moderator = User(username=MODERATOR,
                              email=MODERATOR + '@example.com')
        db.session.add_all([self.reporter, self.author, self.moderator])
        db.session.flush()

    def new_post(self):
        self.posts += 1
        post = Post(body='LEAKCHECK-BODY %d' % self.posts, author=self.author)
        db.session.add(post)
        db.session.flush()
        return post

    def add_report(self, reason, created_at, decided_at=None, action=None,
                   decision_at=None):
        post = self.new_post()
        report = Report(post=post, reporter=self.reporter, reason=reason,
                        note='LEAKCHECK-NOTE', created_at=created_at)
        if decided_at is not None:
            decision = Decision(post=post, moderator=self.moderator,
                                action=action, note='LEAKCHECK-NOTE',
                                created_at=decision_at or decided_at)
            db.session.add(decision)
            db.session.flush()
            report.decision = decision
            report.decided_at = decided_at
            report.status = 'decided'
        db.session.add(report)
        return report

    def add_appeal(self, created_at, status):
        db.session.add(Appeal(post=self.new_post(), author=self.author,
                              note='LEAKCHECK-NOTE', status=status,
                              created_at=created_at))

    def seed_activity(self):
        self.seed_people()
        # January: decided after 24h, exactly 48h and 48h01m, plus one open
        # report and one report whose decision lands in February.
        self.add_report('spam', at(10, 12), at(11, 12), 'dismiss')
        self.add_report('spam', at(20), at(22), 'remove')
        self.add_report('harassment', at(25), at(27, 0, 1), 'warn')
        self.add_report('other', at(30))
        self.add_report('false_information', at(31, 20),
                        at(1, 8, month=2), 'remove')
        # February: decided after 10h, 24h, 12h (from January) and 72h.
        self.add_report('harassment', at(3, month=2), at(3, 10, month=2),
                        'dismiss')
        self.add_report('other', at(5, month=2), at(6, month=2), 'dismiss')
        self.add_report('spam', at(7, month=2), at(10, month=2), 'warn')
        self.add_appeal(at(15, month=2), 'restored')
        self.add_appeal(at(16, month=2), 'upheld')
        # March: one open report and one open appeal, nothing decided.
        self.add_report('spam', at(5, month=3))
        self.add_appeal(at(1, month=3), 'open')
        # April: nothing but a restored appeal.
        self.add_appeal(at(2, month=4), 'restored')
        db.session.commit()

    def by_month(self):
        return {row['month']: row for row in monthly_stats()}

    def get_html(self):
        response = self.client.get('/transparency')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)


class MonthlyStatsTests(TransparencyCase):
    def test_empty(self):
        self.assertEqual(monthly_stats(), [])

    def test_months_newest_first_and_only_months_with_data(self):
        self.seed_activity()
        self.assertEqual([row['month'] for row in monthly_stats()],
                         ['2026-04', '2026-03', '2026-02', '2026-01'])

    def test_january_counts_and_timing(self):
        self.seed_activity()
        self.assertEqual(self.by_month()['2026-01'], {
            'month': '2026-01',
            'reports_by_reason': {'spam': 2, 'harassment': 1,
                                  'false_information': 1, 'other': 1},
            'decisions_by_outcome': {'dismiss': 1, 'remove': 1, 'warn': 1},
            'decided_within_target_pct': 66.7,
            'median_hours_to_decision': 48.0,
            'appeals_received': 0,
            'appeals_restored': 0,
        })

    def test_february_counts_and_timing(self):
        self.seed_activity()
        self.assertEqual(self.by_month()['2026-02'], {
            'month': '2026-02',
            'reports_by_reason': {'spam': 1, 'harassment': 1,
                                  'false_information': 0, 'other': 1},
            'decisions_by_outcome': {'dismiss': 2, 'remove': 1, 'warn': 1},
            'decided_within_target_pct': 75.0,
            'median_hours_to_decision': 18.0,
            'appeals_received': 2,
            'appeals_restored': 1,
        })

    def test_month_with_nothing_decided_has_no_timing(self):
        self.seed_activity()
        march = self.by_month()['2026-03']
        self.assertEqual(march['reports_by_reason']['spam'], 1)
        self.assertEqual(march['decisions_by_outcome'],
                         {'dismiss': 0, 'remove': 0, 'warn': 0})
        self.assertIsNone(march['decided_within_target_pct'])
        self.assertIsNone(march['median_hours_to_decision'])
        self.assertEqual(march['appeals_received'], 1)
        self.assertEqual(march['appeals_restored'], 0)

    def test_month_with_only_an_appeal_appears(self):
        self.seed_activity()
        april = self.by_month()['2026-04']
        self.assertEqual(april['appeals_received'], 1)
        self.assertEqual(april['appeals_restored'], 1)
        self.assertEqual(sum(april['reports_by_reason'].values()), 0)
        self.assertEqual(sum(april['decisions_by_outcome'].values()), 0)

    def test_exactly_at_target_counts_as_within(self):
        self.seed_people()
        self.add_report('spam', at(1), at(3), 'dismiss')
        db.session.commit()
        row = self.by_month()['2026-01']
        self.assertEqual(row['decided_within_target_pct'], 100.0)
        self.assertEqual(row['median_hours_to_decision'], 48.0)

    def test_a_minute_over_target_is_not_within(self):
        self.seed_people()
        self.add_report('spam', at(1), at(3, 0, 1), 'dismiss')
        db.session.commit()
        row = self.by_month()['2026-01']
        self.assertEqual(row['decided_within_target_pct'], 0.0)
        self.assertEqual(row['median_hours_to_decision'], 48.0)

    def test_odd_median_is_the_middle_value(self):
        self.seed_people()
        for hours in (5, 1, 9):
            self.add_report('spam', at(1), at(1, hours), 'dismiss')
        db.session.commit()
        self.assertEqual(
            self.by_month()['2026-01']['median_hours_to_decision'], 5.0)

    def test_even_median_averages_the_middle_pair(self):
        self.seed_people()
        for hours in (1, 2, 9, 20):
            self.add_report('spam', at(1), at(1, hours), 'dismiss')
        db.session.commit()
        self.assertEqual(
            self.by_month()['2026-01']['median_hours_to_decision'], 5.5)

    def test_median_rounds_to_one_decimal(self):
        self.seed_people()
        self.add_report('spam', at(1), at(1, 1, 7), 'dismiss')
        db.session.commit()
        self.assertEqual(
            self.by_month()['2026-01']['median_hours_to_decision'], 1.1)

    def test_timing_is_bucketed_by_the_month_of_the_decision(self):
        self.seed_people()
        self.add_report('spam', at(31, 20), at(1, 8, month=2), 'remove')
        db.session.commit()
        rows = self.by_month()
        self.assertEqual(rows['2026-01']['reports_by_reason']['spam'], 1)
        self.assertEqual(rows['2026-01']['decisions_by_outcome']['remove'], 0)
        self.assertIsNone(rows['2026-01']['median_hours_to_decision'])
        self.assertEqual(rows['2026-02']['reports_by_reason']['spam'], 0)
        self.assertEqual(rows['2026-02']['decisions_by_outcome']['remove'], 1)
        self.assertEqual(rows['2026-02']['median_hours_to_decision'], 12.0)
        self.assertEqual(rows['2026-02']['decided_within_target_pct'], 100.0)

    def test_nothing_identifying_in_the_stats(self):
        self.seed_activity()
        text = repr(monthly_stats())
        for secret in SECRETS:
            self.assertNotIn(secret, text)


class TransparencyPageTests(TransparencyCase):
    def test_public_page_needs_no_sign_in(self):
        self.seed_activity()
        response = self.client.get('/transparency')
        self.assertEqual(response.status_code, 200)
        self.assertIn('<h1>Transparency report</h1>',
                      response.get_data(as_text=True))

    def test_one_section_per_month_newest_first(self):
        self.seed_activity()
        html = self.get_html()
        months = re.findall(r'data-testid="month-(\d{4}-\d{2})"', html)
        self.assertEqual(months, ['2026-04', '2026-03', '2026-02', '2026-01'])
        for month in months:
            self.assertIn('<h2 class="h4">%s</h2>' % month, html)

    def test_figures_match_the_stats(self):
        self.seed_activity()
        html = self.get_html()
        expected = {
            '2026-01': {
                'reports-spam': '2', 'reports-harassment': '1',
                'reports-false_information': '1', 'reports-other': '1',
                'decisions-dismiss': '1', 'decisions-remove': '1',
                'decisions-warn': '1', 'within-target': '66.7%',
                'median-hours': '48.0', 'appeals-received': '0',
                'appeals-restored': '0'},
            '2026-02': {
                'reports-spam': '1', 'reports-harassment': '1',
                'reports-false_information': '0', 'reports-other': '1',
                'decisions-dismiss': '2', 'decisions-remove': '1',
                'decisions-warn': '1', 'within-target': '75.0%',
                'median-hours': '18.0', 'appeals-received': '2',
                'appeals-restored': '1'},
        }
        for month, figures in expected.items():
            for metric, value in figures.items():
                self.assertEqual(figure(html, metric, month), value,
                                 '%s %s' % (metric, month))

    def test_missing_figures_read_n_a(self):
        self.seed_activity()
        html = self.get_html()
        self.assertEqual(figure(html, 'within-target', '2026-03'), 'n/a')
        self.assertEqual(figure(html, 'median-hours', '2026-03'), 'n/a')
        self.assertEqual(figure(html, 'within-target', '2026-04'), 'n/a')
        self.assertEqual(figure(html, 'reports-spam', '2026-03'), '1')
        self.assertEqual(figure(html, 'appeals-restored', '2026-04'), '1')

    def test_reason_names_come_from_the_labels(self):
        self.seed_activity()
        html = self.get_html()
        for label in ('Spam', 'Harassment', 'False information', 'Other'):
            self.assertIn('>%s</th>' % label, html)

    def test_no_username_or_post_text_on_the_page(self):
        self.seed_activity()
        html = self.get_html()
        for secret in SECRETS:
            self.assertNotIn(secret, html)

    def test_empty_state(self):
        html = self.get_html()
        self.assertIn('data-testid="transparency-empty"', html)
        self.assertIn('No moderation activity yet.', html)
        self.assertNotIn('data-testid="month-', html)

    def test_no_empty_state_when_there_is_data(self):
        self.seed_activity()
        self.assertNotIn('transparency-empty', self.get_html())


if __name__ == '__main__':
    unittest.main(verbosity=2)
