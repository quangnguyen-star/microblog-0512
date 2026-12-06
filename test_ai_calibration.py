#!/usr/bin/env python
from datetime import datetime
import json
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    AuditLog, Decision, ModerationScore, Notice, Post, RubricVersion, User)
from app.moderation import ModerationError
from app.moderation.calibration import calibration_report
from app.moderation.rules import CRITERIA, DEFAULT_CRITERIA, PROMPT_VERSION
from config import Config

AUTHOR = 'calib_author'
MODERATOR = 'calib_moderator'
BODY_MARK = 'CALIB-BODY-TEXT'
FROM = '2026-11-10'
TO = '2026-11-12'
RANGE = f'from={FROM}&to={TO}'
ACTIONS = ('remove', 'warn', 'dismiss')
TODAY = datetime(2026, 12, 6, 15, 0)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def at(day, hour=0, minute=0, second=0, month=11, microsecond=0):
    return datetime(2026, month, day, hour, minute, second, microsecond)


def criteria(spam=0, harassment=0, false_information=0, adult_content=0):
    """The stored criteria of a scored row. None drops that criterion for
    bad evidence."""
    stored = {}
    given = {'spam': spam, 'harassment': harassment,
             'false_information': false_information,
             'adult_content': adult_content}
    for name, score in given.items():
        stored[name] = {
            'score': score,
            'dropped': 'bad_evidence' if score is None else None,
            'rationale': None if score is None else 'fine',
            'evidence': [],
        }
    return stored


def figure(html, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>\s*([^<]*?)\s*<' % re.escape(testid), html)
    return match.group(1) if match else None


def options(html, field):
    block = re.search(r'<select[^>]*name="%s">(.*?)</select>' % field, html,
                      re.S).group(1)
    return re.findall(r'<option value="([^"]*)"( selected)?>([^<]*)</option>',
                      block)


def zero_agreement():
    return {'agreed': 0, 'total': 0, 'rate': None}


def zero_report(version, first, last, decisions=0):
    return {
        'version': version, 'from': first, 'to': last,
        'decisions': decisions, 'scored': 0, 'not_scored': decisions,
        'criteria_dropped': {'total': 0, **dict.fromkeys(CRITERIA, 0)},
        'agreement': {
            'overall': zero_agreement(),
            'per_criterion': {name: zero_agreement() for name in CRITERIA}},
        'confusion': {s: dict.fromkeys(ACTIONS, 0) for s in ACTIONS},
        'recent_disagreements': [],
    }


class CalibrationCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.posts = 0
        self.author = self.add_user(AUTHOR)
        self.moderator = self.add_user(MODERATOR, is_moderator=True)
        self.admin = self.add_user('calib_admin', is_admin=True)
        self.plain = self.add_user('calib_plain')
        for number in (1, 2):
            self.add_version(number)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, **flags):
        user = User(username=username, email=username + '@example.com',
                    **flags)
        user.set_password('cat')
        db.session.add(user)
        return user

    def add_version(self, number):
        db.session.add(RubricVersion(
            id=number, criteria_json=json.dumps(DEFAULT_CRITERIA)))

    def add_post(self):
        self.posts += 1
        post = Post(body=f'{BODY_MARK} {self.posts}', author=self.author)
        db.session.add(post)
        db.session.flush()
        return post

    def add_decision(self, action, created_at, post=None):
        decision = Decision(post=post or self.add_post(),
                            moderator=self.moderator, action=action,
                            created_at=created_at)
        db.session.add(decision)
        db.session.flush()
        return decision

    def add_row(self, post, version=1, status='scored', suggestion=None,
                stored=None, dropped=0):
        scores = [] if stored is None else [
            entry['score'] for entry in stored.values()
            if entry['score'] is not None]
        row = ModerationScore(
            post=post, rubric_version_id=version,
            prompt_version=PROMPT_VERSION, source='live', status=status,
            suggestion=suggestion, dropped_count=dropped,
            max_score=max(scores) if scores else None,
            criteria_json=None if stored is None else json.dumps(stored))
        db.session.add(row)
        db.session.flush()
        return row

    def add_scored(self, action, suggestion, created_at, version=1,
                   **scores):
        decision = self.add_decision(action, created_at)
        dropped = sum(1 for score in scores.values() if score is None)
        self.add_row(decision.post, version, 'scored', suggestion,
                     criteria(**scores), dropped)
        return decision

    def seed_main(self):
        """Nine decisions inside FROM..TO at version 1, and two outside."""
        d = {}
        d[1] = self.add_scored('remove', 'remove', at(10), spam=3,
                               false_information=1)
        d[2] = self.add_scored('warn', 'warn', at(10, 12), spam=2)
        d[3] = self.add_scored('dismiss', 'dismiss', at(11, 9), harassment=1)
        d[4] = self.add_scored('dismiss', 'remove', at(11, 15), harassment=3,
                               false_information=None)
        d[5] = self.add_scored('remove', 'warn', at(12, 23, 59, 59),
                               harassment=2, adult_content=None)
        d[6] = self.add_scored('warn', None, at(12, 10),
                               false_information=None, adult_content=1)
        d[7] = self.add_decision('remove', at(11, 8))
        self.add_row(d[7].post, status='queued')
        d[8] = self.add_decision('warn', at(11, 7))
        self.add_row(d[8].post, status='not_scored')
        d[9] = self.add_decision('dismiss', at(10, 6))
        self.add_row(d[9].post, version=2, suggestion='remove',
                     stored=criteria(spam=3))
        self.add_scored('warn', 'remove', at(9, 23, 59, 59), spam=3)
        self.add_scored('warn', 'remove', at(13), spam=3)
        db.session.commit()
        self.d = d
        return d

    def counts(self):
        return [db.session.scalar(sa.select(sa.func.count()).select_from(m))
                for m in (Decision, ModerationScore, AuditLog, Notice,
                          RubricVersion, Post, User)]


