#!/usr/bin/env python
from datetime import date, datetime
import importlib
import json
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
from app.models import (
    User, Post, Decision, AuditLog, RubricVersion, ModerationScore,
    RescoreBatch, AiCallLog, AiUsage)
from app.moderation import ModerationError, rubric, rules, scores, utcnow
from config import Config

MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations')
EVENTS_HEAD = 'c2f6a9d83e15'
DM_HEAD = 'e8a4d1f6b392'
AI_HEAD = 'f3b8c2e47a19'
FEED_HEAD = 'a5c9e2b73d18'
CREATOR_HEAD = 'b6d1f3a89c24'
NEW_TABLES = ('rubric_version', 'moderation_score', 'rescore_batch',
              'ai_call_log', 'ai_usage')
DECISION_COLUMNS = ('ai_score_id', 'ai_suggestion', 'ai_agreed')
FAKE_KEY = 'test-key'
NOW_TEXT = '2026-12-06 10:30:15.000000'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def scored(score, rationale='the reason', evidence=None):
    return {'score': score, 'rationale': rationale,
            'evidence': evidence or [], 'dropped': None}


def dropped(score=None):
    return {'score': score, 'rationale': None, 'evidence': [],
            'dropped': 'bad_evidence'}


def criteria_of(**entries):
    return {name: entries[name] for name in rules.CRITERIA if name in entries}


class AiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = User(username='alice', email='alice@example.com')
        self.bob = User(username='bob', email='bob@example.com')
        self.carol = User(username='carol', email='carol@example.com',
                          is_admin=True)
        self.post = Post(body='hello', author=self.alice)
        db.session.add_all([self.alice, self.bob, self.carol, self.post])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def key_set(self):
        self.app.config['GEMINI_API_KEY'] = FAKE_KEY

    def add_version(self, number):
        version = db.session.get(RubricVersion, number)
        if version is None:
            version = RubricVersion(
                id=number, criteria_json=json.dumps(rules.DEFAULT_CRITERIA))
            db.session.add(version)
            db.session.commit()
        return version

    def add_score(self, post=None, version=1, criteria=None, **fields):
        self.add_version(version)
        fields.setdefault('prompt_version', rules.PROMPT_VERSION)
        fields.setdefault('source', 'live')
        row = ModerationScore(
            post=post or self.post, rubric_version_id=version,
            criteria_json=None if criteria is None else json.dumps(criteria),
            **fields)
        db.session.add(row)
        db.session.commit()
        return row

    def audit_rows(self):
        return db.session.scalars(sa.select(AuditLog)).all()

    def rubric_ids(self):
        return list(db.session.scalars(
            sa.select(RubricVersion.id).order_by(RubricVersion.id)))


class ConstantsCase(AiCase):
    def test_the_criteria_and_limits_are_the_ones_of_the_spec(self):
        self.assertEqual(
            rules.CRITERIA,
            ('spam', 'harassment', 'false_information', 'adult_content'))
        self.assertEqual(rules.SCORE_MAX, 3)
        self.assertEqual(rules.RATIONALE_MAX, 200)
        self.assertEqual(rules.DESCRIPTION_MAX, 500)
        self.assertEqual(rules.RESCORE_LIMIT_MAX, 500)
        self.assertEqual(rules.RETRY_DELAYS_MINUTES, (1, 5, 15))
        self.assertEqual(rules.LEASE_MINUTES, 5)
        self.assertEqual(rules.PROMPT_VERSION, 'p1')

    def test_every_criterion_has_a_label_and_a_default_description(self):
        self.assertEqual(set(rules.CRITERION_LABELS), set(rules.CRITERIA))
        self.assertEqual(set(rules.DEFAULT_CRITERIA), set(rules.CRITERIA))
        with self.app.test_request_context():
            self.assertEqual(
                [str(rules.CRITERION_LABELS[name]) for name in rules.CRITERIA],
                ['Spam', 'Harassment', 'False information', 'Adult content'])
        for name, text in rules.DEFAULT_CRITERIA.items():
            with self.subTest(criterion=name):
                self.assertTrue(text.strip())
                self.assertLessEqual(len(text), rules.DESCRIPTION_MAX)
                for level in '0123':
                    self.assertIn(level, text)

    def test_the_new_audit_actions_are_added_once_and_the_old_ones_stay(self):
        for action in ('rubric_published', 'rescore_started',
                       'rescore_paused', 'rescore_resumed'):
            with self.subTest(action=action):
                self.assertEqual(rules.AUDIT_ACTIONS.count(action), 1)
        self.assertEqual(len(set(rules.AUDIT_ACTIONS)),
                         len(rules.AUDIT_ACTIONS))
        for action in ('report_filed', 'message_report_filed'):
            self.assertIn(action, rules.AUDIT_ACTIONS)
        for action in rules.AUDIT_ACTIONS:
            self.assertLessEqual(len(action), 32)


