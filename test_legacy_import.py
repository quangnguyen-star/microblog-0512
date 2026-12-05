#!/usr/bin/env python
from datetime import datetime
import os
import tempfile
import unittest
from unittest import mock
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from app import create_app, db
from app.legacy_import import ImportFileError, ImportReport, run_import
from app.models import User, Post
from config import Config

HEADER = 'kind,username,email,about_me,author_username,body,timestamp'
NOON = '2024-05-01T12:00:00'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def user_row(username, email, about_me=''):
    return f'user,{username},{email},{about_me},,,'


def post_row(author, body, timestamp=NOON):
    return f'post,,,,{author},{body},{timestamp}'


def outcomes(report):
    return [(row.line, row.kind, row.outcome) for row in report.rows]


class LegacyImportCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def write_csv(self, *lines, header=HEADER):
        name = f'legacy-{len(os.listdir(self.directory.name))}.csv'
        path = os.path.join(self.directory.name, name)
        with open(path, 'w', encoding='utf-8', newline='') as handle:
            handle.write('\n'.join([header, *lines]) + '\n')
        return path

    def add_user(self, username, email):
        user = User(username=username, email=email)
        db.session.add(user)
        db.session.commit()
        return user

    def count(self, model):
        return db.session.scalar(sa.select(sa.func.count()).select_from(model))

    def statements_during(self, action):
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            action()
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        return statements

    def bulk_rows(self, size):
        return ([user_row(f'u{n}', f'u{n}@example.com') for n in range(size)]
                + [post_row(f'u{n}', f'post {n}', f'2024-05-01T12:{n:02d}:00')
                   for n in range(size)])