class ReportFiguresCase(CalibrationCase):
    def test_every_figure_of_a_seeded_range_is_exact(self):
        d = self.seed_main()
        report = calibration_report(1, FROM, TO)
        self.assertEqual(report['version'], 1)
        self.assertEqual(report['from'], FROM)
        self.assertEqual(report['to'], TO)
        self.assertEqual(report['decisions'], 9)
        self.assertEqual(report['scored'], 6)
        self.assertEqual(report['not_scored'], 3)
        self.assertEqual(report['criteria_dropped'], {
            'total': 3, 'spam': 0, 'harassment': 0, 'false_information': 2,
            'adult_content': 1})
        self.assertEqual(report['agreement']['overall'],
                         {'agreed': 3, 'total': 5, 'rate': 0.6})
        self.assertEqual(report['agreement']['per_criterion'], {
            'spam': {'agreed': 4, 'total': 6, 'rate': 0.67},
            'harassment': {'agreed': 1, 'total': 6, 'rate': 0.17},
            'false_information': {'agreed': 1, 'total': 4, 'rate': 0.25},
            'adult_content': {'agreed': 2, 'total': 5, 'rate': 0.4}})
        expected = {s: dict.fromkeys(ACTIONS, 0) for s in ACTIONS}
        expected['remove']['remove'] = 1
        expected['remove']['dismiss'] = 1
        expected['warn']['warn'] = 1
        expected['warn']['remove'] = 1
        expected['dismiss']['dismiss'] = 1
        self.assertEqual(report['confusion'], expected)
        cells = sum(sum(row.values()) for row in report['confusion'].values())
        self.assertEqual(cells, report['agreement']['overall']['total'])
        self.assertEqual(report['recent_disagreements'], [
            {'decision_id': d[5].id, 'post_id': d[5].post_id,
             'suggested': 'warn', 'decided': 'remove',
             'decided_at': '2026-11-12T23:59:59+00:00',
             'url': f'/moderation/post/{d[5].post_id}'},
            {'decision_id': d[4].id, 'post_id': d[4].post_id,
             'suggested': 'remove', 'decided': 'dismiss',
             'decided_at': '2026-11-11T15:00:00+00:00',
             'url': f'/moderation/post/{d[4].post_id}'}])

    def test_the_report_has_exactly_the_documented_keys(self):
        self.seed_main()
        report = calibration_report(1, FROM, TO)
        self.assertEqual(set(report), {
            'version', 'from', 'to', 'decisions', 'scored', 'not_scored',
            'criteria_dropped', 'agreement', 'confusion',
            'recent_disagreements'})
        self.assertEqual(set(report['criteria_dropped']),
                         {'total', *CRITERIA})
        self.assertEqual(set(report['agreement']),
                         {'overall', 'per_criterion'})
        self.assertEqual(set(report['agreement']['per_criterion']),
                         set(CRITERIA))
        for row in report['confusion'].values():
            self.assertEqual(set(row), set(ACTIONS))
        self.assertEqual(set(report['confusion']), set(ACTIONS))
        json.dumps(report)

    def test_a_dropped_criterion_is_left_out_of_its_own_total(self):
        self.add_scored('remove', 'remove', at(10), spam=3,
                        harassment=None)
        self.add_scored('warn', 'warn', at(10, 1), spam=2, harassment=None)
        db.session.commit()
        report = calibration_report(1, FROM, TO)
        per = report['agreement']['per_criterion']
        self.assertEqual(per['spam'], {'agreed': 2, 'total': 2, 'rate': 1.0})
        self.assertEqual(per['harassment'], zero_agreement())
        self.assertEqual(report['criteria_dropped']['harassment'], 2)
        self.assertEqual(report['criteria_dropped']['total'], 2)

    def test_a_scored_row_without_a_suggestion_counts_as_scored_only(self):
        self.add_scored('warn', None, at(10), spam=0, harassment=0,
                        false_information=None, adult_content=1)
        db.session.commit()
        report = calibration_report(1, FROM, TO)
        self.assertEqual(report['scored'], 1)
        self.assertEqual(report['not_scored'], 0)
        self.assertEqual(report['agreement']['overall'], zero_agreement())
        self.assertEqual(report['agreement']['per_criterion']['spam'],
                         {'agreed': 0, 'total': 1, 'rate': 0.0})

    def test_a_scored_row_with_unreadable_criteria_does_not_break_it(self):
        for stored in (None, 'not json', '[]'):
            decision = self.add_decision('warn', at(10))
            row = self.add_row(decision.post, suggestion='warn')
            row.criteria_json = stored
        db.session.commit()
        report = calibration_report(1, FROM, TO)
        self.assertEqual(report['scored'], 3)
        self.assertEqual(report['agreement']['overall'],
                         {'agreed': 3, 'total': 3, 'rate': 1.0})
        for name in CRITERIA:
            self.assertEqual(report['agreement']['per_criterion'][name],
                             zero_agreement())

    def test_each_decision_of_a_post_is_looked_up_on_its_own(self):
        post = self.add_post()
        self.add_decision('remove', at(10), post=post)
        self.add_decision('warn', at(11), post=post)
        self.add_row(post, suggestion='remove', stored=criteria(spam=3))
        db.session.commit()
        report = calibration_report(1, FROM, TO)
        self.assertEqual(report['decisions'], 2)
        self.assertEqual(report['scored'], 2)
        self.assertEqual(report['agreement']['overall'],
                         {'agreed': 1, 'total': 2, 'rate': 0.5})

    def test_agreed_is_the_number_of_live_decisions_flagged_as_agreeing(self):
        pairs = [('remove', 'remove'), ('warn', 'warn'), ('dismiss', 'warn'),
                 ('remove', 'dismiss'), ('dismiss', 'dismiss')]
        for index, (action, suggestion) in enumerate(pairs):
            decision = self.add_scored(action, suggestion, at(10, index))
            row = db.session.scalar(
                sa.select(ModerationScore).where(
                    ModerationScore.post_id == decision.post_id))
            decision.ai_score_id = row.id
            decision.ai_suggestion = suggestion
            decision.ai_agreed = suggestion == action
        db.session.commit()
        flagged = db.session.scalar(
            sa.select(sa.func.count()).select_from(Decision)
            .where(Decision.ai_agreed.is_(True)))
        report = calibration_report(1, FROM, TO)
        self.assertEqual(flagged, 3)
        self.assertEqual(report['agreement']['overall']['agreed'], flagged)
        self.assertEqual(report['agreement']['overall']['total'], 5)

    def test_two_versions_are_compared_over_the_same_decisions(self):
        first = self.add_decision('remove', at(10))
        second = self.add_decision('warn', at(11))
        third = self.add_decision('dismiss', at(12))
        for post, suggestion in ((first.post, 'remove'), (second.post, 'warn'),
                                 (third.post, 'dismiss')):
            self.add_row(post, version=1, suggestion=suggestion)
        self.add_row(first.post, version=2, suggestion='warn')
        self.add_row(second.post, version=2, suggestion='warn')
        db.session.commit()
        one = calibration_report(1, FROM, TO)
        two = calibration_report(2, FROM, TO)
        self.assertEqual(one['decisions'], 3)
        self.assertEqual(two['decisions'], 3)
        self.assertEqual((one['scored'], one['not_scored']), (3, 0))
        self.assertEqual((two['scored'], two['not_scored']), (2, 1))
        self.assertEqual(one['agreement']['overall'],
                         {'agreed': 3, 'total': 3, 'rate': 1.0})
        self.assertEqual(two['agreement']['overall'],
                         {'agreed': 1, 'total': 2, 'rate': 0.5})
        self.assertEqual([x['decision_id']
                          for x in two['recent_disagreements']],
                         [first.id])
        self.assertEqual(one['recent_disagreements'], [])