class ModelCase(AiCase):
    def test_a_second_row_for_a_post_and_version_is_refused(self):
        self.add_score()
        db.session.add(ModerationScore(
            post=self.post, rubric_version_id=1, prompt_version='p1',
            source='rescore'))
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_another_version_or_another_post_is_allowed(self):
        other = Post(body='second', author=self.alice)
        db.session.add(other)
        db.session.commit()
        self.add_score()
        self.add_score(version=2)
        self.add_score(post=other)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count(ModerationScore.id))), 3)

    def test_a_new_score_starts_queued_with_nothing_scored(self):
        row = self.add_score()
        self.assertEqual(row.status, 'queued')
        self.assertEqual(row.attempts, 0)
        self.assertEqual(row.dropped_count, 0)
        for name in ('next_attempt_at', 'lease_until', 'suggestion',
                     'max_score', 'criteria_json', 'scored_at', 'batch_id'):
            with self.subTest(column=name):
                self.assertIsNone(getattr(row, name))
        self.assertIsInstance(row.created_at, datetime)
        self.assertEqual(row.criteria, {})
        self.assertIs(row.post, self.post)
        self.assertEqual(row.rubric_version.id, 1)
        self.assertIsNone(row.batch)

    def test_criteria_reads_the_json_back_as_a_dict(self):
        entries = criteria_of(spam=scored(2, evidence=[{'start': 0, 'end': 3}]),
                              harassment=dropped())
        row = self.add_score(criteria=entries)
        self.assertEqual(row.criteria, entries)

    def test_a_rubric_version_keeps_its_number_and_its_descriptions(self):
        version = RubricVersion(id=7, created_by=self.carol,
                                criteria_json=json.dumps({'spam': 'text'}))
        db.session.add(version)
        db.session.commit()
        self.assertEqual(version.id, 7)
        self.assertEqual(version.criteria, {'spam': 'text'})
        self.assertIs(version.created_by, self.carol)
        self.assertIsInstance(version.created_at, datetime)

    def test_a_rescore_batch_starts_running(self):
        self.add_version(1)
        batch = RescoreBatch(rubric_version_id=1, requested_limit=50,
                             created_by=self.carol)
        db.session.add(batch)
        db.session.commit()
        self.assertEqual(batch.status, 'running')
        self.assertEqual((batch.total, batch.skipped), (0, 0))
        self.assertIsInstance(batch.updated_at, datetime)
        row = self.add_score(batch_id=batch.id, source='rescore')
        self.assertIs(row.batch, batch)

    def test_the_call_log_holds_counts_and_codes_but_no_text(self):
        columns = AiCallLog.__table__.columns
        self.assertEqual(
            set(columns.keys()),
            {'id', 'created_at', 'kind', 'score_id', 'post_id',
             'rubric_version_id', 'prompt_version', 'duration_ms',
             'prompt_tokens', 'output_tokens', 'http_status', 'outcome'})
        for column in columns:
            self.assertNotIsInstance(column.type, sa.Text)
        row = AiCallLog(kind='score', score_id=1, post_id=1,
                        rubric_version_id=1, prompt_version='p1',
                        duration_ms=120, outcome='ok')
        db.session.add(row)
        db.session.commit()
        self.assertIsNone(row.prompt_tokens)
        self.assertIsNone(row.output_tokens)
        self.assertIsNone(row.http_status)

    def test_the_usage_row_is_keyed_by_the_day(self):
        day = date(2026, 12, 6)
        db.session.add(AiUsage(day=day))
        db.session.commit()
        usage = db.session.get(AiUsage, day)
        self.assertEqual(usage.calls, 0)
        with self.assertRaises(IntegrityError):
            db.session.execute(sa.insert(AiUsage).values(day=day))
        db.session.rollback()

    def test_a_decision_can_remember_the_score_it_followed(self):
        row = self.add_score(status='scored', suggestion='remove')
        quiet = Decision(post=self.post, moderator=self.carol,
                         action='dismiss')
        db.session.add(quiet)
        db.session.commit()
        self.assertIsNone(quiet.ai_score_id)
        self.assertIsNone(quiet.ai_suggestion)
        self.assertIsNone(quiet.ai_agreed)
        self.assertIsNone(quiet.ai_score)
        followed = Decision(post=self.post, moderator=self.carol,
                            action='remove', ai_score=row,
                            ai_suggestion='remove', ai_agreed=True)
        db.session.add(followed)
        db.session.commit()
        self.assertEqual(followed.ai_score_id, row.id)
        self.assertIs(followed.ai_score, row)
        self.assertIs(followed.ai_agreed, True)


class ConfigCase(unittest.TestCase):
    KEYS = ('AI_DAILY_CALL_CAP', 'AI_SCORING_SECONDS', 'AI_SCORING_TICK_LIMIT')

    def setUp(self):
        self.addCleanup(importlib.reload, config)

    def reloaded(self, **values):
        with mock.patch.dict(os.environ):
            for key in self.KEYS:
                os.environ.pop(key, None)
            os.environ.update(values)
            return importlib.reload(config).Config

    def test_the_limits_have_their_defaults(self):
        loaded = self.reloaded()
        self.assertEqual(loaded.AI_DAILY_CALL_CAP, 300)
        self.assertEqual(loaded.AI_SCORING_SECONDS, 60)
        self.assertEqual(loaded.AI_SCORING_TICK_LIMIT, 10)

    def test_empty_values_fall_back_to_the_defaults(self):
        loaded = self.reloaded(AI_DAILY_CALL_CAP='', AI_SCORING_SECONDS='',
                               AI_SCORING_TICK_LIMIT='')
        self.assertEqual(loaded.AI_DAILY_CALL_CAP, 300)
        self.assertEqual(loaded.AI_SCORING_SECONDS, 60)
        self.assertEqual(loaded.AI_SCORING_TICK_LIMIT, 10)

    def test_the_limits_read_the_environment_as_integers(self):
        loaded = self.reloaded(AI_DAILY_CALL_CAP='25', AI_SCORING_SECONDS='5',
                               AI_SCORING_TICK_LIMIT='2')
        self.assertEqual(loaded.AI_DAILY_CALL_CAP, 25)
        self.assertEqual(loaded.AI_SCORING_SECONDS, 5)
        self.assertEqual(loaded.AI_SCORING_TICK_LIMIT, 2)