class ImportRunTests(LegacyImportCase):
    def acceptance_file(self):
        self.add_user('ann', 'ann@example.com')
        self.add_user('bob', 'bob@example.com')
        return self.write_csv(
            user_row('cara', 'cara@example.com', 'Hello there'),
            user_row('dave', 'dave@example.com'),
            user_row('ann', 'ann@example.com'),
            user_row('bob', 'other@example.com'),
            post_row('cara', 'first post'),
            post_row('zed', 'who am I'),
            post_row('cara', 'x' * 141))

    def test_dry_run_counts_rows_and_writes_nothing(self):
        path = self.acceptance_file()
        report = run_import(path, dry_run=True)
        self.assertIsInstance(report, ImportReport)
        self.assertEqual(report.mode, 'dry-run')
        self.assertEqual(report.users,
                         {'created': 2, 'skipped': 1, 'rejected': 1})
        self.assertEqual(report.posts,
                         {'created': 1, 'skipped': 0, 'rejected': 2})
        self.assertEqual(report.users.created, report.users['created'])
        self.assertEqual(self.count(User), 2)
        self.assertEqual(self.count(Post), 0)

    def test_every_row_is_listed_with_its_line_and_reason(self):
        report = run_import(self.acceptance_file(), dry_run=True)
        self.assertEqual(outcomes(report), [
            (2, 'user', 'created'), (3, 'user', 'created'),
            (4, 'user', 'skipped'), (5, 'user', 'rejected'),
            (6, 'post', 'created'), (7, 'post', 'rejected'),
            (8, 'post', 'rejected')])
        reasons = {row.line: row.reason for row in report.rows}
        self.assertIsNone(reasons[2])
        self.assertEqual(reasons[5], 'username already used by another email')
        self.assertEqual(reasons[7], "unknown author 'zed'")
        self.assertIn('140', reasons[8])

    def test_dry_run_runs_no_insert_update_or_delete(self):
        path = self.acceptance_file()
        statements = self.statements_during(
            lambda: run_import(path, dry_run=True))
        self.assertTrue(statements)
        for statement in statements:
            self.assertTrue(statement.lstrip().upper().startswith('SELECT'),
                            statement)
        self.assertFalse(db.session.new)
        self.assertFalse(db.session.dirty)
        self.assertFalse(db.session.deleted)

    def test_real_run_creates_what_the_dry_run_reported(self):
        path = self.acceptance_file()
        dry = run_import(path, dry_run=True)
        real = run_import(path, dry_run=False)
        self.assertEqual(real.mode, 'applied')
        self.assertEqual(real.users, dry.users)
        self.assertEqual(real.posts, dry.posts)
        self.assertEqual(real.rows, dry.rows)
        usernames = set(db.session.scalars(sa.select(User.username)))
        self.assertEqual(usernames, {'ann', 'bob', 'cara', 'dave'})
        post = db.session.scalar(sa.select(Post))
        self.assertEqual(self.count(Post), 1)
        self.assertEqual(post.body, 'first post')
        self.assertEqual(post.author.username, 'cara')
        cara = db.session.scalar(
            sa.select(User).where(User.username == 'cara'))
        self.assertEqual(cara.about_me, 'Hello there')

    def test_second_run_turns_every_created_row_into_skipped(self):
        path = self.acceptance_file()
        first = run_import(path, dry_run=False)
        second = run_import(path, dry_run=False)
        self.assertEqual(second.users,
                         {'created': 0, 'skipped': 3, 'rejected': 1})
        self.assertEqual(second.posts,
                         {'created': 0, 'skipped': 1, 'rejected': 2})
        for before, after in zip(first.rows, second.rows):
            expected = 'skipped' if before.outcome == 'created' \
                else before.outcome
            self.assertEqual(after.outcome, expected)
        self.assertEqual(self.count(User), 4)
        self.assertEqual(self.count(Post), 1)

    def test_post_row_before_its_author_row_still_imports(self):
        path = self.write_csv(post_row('cara', 'early bird'),
                              user_row('cara', 'cara@example.com'))
        report = run_import(path, dry_run=False)
        self.assertEqual(report.users['created'], 1)
        self.assertEqual(report.posts['created'], 1)
        self.assertEqual(
            outcomes(report),
            [(2, 'post', 'created'), (3, 'user', 'created')])
        post = db.session.scalar(sa.select(Post))
        self.assertEqual(post.author.username, 'cara')

    def test_post_by_an_existing_user_without_a_user_row_imports(self):
        self.add_user('ann', 'ann@example.com')
        path = self.write_csv(post_row('ANN', 'hello again'))
        report = run_import(path, dry_run=False)
        self.assertEqual(report.posts['created'], 1)
        post = db.session.scalar(sa.select(Post))
        self.assertEqual(post.author.username, 'ann')

    def test_a_database_error_rolls_back_the_whole_run(self):
        path = self.write_csv(user_row('cara', 'cara@example.com'),
                              post_row('cara', 'hello'))

        def failing_commit():
            db.session.flush()
            raise OperationalError('INSERT INTO post', {},
                                   Exception('disk full'))

        with mock.patch.object(db.session, 'commit',
                               side_effect=failing_commit):
            with self.assertRaises(OperationalError):
                run_import(path, dry_run=False)
        self.assertEqual(self.count(User), 0)
        self.assertEqual(self.count(Post), 0)

    def test_user_lookups_do_not_scale_with_the_row_count(self):
        small = self.write_csv(*self.bulk_rows(2))
        large = self.write_csv(*self.bulk_rows(60))
        few = self.statements_during(lambda: run_import(small, True))
        many = self.statements_during(lambda: run_import(large, True))
        self.assertEqual(len(many), len(few))
        self.assertLessEqual(len(many), 3)


