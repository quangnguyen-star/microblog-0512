#!/usr/bin/env python
import ast
from datetime import timedelta
import inspect
import json
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    AuditLog, Decision, ModerationScore, Notice, Post, Report, RubricVersion,
    User, Warning)
from app.moderation import ModerationError, rules, scores, utcnow
from app.moderation import highlight
from app.moderation.decisions import decide_reports
from app.moderation.highlight import highlight_segments
from app.moderation.reports import QueueRow, queue_rows
from app.moderation.scores import overall_suggestion, scores_for_posts
from config import Config

FAKE_KEY = 'test-key'
SCRIPT = '<script>alert(1)</script>'
ESCAPED_SCRIPT = '&lt;script&gt;alert(1)&lt;/script&gt;'
VIEW_KEYS = {'status', 'rubric_version', 'prompt_version', 'scored_at',
             'suggestion', 'max_score', 'criteria'}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = None


def scored(score, rationale='the reason', evidence=None):
    return {'score': score, 'rationale': rationale,
            'evidence': evidence or [], 'dropped': None}


def dropped():
    return {'score': None, 'rationale': None, 'evidence': [],
            'dropped': 'bad_evidence'}


def criteria_of(default=0, **entries):
    return {name: entries.get(name, scored(default))
            for name in rules.CRITERIA}


def top_score(criteria):
    return max((entry['score'] for entry in criteria.values()
                if entry['dropped'] is None and entry['score'] is not None),
               default=None)


def queue_order(html):
    return [int(found) for found in
            re.findall(r'data-testid="queue-row-(\d+)"', html)]


def queue_row_html(html, post_id):
    marker = '<tr data-testid="queue-row-%d">' % post_id
    return html.split(marker)[1].split('</tr>')[0]