class CurrentRubricCase(AiCase):
    def test_the_first_call_creates_version_one_from_the_defaults(self):
        self.assertEqual(self.rubric_ids(), [])
        current = rubric.current_rubric()
        self.assertEqual(current.id, 1)
        self.assertEqual(current.criteria, rules.DEFAULT_CRITERIA)
        self.assertIsNone(current.created_by_id)
        self.assertEqual(self.rubric_ids(), [1])

    def test_two_callers_get_one_version(self):
        first = rubric.current_rubric()
        second = rubric.current_rubric()
        self.assertEqual((first.id, second.id), (1, 1))
        self.assertEqual(self.rubric_ids(), [1])

    def test_the_highest_version_is_the_current_one(self):
        self.add_version(1)
        self.add_version(3)
        self.add_version(2)
        self.assertEqual(rubric.current_rubric().id, 3)

    def test_a_caller_that_loses_the_race_reads_the_version_that_won(self):
        winner = {name: 'written by the winner' for name in rules.CRITERIA}
        db.session.execute(sa.insert(RubricVersion).values(
            id=1, created_at=utcnow(), criteria_json=json.dumps(winner)))
        db.session.commit()
        real = rubric.latest_version
        calls = []

        def looks_empty_once():
            calls.append(1)
            return None if len(calls) == 1 else real()

        with mock.patch.object(rubric, 'latest_version', looks_empty_once):
            current = rubric.current_rubric()
        self.assertEqual(len(calls), 2)
        self.assertEqual(current.id, 1)
        self.assertEqual(current.criteria, winner)
        self.assertEqual(self.rubric_ids(), [1])

    def test_a_failed_insert_that_leaves_the_table_empty_is_raised(self):
        with mock.patch.object(rubric, 'latest_version', return_value=None), \
                mock.patch.object(db.session, 'commit',
                                  side_effect=IntegrityError('x', {}, None)):
            with self.assertRaises(IntegrityError):
                rubric.current_rubric()