class ImportedRowTests(LegacyImportCase):
    def test_imported_users_are_unprivileged_with_unusable_passwords(self):
        path = self.write_csv(
            'user,cara,cara@example.com,hi,,,,secret',
            'user,dave,dave@example.com,,,,,secret',
            'post,,,,cara,hello,' + NOON + ',secret',
            header=HEADER + ',password')
        with mock.patch.object(User, 'claim_first_admin') as claim:
            run_import(path, dry_run=False)
        claim.assert_not_called()
        users = list(db.session.scalars(sa.select(User).order_by(User.id)))
        self.assertEqual([user.username for user in users], ['cara', 'dave'])
        for user in users:
            self.assertIs(user.is_admin, False)
            self.assertTrue(user.password_hash)
            self.assertFalse(user.check_password('secret'))
            self.assertFalse(user.check_password(''))
        self.assertNotEqual(users[0].password_hash, users[1].password_hash)
        self.assertEqual(users[0].about_me, 'hi')
        self.assertIsNone(users[1].about_me)
        post = db.session.scalar(sa.select(Post))
        self.assertIsNone(post.language)
        self.assertIs(post.hidden, False)

    def test_usernames_and_emails_differing_by_case_are_duplicates(self):
        self.add_user('Ann', 'Ann@Example.com')
        path = self.write_csv(
            user_row(' ANN ', ' ANN@EXAMPLE.COM '),
            user_row('ann', 'different@example.com'),
            user_row('eve', 'ANN@example.com'),
            user_row('Fay', 'fay@example.com'),
            user_row('FAY', 'FAY@EXAMPLE.COM'),
            user_row('fay', 'fay2@example.com'),
            user_row('Gus', 'gus@example.com'),
            user_row('gus2', 'GUS@example.com'))
        report = run_import(path, dry_run=False)
        self.assertEqual(
            [outcome for _, _, outcome in outcomes(report)],
            ['skipped', 'rejected', 'rejected', 'created', 'skipped',
             'rejected', 'created', 'rejected'])
        usernames = set(db.session.scalars(sa.select(User.username)))
        self.assertEqual(usernames, {'Ann', 'Fay', 'Gus'})

    def test_user_rows_that_break_a_rule_are_rejected(self):
        cases = [
            (user_row('', 'a@example.com'), 'username'),
            (user_row('a', ''), 'email'),
            (user_row('u' * 65, 'a@example.com'), 'username'),
            (user_row('a', 'e' * 109 + '@example.com'), 'email'),
            (user_row('a', 'not-an-email'), 'email'),
            (user_row('a', 'a@localhost'), 'email'),
            (user_row('a', 'a b@example.com'), 'email'),
            (user_row('a', 'a@@example.com'), 'email'),
            (user_row('a', 'a@example..com'), 'email'),
            (user_row('a', 'a@example.com', 'x' * 141), 'about_me')]
        for row, word in cases:
            with self.subTest(row=row[:40]):
                report = run_import(self.write_csv(row), dry_run=True)
                self.assertEqual(report.users['rejected'], 1)
                self.assertIn(word, report.rows[0].reason)

    def test_rows_at_the_length_limits_are_created(self):
        path = self.write_csv(
            user_row('u' * 64, 'e' * 108 + '@example.com', 'a' * 140),
            post_row('u' * 64, 'b' * 140))
        report = run_import(path, dry_run=True)
        self.assertEqual(report.users['created'], 1)
        self.assertEqual(report.posts['created'], 1)

    def test_post_rows_that_break_a_rule_are_rejected(self):
        self.add_user('ann', 'ann@example.com')
        cases = [
            (post_row('', 'hi'), 'author'),
            (post_row('ann', ''), 'body'),
            (post_row('ann', 'x' * 141), 'body'),
            (post_row('ann', 'hi', ''), 'timestamp'),
            (post_row('ann', 'hi', 'yesterday'), 'timestamp'),
            (post_row('ann', 'hi', '2024-13-45T00:00:00'), 'timestamp')]
        for row, word in cases:
            with self.subTest(row=row[:40]):
                report = run_import(self.write_csv(row), dry_run=True)
                self.assertEqual(report.posts['rejected'], 1)
                self.assertIn(word, report.rows[0].reason)

    def test_post_by_a_rejected_author_is_rejected(self):
        self.add_user('ann', 'ann@example.com')
        path = self.write_csv(
            user_row('ann', 'other@example.com'),
            user_row('bad', 'not-an-email'),
            post_row('ann', 'hi'),
            post_row('bad', 'hi'))
        report = run_import(path, dry_run=False)
        self.assertEqual(report.posts['rejected'], 2)
        for row in report.rows[2:]:
            self.assertIn('was rejected', row.reason)
        self.assertEqual(self.count(Post), 0)

    def test_unknown_and_blank_kinds_are_rejected(self):
        path = self.write_csv('comment,x,x@example.com,,,,', ',,,,,,')
        report = run_import(path, dry_run=True)
        self.assertEqual(report.users, {'created': 0, 'skipped': 0,
                                        'rejected': 0})
        self.assertEqual(report.posts, {'created': 0, 'skipped': 0,
                                        'rejected': 0})
        self.assertEqual(outcomes(report), [(2, 'comment', 'rejected'),
                                            (3, 'unknown', 'rejected')])

    def test_timestamps_are_stored_as_naive_utc(self):
        path = self.write_csv(
            user_row('ann', 'ann@example.com'),
            post_row('ann', 'offset', '2024-05-01T12:00:00+02:00'),
            post_row('ann', 'naive', '2024-05-01 12:00:00'),
            post_row('ann', 'zulu', '2024-05-01T12:00:00Z'),
            post_row('ann', 'date only', '2024-05-01'))
        run_import(path, dry_run=False)
        stored = dict(db.session.execute(
            sa.select(Post.body, Post.timestamp)).all())
        self.assertEqual(stored, {
            'offset': datetime(2024, 5, 1, 10, 0, 0),
            'naive': datetime(2024, 5, 1, 12, 0, 0),
            'zulu': datetime(2024, 5, 1, 12, 0, 0),
            'date only': datetime(2024, 5, 1, 0, 0, 0)})

    def test_same_instant_in_two_notations_is_a_repeat(self):
        path = self.write_csv(
            user_row('ann', 'ann@example.com'),
            post_row('ann', 'twice', '2024-05-01T12:00:00+02:00'),
            post_row('ANN', 'twice', '2024-05-01T10:00:00'))
        report = run_import(path, dry_run=False)
        self.assertEqual(report.posts, {'created': 1, 'skipped': 1,
                                        'rejected': 0})
        self.assertEqual(self.count(Post), 1)

    def test_post_already_in_the_database_is_skipped(self):
        ann = self.add_user('ann', 'ann@example.com')
        db.session.add(Post(body='hello', author=ann,
                            timestamp=datetime(2024, 5, 1, 12, 0, 0)))
        db.session.commit()
        path = self.write_csv(post_row('ann', 'hello'),
                              post_row('ann', 'hello', '2024-05-01T12:00:01'),
                              post_row('ann', 'other'))
        report = run_import(path, dry_run=False)
        self.assertEqual(
            [outcome for _, _, outcome in outcomes(report)],
            ['skipped', 'created', 'created'])
        self.assertEqual(self.count(Post), 3)


