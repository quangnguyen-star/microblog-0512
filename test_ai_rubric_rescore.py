#!/usr/bin/env python
from datetime import datetime, timedelta
import json
import os
import re
import tempfile
import unittest
from unittest import mock
from markupsafe import escape
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    AuditLog, Decision, ModerationScore, Notice, Post, RescoreBatch, Report,
    RubricVersion, User, Warning as UserWarning)
from app.moderation import ModerationError, rescore, rules, utcnow
from app.moderation.rescore import (
    control_rescore, get_batch, pause_rescore, rescore_status, resume_rescore,
    start_rescore)
from app.moderation.rubric import current_rubric, publish_rubric
from config import Config

STATUS_KEYS = {'id', 'status', 'rubric_version', 'requested_limit', 'total',
               'skipped', 'done', 'failed', 'created_at'}
BAD_LIMITS = (0, -1, 501, 'x', None, True, 1.5, '5', [5])
NOT_OBJECTS = [{'json': ['pause']}, {'json': 'pause'}, {'json': 5},
               {'data': 'action=pause'}, {}]
NEW_SPAM = 'Strict about spam. 0 means none, 3 means a flood of adverts.'
BIG_BATCH_IDS = (2 ** 31, 2 ** 63 - 1, 2 ** 63)
LOCK_CODES = ('40P01', '55P03', '40001')
LOCK_MESSAGE = ('The re-score could not be started just now. Try again in '
                'a moment.')
PEOPLE = [('alice', {}), ('bob', {}), ('mod', {'is_moderator': True}),
          ('carol', {'is_admin': True})]


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class DriverError(Exception):
    """What psycopg2 puts in `orig`: an error with a Postgres code."""

    def __init__(self, pgcode):
        super().__init__(pgcode)
        self.pgcode = pgcode


def database_error(code):
    return sa.exc.OperationalError('SELECT 1', {}, DriverError(code))


def user_named(username):
    return db.session.scalar(sa.select(User).where(User.username == username))


def add_posts(count):
    author = user_named('alice')
    posts = [Post(body=f'post {number}', author=author)
             for number in range(count)]
    db.session.add_all(posts)
    db.session.commit()
    return [post.id for post in posts]


def add_decisions(post_ids):
    """One dismiss decision per id, in the order given."""
    moderator = user_named('mod')
    decisions = [Decision(post_id=post_id, moderator=moderator,
                          action='dismiss') for post_id in post_ids]
    db.session.add_all(decisions)
    db.session.commit()
    return [decision.id for decision in decisions]


def add_version(number):
    version = db.session.get(RubricVersion, number)
    if version is None:
        version = RubricVersion(
            id=number, criteria_json=json.dumps(rules.DEFAULT_CRITERIA))
        db.session.add(version)
        db.session.commit()
    return version


def add_score(post_id, version=1, status='queued', **fields):
    add_version(version)
    fields.setdefault('source', 'live')
    row = ModerationScore(post_id=post_id, rubric_version_id=version,
                          prompt_version=rules.PROMPT_VERSION, status=status,
                          **fields)
    db.session.add(row)
    db.session.commit()
    return row.id


def queued_post_ids(batch_id):
    """The posts of a batch's rows, in the order the rows were created."""
    return list(db.session.scalars(
        sa.select(ModerationScore.post_id)
        .where(ModerationScore.batch_id == batch_id)
        .order_by(ModerationScore.id)))


def set_rows(batch_id, status, limit=None):
    """Finish up to `limit` of a batch's pending rows with `status`, the way
    the engine does, oldest row first."""
    ids = list(db.session.scalars(
        sa.select(ModerationScore.id)
        .where(ModerationScore.batch_id == batch_id,
               ModerationScore.status.in_(('queued', 'scoring')))
        .order_by(ModerationScore.id).limit(limit)))
    db.session.execute(sa.update(ModerationScore)
                       .where(ModerationScore.id.in_(ids))
                       .values(status=status))
    db.session.commit()


def audit_actions():
    return [(row.action, row.actor.username if row.actor else None)
            for row in db.session.scalars(
                sa.select(AuditLog).order_by(AuditLog.id))]


def count_of(model):
    return db.session.scalar(sa.select(sa.func.count()).select_from(model))


def snapshot():
    """Every column of every row of the tables a re-score must not touch."""
    tables = (Decision, Report, Post, Notice, UserWarning)
    return {table.__table__.name: [
        tuple(row) for row in db.session.execute(
            sa.select(table.__table__).order_by(table.__table__.c.id))]
        for table in tables}


def testid_text(html, testid):
    match = re.search(r'data-testid="%s"[^>]*>\s*([^<]*?)\s*<'
                      % re.escape(testid), html)
    return match.group(1) if match else None