class ReportRangeCase(CalibrationCase):
    def test_the_range_is_inclusive_on_both_dates(self):
        inside = [self.add_decision('warn', at(10)),
                  self.add_decision('warn', at(11, 12)),
                  self.add_decision('warn', at(12, 23, 59, 59)),
                  self.add_decision('warn', at(12, 23, 59, 59, microsecond=999999))]
        self.add_decision('warn', at(9, 23, 59, 59))
        self.add_decision('warn', at(13))
        db.session.commit()
        report = calibration_report(1, FROM, TO)
        self.assertEqual(report['decisions'], len(inside))
        self.assertEqual(report['not_scored'], len(inside))

    def test_a_one_day_range_holds_that_whole_day(self):
        self.add_decision('warn', at(10))
        self.add_decision('warn', at(10, 23, 59, 59))
        self.add_decision('warn', at(11))
        db.session.commit()
        self.assertEqual(calibration_report(1, FROM, FROM)['decisions'], 2)

    def test_an_empty_range_gives_zeros_and_null_rates(self):
        self.seed_main()
        report = calibration_report(1, '2020-01-01', '2020-01-02')
        self.assertEqual(report, zero_report(1, '2020-01-01', '2020-01-02'))

    def test_a_version_with_no_rows_gives_zeros_and_null_rates(self):
        self.seed_main()
        self.add_version(3)
        db.session.commit()
        report = calibration_report(3, FROM, TO)
        self.assertEqual(report, zero_report(3, FROM, TO, decisions=9))

    def test_the_defaults_are_the_last_30_days_and_the_current_version(self):
        today = self.add_decision('warn', datetime(2026, 12, 6, 14, 0))
        edge = self.add_decision('warn', datetime(2026, 11, 7, 0, 0))
        self.add_decision('warn', datetime(2026, 11, 6, 23, 59, 59))
        self.add_row(today.post, version=2, suggestion='warn')
        self.add_row(edge.post, version=2, suggestion='remove')
        db.session.commit()
        with mock.patch('app.moderation.calibration.utcnow',
                        return_value=TODAY):
            report = calibration_report()
            only_to = calibration_report(None, None, '2026-03-31')
            only_from = calibration_report(None, '2026-12-01', None)
        self.assertEqual(report['version'], 2)
        self.assertEqual(report['to'], '2026-12-06')
        self.assertEqual(report['from'], '2026-11-07')
        self.assertEqual(report['decisions'], 2)
        self.assertEqual(report['agreement']['overall'],
                         {'agreed': 1, 'total': 2, 'rate': 0.5})
        self.assertEqual((only_to['from'], only_to['to']),
                         ('2026-03-02', '2026-03-31'))
        self.assertEqual((only_from['from'], only_from['to']),
                         ('2026-12-01', '2026-12-06'))

    def test_a_version_and_dates_can_be_given_as_text_or_values(self):
        self.seed_main()
        by_text = calibration_report('1', FROM, TO)
        by_value = calibration_report(1, datetime(2026, 11, 10).date(),
                                      datetime(2026, 11, 12).date())
        self.assertEqual(by_text, by_value)
        self.assertEqual(by_text['version'], 1)

    def test_only_the_20_newest_disagreements_are_listed(self):
        made = []
        for minute in range(23):
            made.append(self.add_scored('dismiss', 'remove',
                                        at(10, 1, minute), spam=3))
        made.append(self.add_scored('dismiss', 'remove', at(10, 1, 22),
                                    spam=3))
        db.session.commit()
        report = calibration_report(1, FROM, FROM)
        newest = sorted(made, key=lambda x: (x.created_at, x.id),
                        reverse=True)[:20]
        listed = report['recent_disagreements']
        self.assertEqual([x['decision_id'] for x in listed],
                         [x.id for x in newest])
        self.assertEqual(listed[0]['decision_id'], made[-1].id)
        self.assertEqual(listed[1]['decision_id'], made[-2].id)
        for item in listed:
            self.assertEqual(item['url'],
                             '/moderation/post/%d' % item['post_id'])
        self.assertEqual(report['decisions'], 24)
        self.assertEqual(report['agreement']['overall'],
                         {'agreed': 0, 'total': 24, 'rate': 0.0})
        self.assertEqual(report['confusion']['remove']['dismiss'], 24)
        self.assertEqual(report['agreement']['per_criterion']['spam'],
                         {'agreed': 0, 'total': 24, 'rate': 0.0})