class ImportFileTests(LegacyImportCase):
    def test_missing_header_column_raises_and_writes_nothing(self):
        path = self.write_csv(
            user_row('cara', 'cara@example.com'),
            header='kind,username,email,about_me,author_username,timestamp')
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaises(ImportFileError) as caught:
                    run_import(path, dry_run=dry_run)
                self.assertIn('body', str(caught.exception))
        self.assertEqual(self.count(User), 0)
        self.assertEqual(self.count(Post), 0)

    def test_unreadable_files_raise(self):
        empty = os.path.join(self.directory.name, 'empty.csv')
        open(empty, 'w').close()
        undecodable = os.path.join(self.directory.name, 'binary.csv')
        with open(undecodable, 'wb') as handle:
            handle.write(b'kind,username\n\xff\xfe\n')
        missing = os.path.join(self.directory.name, 'absent.csv')
        for path in (empty, undecodable, missing):
            with self.subTest(path=os.path.basename(path)):
                with self.assertRaises(ImportFileError):
                    run_import(path, dry_run=True)

    def test_header_only_file_imports_nothing(self):
        report = run_import(self.write_csv(), dry_run=False)
        self.assertEqual(report.rows, [])
        self.assertEqual(report.users, {'created': 0, 'skipped': 0,
                                        'rejected': 0})

    def test_byte_order_mark_is_tolerated(self):
        path = self.write_csv(user_row('cara', 'cara@example.com'),
                              header='﻿' + HEADER)
        report = run_import(path, dry_run=True)
        self.assertEqual(report.users['created'], 1)

    def test_columns_are_found_by_name_and_extras_are_ignored(self):
        reverse = [','.join(reversed(row.split(',')))
                   for row in (user_row('cara', 'cara@example.com'),
                               post_row('cara', 'hi'))]
        header = ','.join(reversed(HEADER.upper().split(','))) + ',notes'
        path = self.write_csv(*(row + ',ignored' for row in reverse),
                              header=header)
        report = run_import(path, dry_run=True)
        self.assertEqual(report.users['created'], 1)
        self.assertEqual(report.posts['created'], 1)

    def test_line_numbers_are_physical_lines(self):
        path = self.write_csv(
            'user,ann,ann@example.com,"two\nlines",,,',
            '',
            user_row('bob', 'not-an-email'))
        report = run_import(path, dry_run=True)
        self.assertEqual([row.line for row in report.rows], [2, 5])


if __name__ == '__main__':
    unittest.main(verbosity=2)