class Base(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.tokens = {}
        with self.app.app_context():
            db.create_all()
            for name, flags in PEOPLE:
                user = User(username=name, email=f'{name}@example.com',
                            **flags)
                user.set_password('cat')
                db.session.add(user)
            db.session.commit()
            for user in db.session.scalars(sa.select(User)):
                self.tokens[user.username] = user.get_token()
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def assertRefused(self, status, call, *args):
        with self.assertRaises(ModerationError) as caught:
            call(*args)
        self.assertEqual(caught.exception.status, status)


class ServiceCase(Base):
    def setUp(self):
        super().setUp()
        self.app_context = self.app.app_context()
        self.app_context.push()
        self.admin = user_named('carol')

    def tearDown(self):
        db.session.remove()
        self.app_context.pop()
        super().tearDown()

    def start(self, limit):
        return start_rescore(self.admin, limit)

    def decided_posts(self, count):
        post_ids = add_posts(count)
        add_decisions(post_ids)
        return post_ids


class PublishCase(ServiceCase):
    def test_a_change_creates_the_next_version_and_the_next_row_stores_it(
            self):
        self.assertEqual(current_rubric().id, 1)
        version, created = publish_rubric(self.admin, {'spam': NEW_SPAM})
        self.assertTrue(created)
        self.assertEqual(version.id, 2)
        self.assertEqual(current_rubric().id, 2)
        self.assertEqual(current_rubric().criteria['spam'], NEW_SPAM)
        self.assertEqual(current_rubric().criteria['harassment'],
                         rules.DEFAULT_CRITERIA['harassment'])
        post_id = self.decided_posts(1)[0]
        batch = self.start(1)
        row = db.session.scalar(sa.select(ModerationScore))
        self.assertEqual((row.post_id, row.rubric_version_id),
                         (post_id, 2))
        self.assertEqual(batch.rubric_version_id, 2)

    def test_unchanged_text_creates_nothing(self):
        publish_rubric(self.admin, {'spam': NEW_SPAM})
        before = audit_actions()
        version, created = publish_rubric(self.admin, {'spam': NEW_SPAM})
        self.assertFalse(created)
        self.assertEqual(version.id, 2)
        self.assertEqual(count_of(RubricVersion), 2)
        self.assertEqual(audit_actions(), before)


class StartRescoreCase(ServiceCase):
    def test_only_an_admin_can_start(self):
        for name in ('mod', 'bob'):
            with self.subTest(user=name):
                self.assertRefused(403, start_rescore, user_named(name), 5)
        self.assertRefused(403, start_rescore, None, 5)
        self.assertEqual(count_of(RescoreBatch), 0)

    def test_the_limit_is_a_whole_number_from_one_to_the_maximum(self):
        self.decided_posts(2)
        for limit in BAD_LIMITS:
            with self.subTest(limit=limit):
                self.assertRefused(400, self.start, limit)
        self.assertEqual(count_of(RescoreBatch), 0)
        self.assertEqual(count_of(ModerationScore), 0)
        self.assertEqual(audit_actions(), [])
        self.assertEqual(self.start(rules.RESCORE_LIMIT_MAX).total, 2)

    def test_a_start_queues_the_rows_of_the_target_version(self):
        post_ids = self.decided_posts(3)
        batch = self.start(3)
        self.assertEqual(
            (batch.status, batch.requested_limit, batch.total, batch.skipped,
             batch.rubric_version_id, batch.created_by.username),
            ('running', 3, 3, 0, 1, 'carol'))
        rows = db.session.scalars(sa.select(ModerationScore)).all()
        self.assertEqual({row.post_id for row in rows}, set(post_ids))
        for row in rows:
            self.assertEqual(
                (row.source, row.batch_id, row.rubric_version_id,
                 row.prompt_version, row.status, row.attempts),
                ('rescore', batch.id, 1, rules.PROMPT_VERSION, 'queued', 0))

    def test_700_decisions_with_limit_500_queue_the_newest_500_posts(self):
        post_ids = self.decided_posts(700)
        batch = self.start(500)
        self.assertEqual((batch.total, batch.skipped, batch.status),
                         (500, 0, 'running'))
        self.assertEqual(queued_post_ids(batch.id), post_ids[::-1][:500])
        self.assertEqual(count_of(ModerationScore), 500)

    def test_700_decisions_with_scored_posts_report_the_skipped_count(self):
        post_ids = self.decided_posts(700)
        newest = post_ids[::-1][:500]
        current_rubric()
        in_window = {newest[0]: 'scored', newest[1]: 'queued',
                     newest[2]: 'scoring', newest[3]: 'not_scored',
                     newest[250]: 'scored', newest[251]: 'scored',
                     newest[497]: 'queued', newest[499]: 'scored'}
        for post_id, status in in_window.items():
            add_score(post_id, status=status)
        for post_id in post_ids[:5]:
            add_score(post_id, status='scored')
        batch = self.start(500)
        self.assertEqual((batch.total, batch.skipped, batch.status),
                         (492, 8, 'running'))
        self.assertEqual(queued_post_ids(batch.id),
                         [post_id for post_id in newest
                          if post_id not in in_window])
        self.assertEqual(rescore_status(batch)['skipped'], 8)
        self.assertEqual(count_of(ModerationScore), 492 + 8 + 5)

    def test_limit_counts_decisions_and_the_newest_come_first(self):
        a, b, c = add_posts(3)
        add_decisions([a, b, a, c])
        batch = self.start(3)
        self.assertEqual(queued_post_ids(batch.id), [c, a, b])
        self.assertEqual((batch.total, batch.skipped), (3, 0))

    def test_a_smaller_limit_takes_fewer_decisions(self):
        a, b, c = add_posts(3)
        add_decisions([a, b, a, c])
        batch = self.start(2)
        self.assertEqual(queued_post_ids(batch.id), [c, a])
        self.assertEqual(batch.total, 2)

    def test_a_post_decided_twice_is_queued_once(self):
        a, b, c = add_posts(3)
        add_decisions([a, b, a, c])
        batch = self.start(4)
        self.assertEqual(queued_post_ids(batch.id), [c, a, b])
        self.assertEqual((batch.total, batch.skipped), (3, 0))

    def test_posts_scored_at_the_target_version_are_skipped(self):
        post_ids = self.decided_posts(5)
        current_rubric()
        add_score(post_ids[4], status='scored')
        add_score(post_ids[3], status='queued')
        add_score(post_ids[2], status='not_scored')
        batch = self.start(5)
        self.assertEqual(queued_post_ids(batch.id),
                         [post_ids[1], post_ids[0]])
        self.assertEqual((batch.total, batch.skipped), (2, 3))
        self.assertEqual(batch.status, 'running')

    def test_a_row_at_an_older_version_does_not_skip_the_post(self):
        post_ids = self.decided_posts(2)
        for post_id in post_ids:
            add_score(post_id, version=1, status='scored')
        publish_rubric(self.admin, {'spam': NEW_SPAM})
        batch = self.start(10)
        self.assertEqual((batch.rubric_version_id, batch.total,
                          batch.skipped), (2, 2, 0))

    def test_a_lost_race_on_the_unique_key_counts_as_skipped(self):
        post_id = self.decided_posts(1)[0]
        with mock.patch.object(rescore, 'recent_post_ids',
                               return_value=[post_id, post_id]):
            batch = self.start(5)
        self.assertEqual((batch.total, batch.skipped, batch.status),
                         (1, 1, 'running'))
        self.assertEqual(queued_post_ids(batch.id), [post_id])

    def test_with_nothing_to_queue_the_batch_is_done_at_once(self):
        batch = self.start(5)
        self.assertEqual((batch.status, batch.total, batch.skipped),
                         ('done', 0, 0))
        post_ids = self.decided_posts(2)
        for post_id in post_ids:
            add_score(post_id, status='scored')
        batch = self.start(5)
        self.assertEqual((batch.status, batch.total, batch.skipped),
                         ('done', 0, 2))
        self.assertEqual(count_of(ModerationScore), 2)

    def test_a_start_writes_one_audit_row(self):
        post_ids = self.decided_posts(3)
        add_score(post_ids[2], status='scored')
        batch = self.start(3)
        entry = db.session.scalar(sa.select(AuditLog))
        self.assertEqual((entry.action, entry.actor.username),
                         ('rescore_started', 'carol'))
        self.assertEqual(
            json.loads(entry.detail_json),
            {'batch': batch.id, 'limit': 3, 'total': 2, 'skipped': 1})
        self.assertEqual(count_of(AuditLog), 1)

    def test_a_second_start_while_running_or_paused_is_409(self):
        self.decided_posts(2)
        batch = self.start(2)
        self.assertRefused(409, self.start, 2)
        pause_rescore(self.admin, batch)
        self.assertRefused(409, self.start, 2)
        self.assertEqual(count_of(RescoreBatch), 1)
        self.assertEqual(count_of(ModerationScore), 2)
        self.assertEqual(
            [action for action, _ in audit_actions()],
            ['rescore_started', 'rescore_paused'])

    def test_a_new_start_is_allowed_once_the_batch_is_done(self):
        self.decided_posts(2)
        first = self.start(2)
        set_rows(first.id, 'scored')
        self.assertEqual(rescore_status(first)['status'], 'done')
        publish_rubric(self.admin, {'spam': NEW_SPAM})
        second = self.start(2)
        self.assertNotEqual(second.id, first.id)
        self.assertEqual((second.status, second.total), ('running', 2))


class StartLockCase(ServiceCase):
    def while_waiting(self, action):
        """Patch lock_starts so that `action` runs once before the lock is
        taken, the way another start does while this one waits for it."""
        real = rescore.lock_starts
        calls = []

        def lock():
            if not calls:
                calls.append(1)
                action()
            real()
        return mock.patch.object(rescore, 'lock_starts', side_effect=lock)

    def test_a_start_that_waited_sees_the_batch_committed_meanwhile(self):
        self.decided_posts(3)
        with self.while_waiting(lambda: start_rescore(self.admin, 3)):
            self.assertRefused(409, self.start, 3)
        self.assertEqual(count_of(RescoreBatch), 1)
        self.assertEqual(count_of(ModerationScore), 3)
        self.assertEqual([action for action, _ in audit_actions()],
                         ['rescore_started'])

    def test_that_batch_is_seen_after_a_publish_in_between(self):
        self.decided_posts(3)

        def other_start():
            publish_rubric(self.admin, {'spam': NEW_SPAM})
            start_rescore(self.admin, 3)

        with self.while_waiting(other_start):
            self.assertRefused(409, self.start, 3)
        batches = db.session.scalars(sa.select(RescoreBatch)).all()
        self.assertEqual([batch.rubric_version_id for batch in batches], [2])
        self.assertEqual(count_of(ModerationScore), 3)

    def test_a_paused_batch_is_seen_after_a_publish_in_between(self):
        self.decided_posts(3)

        def other_start():
            batch = start_rescore(self.admin, 3)
            pause_rescore(self.admin, batch)
            publish_rubric(self.admin, {'spam': NEW_SPAM})

        with self.while_waiting(other_start):
            self.assertRefused(409, self.start, 3)
        self.assertEqual(count_of(RescoreBatch), 1)
        self.assertEqual(count_of(ModerationScore), 3)

    def test_the_target_version_is_read_after_the_lock(self):
        self.decided_posts(2)

        def publish():
            publish_rubric(self.admin, {'spam': NEW_SPAM})

        with self.while_waiting(publish):
            batch = self.start(2)
        self.assertEqual(batch.rubric_version_id, 2)
        self.assertEqual(
            {row.rubric_version_id
             for row in db.session.scalars(sa.select(ModerationScore))},
            {2})

    def test_version_one_exists_before_the_lock_is_taken(self):
        self.decided_posts(1)
        real = rescore.lock_starts
        seen = []

        def lock():
            seen.append(count_of(RubricVersion))
            real()

        with mock.patch.object(rescore, 'lock_starts', side_effect=lock):
            batch = self.start(1)
        self.assertEqual(seen, [1])
        self.assertEqual(batch.rubric_version_id, 1)

    def test_a_lock_or_deadlock_error_is_a_409_and_writes_nothing(self):
        self.decided_posts(3)
        for code in LOCK_CODES:
            with self.subTest(code=code):
                with mock.patch.object(rescore, 'lock_starts',
                                       side_effect=database_error(code)):
                    self.assertRefused(409, self.start, 3)
        self.assertEqual((count_of(RescoreBatch), count_of(ModerationScore),
                          count_of(AuditLog)), (0, 0, 0))
        batch = self.start(3)
        self.assertEqual((batch.status, batch.total), ('running', 3))

    def test_a_deadlock_while_queueing_rolls_the_whole_start_back(self):
        self.decided_posts(3)
        real = rescore.queue_row
        calls = []

        def queue_row(post_id, version, batch):
            calls.append(post_id)
            if len(calls) == 2:
                raise database_error('40P01')
            return real(post_id, version, batch)

        with mock.patch.object(rescore, 'queue_row', side_effect=queue_row):
            self.assertRefused(409, self.start, 3)
        self.assertEqual((count_of(RescoreBatch), count_of(ModerationScore),
                          count_of(AuditLog)), (0, 0, 0))
        self.assertEqual(self.start(3).total, 3)

    def test_another_database_error_is_not_hidden(self):
        self.decided_posts(1)
        with mock.patch.object(rescore, 'lock_starts',
                               side_effect=database_error('XX000')):
            with self.assertRaises(sa.exc.OperationalError):
                self.start(1)
        self.assertEqual(count_of(RescoreBatch), 0)

    def test_sqlite_takes_no_lock(self):
        with mock.patch.object(db.session, 'execute') as execute:
            rescore.lock_starts()
        execute.assert_not_called()

    def test_on_postgres_the_lock_is_an_advisory_transaction_lock(self):
        bind = mock.Mock()
        bind.dialect.name = 'postgresql'
        with mock.patch.object(db.session, 'get_bind', return_value=bind), \
                mock.patch.object(db.session, 'execute') as execute:
            rescore.lock_starts()
        statements = [call.args[0] for call in execute.call_args_list]
        self.assertEqual(len(statements), 2)
        self.assertIn('SET LOCAL lock_timeout', str(statements[0]))
        self.assertIn('pg_advisory_xact_lock', str(statements[1]))
        self.assertIn(rescore.START_LOCK_KEY,
                      statements[1].compile().params.values())
        for statement in statements:
            self.assertNotIn('FOR UPDATE', str(statement).upper())


class ControlCase(ServiceCase):
    def running_batch(self):
        self.decided_posts(2)
        return self.start(2)

    def test_pause_and_resume_write_one_audit_row_per_real_change(self):
        batch = self.running_batch()
        self.assertEqual(pause_rescore(self.admin, batch).status, 'paused')
        self.assertEqual(pause_rescore(self.admin, batch).status, 'paused')
        self.assertEqual(resume_rescore(self.admin, batch).status, 'running')
        self.assertEqual(resume_rescore(self.admin, batch).status, 'running')
        self.assertEqual(
            audit_actions(),
            [('rescore_started', 'carol'), ('rescore_paused', 'carol'),
             ('rescore_resumed', 'carol')])
        paused = db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == 'rescore_paused'))
        self.assertEqual(json.loads(paused.one().detail_json),
                         {'batch': batch.id})

    def test_resuming_a_running_batch_changes_nothing(self):
        batch = self.running_batch()
        self.assertEqual(resume_rescore(self.admin, batch).status, 'running')
        self.assertEqual(len(audit_actions()), 1)

    def test_a_done_batch_is_409_for_both(self):
        batch = self.start(5)
        self.assertEqual(batch.status, 'done')
        self.assertRefused(409, pause_rescore, self.admin, batch)
        self.assertRefused(409, resume_rescore, self.admin, batch)
        self.assertEqual(len(audit_actions()), 1)

    def test_only_an_admin_can_pause_or_resume(self):
        batch = self.running_batch()
        for name in ('mod', 'bob'):
            with self.subTest(user=name):
                self.assertRefused(403, pause_rescore, user_named(name),
                                   batch)
        pause_rescore(self.admin, batch)
        for name in ('mod', 'bob'):
            with self.subTest(user=name):
                self.assertRefused(403, resume_rescore, user_named(name),
                                   batch)
        self.assertEqual(batch.status, 'paused')

    def test_control_takes_only_pause_or_resume(self):
        batch = self.running_batch()
        for action in (None, 'stop', '', ['pause'], 5):
            with self.subTest(action=action):
                self.assertRefused(400, control_rescore, self.admin, batch,
                                   action)
        self.assertEqual(
            control_rescore(self.admin, batch, 'pause').status, 'paused')
        self.assertEqual(
            control_rescore(self.admin, batch, 'resume').status, 'running')