def testid_text(html, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>([^<]*)<' % re.escape(testid), html)
    return match.group(1).strip() if match else None


def opening_tag(html, tag, testid):
    match = re.search(
        r'<%s[^>]*data-testid="%s"[^>]*>' % (tag, re.escape(testid)), html)
    return match.group(0) if match else None


def rationale_wrapper(html, criterion):
    match = re.search(
        r'<div[^>]*class="ai-rationale[^"]*"[^>]*data-criterion="%s"[^>]*>'
        % re.escape(criterion), html)
    return match.group(0) if match else None


def plain_text(html, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>(.*?)</p>' % re.escape(testid), html, re.S)
    return re.sub(r'<[^>]+>', '', match.group(1)) if match else None


def imported_modules(module):
    names = set()
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update('%s.%s' % (node.module, alias.name)
                         for alias in node.names)
    return names


class Seeds:
    """Rows for the cases below, made inside an active app context."""

    def seed(self):
        self.ids = {}
        self.tokens = {}
        self.reporter_count = 0
        people = (('author', {}), ('other', {}),
                  ('moderator', {'is_moderator': True}),
                  ('admin', {'is_admin': True}))
        for name, flags in people:
            user = User(username=name, email=name + '@example.com', **flags)
            user.set_password('cat')
            db.session.add(user)
            db.session.flush()
            self.ids[name] = user.id
        db.session.commit()
        for name in self.ids:
            self.tokens[name] = db.session.get(
                User, self.ids[name]).get_token()
        db.session.commit()

    def new_reporter(self):
        self.reporter_count += 1
        name = 'snitch%d' % self.reporter_count
        user = User(username=name, email=name + '@example.com')
        db.session.add(user)
        db.session.commit()
        return user.id

    def reported_post(self, body='a reported post', hours_old=1,
                      author='author', reports=1, escalated=False):
        post = Post(body=body, user_id=self.ids[author])
        db.session.add(post)
        db.session.commit()
        for _ in range(reports):
            db.session.add(Report(
                post_id=post.id, reporter_id=self.new_reporter(),
                reason='spam',
                created_at=utcnow() - timedelta(hours=hours_old),
                escalated_at=utcnow() if escalated else None))
        db.session.commit()
        return post.id

    def add_score(self, post_id, criteria=None, status='scored', version=1,
                  **fields):
        if db.session.get(RubricVersion, version) is None:
            db.session.add(RubricVersion(
                id=version, criteria_json=json.dumps(rules.DEFAULT_CRITERIA)))
        if status == 'scored':
            fields.setdefault('scored_at', utcnow())
            if criteria is not None:
                fields.setdefault('suggestion', overall_suggestion(criteria))
                fields.setdefault('max_score', top_score(criteria))
        row = ModerationScore(
            post_id=post_id, rubric_version_id=version,
            prompt_version=rules.PROMPT_VERSION, source='live',
            status=status,
            criteria_json=None if criteria is None else json.dumps(criteria),
            **fields)
        db.session.add(row)
        db.session.commit()
        return row

    def key_set(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY


class ServiceCase(Seeds, unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.seed()
        self.moderator = db.session.get(User, self.ids['moderator'])
        self.admin = db.session.get(User, self.ids['admin'])
        self.author = db.session.get(User, self.ids['author'])

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def posts_of(self, rows):
        return [row.post.id for row in rows]

    def assertRefused(self, status, function, *args, **kwargs):
        with self.assertRaises(ModerationError) as context:
            function(*args, **kwargs)
        self.assertEqual(context.exception.status, status)


class HighlightCase(unittest.TestCase):
    def test_text_without_evidence_is_one_plain_segment(self):
        self.assertEqual(highlight_segments('hello there', {}),
                         [('hello there', [])])
        self.assertEqual(highlight_segments('hello', {'spam': []}),
                         [('hello', [])])

    def test_empty_text_has_no_segments(self):
        self.assertEqual(highlight_segments('', {}), [])
        self.assertEqual(
            highlight_segments('', {'spam': [{'start': 0, 'end': 1}]}), [])

    def test_a_range_cuts_the_text_into_before_inside_and_after(self):
        segments = highlight_segments(
            'buy cheap pills now', {'spam': [{'start': 4, 'end': 9}]})
        self.assertEqual(segments, [
            ('buy ', []), ('cheap', ['spam']), (' pills now', [])])

    def test_an_emoji_before_the_range_is_one_position(self):
        text = 'hi \U0001F600 buy now'
        segments = highlight_segments(
            text, {'spam': [{'start': 5, 'end': 8}]})
        self.assertEqual(segments, [
            ('hi \U0001F600 ', []), ('buy', ['spam']), (' now', [])])

    def test_a_range_can_cover_an_emoji(self):
        segments = highlight_segments(
            'a\U0001F600b', {'spam': [{'start': 1, 'end': 2}]})
        self.assertEqual(segments, [
            ('a', []), ('\U0001F600', ['spam']), ('b', [])])

    def test_overlapping_ranges_from_two_criteria_share_a_segment(self):
        segments = highlight_segments('abcdefgh', {
            'spam': [{'start': 1, 'end': 5}],
            'harassment': [{'start': 3, 'end': 7}]})
        self.assertEqual(segments, [
            ('a', []), ('bc', ['spam']), ('de', ['spam', 'harassment']),
            ('fg', ['harassment']), ('h', [])])

    def test_overlapping_ranges_of_one_criterion_are_one_segment(self):
        segments = highlight_segments('abcdefgh', {
            'spam': [{'start': 1, 'end': 4}, {'start': 3, 'end': 6}]})
        self.assertEqual(segments, [
            ('a', []), ('bcdef', ['spam']), ('gh', [])])

    def test_a_range_inside_another_keeps_both_names_inside(self):
        segments = highlight_segments('abcdef', {
            'spam': [{'start': 0, 'end': 6}],
            'adult_content': [{'start': 2, 'end': 4}]})
        self.assertEqual(segments, [
            ('ab', ['spam']), ('cd', ['spam', 'adult_content']),
            ('ef', ['spam'])])

    def test_ranges_outside_the_text_are_ignored(self):
        text = 'short'
        evidence = {'spam': [{'start': 10, 'end': 20},
                             {'start': -1, 'end': 2},
                             {'start': 2, 'end': 99},
                             {'start': 3, 'end': 3},
                             {'start': 4, 'end': 2}]}
        self.assertEqual(highlight_segments(text, evidence),
                         [('short', [])])

    def test_a_valid_range_is_kept_next_to_an_ignored_one(self):
        segments = highlight_segments('short', {
            'spam': [{'start': 0, 'end': 99}, {'start': 1, 'end': 3}]})
        self.assertEqual(segments, [
            ('s', []), ('ho', ['spam']), ('rt', [])])

    def test_ranges_that_are_not_integers_are_ignored(self):
        evidence = {'spam': [{'start': '0', 'end': 2},
                             {'start': True, 'end': 2},
                             {'start': 0.5, 'end': 2}, {'start': 0}, 'x',
                             None]}
        self.assertEqual(highlight_segments('short', evidence),
                         [('short', [])])

    def test_the_segments_always_rejoin_into_the_text(self):
        text = 'one \U0001F600 two <b>three</b>'
        evidence = {'spam': [{'start': 2, 'end': 7}],
                    'harassment': [{'start': 5, 'end': 12}]}
        joined = ''.join(part for part, _ in highlight_segments(text,
                                                                 evidence))
        self.assertEqual(joined, text)


class ImportsCase(unittest.TestCase):
    ACTION_MODULES = ('app.moderation.decisions', 'app.moderation.appeals',
                      'app.moderation.reports', 'app.moderation.sweep',
                      'app.moderation.author', 'app.messaging')

    def test_scores_and_highlight_import_nothing_that_acts(self):
        for module in (scores, highlight):
            names = imported_modules(module)
            for name in names:
                with self.subTest(module=module.__name__, imported=name):
                    self.assertFalse(
                        any(name == action or name.startswith(action + '.')
                            for action in self.ACTION_MODULES))


class QueueAiCase(ServiceCase):
    def test_queue_row_carries_the_ai_view(self):
        self.assertIn('ai', QueueRow.__dataclass_fields__)

    def test_with_the_key_unset_every_row_is_not_scored(self):
        stored = self.reported_post()
        self.add_score(stored, criteria_of(3, spam=scored(3)))
        bare = self.reported_post()
        for row in queue_rows(self.moderator):
            with self.subTest(post=row.post.id):
                self.assertEqual(row.ai['status'], 'not_scored')
                self.assertEqual(set(row.ai), VIEW_KEYS)
                self.assertIsNone(row.ai['suggestion'])
        self.assertEqual(set(self.posts_of(queue_rows(self.moderator))),
                         {stored, bare})

    def test_a_queued_row_and_a_post_without_a_row_read_as_queued(self):
        self.key_set()
        queued = self.reported_post()
        self.add_score(queued, status='queued')
        scoring = self.reported_post()
        self.add_score(scoring, status='scoring')
        bare = self.reported_post()
        rows = {row.post.id: row for row in queue_rows(self.moderator)}
        for post_id in (queued, scoring, bare):
            with self.subTest(post=post_id):
                self.assertEqual(rows[post_id].ai['status'], 'queued')

    def test_a_scored_row_shows_its_suggestion_and_criteria(self):
        self.key_set()
        post_id = self.reported_post()
        criteria = criteria_of(
            0, spam=scored(2, 'Promotion.', [{'start': 0, 'end': 3}]),
            harassment=dropped())
        self.add_score(post_id, criteria)
        row, = queue_rows(self.moderator)
        self.assertEqual(row.ai['status'], 'scored')
        self.assertEqual(row.ai['suggestion'], 'warn')
        self.assertEqual(row.ai['max_score'], 2)
        self.assertEqual(row.ai['criteria']['spam']['score'], 2)
        self.assertEqual(row.ai['criteria']['spam']['evidence'],
                         [{'start': 0, 'end': 3}])
        self.assertEqual(row.ai['criteria']['harassment']['status'],
                         'not_scored')
        self.assertIsNone(row.ai['criteria']['harassment']['score'])

    def test_the_scores_of_the_whole_queue_are_read_in_one_call(self):
        self.key_set()
        for _ in range(5):
            self.add_score(self.reported_post(), criteria_of(1))
        with mock.patch('app.moderation.reports.scores_for_posts',
                        wraps=scores_for_posts) as spy:
            rows = queue_rows(self.moderator)
        self.assertEqual(len(rows), 5)
        spy.assert_called_once()
        self.assertEqual(set(spy.call_args.args[0]),
                         {row.post.id for row in rows})

    def queue_statements(self):
        """Every statement one queue_rows call sends, from a session with
        nothing loaded."""
        statements = []

        def record(conn, cursor, statement, parameters, context, many):
            statements.append(statement)

        db.session.expire_all()
        sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            queue_rows(self.moderator)
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', record)
        return statements

    def test_no_query_is_made_per_row(self):
        self.key_set()
        self.add_score(self.reported_post(), criteria_of(1))
        one_row = self.queue_statements()
        for _ in range(4):
            self.add_score(self.reported_post(), criteria_of(1))
        five_rows = self.queue_statements()
        self.assertEqual(len(five_rows), len(one_row))
        self.assertEqual(
            sum('moderation_score' in statement for statement in five_rows),
            1)

    def test_the_newest_rubric_version_is_the_one_shown(self):
        self.key_set()
        post_id = self.reported_post()
        self.add_score(post_id, criteria_of(0), version=1)
        self.add_score(post_id, criteria_of(0, spam=scored(3)), version=2)
        row, = queue_rows(self.moderator)
        self.assertEqual(row.ai['rubric_version'], 2)
        self.assertEqual(row.ai['suggestion'], 'remove')


class QueueSortCase(ServiceCase):
    def test_age_is_the_default_order(self):
        newer = self.reported_post(hours_old=1)
        older = self.reported_post(hours_old=9)
        self.assertEqual(self.posts_of(queue_rows(self.moderator)),
                         [older, newer])
        self.assertEqual(
            self.posts_of(queue_rows(self.moderator, 'age')), [older, newer])

    def test_score_orders_by_the_highest_criterion_then_age(self):
        self.key_set()
        mild_old = self.reported_post(hours_old=40)
        self.add_score(mild_old, criteria_of(1))
        warn = self.reported_post(hours_old=30)
        self.add_score(warn, criteria_of(0, harassment=scored(2)))
        remove_new = self.reported_post(hours_old=2)
        self.add_score(remove_new, criteria_of(0, spam=scored(3)))
        remove_old = self.reported_post(hours_old=20)
        self.add_score(remove_old,
                       criteria_of(0, adult_content=scored(3)))
        rows = queue_rows(self.moderator, 'score')
        self.assertEqual(self.posts_of(rows),
                         [remove_old, remove_new, warn, mild_old])

    def test_equal_scores_are_ordered_remove_warn_dismiss_then_none(self):
        self.key_set()
        crafted = {}
        for hours_old, suggestion in ((1, 'remove'), (2, 'warn'),
                                      (3, 'dismiss'), (4, None)):
            post_id = self.reported_post(hours_old=hours_old)
            self.add_score(post_id, criteria_of(0, spam=scored(2)),
                           suggestion=suggestion)
            crafted[suggestion] = post_id
        rows = queue_rows(self.moderator, 'score')
        self.assertEqual(
            self.posts_of(rows),
            [crafted[name] for name in ('remove', 'warn', 'dismiss', None)])

    def test_posts_that_are_not_scored_go_last_in_age_order(self):
        self.key_set()
        queued = self.reported_post(hours_old=50)
        self.add_score(queued, status='queued')
        bare = self.reported_post(hours_old=45)
        low = self.reported_post(hours_old=1)
        self.add_score(low, criteria_of(1))
        high = self.reported_post(hours_old=2)
        self.add_score(high, criteria_of(0, spam=scored(3)))
        rows = queue_rows(self.moderator, 'score')
        self.assertEqual(self.posts_of(rows), [high, low, queued, bare])

    def test_with_the_key_unset_score_is_the_age_order(self):
        newer = self.reported_post(hours_old=1)
        self.add_score(newer, criteria_of(0, spam=scored(3)))
        older = self.reported_post(hours_old=9)
        self.assertEqual(self.posts_of(queue_rows(self.moderator, 'score')),
                         [older, newer])

    def test_an_unknown_sort_is_a_400(self):
        self.reported_post()
        for sort in ('bogus', '', 'Score', None, 3):
            with self.subTest(sort=sort):
                self.assertRefused(400, queue_rows, self.moderator, sort)

    def test_a_user_who_cannot_moderate_gets_403_before_the_sort_is_read(
            self):
        self.assertRefused(403, queue_rows, self.author, 'score')
        self.assertRefused(403, queue_rows, self.author, 'bogus')

    def test_sorting_by_score_keeps_the_viewer_rules(self):
        self.key_set()
        own = self.reported_post(author='moderator')
        self.add_score(own, criteria_of(0, spam=scored(3)))
        other = self.reported_post()
        self.add_score(other, criteria_of(1))
        self.assertEqual(self.posts_of(queue_rows(self.moderator, 'score')),
                         [other])
        self.assertEqual(self.posts_of(queue_rows(self.admin, 'score')),
                         [own, other])


class DecisionSnapshotCase(ServiceCase):
    def decide(self, post_id, action, **fields):
        post = db.session.get(Post, post_id)
        if action == 'remove':
            fields.setdefault('reason', 'spam')
        return decide_reports(self.moderator, post, action, **fields)

    def effects(self, post_id):
        post = db.session.get(Post, post_id)
        decision = db.session.scalar(
            sa.select(Decision).where(Decision.post_id == post_id))
        return {
            'post': (post.moderation_status, post.hidden,
                     post.removal_decision_id is not None),
            'reports': sorted(db.session.scalars(
                sa.select(Report.status).where(Report.post_id == post_id))),
            'decision': (decision.action, decision.reason, decision.note),
            'notices': sorted(db.session.scalars(
                sa.select(Notice.kind).where(Notice.post_id == post_id))),
            'audit': sorted(db.session.scalars(
                sa.select(AuditLog.action).where(
                    AuditLog.post_id == post_id))),
            'warnings': db.session.scalar(
                sa.select(sa.func.count()).select_from(Warning).where(
                    Warning.decision_id == decision.id)),
        }

    def test_an_agreeing_decision_stores_the_snapshot(self):
        self.key_set()
        post_id = self.reported_post()
        row = self.add_score(post_id, criteria_of(0, spam=scored(3)))
        decision = self.decide(post_id, 'remove')
        self.assertEqual(decision.ai_score_id, row.id)
        self.assertEqual(decision.ai_suggestion, 'remove')
        self.assertIs(decision.ai_agreed, True)

    def test_a_disagreeing_decision_stores_the_snapshot(self):
        self.key_set()
        post_id = self.reported_post()
        row = self.add_score(post_id, criteria_of(0, spam=scored(3)))
        decision = self.decide(post_id, 'dismiss')
        self.assertEqual(decision.ai_score_id, row.id)
        self.assertEqual(decision.ai_suggestion, 'remove')
        self.assertIs(decision.ai_agreed, False)

    def test_warn_against_a_warn_suggestion_agrees(self):
        self.key_set()
        post_id = self.reported_post()
        self.add_score(post_id, criteria_of(0, harassment=scored(2)))
        decision = self.decide(post_id, 'warn')
        self.assertEqual(decision.ai_suggestion, 'warn')
        self.assertIs(decision.ai_agreed, True)

    def test_a_scored_row_without_a_suggestion_agrees_with_nothing(self):
        self.key_set()
        post_id = self.reported_post()
        criteria = criteria_of(0, spam=scored(1), harassment=dropped())
        row = self.add_score(post_id, criteria)
        self.assertIsNone(row.suggestion)
        decision = self.decide(post_id, 'dismiss')
        self.assertEqual(decision.ai_score_id, row.id)
        self.assertIsNone(decision.ai_suggestion)
        self.assertIsNone(decision.ai_agreed)

    def test_a_row_that_is_not_scored_leaves_all_three_empty(self):
        self.key_set()
        for status in ('queued', 'scoring'):
            with self.subTest(status=status):
                post_id = self.reported_post()
                self.add_score(post_id, status=status)
                decision = self.decide(post_id, 'dismiss')
                self.assertIsNone(decision.ai_score_id)
                self.assertIsNone(decision.ai_suggestion)
                self.assertIsNone(decision.ai_agreed)

    def test_a_post_without_a_row_leaves_all_three_empty(self):
        self.key_set()
        decision = self.decide(self.reported_post(), 'remove')
        self.assertIsNone(decision.ai_score_id)
        self.assertIsNone(decision.ai_suggestion)
        self.assertIsNone(decision.ai_agreed)

    def test_with_the_key_unset_a_scored_row_is_not_copied(self):
        post_id = self.reported_post()
        self.add_score(post_id, criteria_of(0, spam=scored(3)))
        decision = self.decide(post_id, 'remove')
        self.assertIsNone(decision.ai_score_id)
        self.assertIsNone(decision.ai_suggestion)
        self.assertIsNone(decision.ai_agreed)

    def test_the_snapshot_belongs_to_the_newest_rubric_version(self):
        self.key_set()
        post_id = self.reported_post()
        self.add_score(post_id, criteria_of(0), version=1)
        newest = self.add_score(post_id, criteria_of(0, spam=scored(3)),
                                version=2)
        decision = self.decide(post_id, 'remove')
        self.assertEqual(decision.ai_score_id, newest.id)

    def test_a_refused_decision_stores_nothing(self):
        self.key_set()
        post_id = self.reported_post()
        self.add_score(post_id, criteria_of(0, spam=scored(3)))
        self.assertRefused(400, self.decide, post_id, 'remove', reason='')
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.count()).select_from(
                Decision)), 0)

    def test_the_decision_does_the_same_with_and_without_a_score(self):
        self.key_set()
        for action, criteria in (
                ('remove', criteria_of(0, spam=scored(3))),
                ('warn', criteria_of(0, harassment=scored(2))),
                ('dismiss', criteria_of(1))):
            with self.subTest(action=action):
                with_score = self.reported_post(reports=2)
                self.add_score(with_score, criteria)
                without = self.reported_post(reports=2)
                self.decide(with_score, action, note='the same note')
                self.decide(without, action, note='the same note')
                self.assertEqual(self.effects(with_score),
                                 self.effects(without))

    def test_the_decision_does_the_same_when_the_score_disagrees(self):
        self.key_set()
        agreeing = self.reported_post()
        self.add_score(agreeing, criteria_of(0, spam=scored(3)))
        disagreeing = self.reported_post()
        self.add_score(disagreeing, criteria_of(1))
        self.decide(agreeing, 'remove')
        self.decide(disagreeing, 'remove')
        self.assertEqual(self.effects(agreeing), self.effects(disagreeing))

    def test_deciding_never_writes_a_score(self):
        self.key_set()
        post_id = self.reported_post()
        row = self.add_score(post_id, criteria_of(0, spam=scored(3)))
        before = (row.status, row.suggestion, row.max_score,
                  row.criteria_json, row.scored_at, row.attempts)
        self.decide(post_id, 'dismiss')
        row = db.session.get(ModerationScore, row.id)
        self.assertEqual(
            (row.status, row.suggestion, row.max_score, row.criteria_json,
             row.scored_at, row.attempts), before)
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.count()).select_from(
                ModerationScore)), 1)