class PublishRubricCase(AiCase):
    def assert_refused(self, status, admin, descriptions):
        with self.assertRaises(ModerationError) as caught:
            rubric.publish_rubric(admin, descriptions)
        self.assertEqual(caught.exception.status, status)
        self.assertEqual(self.audit_rows(), [])
        self.assertLessEqual(len(self.rubric_ids()), 1)

    def test_only_an_admin_can_publish(self):
        for who in (self.alice, self.bob, None):
            with self.subTest(who=who):
                self.assert_refused(403, who, {'spam': 'new text'})

    def test_a_moderator_is_not_an_admin(self):
        self.bob.is_moderator = True
        db.session.commit()
        self.assert_refused(403, self.bob, {'spam': 'new text'})

    def test_descriptions_must_be_a_dict(self):
        for value in (None, 'spam', ['spam'], 5, ('spam', 'text')):
            with self.subTest(value=value):
                self.assert_refused(400, self.carol, value)

    def test_an_unknown_key_is_a_400_even_next_to_a_good_one(self):
        self.assert_refused(400, self.carol, {'bullying': 'text'})
        self.assert_refused(400, self.carol,
                            {'spam': 'new text', 'bullying': 'text'})
        self.assert_refused(400, self.carol, {1: 'text'})

    def test_a_blank_or_non_text_description_is_a_400(self):
        for value in ('', '   ', '\n\t', None, 5, ['text']):
            with self.subTest(value=value):
                self.assert_refused(400, self.carol, {'spam': value})

    def test_one_bad_description_stops_the_good_ones_too(self):
        self.assert_refused(400, self.carol,
                            {'spam': 'new text', 'harassment': ' '})

    def test_an_over_long_description_is_a_400(self):
        too_long = 'a' * (rules.DESCRIPTION_MAX + 1)
        self.assert_refused(400, self.carol, {'spam': too_long})

    def test_the_limit_counts_the_stripped_text(self):
        text = 'a' * rules.DESCRIPTION_MAX
        version, created = rubric.publish_rubric(
            self.carol, {'spam': '  ' + text + '\n'})
        self.assertTrue(created)
        self.assertEqual(version.criteria['spam'], text)

    def test_a_subset_is_merged_over_the_current_descriptions(self):
        version, created = rubric.publish_rubric(
            self.carol, {'spam': '  Only ads.  '})
        self.assertTrue(created)
        self.assertEqual(version.id, 2)
        self.assertEqual(version.created_by_id, self.carol.id)
        expected = dict(rules.DEFAULT_CRITERIA, spam='Only ads.')
        self.assertEqual(version.criteria, expected)
        self.assertEqual(rubric.current_rubric().id, 2)
        self.assertEqual(rubric.get_version(1).criteria,
                         rules.DEFAULT_CRITERIA)

    def test_a_change_writes_one_audit_row(self):
        version, _ = rubric.publish_rubric(self.carol, {'spam': 'Only ads.'})
        rows = self.audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].action, 'rubric_published')
        self.assertEqual(rows[0].actor_id, self.carol.id)
        self.assertEqual(json.loads(rows[0].detail_json),
                         {'version': version.id})

    def test_identical_text_creates_no_version_and_no_audit_row(self):
        current = rubric.current_rubric()
        for descriptions in (
                {}, dict(rules.DEFAULT_CRITERIA),
                {'spam': '  ' + rules.DEFAULT_CRITERIA['spam'] + '  '}):
            with self.subTest(descriptions=descriptions):
                version, created = rubric.publish_rubric(
                    self.carol, descriptions)
                self.assertFalse(created)
                self.assertEqual(version.id, current.id)
        self.assertEqual(self.rubric_ids(), [1])
        self.assertEqual(self.audit_rows(), [])

    def test_identical_text_on_the_first_call_still_answers_version_one(self):
        version, created = rubric.publish_rubric(
            self.carol, {'harassment': rules.DEFAULT_CRITERIA['harassment']})
        self.assertEqual((version.id, created), (1, False))
        self.assertEqual(self.audit_rows(), [])

    def test_publishing_the_same_change_twice_makes_one_version(self):
        first, created_first = rubric.publish_rubric(
            self.carol, {'spam': 'Only ads.'})
        second, created_second = rubric.publish_rubric(
            self.carol, {'spam': 'Only ads.'})
        self.assertEqual((created_first, created_second), (True, False))
        self.assertEqual(second.id, first.id)
        self.assertEqual(self.rubric_ids(), [1, 2])
        self.assertEqual(len(self.audit_rows()), 1)

    def test_each_further_change_is_the_next_number(self):
        rubric.publish_rubric(self.carol, {'spam': 'one'})
        rubric.publish_rubric(self.carol, {'harassment': 'two'})
        version, created = rubric.publish_rubric(
            self.carol, {'spam': 'three', 'adult_content': 'four'})
        self.assertEqual((version.id, created), (3, True))
        self.assertEqual(version.criteria['harassment'], 'two')
        self.assertEqual(version.criteria['spam'], 'three')
        self.assertEqual(len(self.audit_rows()), 3)

    def test_a_peer_publishing_first_is_a_409_and_writes_nothing(self):
        stale = rubric.current_rubric()
        db.session.execute(sa.insert(RubricVersion).values(
            id=2, created_at=utcnow(), criteria_json='{}'))
        db.session.commit()
        with mock.patch.object(rubric, 'current_rubric', return_value=stale):
            with self.assertRaises(ModerationError) as caught:
                rubric.publish_rubric(self.carol, {'spam': 'Only ads.'})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.audit_rows(), [])
        self.assertEqual(self.rubric_ids(), [1, 2])


class RubricHistoryCase(AiCase):
    def test_history_is_empty_before_any_version(self):
        self.assertEqual(rubric.rubric_history(), [])

    def test_history_lists_the_newest_version_first(self):
        rubric.publish_rubric(self.carol, {'spam': 'one'})
        rubric.publish_rubric(self.carol, {'spam': 'two'})
        self.assertEqual([v.id for v in rubric.rubric_history()], [3, 2, 1])

    def test_get_version_answers_the_row_or_none(self):
        rubric.publish_rubric(self.carol, {'spam': 'one'})
        self.assertEqual(rubric.get_version(2).criteria['spam'], 'one')
        for number in (3, 0, -1, 2 ** 31, 2 ** 63, 10 ** 30, '1', None, 1.5):
            with self.subTest(number=number):
                self.assertIsNone(rubric.get_version(number))