class StatusCase(ServiceCase):
    def test_the_status_has_the_agreed_keys_and_values(self):
        self.decided_posts(3)
        batch = self.start(2)
        status = rescore_status(batch)
        self.assertEqual(set(status), STATUS_KEYS)
        created_at = status.pop('created_at')
        self.assertEqual(
            status,
            {'id': batch.id, 'status': 'running', 'rubric_version': 1,
             'requested_limit': 2, 'total': 2, 'skipped': 0, 'done': 0,
             'failed': 0})
        self.assertEqual(datetime.fromisoformat(created_at).utcoffset(),
                         timedelta(0))

    def test_the_counts_follow_the_rows(self):
        self.decided_posts(4)
        batch = self.start(4)
        ids = list(db.session.scalars(
            sa.select(ModerationScore.id).order_by(ModerationScore.id)))
        for row_id, status in zip(ids, ('scored', 'not_scored', 'scoring',
                                        'queued')):
            db.session.execute(sa.update(ModerationScore)
                               .where(ModerationScore.id == row_id)
                               .values(status=status))
        db.session.commit()
        status = rescore_status(batch)
        self.assertEqual((status['status'], status['done'],
                          status['failed'], status['total']),
                         ('running', 1, 1, 4))
        db.session.execute(sa.update(ModerationScore)
                           .where(ModerationScore.id.in_(ids[2:]))
                           .values(status='scored'))
        db.session.commit()
        status = rescore_status(batch)
        self.assertEqual((status['status'], status['done'],
                          status['failed'], status['total']),
                         ('done', 3, 1, 4))

    def test_rows_outside_the_batch_are_not_counted(self):
        post_ids = self.decided_posts(2)
        batch = self.start(1)
        add_score(post_ids[0], version=2, status='scored')
        status = rescore_status(batch)
        self.assertEqual((status['done'], status['failed'], status['total']),
                         (0, 0, 1))

    def test_the_batch_turns_done_once_nothing_is_pending(self):
        self.decided_posts(2)
        batch = self.start(2)
        set_rows(batch.id, 'scored', limit=1)
        self.assertEqual(rescore_status(batch)['status'], 'running')
        set_rows(batch.id, 'not_scored')
        first = rescore_status(batch)
        self.assertEqual((first['status'], first['done'], first['failed']),
                         ('done', 1, 1))
        db.session.expire_all()
        self.assertEqual(db.session.get(RescoreBatch, batch.id).status,
                         'done')
        self.assertEqual(rescore_status(batch), first)

    def test_a_paused_batch_with_pending_rows_stays_paused(self):
        self.decided_posts(2)
        batch = self.start(2)
        pause_rescore(self.admin, batch)
        set_rows(batch.id, 'scored', limit=1)
        self.assertEqual(rescore_status(batch)['status'], 'paused')
        set_rows(batch.id, 'scored')
        self.assertEqual(rescore_status(batch)['status'], 'done')

    def test_get_batch_answers_404_for_what_does_not_exist(self):
        self.decided_posts(1)
        batch = self.start(1)
        self.assertEqual(get_batch(batch.id).id, batch.id)
        for batch_id in (batch.id + 1, 0, -1, 2 ** 31, 2 ** 63 - 1, 2 ** 63,
                         True, 'x', None):
            with self.subTest(batch_id=batch_id):
                self.assertRefused(404, get_batch, batch_id)