class ReportInputCase(CalibrationCase):
    def assert_bad(self, *args):
        with self.assertRaises(ModerationError) as caught:
            calibration_report(*args)
        self.assertEqual(caught.exception.status, 400)
        self.assertTrue(str(caught.exception.message))

    def test_a_bad_date_is_a_400(self):
        for value in ('yesterday', '2026-13-01', '2026-02-30', '20261101',
                      '2026-1-1', '', ' 2026-11-01', '2026-11-01 ',
                      '2026-11-01T00:00:00', '2026-11-01\n', 5, 1.5,
                      '٢٠٢٦-١١-٠١'):
            self.assert_bad(1, value, TO)
            self.assert_bad(1, FROM, value)

    def test_a_reversed_range_is_a_400(self):
        self.assert_bad(1, TO, FROM)

    def test_a_bad_version_is_a_400(self):
        for value in ('abc', '1.5', '', '0', '-1', '99', 99, 0, -1, 2 ** 31,
                      '99999999999', True, 1.0, ' 1', [1]):
            self.assert_bad(value, FROM, TO)

    def test_a_valid_request_after_a_bad_one_still_works(self):
        self.assert_bad('abc', FROM, TO)
        self.assertEqual(calibration_report(1, FROM, TO)['decisions'], 0)


class ReadOnlyCase(CalibrationCase):
    def test_the_report_writes_nothing_and_holds_no_text_or_names(self):
        self.seed_main()
        before = self.counts()
        rows = db.session.execute(
            sa.select(Decision.id, Decision.action, Decision.ai_agreed,
                      Decision.created_at).order_by(Decision.id)).all()
        report = calibration_report(1, FROM, TO)
        self.assertEqual(self.counts(), before)
        self.assertFalse(db.session.new or db.session.dirty
                         or db.session.deleted)
        self.assertEqual(
            rows, db.session.execute(
                sa.select(Decision.id, Decision.action, Decision.ai_agreed,
                          Decision.created_at).order_by(Decision.id)).all())
        text = json.dumps(report)
        for secret in (BODY_MARK, AUTHOR, MODERATOR):
            self.assertNotIn(secret, text)