class SuggestionCase(unittest.TestCase):
    def test_a_criterion_maps_to_an_action(self):
        self.assertEqual(scores.criterion_action(3), 'remove')
        self.assertEqual(scores.criterion_action(2), 'warn')
        self.assertEqual(scores.criterion_action(1), 'dismiss')
        self.assertEqual(scores.criterion_action(0), 'dismiss')
        self.assertIsNone(scores.criterion_action(None))
        self.assertIsNone(scores.criterion_action(4))
        self.assertIsNone(scores.criterion_action(-1))

    def test_a_value_that_is_not_an_integer_has_no_action(self):
        for value in (True, False, 3.0, 2.0, '3', [3], {}):
            with self.subTest(value=value):
                self.assertIsNone(scores.criterion_action(value))

    def test_a_three_anywhere_is_remove_even_with_dropped_criteria(self):
        for entries in (
                criteria_of(spam=scored(3), harassment=scored(0),
                            false_information=scored(1),
                            adult_content=scored(2)),
                criteria_of(spam=dropped(), harassment=dropped(),
                            false_information=dropped(),
                            adult_content=scored(3)),
                criteria_of(spam=dropped(), harassment=scored(3)),
                criteria_of(spam=scored(2), harassment=scored(3),
                            false_information=dropped(),
                            adult_content=dropped())):
            with self.subTest(entries=entries):
                self.assertEqual(scores.overall_suggestion(entries), 'remove')

    def test_a_two_with_no_three_is_warn(self):
        for entries in (
                criteria_of(spam=scored(2), harassment=scored(0),
                            false_information=scored(1),
                            adult_content=scored(0)),
                criteria_of(spam=dropped(), harassment=dropped(),
                            false_information=scored(2),
                            adult_content=dropped()),
                criteria_of(spam=scored(2), harassment=scored(1))):
            with self.subTest(entries=entries):
                self.assertEqual(scores.overall_suggestion(entries), 'warn')

    def test_all_four_scored_at_most_one_is_dismiss(self):
        for top in (0, 1):
            with self.subTest(top=top):
                entries = criteria_of(
                    spam=scored(top), harassment=scored(0),
                    false_information=scored(1), adult_content=scored(0))
                self.assertEqual(scores.overall_suggestion(entries),
                                 'dismiss')

    def test_a_dropped_criterion_blocks_dismiss(self):
        entries = criteria_of(spam=scored(0), harassment=scored(1),
                              false_information=scored(0),
                              adult_content=dropped())
        self.assertIsNone(scores.overall_suggestion(entries))

    def test_nothing_scored_is_no_suggestion(self):
        everything_dropped = criteria_of(
            spam=dropped(), harassment=dropped(), false_information=dropped(),
            adult_content=dropped())
        self.assertIsNone(scores.overall_suggestion(everything_dropped))
        self.assertIsNone(scores.overall_suggestion({}))
        unscored = {name: {'score': None, 'rationale': None, 'evidence': [],
                           'dropped': None} for name in rules.CRITERIA}
        self.assertIsNone(scores.overall_suggestion(unscored))

    def test_a_dropped_criterion_never_counts_even_if_it_kept_a_score(self):
        entries = criteria_of(spam=dropped(3), harassment=scored(0),
                              false_information=scored(0),
                              adult_content=scored(0))
        self.assertIsNone(scores.overall_suggestion(entries))
        entries['spam'] = dropped(2)
        self.assertIsNone(scores.overall_suggestion(entries))

    def test_a_missing_criterion_counts_as_not_scored(self):
        entries = criteria_of(spam=scored(0), harassment=scored(0),
                              false_information=scored(0))
        self.assertIsNone(scores.overall_suggestion(entries))

    def test_a_score_that_is_not_an_integer_never_counts(self):
        for bad in ('3', 3.0, True, None):
            with self.subTest(bad=bad):
                entries = criteria_of(
                    spam={'score': bad, 'dropped': None},
                    harassment=scored(0), false_information=scored(0),
                    adult_content=scored(0))
                self.assertIsNone(scores.overall_suggestion(entries))


class ScoringEnabledCase(AiCase):
    def test_only_a_non_empty_key_turns_scoring_on(self):
        for value, enabled in ((None, False), ('', False), ('   ', False),
                               ('\n', False), (FAKE_KEY, True),
                               ('  ' + FAKE_KEY + ' ', True)):
            with self.subTest(value=value):
                self.app.config['GEMINI_API_KEY'] = value
                self.assertIs(scores.scoring_enabled(), enabled)

    def test_a_missing_setting_counts_as_unset(self):
        self.app.config.pop('GEMINI_API_KEY', None)
        self.assertIs(scores.scoring_enabled(), False)


class ScoreLookupCase(AiCase):
    def setUp(self):
        super().setUp()
        self.second = Post(body='second', author=self.alice)
        self.third = Post(body='third', author=self.bob)
        db.session.add_all([self.second, self.third])
        db.session.commit()

    def test_a_post_with_no_row_has_no_score(self):
        self.assertIsNone(scores.score_for_post(self.post.id))
        self.assertIsNone(scores.score_for_post(999999))

    def test_the_row_of_the_highest_version_wins(self):
        self.add_score(version=1)
        newest = self.add_score(version=3)
        self.add_score(version=2)
        self.assertIs(scores.score_for_post(self.post.id), newest)

    def test_scores_for_posts_maps_each_post_to_its_newest_row(self):
        self.add_score(version=1)
        newest = self.add_score(version=2)
        other = self.add_score(post=self.second, version=1)
        found = scores.scores_for_posts(
            [self.post.id, self.second.id, self.third.id])
        self.assertEqual(found, {self.post.id: newest,
                                 self.second.id: other})

    def test_scores_for_posts_takes_any_iterable_and_repeated_ids(self):
        row = self.add_score()
        found = scores.scores_for_posts(
            iter([self.post.id, self.post.id, self.third.id]))
        self.assertEqual(found, {self.post.id: row})

    def test_scores_for_posts_with_no_ids_is_empty(self):
        self.add_score()
        self.assertEqual(scores.scores_for_posts([]), {})

    def test_scores_for_posts_is_one_query(self):
        self.add_score(version=1)
        self.add_score(version=2)
        self.add_score(post=self.second, version=1)
        self.add_score(post=self.third, version=1)
        post_ids = [self.post.id, self.second.id, self.third.id]
        db.session.expire_all()
        statements = []

        def count(conn, cursor, statement, *args):
            statements.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', count)
        try:
            found = scores.scores_for_posts(post_ids)
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', count)
        self.assertEqual(len(found), 3)
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].lstrip().upper().startswith('SELECT'))

    def test_no_ids_is_no_query(self):
        statements = []

        def count(conn, cursor, statement, *args):
            statements.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', count)
        try:
            scores.scores_for_posts([])
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', count)
        self.assertEqual(statements, [])