class UntouchedCase(ServiceCase):
    def test_a_re_score_changes_no_decision_report_or_post(self):
        post_ids = self.decided_posts(5)
        score_id = add_score(post_ids[0], status='scored', source='live')
        decision = db.session.scalar(
            sa.select(Decision).where(Decision.post_id == post_ids[0]))
        decision.ai_score_id = score_id
        decision.ai_suggestion = 'warn'
        decision.ai_agreed = True
        db.session.add(Report(post_id=post_ids[1],
                              reporter_id=user_named('bob').id,
                              reason='spam'))
        db.session.commit()
        before = snapshot()
        self.assertEqual(before['decision'][0][-3:], (score_id, 'warn', 1))

        batch = self.start(5)
        pause_rescore(self.admin, batch)
        resume_rescore(self.admin, batch)
        set_rows(batch.id, 'scored', limit=2)
        set_rows(batch.id, 'not_scored')
        self.assertEqual(rescore_status(batch)['status'], 'done')

        self.assertEqual(snapshot(), before)
        self.assertEqual(
            {action for action, _ in audit_actions()},
            {'rescore_started', 'rescore_paused', 'rescore_resumed'})


class RestartCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.uri = 'sqlite:///' + os.path.join(self.directory.name, 'app.db')

    def new_app(self):
        uri = self.uri

        class FileConfig(TestConfig):
            SQLALCHEMY_DATABASE_URI = uri

        return create_app(FileConfig)

    def test_a_restart_with_claimed_rows_loses_nothing(self):
        first = self.new_app()
        with first.app_context():
            db.create_all()
            for name, flags in PEOPLE:
                db.session.add(User(username=name,
                                    email=f'{name}@example.com', **flags))
            db.session.commit()
            add_decisions(add_posts(4))
            batch = start_rescore(user_named('carol'), 4)
            batch_id = batch.id
            ids = list(db.session.scalars(
                sa.select(ModerationScore.id).order_by(ModerationScore.id)))
            expired = utcnow() - timedelta(minutes=rules.LEASE_MINUTES + 1)
            for row_id, status in zip(ids, ('scored', 'scoring', 'scoring',
                                            'queued')):
                db.session.execute(
                    sa.update(ModerationScore)
                    .where(ModerationScore.id == row_id)
                    .values(status=status, attempts=1,
                            lease_until=expired if status == 'scoring'
                            else None))
            db.session.commit()
            db.session.remove()
            db.engine.dispose()

        second = self.new_app()
        with second.app_context():
            batch = get_batch(batch_id)
            self.assertEqual((batch.status, batch.total), ('running', 4))
            status = rescore_status(batch)
            self.assertEqual((status['status'], status['done'],
                              status['failed']), ('running', 1, 0))
            self.assertEqual(
                list(db.session.scalars(
                    sa.select(ModerationScore.id)
                    .order_by(ModerationScore.id))), ids)
            admin = user_named('carol')
            self.assertEqual(pause_rescore(admin, batch).status, 'paused')
            self.assertEqual(resume_rescore(admin, batch).status, 'running')
            fresh = utcnow() + timedelta(minutes=rules.LEASE_MINUTES)
            db.session.execute(
                sa.update(ModerationScore)
                .where(ModerationScore.status == 'scoring')
                .values(lease_until=fresh))
            db.session.commit()
            self.assertEqual(rescore_status(batch)['status'], 'running')
            set_rows(batch_id, 'scored', limit=3)
            set_rows(batch_id, 'not_scored')
            status = rescore_status(batch)
            self.assertEqual(
                (status['status'], status['done'], status['failed'],
                 status['total']), ('done', 3, 1, 4))
            self.assertEqual(count_of(ModerationScore), 4)
            db.session.remove()
            db.engine.dispose()