class WebCase(Seeds, unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            self.seed()
        self.client = self.app.test_client()
        self.clients = {}

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def seeded(self, function, *args, **kwargs):
        with self.app.app_context():
            return function(*args, **kwargs)

    def reported(self, **fields):
        return self.seeded(self.reported_post, **fields)

    def scored(self, post_id, criteria=None, **fields):
        with self.app.app_context():
            return self.add_score(post_id, criteria, **fields).id

    def client_of(self, username):
        if username not in self.clients:
            client = self.app.test_client()
            response = client.post('/auth/login', data={
                'username': username, 'password': 'cat'})
            self.assertEqual(response.status_code, 302)
            self.clients[username] = client
        return self.clients[username]

    def page(self, url, user='moderator'):
        response = self.client_of(user).get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def api(self, url, user='moderator'):
        headers = {} if user is None else {
            'Authorization': 'Bearer ' + self.tokens[user]}
        return self.client.get(url, headers=headers)


class QueuePageCase(WebCase):
    def test_with_the_key_unset_every_row_says_not_scored(self):
        first = self.reported(body='first body', hours_old=5)
        second = self.reported(body='second body', hours_old=2)
        self.scored(first, criteria_of(0, spam=scored(3)))
        html = self.page('/moderation')
        for post_id in (first, second):
            with self.subTest(post=post_id):
                self.assertEqual(
                    testid_text(html, 'ai-status-%d' % post_id), 'Not scored')
        self.assertNotIn('data-testid="ai-chip-', html)
        self.assertNotIn('data-testid="ai-evidence-', html)
        self.assertNotIn('data-testid="ai-rationale-', html)

    def test_the_old_row_testids_are_all_still_there(self):
        post_id = self.reported(reports=2)
        html = self.page('/moderation')
        self.assertEqual(queue_order(html), [post_id])
        self.assertEqual(testid_text(html, 'queue-count-%d' % post_id), '2')
        self.assertTrue(testid_text(html, 'queue-age-%d' % post_id))
        self.assertEqual(testid_text(html, 'queue-review-%d' % post_id),
                         'Review')
        self.assertIn('/moderation/post/%d' % post_id, html)

    def test_an_empty_queue_still_has_the_sort_links(self):
        html = self.page('/moderation')
        self.assertEqual(testid_text(html, 'queue-empty'),
                         'No reported posts.')
        self.assertEqual(testid_text(html, 'queue-sort-score'),
                         'Sort by highest score')
        self.assertEqual(testid_text(html, 'queue-sort-age'), 'Sort by age')
        self.assertIn('href="/moderation?sort=score"',
                      opening_tag(html, 'a', 'queue-sort-score'))
        self.assertIn('href="/moderation"',
                      opening_tag(html, 'a', 'queue-sort-age'))

    def test_the_two_sort_links_are_there(self):
        self.reported()
        html = self.page('/moderation')
        self.assertEqual(testid_text(html, 'queue-sort-score'),
                         'Sort by highest score')
        self.assertEqual(testid_text(html, 'queue-sort-age'), 'Sort by age')
        self.assertIn('href="/moderation?sort=score"',
                      opening_tag(html, 'a', 'queue-sort-score'))
        self.assertIn('href="/moderation"',
                      opening_tag(html, 'a', 'queue-sort-age'))

    def test_the_sort_links_say_which_order_is_on(self):
        self.reported()
        by_age = self.page('/moderation')
        self.assertIn('aria-current', opening_tag(by_age, 'a',
                                                  'queue-sort-age'))
        self.assertNotIn('aria-current', opening_tag(by_age, 'a',
                                                     'queue-sort-score'))
        by_score = self.page('/moderation?sort=score')
        self.assertIn('aria-current', opening_tag(by_score, 'a',
                                                  'queue-sort-score'))
        self.assertNotIn('aria-current', opening_tag(by_score, 'a',
                                                     'queue-sort-age'))

    def test_sort_score_puts_the_highest_score_first(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        old_low = self.reported(hours_old=30)
        self.scored(old_low, criteria_of(1))
        new_high = self.reported(hours_old=1)
        self.scored(new_high, criteria_of(0, spam=scored(3)))
        unscored = self.reported(hours_old=60)
        self.assertEqual(queue_order(self.page('/moderation')),
                         [unscored, old_low, new_high])
        self.assertEqual(queue_order(self.page('/moderation?sort=score')),
                         [new_high, old_low, unscored])

    def test_an_unknown_sort_means_age(self):
        newer = self.reported(hours_old=1)
        older = self.reported(hours_old=9)
        for query in ('?sort=bogus', '?sort=', '?sort=SCORE'):
            with self.subTest(query=query):
                self.assertEqual(queue_order(self.page('/moderation' + query)),
                                 [older, newer])

    def test_a_queued_row_says_queued_for_scoring(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported()
        self.scored(post_id, status='queued')
        html = self.page('/moderation')
        self.assertEqual(testid_text(html, 'ai-status-%d' % post_id),
                         'Queued for scoring')
        self.assertNotIn('data-testid="ai-chip-', html)

    def test_scored_rows_show_the_suggestion_text(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        cases = (
            ('Suggestion: Remove', criteria_of(0, spam=scored(3))),
            ('Suggestion: Warn', criteria_of(0, spam=scored(2))),
            ('Suggestion: Dismiss', criteria_of(1)),
            ('No suggestion', criteria_of(0, spam=dropped())))
        ids = {text: self.reported() for text, _ in cases}
        for text, criteria in cases:
            self.scored(ids[text], criteria)
        html = self.page('/moderation')
        for text, post_id in ids.items():
            with self.subTest(text=text):
                self.assertEqual(
                    testid_text(html, 'ai-status-%d' % post_id), text)

    def test_a_scored_row_has_four_unpressed_chips(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported()
        self.scored(post_id, criteria_of(
            0, spam=scored(2), harassment=dropped(),
            adult_content=scored(1)))
        row_html = queue_row_html(self.page('/moderation'), post_id)
        expected = {
            'spam': 'Spam 2', 'harassment': 'Harassment Not scored',
            'false_information': 'False information 0',
            'adult_content': 'Adult content 1'}
        for name, text in expected.items():
            testid = 'ai-chip-%d-%s' % (post_id, name)
            with self.subTest(criterion=name):
                self.assertEqual(testid_text(row_html, testid), text)
                tag = opening_tag(row_html, 'button', testid)
                self.assertIn('aria-pressed="false"', tag)
                self.assertIn('type="button"', tag)
        self.assertNotIn('Harassment 0', row_html)

    def test_the_evidence_is_marked_and_the_text_is_unchanged(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        body = 'buy cheap pills now'
        post_id = self.reported(body=body)
        self.scored(post_id, criteria_of(
            0, spam=scored(2, 'Promotion.', [{'start': 0, 'end': 3}]),
            harassment=scored(1, 'Rude.', [{'start': 4, 'end': 9}])))
        html = self.page('/moderation')
        self.assertEqual(
            testid_text(html, 'ai-evidence-%d-spam' % post_id), 'buy')
        mark = opening_tag(html, 'mark', 'ai-evidence-%d-spam' % post_id)
        self.assertIn('data-criterion="spam"', mark)
        self.assertEqual(
            testid_text(html, 'ai-evidence-%d-harassment' % post_id),
            'cheap')
        self.assertEqual(plain_text(html, 'ai-text-%d' % post_id), body)

    def test_overlapping_evidence_nests_one_mark_per_criterion(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported(body='abcdefgh')
        self.scored(post_id, criteria_of(
            0, spam=scored(2, 'one', [{'start': 1, 'end': 5}]),
            harassment=scored(2, 'two', [{'start': 3, 'end': 7}])))
        html = self.page('/moderation')
        self.assertEqual(plain_text(html, 'ai-text-%d' % post_id), 'abcdefgh')
        self.assertIsNotNone(
            opening_tag(html, 'mark', 'ai-evidence-%d-spam' % post_id))
        self.assertIsNotNone(
            opening_tag(html, 'mark', 'ai-evidence-%d-harassment' % post_id))

    def test_every_rationale_is_in_the_page_without_javascript(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported()
        self.scored(post_id, criteria_of(
            0, spam=scored(2, 'Looks like an advert.'),
            harassment=dropped(),
            false_information=scored(1, 'Mostly fine.')))
        html = self.page('/moderation')
        self.assertEqual(
            testid_text(html, 'ai-rationale-%d-spam' % post_id),
            'Looks like an advert.')
        self.assertEqual(
            testid_text(html, 'ai-rationale-%d-false_information' % post_id),
            'Mostly fine.')
        self.assertIsNone(
            testid_text(html, 'ai-rationale-%d-harassment' % post_id))
        for name in ('spam', 'false_information'):
            with self.subTest(criterion=name):
                wrapper = rationale_wrapper(html, name)
                self.assertIsNotNone(wrapper)
                self.assertNotIn('hidden', wrapper)
        self.assertIsNone(rationale_wrapper(html, 'harassment'))

    def test_a_script_in_a_rationale_or_a_post_is_shown_as_text(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported(body='<b>bold</b> ' + SCRIPT)
        self.scored(post_id, criteria_of(
            0, spam=scored(2, SCRIPT, [{'start': 0, 'end': 3}])))
        for url in ('/moderation', '/moderation/post/%d' % post_id):
            with self.subTest(url=url):
                html = self.page(url)
                self.assertNotIn(SCRIPT, html)
                self.assertNotIn('<b>bold</b>', html)
                self.assertIn(ESCAPED_SCRIPT, html)
                self.assertIn('&lt;b&gt;', html)
                self.assertEqual(
                    testid_text(html, 'ai-rationale-%d-spam' % post_id),
                    ESCAPED_SCRIPT)

    def test_the_rows_of_other_posts_keep_their_own_chips(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        first = self.reported(hours_old=3)
        second = self.reported(hours_old=2)
        self.scored(first, criteria_of(0, spam=scored(3)))
        self.scored(second, criteria_of(1))
        html = self.page('/moderation')
        self.assertEqual(
            testid_text(queue_row_html(html, first),
                        'ai-chip-%d-spam' % first), 'Spam 3')
        self.assertEqual(
            testid_text(queue_row_html(html, second),
                        'ai-chip-%d-spam' % second), 'Spam 1')
        self.assertNotIn('ai-chip-%d-' % second, queue_row_html(html, first))

    def test_the_page_loads_the_chip_script(self):
        self.reported()
        html = self.page('/moderation')
        self.assertIn('moderation_scores.js', html)
        response = self.client_of('moderator').get(
            '/static/moderation_scores.js')
        self.assertEqual(response.status_code, 200)
        script = response.get_data(as_text=True)
        response.close()
        self.assertIn('aria-pressed', script)

    def test_a_non_moderator_still_gets_403(self):
        response = self.client_of('author').get('/moderation?sort=score')
        self.assertEqual(response.status_code, 403)


class PostPageCase(WebCase):
    def test_with_the_key_unset_the_page_says_not_scored(self):
        post_id = self.reported(body='plain body')
        self.scored(post_id, criteria_of(0, spam=scored(3)))
        html = self.page('/moderation/post/%d' % post_id)
        self.assertEqual(testid_text(html, 'ai-status-%d' % post_id),
                         'Not scored')
        self.assertNotIn('data-testid="ai-chip-', html)
        self.assertIn('data-testid="decision-form"', html)
        self.assertIn('data-testid="moderation-post-%d"' % post_id, html)

    def test_a_queued_post_says_queued_for_scoring(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported()
        html = self.page('/moderation/post/%d' % post_id)
        self.assertEqual(testid_text(html, 'ai-status-%d' % post_id),
                         'Queued for scoring')

    def test_a_scored_post_shows_the_suggestion_chips_and_rationales(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        body = 'buy cheap pills now'
        post_id = self.reported(body=body)
        self.scored(post_id, criteria_of(
            0, spam=scored(3, 'An advert.', [{'start': 0, 'end': 3}]),
            harassment=dropped()))
        html = self.page('/moderation/post/%d' % post_id)
        self.assertEqual(testid_text(html, 'ai-status-%d' % post_id),
                         'Suggestion: Remove')
        self.assertEqual(
            testid_text(html, 'ai-chip-%d-spam' % post_id), 'Spam 3')
        self.assertEqual(
            testid_text(html, 'ai-chip-%d-harassment' % post_id),
            'Harassment Not scored')
        self.assertIn('aria-pressed="false"', opening_tag(
            html, 'button', 'ai-chip-%d-spam' % post_id))
        self.assertEqual(
            testid_text(html, 'ai-evidence-%d-spam' % post_id), 'buy')
        self.assertEqual(
            testid_text(html, 'ai-rationale-%d-spam' % post_id), 'An advert.')
        self.assertEqual(plain_text(html, 'ai-text-%d' % post_id), body)
        self.assertIn('moderation_scores.js', html)

    def test_the_decision_form_still_records_a_decision(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported()
        row_id = self.scored(post_id, criteria_of(0, spam=scored(3)))
        response = self.client_of('moderator').post(
            '/moderation/post/%d' % post_id, data={'action': 'dismiss'})
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            decision = db.session.scalar(
                sa.select(Decision).where(Decision.post_id == post_id))
            self.assertEqual(decision.action, 'dismiss')
            self.assertEqual(decision.ai_score_id, row_id)
            self.assertEqual(decision.ai_suggestion, 'remove')
            self.assertIs(decision.ai_agreed, False)


class QueueApiCase(WebCase):
    def queue(self, query='', user='moderator'):
        return self.api('/api/moderation/queue' + query, user)

    def test_every_item_has_the_ai_view(self):
        post_id = self.reported()
        item, = self.queue().get_json()['items']
        self.assertEqual(item['post_id'], post_id)
        self.assertEqual(set(item['ai']), VIEW_KEYS)
        self.assertEqual(item['ai']['status'], 'not_scored')
        self.assertEqual(set(item['ai']['criteria']), set(rules.CRITERIA))

    def test_the_old_fields_are_all_still_there(self):
        self.reported()
        item, = self.queue().get_json()['items']
        self.assertEqual(set(item), {
            'post_id', 'body', 'author', 'moderation_status',
            'report_count', 'reasons', 'oldest_report_at', 'age_hours',
            'overdue', 'escalated', 'ai'})

    def test_a_scored_item_carries_the_score_view(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported()
        self.scored(post_id, criteria_of(
            0, spam=scored(3, 'An advert.', [{'start': 0, 'end': 4}]),
            harassment=dropped()))
        item, = self.queue().get_json()['items']
        ai = item['ai']
        self.assertEqual(ai['status'], 'scored')
        self.assertEqual(ai['suggestion'], 'remove')
        self.assertEqual(ai['max_score'], 3)
        self.assertEqual(ai['rubric_version'], 1)
        self.assertEqual(ai['criteria']['spam'], {
            'status': 'scored', 'score': 3, 'rationale': 'An advert.',
            'evidence': [{'start': 0, 'end': 4}], 'reason': None})
        self.assertEqual(ai['criteria']['harassment']['status'], 'not_scored')
        self.assertEqual(ai['criteria']['harassment']['reason'],
                         'bad_evidence')

    def test_age_is_the_default_and_sort_age_is_the_same(self):
        newer = self.reported(hours_old=1)
        older = self.reported(hours_old=9)
        for query in ('', '?sort=age'):
            with self.subTest(query=query):
                ids = [item['post_id'] for item in
                       self.queue(query).get_json()['items']]
                self.assertEqual(ids, [older, newer])

    def test_sort_score_orders_the_items(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        low = self.reported(hours_old=10)
        self.scored(low, criteria_of(1))
        high = self.reported(hours_old=5)
        self.scored(high, criteria_of(0, spam=scored(3)))
        middle = self.reported(hours_old=1)
        self.scored(middle, criteria_of(0, harassment=scored(2)))
        unscored = self.reported(hours_old=50)
        ids = [item['post_id'] for item in
               self.queue('?sort=score').get_json()['items']]
        self.assertEqual(ids, [high, middle, low, unscored])

    def test_sort_score_is_applied_before_paging(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        low = self.reported(hours_old=10)
        self.scored(low, criteria_of(1))
        high = self.reported(hours_old=5)
        self.scored(high, criteria_of(0, spam=scored(3)))
        middle = self.reported(hours_old=1)
        self.scored(middle, criteria_of(0, harassment=scored(2)))
        seen = []
        for page in (1, 2, 3):
            body = self.queue('?sort=score&per_page=1&page=%d' % page
                              ).get_json()
            self.assertEqual(body['_meta']['total_items'], 3)
            seen.extend(item['post_id'] for item in body['items'])
            if page < 3:
                self.assertIn('sort=score', body['_links']['next'])
        self.assertEqual(seen, [high, middle, low])

    def test_the_default_links_do_not_name_a_sort(self):
        self.reported()
        self.reported()
        body = self.queue('?per_page=1').get_json()
        self.assertNotIn('sort', body['_links']['self'])
        self.assertNotIn('sort', body['_links']['next'])

    def test_an_unknown_sort_is_a_400(self):
        self.reported()
        for query in ('?sort=bogus', '?sort=', '?sort=Score',
                      '?sort=age,score'):
            with self.subTest(query=query):
                response = self.queue(query)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()['error'], 'Bad Request')

    def test_a_non_moderator_gets_403_whatever_the_sort(self):
        for query in ('', '?sort=score', '?sort=bogus'):
            with self.subTest(query=query):
                self.assertEqual(self.queue(query, 'author').status_code, 403)

    def test_without_a_token_it_is_401(self):
        self.assertEqual(self.queue(user=None).status_code, 401)


class ScoreApiCase(WebCase):
    def score(self, post_id, user='moderator'):
        return self.api('/api/moderation/scores/%s' % post_id, user)

    def test_a_scored_post_answers_with_the_score_view(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported()
        self.scored(post_id, criteria_of(
            0, harassment=scored(2, 'Rude.', [{'start': 1, 'end': 3}])))
        response = self.score(post_id)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(set(body), VIEW_KEYS | {'post_id'})
        self.assertEqual(body['post_id'], post_id)
        self.assertEqual(body['status'], 'scored')
        self.assertEqual(body['suggestion'], 'warn')
        self.assertEqual(body['max_score'], 2)
        self.assertEqual(body['prompt_version'], rules.PROMPT_VERSION)
        self.assertTrue(body['scored_at'].endswith('+00:00'))
        self.assertEqual(body['criteria']['harassment']['rationale'], 'Rude.')
        self.assertEqual(body['criteria']['harassment']['evidence'],
                         [{'start': 1, 'end': 3}])
        self.assertEqual(body['criteria']['spam']['score'], 0)

    def test_a_queued_post_answers_queued(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported()
        self.scored(post_id, status='queued')
        for target in (post_id, self.reported()):
            with self.subTest(post=target):
                body = self.score(target).get_json()
                self.assertEqual(body['status'], 'queued')
                self.assertEqual(body['post_id'], target)
                self.assertIsNone(body['suggestion'])
                self.assertIsNone(body['scored_at'])

    def test_with_the_key_unset_it_answers_not_scored(self):
        post_id = self.reported()
        self.scored(post_id, criteria_of(0, spam=scored(3)))
        response = self.score(post_id)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body['status'], 'not_scored')
        self.assertIsNone(body['suggestion'])
        self.assertIsNone(body['max_score'])
        for criterion in body['criteria'].values():
            self.assertEqual(criterion['status'], 'not_scored')
            self.assertIsNone(criterion['score'])

    def test_an_unknown_post_is_404(self):
        for post_id in (999999, 0, 2 ** 63, 2 ** 63 - 1):
            with self.subTest(post=post_id):
                self.assertEqual(self.score(post_id).status_code, 404)

    def test_an_admin_may_read_it(self):
        post_id = self.reported()
        self.assertEqual(self.score(post_id, 'admin').status_code, 200)

    def test_a_moderator_may_not_read_the_score_of_their_own_post(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported(author='moderator')
        self.scored(post_id, criteria_of(0, spam=scored(3)))
        response = self.score(post_id)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('criteria', response.get_json())

    def test_an_admin_may_not_read_the_score_of_their_own_post(self):
        post_id = self.reported(author='admin')
        self.assertEqual(self.score(post_id, 'admin').status_code, 403)

    def test_an_escalated_post_is_for_an_admin_only(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY
        post_id = self.reported(escalated=True)
        self.scored(post_id, criteria_of(0, spam=scored(3)))
        response = self.score(post_id)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('criteria', response.get_json())
        response = self.score(post_id, 'admin')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['suggestion'], 'remove')

    def test_it_answers_as_the_decision_page_does(self):
        posts = {
            'plain': self.reported(),
            'moderators': self.reported(author='moderator'),
            'admins': self.reported(author='admin'),
            'escalated': self.reported(escalated=True)}
        for user in ('moderator', 'admin'):
            for name, post_id in posts.items():
                with self.subTest(user=user, post=name):
                    page = self.client_of(user).get(
                        '/moderation/post/%d' % post_id)
                    self.assertEqual(self.score(post_id, user).status_code,
                                     page.status_code)

    def test_it_refuses_what_the_queue_hides_and_reads_what_it_lists(self):
        listed = self.reported()
        own = self.reported(author='moderator')
        escalated = self.reported(escalated=True)
        for user, shown in (('moderator', {listed}),
                            ('admin', {listed, own, escalated})):
            items = self.api('/api/moderation/queue', user).get_json()['items']
            self.assertEqual({item['post_id'] for item in items}, shown)
            for post_id in (listed, own, escalated):
                with self.subTest(user=user, post=post_id):
                    self.assertEqual(
                        self.score(post_id, user).status_code,
                        200 if post_id in shown else 403)

    def test_a_non_moderator_gets_403(self):
        post_id = self.reported()
        for user in ('author', 'other'):
            with self.subTest(user=user):
                self.assertEqual(self.score(post_id, user).status_code, 403)

    def test_a_non_moderator_cannot_tell_a_missing_post_from_a_real_one(self):
        self.assertEqual(self.score(999999, 'author').status_code, 403)

    def test_without_a_token_it_is_401(self):
        post_id = self.reported()
        self.assertEqual(self.score(post_id, None).status_code, 401)


if __name__ == '__main__':
    unittest.main(verbosity=2)