class WebClientCase(CalibrationCase):
    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client


class ApiCase(WebClientCase):
    def setUp(self):
        super().setUp()
        self.tokens = {user.username: user.get_token()
                       for user in (self.admin, self.moderator, self.plain)}
        db.session.commit()
        self.client = self.app.test_client()

    def get(self, query='', user='calib_admin'):
        headers = {}
        if user is not None:
            headers['Authorization'] = f'Bearer {self.tokens[user]}'
        return self.client.get('/api/admin/calibration' + query,
                               headers=headers)

    def test_an_admin_gets_the_report(self):
        self.seed_main()
        response = self.get(f'?{RANGE}&version=1')
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(
            body, json.loads(json.dumps(calibration_report(1, FROM, TO))))
        self.assertEqual(body['decisions'], 9)
        self.assertEqual(body['agreement']['overall'],
                         {'agreed': 3, 'total': 5, 'rate': 0.6})
        self.assertEqual(len(body['recent_disagreements']), 2)

    def test_the_defaults_apply_without_a_query(self):
        with mock.patch('app.moderation.calibration.utcnow',
                        return_value=TODAY):
            response = self.get()
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body['version'], 2)
        self.assertEqual((body['from'], body['to']),
                         ('2026-11-07', '2026-12-06'))

    def test_a_version_with_no_rows_is_zeros_not_an_error(self):
        self.seed_main()
        self.add_version(3)
        db.session.commit()
        response = self.get(f'?{RANGE}&version=3')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         zero_report(3, FROM, TO, decisions=9))

    def test_bad_input_is_a_400_with_a_message(self):
        for query in ('?from=nope', '?to=2026-02-30', '?from=', '?to=',
                      '?from=2026-11-12&to=2026-11-10', '?version=abc',
                      '?version=99', '?version=', '?version=1.5',
                      '?version=0'):
            response = self.get(query)
            self.assertEqual(response.status_code, 400, query)
            body = response.get_json()
            self.assertEqual(body['error'], 'Bad Request')
            self.assertTrue(body['message'], query)

    def test_only_an_admin_may_read_it(self):
        self.seed_main()
        for user in ('calib_moderator', 'calib_plain'):
            response = self.get(f'?{RANGE}', user)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.get_json()['error'], 'Forbidden')
            self.assertNotIn('decisions', response.get_json())

    def test_a_request_without_a_token_is_a_401(self):
        self.assertEqual(self.get(user=None).status_code, 401)
        response = self.client.get(
            '/api/admin/calibration',
            headers={'Authorization': 'Bearer not-a-token'})
        self.assertEqual(response.status_code, 401)

    def test_the_endpoint_only_answers_get(self):
        response = self.client.post(
            '/api/admin/calibration',
            headers={'Authorization': 'Bearer ' + self.tokens['calib_admin']})
        self.assertEqual(response.status_code, 405)

    def test_the_endpoint_writes_nothing_and_holds_no_text_or_names(self):
        self.seed_main()
        before = self.counts()
        response = self.get(f'?{RANGE}&version=1')
        self.assertEqual(self.counts(), before)
        text = response.get_data(as_text=True)
        for secret in (BODY_MARK, AUTHOR, MODERATOR):
            self.assertNotIn(secret, text)