class ScoreViewCase(AiCase):
    SCORED_AT = datetime(2026, 12, 6, 10, 30, 15)

    def unscored_criteria(self):
        return {name: {'status': 'not_scored', 'score': None,
                       'rationale': None, 'evidence': [], 'reason': None}
                for name in rules.CRITERIA}

    def empty_view(self, status):
        return {'status': status, 'rubric_version': None,
                'prompt_version': None, 'scored_at': None,
                'suggestion': None, 'max_score': None,
                'criteria': self.unscored_criteria()}

    def scored_row(self, criteria, **fields):
        fields.setdefault('suggestion', scores.overall_suggestion(criteria))
        fields.setdefault('max_score', 3)
        return self.add_score(status='scored', criteria=criteria,
                              scored_at=self.SCORED_AT, **fields)

    def full_criteria(self):
        return criteria_of(
            spam=scored(0, 'No ads.'),
            harassment=scored(3, 'A threat.', [{'start': 4, 'end': 12}]),
            false_information=scored(1, 'Unchecked.'),
            adult_content=scored(2, 'Suggestive.', [{'start': 0, 'end': 2},
                                                    {'start': 5, 'end': 9}]))

    def partly_dropped_criteria(self):
        return criteria_of(
            spam=scored(2, 'Promotion.', [{'start': 1, 'end': 6}]),
            harassment=dropped(3), false_information=dropped(),
            adult_content=scored(0, 'None.'))

    def test_with_the_key_set_no_row_and_open_rows_are_queued(self):
        self.key_set()
        self.assertEqual(scores.score_view(None), self.empty_view('queued'))
        for status in ('queued', 'scoring'):
            with self.subTest(status=status):
                row = self.add_score(
                    post=Post(body=status, author=self.bob), status=status)
                self.assertEqual(scores.score_view(row),
                                 self.empty_view('queued'))

    def test_a_queued_row_shows_nothing_it_may_hold(self):
        self.key_set()
        row = self.add_score(status='queued', suggestion='remove',
                             max_score=3, scored_at=self.SCORED_AT,
                             criteria=self.full_criteria())
        self.assertEqual(scores.score_view(row), self.empty_view('queued'))

    def test_a_not_scored_row_is_not_scored(self):
        self.key_set()
        row = self.add_score(status='not_scored', attempts=3)
        self.assertEqual(scores.score_view(row),
                         self.empty_view('not_scored'))

    def test_a_scored_row_shows_every_criterion_with_its_score(self):
        self.key_set()
        row = self.scored_row(self.full_criteria())
        self.assertEqual(scores.score_view(row), {
            'status': 'scored',
            'rubric_version': 1,
            'prompt_version': 'p1',
            'scored_at': '2026-12-06T10:30:15+00:00',
            'suggestion': 'remove',
            'max_score': 3,
            'criteria': {
                'spam': {'status': 'scored', 'score': 0,
                         'rationale': 'No ads.', 'evidence': [],
                         'reason': None},
                'harassment': {'status': 'scored', 'score': 3,
                               'rationale': 'A threat.',
                               'evidence': [{'start': 4, 'end': 12}],
                               'reason': None},
                'false_information': {'status': 'scored', 'score': 1,
                                      'rationale': 'Unchecked.',
                                      'evidence': [], 'reason': None},
                'adult_content': {'status': 'scored', 'score': 2,
                                  'rationale': 'Suggestive.',
                                  'evidence': [{'start': 0, 'end': 2},
                                               {'start': 5, 'end': 9}],
                                  'reason': None},
            }})

    def test_the_view_holds_the_four_names_in_order(self):
        self.key_set()
        row = self.scored_row(criteria_of(spam=scored(0)),
                              suggestion=None, max_score=0)
        view = scores.score_view(row)
        self.assertEqual(list(view['criteria']), list(rules.CRITERIA))
        self.assertEqual(view['criteria']['spam']['status'], 'scored')
        for name in rules.CRITERIA[1:]:
            self.assertEqual(view['criteria'][name]['status'], 'not_scored')
            self.assertIsNone(view['criteria'][name]['score'])

    def test_a_dropped_criterion_is_never_shown_as_a_score(self):
        self.key_set()
        row = self.scored_row(self.partly_dropped_criteria())
        view = scores.score_view(row)
        self.assertEqual(view['status'], 'scored')
        self.assertEqual(view['suggestion'], 'warn')
        for name in ('harassment', 'false_information'):
            with self.subTest(criterion=name):
                self.assertEqual(
                    view['criteria'][name],
                    {'status': 'not_scored', 'score': None,
                     'rationale': None, 'evidence': [],
                     'reason': 'bad_evidence'})
        self.assertEqual(view['criteria']['spam'], {
            'status': 'scored', 'score': 2, 'rationale': 'Promotion.',
            'evidence': [{'start': 1, 'end': 6}], 'reason': None})
        self.assertEqual(view['criteria']['adult_content']['score'], 0)

    def test_a_dropped_criterion_loses_the_text_it_kept_in_storage(self):
        self.key_set()
        entry = dropped(3)
        entry['rationale'] = 'A rationale that was not backed by the post.'
        entry['evidence'] = [{'start': 0, 'end': 99}]
        row = self.scored_row(criteria_of(
            spam=entry, harassment=scored(0), false_information=scored(0),
            adult_content=scored(0)))
        shown = scores.score_view(row)['criteria']['spam']
        self.assertEqual(shown, {'status': 'not_scored', 'score': None,
                                 'rationale': None, 'evidence': [],
                                 'reason': 'bad_evidence'})

    def test_scored_at_is_a_timezone_aware_iso_string(self):
        self.key_set()
        row = self.scored_row(self.full_criteria())
        stamp = scores.score_view(row)['scored_at']
        parsed = datetime.fromisoformat(stamp)
        self.assertIsNotNone(parsed.utcoffset())
        self.assertEqual(parsed.utcoffset().total_seconds(), 0)

    def test_the_view_is_json_ready(self):
        self.key_set()
        row = self.scored_row(self.partly_dropped_criteria())
        view = scores.score_view(row)
        self.assertEqual(json.loads(json.dumps(view)), view)

    def test_with_the_key_unset_every_row_reads_as_not_scored(self):
        self.key_set()
        rows = [
            None,
            self.add_score(post=Post(body='a', author=self.bob),
                           status='queued'),
            self.add_score(post=Post(body='b', author=self.bob),
                           status='scoring'),
            self.add_score(post=Post(body='c', author=self.bob),
                           status='not_scored'),
            self.scored_row(self.full_criteria()),
            self.add_score(post=self.second_post(), version=2,
                           status='scored', suggestion='warn', max_score=2,
                           scored_at=self.SCORED_AT,
                           criteria=self.partly_dropped_criteria()),
        ]
        for unset in (None, '', '   '):
            self.app.config['GEMINI_API_KEY'] = unset
            for row in rows:
                with self.subTest(key=unset, status=getattr(row, 'status',
                                                            None)):
                    self.assertEqual(scores.score_view(row),
                                     self.empty_view('not_scored'))

    def second_post(self):
        post = Post(body='another', author=self.alice)
        db.session.add(post)
        db.session.commit()
        return post

    def test_a_blank_key_is_the_same_as_none(self):
        row = self.scored_row(self.full_criteria())
        self.app.config['GEMINI_API_KEY'] = ' '
        self.assertEqual(scores.score_view(row),
                         self.empty_view('not_scored'))
        self.key_set()
        self.assertEqual(scores.score_view(row)['status'], 'scored')

    def test_the_view_never_hands_out_the_row_criteria_object(self):
        self.key_set()
        row = self.scored_row(self.full_criteria())
        view = scores.score_view(row)
        view['criteria']['spam']['score'] = 3
        self.assertEqual(scores.score_view(row)['criteria']['spam']['score'],
                         0)


class WiringCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            for username, flags in (('alice', {}),
                                    ('mod', {'is_moderator': True}),
                                    ('carol', {'is_admin': True})):
                user = User(username=username,
                            email=username + '@example.com', **flags)
                user.set_password('cat')
                db.session.add(user)
            db.session.commit()
        self.anon_client = self.app.test_client()
        self.alice_client = self.sign_in('alice')
        self.mod_client = self.sign_in('mod')
        self.carol_client = self.sign_in('carol')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def test_the_stub_pages_answer_501_to_an_admin(self):
        self.assertEqual(self.carol_client.get('/admin/rubric').status_code,
                         501)
        self.assertEqual(self.carol_client.post('/admin/rubric').status_code,
                         501)
        self.assertEqual(
            self.carol_client.get('/admin/calibration').status_code, 501)

    def test_the_stub_pages_are_for_admins_only(self):
        for client in (self.alice_client, self.mod_client):
            for url in ('/admin/rubric', '/admin/calibration'):
                with self.subTest(url=url):
                    self.assertEqual(client.get(url).status_code, 403)
        for url in ('/admin/rubric', '/admin/calibration'):
            with self.subTest(url=url, who='anonymous'):
                response = self.anon_client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn('/auth/login', response.headers['Location'])

    def test_the_endpoints_are_named_for_the_later_cards(self):
        rules_by_endpoint = {rule.endpoint: rule
                             for rule in self.app.url_map.iter_rules()}
        self.assertEqual(rules_by_endpoint['main.ai_rubric'].rule,
                         '/admin/rubric')
        self.assertEqual(rules_by_endpoint['main.ai_rubric'].methods
                         & {'GET', 'POST'}, {'GET', 'POST'})
        self.assertEqual(rules_by_endpoint['main.ai_calibration'].rule,
                         '/admin/calibration')

    def test_an_admin_sees_the_two_links_after_the_existing_ones(self):
        response = self.carol_client.get('/explore')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        order = [html.index('data-testid="%s"' % name) for name in (
            'nav-events', 'nav-transparency', 'nav-moderation', 'nav-users',
            'nav-audit', 'nav-ai-rubric', 'nav-ai-calibration')]
        self.assertEqual(order, sorted(order))
        self.assertIn('href="/admin/rubric"', html)
        self.assertIn('href="/admin/calibration"', html)

    def test_nobody_else_sees_the_links(self):
        for client in (self.alice_client, self.mod_client):
            html = client.get('/explore').get_data(as_text=True)
            self.assertNotIn('nav-ai-rubric', html)
            self.assertNotIn('nav-ai-calibration', html)
        html = self.anon_client.get('/auth/login').get_data(as_text=True)
        self.assertNotIn('nav-ai-rubric', html)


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
            uniques = {name: {u['name']: u['column_names']
                              for u in inspector.get_unique_constraints(name)}
                       for name in tables}
            foreign_keys = {
                name: {f['name']: (f['constrained_columns'],
                                   f['referred_table'])
                       for f in inspector.get_foreign_keys(name)}
                for name in tables}
            return tables, columns, indexes, uniques, foreign_keys

    def test_there_is_a_single_head_on_top_of_the_direct_message_revision(
            self):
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
                         EVENTS_HEAD)

    def test_upgrade_creates_the_tables_columns_and_decision_columns(self):
        self.migrate_to(DM_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertNotIn(name, tables)
        for name in DECISION_COLUMNS:
            self.assertNotIn(name, columns['decision'])
        self.migrate_to(AI_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertIn(name, tables)
            self.assertEqual(set(columns[name]),
                             set(db.metadata.tables[name].columns.keys()),
                             name)
        for name in DECISION_COLUMNS:
            self.assertIn(name, columns['decision'])
            self.assertTrue(columns['decision'][name]['nullable'])

    def test_the_constraints_and_the_index_are_named(self):
        self.migrate_to(AI_HEAD)
        _, _, indexes, uniques, foreign_keys = self.inspect()
        self.assertEqual(
            uniques['moderation_score'],
            {'uq_moderation_score_post_id_rubric_version_id':
                 ['post_id', 'rubric_version_id']})
        self.assertEqual(
            indexes['moderation_score'],
            {'ix_moderation_score_status_next_attempt_at':
                 ['status', 'next_attempt_at']})
        self.assertEqual(foreign_keys['moderation_score'], {
            'fk_moderation_score_post_id_post': (['post_id'], 'post'),
            'fk_moderation_score_rubric_version_id_rubric_version':
                (['rubric_version_id'], 'rubric_version'),
            'fk_moderation_score_batch_id_rescore_batch':
                (['batch_id'], 'rescore_batch')})
        self.assertEqual(foreign_keys['rubric_version'], {
            'fk_rubric_version_created_by_id_user':
                (['created_by_id'], 'user')})
        self.assertEqual(foreign_keys['rescore_batch'], {
            'fk_rescore_batch_rubric_version_id_rubric_version':
                (['rubric_version_id'], 'rubric_version'),
            'fk_rescore_batch_created_by_id_user':
                (['created_by_id'], 'user')})
        self.assertEqual(
            foreign_keys['decision']['fk_decision_ai_score_id_moderation_score'],
            (['ai_score_id'], 'moderation_score'))

    def test_the_migrated_unique_constraint_refuses_a_second_row(self):
        self.migrate_to(AI_HEAD)
        insert = sa.text(
            'INSERT INTO moderation_score (post_id, rubric_version_id, '
            'prompt_version, source, created_at) VALUES '
            '(1, 1, \'p1\', \'live\', :now)')
        with self.app.app_context():
            db.engine.dispose()
            with db.engine.begin() as conn:
                conn.execute(insert, {'now': NOW_TEXT})
            with self.assertRaises(IntegrityError):
                with db.engine.begin() as conn:
                    conn.execute(insert, {'now': NOW_TEXT})

    def test_the_server_defaults_match_the_model(self):
        self.migrate_to(AI_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            with db.engine.begin() as conn:
                conn.execute(sa.text(
                    'INSERT INTO moderation_score (post_id, '
                    'rubric_version_id, prompt_version, source, created_at) '
                    'VALUES (1, 1, \'p1\', \'live\', :now)'),
                    {'now': NOW_TEXT})
                row = conn.execute(sa.text(
                    'SELECT status, attempts, dropped_count '
                    'FROM moderation_score')).one()
                conn.execute(sa.text('INSERT INTO ai_usage (day) '
                                     'VALUES (\'2026-12-06\')'))
                calls = conn.execute(sa.text(
                    'SELECT calls FROM ai_usage')).scalar_one()
        self.assertEqual(tuple(row), ('queued', 0, 0))
        self.assertEqual(calls, 0)

    def test_downgrade_drops_what_it_added_and_keeps_the_decisions(self):
        self.migrate_to(DM_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            with db.engine.begin() as conn:
                conn.execute(sa.text(
                    'INSERT INTO "user" (id, username, email) '
                    'VALUES (1, \'alice\', \'alice@example.com\')'))
                conn.execute(sa.text(
                    'INSERT INTO post (id, body, timestamp, user_id) '
                    'VALUES (1, \'hello\', :now, 1)'), {'now': NOW_TEXT})
                conn.execute(sa.text(
                    'INSERT INTO decision (id, post_id, moderator_id, '
                    'action, created_at) VALUES '
                    '(1, 1, 1, \'dismiss\', :now)'), {'now': NOW_TEXT})
        self.migrate_to(AI_HEAD)
        self.migrate_down_to(DM_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertNotIn(name, tables)
        for name in DECISION_COLUMNS:
            self.assertNotIn(name, columns['decision'])
        with self.app.app_context():
            db.engine.dispose()
            actions = list(db.session.scalars(
                sa.text('SELECT action FROM decision')))
        self.assertEqual(actions, ['dismiss'])

    def test_upgrade_after_a_downgrade_works_again(self):
        self.migrate_to(AI_HEAD)
        self.migrate_down_to(DM_HEAD)
        self.migrate_to(AI_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertIn(name, tables)
        for name in DECISION_COLUMNS:
            self.assertIn(name, columns['decision'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