class ApiCase(Base):
    def send(self, method, url, user=None, **kwargs):
        headers = {}
        if user is not None:
            headers['Authorization'] = f'Bearer {self.tokens[user]}'
        return getattr(self.app.test_client(), method)(
            url, headers=headers, **kwargs)

    def decided(self, count):
        with self.app.app_context():
            post_ids = add_posts(count)
            add_decisions(post_ids)
            return post_ids

    def start(self, limit):
        response = self.send('post', '/api/admin/rescore', 'carol',
                             json={'limit': limit})
        self.assertEqual(response.status_code, 201)
        return response.get_json()

    def rows_to(self, batch_id, status, limit=None):
        with self.app.app_context():
            set_rows(batch_id, status, limit)

    def test_get_rubric_has_the_agreed_shape(self):
        response = self.send('get', '/api/admin/rubric', 'carol')
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(set(body),
                         {'version', 'created_at', 'criteria', 'history'})
        self.assertEqual(body['version'], 1)
        self.assertEqual(body['criteria'], rules.DEFAULT_CRITERIA)
        self.assertEqual(
            body['history'],
            [{'version': 1, 'created_at': body['created_at'],
              'created_by': None}])
        self.assertEqual(
            datetime.fromisoformat(body['created_at']).utcoffset(),
            timedelta(0))

    def test_put_a_change_answers_201_with_the_new_version(self):
        response = self.send('put', '/api/admin/rubric', 'carol',
                             json={'criteria': {'spam': NEW_SPAM}})
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(body['version'], 2)
        self.assertEqual(body['criteria']['spam'], NEW_SPAM)
        self.assertEqual(body['criteria']['harassment'],
                         rules.DEFAULT_CRITERIA['harassment'])
        self.assertEqual(
            [(entry['version'], entry['created_by'])
             for entry in body['history']], [(2, 'carol'), (1, None)])
        again = self.send('get', '/api/admin/rubric', 'carol').get_json()
        self.assertEqual(again, body)

    def test_put_with_no_change_answers_200_with_the_current_version(self):
        self.send('put', '/api/admin/rubric', 'carol',
                  json={'criteria': {'spam': NEW_SPAM}})
        for criteria in ({'spam': NEW_SPAM}, {'spam': f'  {NEW_SPAM}\n'},
                         {}):
            with self.subTest(criteria=criteria):
                response = self.send('put', '/api/admin/rubric', 'carol',
                                     json={'criteria': criteria})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()['version'], 2)

    def test_put_refuses_what_is_not_a_set_of_known_texts(self):
        bad = [{'criteria': {'bogus': 'text'}},
               {'criteria': {'spam': 'ok', 'bogus': 'text'}},
               {'criteria': {'spam': ''}}, {'criteria': {'spam': '   '}},
               {'criteria': {'spam': 5}}, {'criteria': {'spam': None}},
               {'criteria': {'spam': 'x' * (rules.DESCRIPTION_MAX + 1)}},
               {'criteria': ['spam']}, {'criteria': 'spam'},
               {'criteria': None}, {}]
        for body in bad:
            with self.subTest(body=body):
                response = self.send('put', '/api/admin/rubric', 'carol',
                                     json=body)
                self.assertEqual(response.status_code, 400)
        for kwargs in NOT_OBJECTS:
            with self.subTest(kwargs=kwargs):
                response = self.send('put', '/api/admin/rubric', 'carol',
                                     **kwargs)
                self.assertEqual(response.status_code, 400)
        body = self.send('get', '/api/admin/rubric', 'carol').get_json()
        self.assertEqual(body['version'], 1)

    def test_every_endpoint_is_403_for_a_non_admin_and_401_for_a_guest(self):
        calls = [
            ('get', '/api/admin/rubric', {}),
            ('put', '/api/admin/rubric', {'json': {'criteria': {}}}),
            ('post', '/api/admin/rescore', {'json': {'limit': 5}}),
            ('get', '/api/admin/rescore/1', {}),
            ('post', '/api/admin/rescore/1', {'json': {'action': 'pause'}}),
        ]
        for method, url, kwargs in calls:
            for user, status in (('bob', 403), ('mod', 403), (None, 401)):
                with self.subTest(method=method, url=url, user=user):
                    response = self.send(method, url, user, **kwargs)
                    self.assertEqual(response.status_code, status)
        with self.app.app_context():
            self.assertEqual(count_of(RescoreBatch), 0)
            self.assertEqual(count_of(RubricVersion), 0)

    def test_start_answers_201_with_the_status(self):
        post_ids = self.decided(3)
        body = self.start(3)
        self.assertEqual(set(body), STATUS_KEYS)
        created_at = body.pop('created_at')
        self.assertEqual(
            body,
            {'id': body['id'], 'status': 'running', 'rubric_version': 1,
             'requested_limit': 3, 'total': 3, 'skipped': 0, 'done': 0,
             'failed': 0})
        self.assertEqual(datetime.fromisoformat(created_at).utcoffset(),
                         timedelta(0))
        with self.app.app_context():
            self.assertEqual(queued_post_ids(body['id']), post_ids[::-1])

    def test_start_refuses_a_bad_limit_with_400(self):
        self.decided(2)
        for body in [{'limit': limit} for limit in BAD_LIMITS] + [{}]:
            with self.subTest(body=body):
                response = self.send('post', '/api/admin/rescore', 'carol',
                                     json=body)
                self.assertEqual(response.status_code, 400)
        for kwargs in NOT_OBJECTS:
            with self.subTest(kwargs=kwargs):
                response = self.send('post', '/api/admin/rescore', 'carol',
                                     **kwargs)
                self.assertEqual(response.status_code, 400)
        with self.app.app_context():
            self.assertEqual(count_of(RescoreBatch), 0)

    def test_a_start_while_a_batch_is_active_is_409(self):
        self.decided(2)
        body = self.start(2)
        response = self.send('post', '/api/admin/rescore', 'carol',
                             json={'limit': 2})
        self.assertEqual(response.status_code, 409)
        self.send('post', f'/api/admin/rescore/{body["id"]}', 'carol',
                  json={'action': 'pause'})
        response = self.send('post', '/api/admin/rescore', 'carol',
                             json={'limit': 2})
        self.assertEqual(response.status_code, 409)

    def test_the_status_follows_the_rows_and_404_for_an_unknown_batch(self):
        self.decided(3)
        body = self.start(3)
        url = f'/api/admin/rescore/{body["id"]}'
        self.assertEqual(self.send('get', url, 'carol').get_json(), body)
        self.rows_to(body['id'], 'scored', limit=2)
        self.rows_to(body['id'], 'not_scored')
        status = self.send('get', url, 'carol').get_json()
        self.assertEqual((status['status'], status['done'],
                          status['failed'], status['total']),
                         ('done', 2, 1, 3))
        for batch_id in (body['id'] + 1, 0) + BIG_BATCH_IDS:
            with self.subTest(batch_id=batch_id):
                response = self.send(
                    'get', f'/api/admin/rescore/{batch_id}', 'carol')
                self.assertEqual(response.status_code, 404)

    def test_pause_and_resume_are_idempotent_and_409_when_done(self):
        self.decided(2)
        body = self.start(2)
        url = f'/api/admin/rescore/{body["id"]}'
        for action, expected in (('pause', 'paused'), ('pause', 'paused'),
                                 ('resume', 'running'),
                                 ('resume', 'running')):
            with self.subTest(action=action, expected=expected):
                response = self.send('post', url, 'carol',
                                     json={'action': action})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()['status'], expected)
                self.assertEqual(set(response.get_json()), STATUS_KEYS)
        with self.app.app_context():
            self.assertEqual(
                [action for action, _ in audit_actions()],
                ['rescore_started', 'rescore_paused', 'rescore_resumed'])
        self.rows_to(body['id'], 'scored')
        for action in ('pause', 'resume'):
            with self.subTest(action=action):
                response = self.send('post', url, 'carol',
                                     json={'action': action})
                self.assertEqual(response.status_code, 409)

    def test_control_refuses_a_bad_action_or_body_and_an_unknown_batch(self):
        self.decided(1)
        body = self.start(1)
        url = f'/api/admin/rescore/{body["id"]}'
        for action in (None, 'stop', '', ['pause'], 5):
            with self.subTest(action=action):
                response = self.send('post', url, 'carol',
                                     json={'action': action})
                self.assertEqual(response.status_code, 400)
        for kwargs in NOT_OBJECTS:
            with self.subTest(kwargs=kwargs):
                response = self.send('post', url, 'carol', **kwargs)
                self.assertEqual(response.status_code, 400)
        response = self.send('post', '/api/admin/rescore/999999', 'carol',
                             json={'action': 'pause'})
        self.assertEqual(response.status_code, 404)

    def test_control_answers_404_for_an_id_no_batch_can_have(self):
        self.decided(1)
        body = self.start(1)
        for batch_id in (body['id'] + 1,) + BIG_BATCH_IDS:
            for action in ('pause', 'resume'):
                with self.subTest(batch_id=batch_id, action=action):
                    response = self.send(
                        'post', f'/api/admin/rescore/{batch_id}', 'carol',
                        json={'action': action})
                    self.assertEqual(response.status_code, 404)
        with self.app.app_context():
            self.assertEqual([action for action, _ in audit_actions()],
                             ['rescore_started'])

    def test_put_counts_crlf_as_lf_like_the_web_form(self):
        crlf = {'criteria': {'spam': 'first line\r\nsecond line'}}
        response = self.send('put', '/api/admin/rubric', 'carol', json=crlf)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['criteria']['spam'],
                         'first line\nsecond line')
        for body in (crlf, {'criteria': {'spam': 'first line\nsecond line'}}):
            with self.subTest(body=body):
                response = self.send('put', '/api/admin/rubric', 'carol',
                                     json=body)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()['version'], 2)
        with self.app.app_context():
            self.assertEqual(count_of(RubricVersion), 2)
            self.assertEqual(
                [action for action, _ in audit_actions()],
                ['rubric_published'])

    def test_a_lock_or_deadlock_error_on_start_is_a_409(self):
        self.decided(2)
        for code in LOCK_CODES:
            with self.subTest(code=code):
                with mock.patch.object(rescore, 'lock_starts',
                                       side_effect=database_error(code)):
                    response = self.send('post', '/api/admin/rescore',
                                         'carol', json={'limit': 2})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.get_json()['message'],
                                 LOCK_MESSAGE)
        with self.app.app_context():
            self.assertEqual(count_of(RescoreBatch), 0)
            self.assertEqual(count_of(ModerationScore), 0)
        self.assertEqual(self.start(2)['total'], 2)