class PageCase(WebClientCase):
    def setUp(self):
        super().setUp()
        self.admin_client = self.sign_in('calib_admin')

    def page(self, query='', client=None):
        return (client or self.admin_client).get('/admin/calibration' + query)

    def html(self, query=''):
        response = self.page(query)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_an_anonymous_visitor_is_sent_to_sign_in(self):
        response = self.app.test_client().get('/admin/calibration')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_only_an_admin_may_open_it(self):
        for username in ('calib_moderator', 'calib_plain'):
            response = self.page(client=self.sign_in(username))
            self.assertEqual(response.status_code, 403)
            self.assertNotIn('calib-decisions',
                             response.get_data(as_text=True))

    def test_the_page_has_its_heading_and_form(self):
        html = self.html(f'?{RANGE}&version=1')
        self.assertIn('<h1>AI calibration</h1>', html)
        for label, field in (('From', 'from'), ('To', 'to'),
                             ('Rubric version', 'version'),
                             ('Compare with', 'compare')):
            match = re.search(r'<label for="([^"]+)"[^>]*>\s*%s\s*</label>'
                              % label, html)
            self.assertIsNotNone(match, label)
            self.assertRegex(html, r'id="%s"[^>]*name="%s"'
                             % (match.group(1), field))
        self.assertRegex(
            html, r'<button[^>]*data-testid="calibration-apply"[^>]*>\s*Show'
            r'\s*</button>')
        self.assertIn('<form method="get"', html)

    def test_the_form_is_prefilled_with_the_defaults(self):
        with mock.patch('app.moderation.calibration.utcnow',
                        return_value=TODAY):
            html = self.html()
        self.assertIn('name="from" value="2026-11-07"', html)
        self.assertIn('name="to" value="2026-12-06"', html)
        self.assertEqual(options(html, 'version'), [
            ('2', ' selected', 'Version 2'), ('1', '', 'Version 1')])
        self.assertEqual(options(html, 'compare'), [
            ('', ' selected', 'No comparison'), ('2', '', 'Version 2'),
            ('1', '', 'Version 1')])

    def test_the_chosen_version_and_dates_stay_in_the_form(self):
        html = self.html(f'?{RANGE}&version=1&compare=2')
        self.assertIn('name="from" value="%s"' % FROM, html)
        self.assertIn('name="to" value="%s"' % TO, html)
        self.assertEqual(options(html, 'version'), [
            ('2', '', 'Version 2'), ('1', ' selected', 'Version 1')])
        self.assertEqual(options(html, 'compare'), [
            ('', '', 'No comparison'), ('2', ' selected', 'Version 2'),
            ('1', '', 'Version 1')])

    def test_the_figures_carry_their_values_and_nothing_else(self):
        d = self.seed_main()
        html = self.html(f'?{RANGE}&version=1')
        expected = {
            'calib-decisions': '9', 'calib-scored': '6',
            'calib-not-scored': '3', 'calib-dropped-total': '3',
            'calib-dropped-spam': '0', 'calib-dropped-harassment': '0',
            'calib-dropped-false_information': '2',
            'calib-dropped-adult_content': '1',
            'calib-agreement-overall': '3 of 5 (60%)',
            'calib-agreement-spam': '4 of 6 (67%)',
            'calib-agreement-harassment': '1 of 6 (17%)',
            'calib-agreement-false_information': '1 of 4 (25%)',
            'calib-agreement-adult_content': '2 of 5 (40%)',
        }
        cells = {s: dict.fromkeys(ACTIONS, 0) for s in ACTIONS}
        cells['remove']['remove'] = 1
        cells['remove']['dismiss'] = 1
        cells['warn']['warn'] = 1
        cells['warn']['remove'] = 1
        cells['dismiss']['dismiss'] = 1
        for suggested in ACTIONS:
            for decided in ACTIONS:
                expected[f'confusion-{suggested}-{decided}'] = str(
                    cells[suggested][decided])
        for testid, value in expected.items():
            self.assertEqual(figure(html, testid), value, testid)
        self.assertNotIn('data-testid="cmp-', html)
        self.assertEqual(html.count('data-testid="disagreements"'), 1)
        for key in (5, 4):
            self.assertRegex(
                html, r'(?s)data-testid="disagreement-%d".*?'
                r'<a href="/moderation/post/%d">Review post %d</a>'
                % (d[key].id, d[key].post_id, d[key].post_id))
        self.assertLess(html.index('disagreement-%d"' % d[5].id),
                        html.index('disagreement-%d"' % d[4].id))
        self.assertNotIn('data-testid="disagreements-empty"', html)

    def test_a_null_rate_reads_n_a(self):
        html = self.html('?from=2020-01-01&to=2020-01-02&version=1')
        self.assertEqual(figure(html, 'calib-agreement-overall'), 'n/a')
        for name in CRITERIA:
            self.assertEqual(figure(html, f'calib-agreement-{name}'), 'n/a')
        self.assertEqual(figure(html, 'calib-decisions'), '0')
        self.assertEqual(figure(html, 'confusion-warn-warn'), '0')

    def test_no_disagreements_shows_the_empty_state(self):
        html = self.html('?from=2020-01-01&to=2020-01-02&version=1')
        self.assertEqual(figure(html, 'disagreements-empty'),
                         'No disagreements in this range.')
        self.assertNotIn('data-testid="disagreements"', html)

    def test_a_chosen_comparison_is_shown_beside_the_first(self):
        self.seed_main()
        html = self.html(f'?{RANGE}&version=1&compare=2')
        self.assertEqual(figure(html, 'calib-scored'), '6')
        self.assertEqual(figure(html, 'cmp-calib-decisions'), '9')
        self.assertEqual(figure(html, 'cmp-calib-scored'), '1')
        self.assertEqual(figure(html, 'cmp-calib-not-scored'), '8')
        self.assertEqual(figure(html, 'cmp-calib-dropped-total'), '0')
        self.assertEqual(figure(html, 'cmp-calib-dropped-spam'), '0')
        self.assertEqual(figure(html, 'cmp-calib-agreement-overall'),
                         '0 of 1 (0%)')
        self.assertEqual(figure(html, 'cmp-calib-agreement-spam'),
                         '0 of 1 (0%)')
        self.assertEqual(figure(html, 'cmp-calib-agreement-harassment'),
                         '1 of 1 (100%)')
        self.assertEqual(figure(html, 'cmp-confusion-remove-dismiss'), '1')
        self.assertEqual(figure(html, 'cmp-confusion-remove-warn'), '0')
        self.assertEqual(figure(html, 'confusion-remove-dismiss'), '1')
        self.assertEqual(html.count('data-testid="disagreements"'), 1)
        self.assertNotIn('cmp-disagreement', html)

    def test_a_bad_date_says_so_on_the_form_with_a_400(self):
        for query in ('?from=nope', '?to=2026-02-30',
                      '?from=2026-11-12&to=2026-11-10', '?from=&to='):
            response = self.page(query)
            self.assertEqual(response.status_code, 400, query)
            html = response.get_data(as_text=True)
            self.assertRegex(
                html, r'data-testid="calibration-error"[^>]*>\s*\S', query)
            self.assertIn('data-testid="calibration-apply"', html)
            self.assertNotIn('calib-decisions', html)

    def test_a_bad_version_says_so_on_the_form_with_a_400(self):
        for query in ('?version=abc', '?version=99',
                      f'?{RANGE}&version=1&compare=99',
                      f'?{RANGE}&version=1&compare=abc'):
            response = self.page(query)
            self.assertEqual(response.status_code, 400, query)
            self.assertIn('data-testid="calibration-error"',
                          response.get_data(as_text=True))

    def test_what_was_typed_stays_in_the_form_after_an_error(self):
        html = self.page('?from=nope&to=2026-11-12').get_data(as_text=True)
        self.assertIn('name="from" value="nope"', html)
        self.assertIn('name="to" value="2026-11-12"', html)

    def test_the_page_writes_nothing_and_shows_no_text_or_names(self):
        self.seed_main()
        before = self.counts()
        html = self.html(f'?{RANGE}&version=1&compare=2')
        self.assertEqual(self.counts(), before)
        for secret in (BODY_MARK, AUTHOR, MODERATOR):
            self.assertNotIn(secret, html)


if __name__ == '__main__':
    unittest.main(verbosity=2)