class WebCase(Base):
    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def setUp(self):
        super().setUp()
        self.carol = self.sign_in('carol')

    def page(self, client=None):
        response = (client or self.carol).get('/admin/rubric')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def publish(self, client=None, follow=True, **fields):
        data = {name: rules.DEFAULT_CRITERIA[name] for name in rules.CRITERIA}
        data.update(fields)
        return (client or self.carol).post(
            '/admin/rubric', data=data, follow_redirects=follow)

    def start(self, limit, follow=True):
        return self.carol.post('/admin/rescore', data={'limit': limit},
                               follow_redirects=follow)

    def control(self, batch_id, action, follow=True):
        return self.carol.post(f'/admin/rescore/{batch_id}',
                               data={'action': action},
                               follow_redirects=follow)

    def decided(self, count):
        with self.app.app_context():
            post_ids = add_posts(count)
            add_decisions(post_ids)
            return post_ids

    def latest_batch_id(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(RescoreBatch.id).order_by(RescoreBatch.id.desc()))

    def rows_to(self, batch_id, status, limit=None):
        with self.app.app_context():
            set_rows(batch_id, status, limit)

    def test_the_page_shows_the_version_the_form_and_the_history(self):
        html = self.page()
        self.assertIn('<h1>AI rubric</h1>', html)
        self.assertEqual(testid_text(html, 'rubric-version'), 'Version 1')
        for name, label in (('spam', 'Spam'), ('harassment', 'Harassment'),
                            ('false_information', 'False information'),
                            ('adult_content', 'Adult content')):
            with self.subTest(criterion=name):
                self.assertIn(
                    f'<label class="form-label" for="rubric-{name}">'
                    f'{label}</label>', html)
                self.assertRegex(
                    html, rf'<textarea[^>]*id="rubric-{name}"[^>]*'
                          rf'name="{name}"[^>]*maxlength="500"')
                self.assertIn(
                    '>' + str(escape(rules.DEFAULT_CRITERIA[name]))
                    + '</textarea>', html)
        self.assertEqual(testid_text(html, 'rubric-publish'),
                         'Publish rubric')
        self.assertIn('data-testid="rubric-history"', html)
        self.assertIn('data-testid="rubric-history-1"', html)
        self.assertNotIn('data-testid="rubric-history-2"', html)

    def test_the_page_has_the_rescore_form_and_no_batch_yet(self):
        html = self.page()
        self.assertIn('<label class="form-label" for="rescore-limit">'
                      'Number of decisions</label>', html)
        self.assertRegex(
            html, r'<input[^>]*type="number"[^>]*id="rescore-limit"'
                  r'[^>]*name="limit"[^>]*min="1"[^>]*max="500"')
        self.assertEqual(testid_text(html, 'rescore-start'), 'Start re-score')
        for testid in ('rescore-status', 'rescore-progress',
                       'rescore-skipped', 'rescore-pause', 'rescore-resume'):
            self.assertNotIn(f'data-testid="{testid}"', html)
        self.assertNotIn('ai_rescore.js', html)

    def test_publishing_a_change_flashes_and_shows_the_new_version(self):
        response = self.publish(spam=NEW_SPAM)
        html = response.get_data(as_text=True)
        self.assertIn('Rubric published as version 2.', html)
        self.assertEqual(testid_text(html, 'rubric-version'), 'Version 2')
        self.assertIn('data-testid="rubric-history-2"', html)
        self.assertIn('data-testid="rubric-history-1"', html)
        self.assertIn('>' + str(escape(NEW_SPAM)) + '</textarea>', html)
        self.assertIn('by carol', html)
        with self.app.app_context():
            self.assertEqual(
                audit_actions(), [('rubric_published', 'carol')])

    def test_unchanged_text_flashes_and_creates_no_version(self):
        html = self.publish().get_data(as_text=True)
        self.assertIn('No changes to publish.', html)
        self.assertEqual(testid_text(html, 'rubric-version'), 'Version 1')
        self.assertNotIn('data-testid="rubric-history-2"', html)
        with self.app.app_context():
            self.assertEqual(count_of(RubricVersion), 1)
            self.assertEqual(audit_actions(), [])

    def test_a_form_with_only_some_criteria_changes_only_those(self):
        response = self.carol.post('/admin/rubric', data={'spam': NEW_SPAM},
                                   follow_redirects=True)
        self.assertIn('Rubric published as version 2.',
                      response.get_data(as_text=True))
        with self.app.app_context():
            criteria = current_rubric().criteria
        self.assertEqual(criteria['spam'], NEW_SPAM)
        self.assertEqual(criteria['adult_content'],
                         rules.DEFAULT_CRITERIA['adult_content'])

    def test_browser_line_breaks_do_not_look_like_a_change(self):
        self.publish(spam='first line\r\nsecond line')
        with self.app.app_context():
            self.assertEqual(current_rubric().criteria['spam'],
                             'first line\nsecond line')
        html = self.publish(spam='first line\r\nsecond line').get_data(
            as_text=True)
        self.assertIn('No changes to publish.', html)
        self.assertEqual(testid_text(html, 'rubric-version'), 'Version 2')

    def test_a_blank_text_is_said_on_the_page_and_publishes_nothing(self):
        response = self.publish(spam='   ', harassment=NEW_SPAM)
        html = response.get_data(as_text=True)
        self.assertIn('The description of a criterion cannot be blank.', html)
        self.assertEqual(testid_text(html, 'rubric-version'), 'Version 1')
        with self.app.app_context():
            self.assertEqual(count_of(RubricVersion), 1)

    def test_every_route_is_403_for_a_non_admin(self):
        clients = {'bob': self.sign_in('bob'), 'mod': self.sign_in('mod')}
        calls = [('get', '/admin/rubric', {}),
                 ('post', '/admin/rubric', {'data': {'spam': NEW_SPAM}}),
                 ('post', '/admin/rescore', {'data': {'limit': '5'}}),
                 ('get', '/admin/rescore/1', {}),
                 ('post', '/admin/rescore/1', {'data': {'action': 'pause'}})]
        for name, client in clients.items():
            for method, url, kwargs in calls:
                with self.subTest(user=name, method=method, url=url):
                    response = getattr(client, method)(url, **kwargs)
                    self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            self.assertEqual(count_of(RescoreBatch), 0)
            self.assertEqual(count_of(RubricVersion), 0)

    def test_a_guest_is_sent_to_the_login_page(self):
        guest = self.app.test_client()
        calls = [('get', '/admin/rubric', {}),
                 ('post', '/admin/rubric', {'data': {'spam': NEW_SPAM}}),
                 ('post', '/admin/rescore', {'data': {'limit': '5'}}),
                 ('get', '/admin/rescore/1', {}),
                 ('post', '/admin/rescore/1', {'data': {'action': 'pause'}})]
        for method, url, kwargs in calls:
            with self.subTest(method=method, url=url):
                response = getattr(guest, method)(url, **kwargs)
                self.assertEqual(response.status_code, 302)
                self.assertIn('/auth/login', response.headers['Location'])

    def test_starting_shows_the_running_batch_with_its_progress(self):
        self.decided(3)
        html = self.start(3).get_data(as_text=True)
        self.assertIn('Re-score started.', html)
        self.assertEqual(testid_text(html, 'rescore-status'), 'running')
        self.assertEqual(testid_text(html, 'rescore-progress'),
                         '0 of 3 done, 0 failed')
        self.assertEqual(testid_text(html, 'rescore-skipped'), '0')
        self.assertEqual(testid_text(html, 'rescore-pause'), 'Pause')
        self.assertNotIn('data-testid="rescore-resume"', html)
        self.assertIn('ai_rescore.js', html)
        batch_id = self.latest_batch_id()
        self.assertIn(f'data-status-url="/admin/rescore/{batch_id}"', html)
        self.assertIn('data-poll-seconds="3"', html)

    def test_skipped_posts_are_shown_as_an_integer(self):
        post_ids = self.decided(3)
        with self.app.app_context():
            add_score(post_ids[2], status='scored')
        html = self.start(3).get_data(as_text=True)
        self.assertEqual(testid_text(html, 'rescore-skipped'), '1')
        self.assertEqual(testid_text(html, 'rescore-progress'),
                         '0 of 2 done, 0 failed')

    def test_a_bad_limit_is_said_on_the_page(self):
        self.decided(1)
        for limit in ('0', '501', 'x', ''):
            with self.subTest(limit=limit):
                html = self.start(limit).get_data(as_text=True)
                self.assertIn(
                    'Enter a whole number of decisions from 1 to 500.', html)
        self.assertIsNone(self.latest_batch_id())

    def test_a_start_while_one_is_active_flashes_the_conflict(self):
        self.decided(2)
        self.start(2)
        html = self.start(2).get_data(as_text=True)
        self.assertIn('A re-score is already running or paused.', html)
        with self.app.app_context():
            self.assertEqual(count_of(RescoreBatch), 1)

    def test_a_start_with_nothing_to_queue_is_done_at_once(self):
        html = self.start(5).get_data(as_text=True)
        self.assertIn('Nothing to re-score for this rubric version.', html)
        self.assertEqual(testid_text(html, 'rescore-status'), 'done')
        self.assertEqual(testid_text(html, 'rescore-progress'),
                         '0 of 0 done, 0 failed')
        self.assertNotIn('data-testid="rescore-pause"', html)
        self.assertNotIn('data-testid="rescore-resume"', html)

    def test_pause_and_resume_swap_the_buttons(self):
        self.decided(2)
        self.start(2)
        batch_id = self.latest_batch_id()
        html = self.control(batch_id, 'pause').get_data(as_text=True)
        self.assertIn('Re-score paused.', html)
        self.assertEqual(testid_text(html, 'rescore-status'), 'paused')
        self.assertEqual(testid_text(html, 'rescore-resume'), 'Resume')
        self.assertNotIn('data-testid="rescore-pause"', html)
        html = self.control(batch_id, 'resume').get_data(as_text=True)
        self.assertIn('Re-score resumed.', html)
        self.assertEqual(testid_text(html, 'rescore-status'), 'running')
        self.assertEqual(testid_text(html, 'rescore-pause'), 'Pause')
        self.assertNotIn('data-testid="rescore-resume"', html)

    def test_the_progress_texts_follow_the_rows(self):
        self.decided(3)
        self.start(3)
        batch_id = self.latest_batch_id()
        self.rows_to(batch_id, 'scored', limit=1)
        self.rows_to(batch_id, 'not_scored', limit=1)
        html = self.page()
        self.assertEqual(testid_text(html, 'rescore-status'), 'running')
        self.assertEqual(testid_text(html, 'rescore-progress'),
                         '1 of 3 done, 1 failed')
        self.rows_to(batch_id, 'scored')
        html = self.page()
        self.assertEqual(testid_text(html, 'rescore-status'), 'done')
        self.assertEqual(testid_text(html, 'rescore-progress'),
                         '2 of 3 done, 1 failed')
        self.assertNotIn('data-testid="rescore-pause"', html)
        self.assertNotIn('data-testid="rescore-resume"', html)

    def test_a_done_batch_or_a_bad_action_is_said_on_the_page(self):
        self.decided(1)
        self.start(1)
        batch_id = self.latest_batch_id()
        html = self.control(batch_id, 'stop').get_data(as_text=True)
        self.assertIn('Pick pause or resume.', html)
        self.rows_to(batch_id, 'scored')
        html = self.control(batch_id, 'pause').get_data(as_text=True)
        self.assertIn('This re-score is already done.', html)
        self.assertEqual(self.control(999999, 'pause', follow=False)
                         .status_code, 404)

    def test_the_status_route_answers_the_status_as_json(self):
        post_ids = self.decided(3)
        self.start(3)
        batch_id = self.latest_batch_id()
        self.rows_to(batch_id, 'scored', limit=1)
        response = self.carol.get(f'/admin/rescore/{batch_id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/json')
        body = response.get_json()
        self.assertEqual(set(body), STATUS_KEYS)
        self.assertEqual(
            (body['id'], body['status'], body['done'], body['failed'],
             body['total'], body['skipped'], body['requested_limit'],
             body['rubric_version']),
            (batch_id, 'running', 1, 0, len(post_ids), 0, 3, 1))
        self.assertEqual(self.carol.get('/admin/rescore/999999').status_code,
                         404)

    def test_a_batch_number_no_batch_can_have_is_404_on_both_routes(self):
        self.decided(1)
        self.start(1)
        batch_id = self.latest_batch_id()
        for number in (batch_id + 1,) + BIG_BATCH_IDS:
            with self.subTest(number=number):
                self.assertEqual(
                    self.carol.get(f'/admin/rescore/{number}').status_code,
                    404)
                for action in ('pause', 'resume'):
                    self.assertEqual(
                        self.control(number, action, follow=False)
                        .status_code, 404)
        with self.app.app_context():
            self.assertEqual([action for action, _ in audit_actions()],
                             ['rescore_started'])

    def test_a_lock_or_deadlock_error_on_start_is_flashed(self):
        self.decided(2)
        for code in LOCK_CODES:
            with self.subTest(code=code):
                with mock.patch.object(rescore, 'lock_starts',
                                       side_effect=database_error(code)):
                    html = self.start(2).get_data(as_text=True)
                self.assertIn(LOCK_MESSAGE, html)
                self.assertIsNone(self.latest_batch_id())
        html = self.start(2).get_data(as_text=True)
        self.assertIn('Re-score started.', html)

    def test_the_panel_hands_the_script_one_control_that_matches_the_status(
            self):
        self.decided(2)
        html = self.start(2).get_data(as_text=True)
        self.assertIn('data-pause-label="Pause"', html)
        self.assertIn('data-resume-label="Resume"', html)
        self.assertEqual(html.count('id="rescore-control-form"'), 1)
        self.assertRegex(
            html, r'(?s)id="rescore-control-form".{0,200}?name="action" '
                  r'value="pause"')
        html = self.control(self.latest_batch_id(), 'pause').get_data(
            as_text=True)
        self.assertEqual(html.count('id="rescore-control-form"'), 1)
        self.assertRegex(
            html, r'(?s)id="rescore-control-form".{0,200}?name="action" '
                  r'value="resume"')
        self.assertIn('ai_rescore.js', html)

    def test_the_polling_script_is_served(self):
        response = self.app.test_client().get('/static/ai_rescore.js')
        self.assertEqual(response.status_code, 200)
        script = response.get_data(as_text=True)
        self.assertIn('rescore-status', script)
        self.assertIn('textContent', script)
        for name in ('rescore-pause', 'rescore-resume', 'application/json'):
            self.assertIn(name, script)
        for status in ('403', '404'):
            self.assertIn(status, script)
        response.close()

    def test_a_web_re_score_changes_no_decision_report_or_post(self):
        post_ids = self.decided(3)
        with self.app.app_context():
            db.session.add(Report(post_id=post_ids[0],
                                  reporter_id=user_named('bob').id,
                                  reason='spam'))
            db.session.commit()
            before = snapshot()
        self.start(3)
        batch_id = self.latest_batch_id()
        self.control(batch_id, 'pause')
        self.control(batch_id, 'resume')
        self.rows_to(batch_id, 'scored')
        self.page()
        with self.app.app_context():
            self.assertEqual(snapshot(), before)


if __name__ == '__main__':
    unittest.main(verbosity=2)
