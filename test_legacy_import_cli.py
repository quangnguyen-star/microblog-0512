#!/usr/bin/env python
import os
import tempfile
import unittest
from unittest import mock
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from app import create_app, db
from app.models import User, Post
from config import Config

HEADER = 'kind,username,email,about_me,author_username,body,timestamp'
NOON = '2024-05-01T12:00:00'
DRY_RUN_TITLE = 'legacy import — DRY RUN, nothing written'
APPLIED_TITLE = 'legacy import — APPLIED'
SAMPLE_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'docs', 'legacy-import.sample.csv')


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


class ImportLegacyCliCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def write_csv(self, *lines, header=HEADER):
        name = f'legacy-{len(os.listdir(self.directory.name))}.csv'
        path = os.path.join(self.directory.name, name)
        with open(path, 'w', encoding='utf-8', newline='') as handle:
            handle.write('\n'.join([header, *lines]) + '\n')
        return path

    def add_user(self, username, email):
        with self.app.app_context():
            db.session.add(User(username=username, email=email))
            db.session.commit()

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

    def run_cli(self, *args):
        return self.app.test_cli_runner().invoke(args=['import-legacy', *args])

    def count(self, model):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model))

    def usernames(self):
        with self.app.app_context():
            return set(db.session.scalars(sa.select(User.username)))


class DryRunTests(ImportLegacyCliCase):
    def test_dry_run_prints_the_report_and_writes_nothing(self):
        path = self.acceptance_file()
        result = self.run_cli(path, '--dry-run')
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(), [
            DRY_RUN_TITLE,
            'users: 2 created, 1 skipped, 1 rejected',
            'posts: 1 created, 0 skipped, 2 rejected',
            'line 4  user  skipped  user already exists',
            'line 5  user  rejected  username already used by another email',
            "line 7  post  rejected  unknown author 'zed'",
            'line 8  post  rejected  body is longer than 140 characters'])
        self.assertEqual(self.usernames(), {'ann', 'bob'})
        self.assertEqual(self.count(Post), 0)

    def test_rows_of_an_unknown_kind_are_listed_but_not_counted(self):
        path = self.write_csv(user_row('cara', 'cara@example.com'),
                              'note,cara,cara@example.com,,,,',
                              ',dave,dave@example.com,,,,')
        result = self.run_cli(path, '--dry-run')
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(), [
            DRY_RUN_TITLE,
            'users: 1 created, 0 skipped, 0 rejected',
            'posts: 0 created, 0 skipped, 0 rejected',
            "line 3  note  rejected  unknown kind 'note'",
            'line 4  unknown  rejected  kind is blank'])

    def test_the_flag_may_come_before_the_path(self):
        path = self.acceptance_file()
        first = self.run_cli(path, '--dry-run')
        second = self.run_cli('--dry-run', path)
        self.assertEqual(second.exit_code, 0, second.output)
        self.assertEqual(second.output, first.output)


class RealRunTests(ImportLegacyCliCase):
    def test_real_run_is_the_default_and_writes_the_rows(self):
        path = self.acceptance_file()
        result = self.run_cli(path)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(), [
            APPLIED_TITLE,
            'users: 2 created, 1 skipped, 1 rejected',
            'posts: 1 created, 0 skipped, 2 rejected',
            'line 4  user  skipped  user already exists',
            'line 5  user  rejected  username already used by another email',
            "line 7  post  rejected  unknown author 'zed'",
            'line 8  post  rejected  body is longer than 140 characters'])
        self.assertEqual(self.usernames(), {'ann', 'bob', 'cara', 'dave'})
        self.assertEqual(self.count(Post), 1)

    def test_real_run_reports_the_same_counts_as_the_dry_run(self):
        path = self.acceptance_file()
        dry = self.run_cli(path, '--dry-run').output.splitlines()
        real = self.run_cli(path).output.splitlines()
        self.assertEqual(real[0], APPLIED_TITLE)
        self.assertEqual(dry[1:3], real[1:3])

    def test_second_run_skips_what_the_first_created(self):
        path = self.write_csv(user_row('cara', 'cara@example.com'),
                              post_row('cara', 'hello'))
        self.run_cli(path)
        result = self.run_cli(path)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(), [
            APPLIED_TITLE,
            'users: 0 created, 1 skipped, 0 rejected',
            'posts: 0 created, 1 skipped, 0 rejected',
            'line 2  user  skipped  user already exists',
            'line 3  post  skipped  post already exists'])
        self.assertEqual(self.count(User), 1)
        self.assertEqual(self.count(Post), 1)

    def test_a_database_error_exits_1_and_writes_nothing(self):
        path = self.write_csv(user_row('cara', 'cara@example.com'),
                              post_row('cara', 'hello'))

        def failing_commit():
            db.session.flush()
            raise OperationalError('INSERT INTO post', {},
                                   Exception('disk full'))

        with mock.patch.object(db.session, 'commit',
                               side_effect=failing_commit):
            result = self.run_cli(path)
        self.assertEqual(result.exit_code, 1)
        self.assertIn('nothing was written', result.output)
        self.assertIn('disk full', result.output)
        self.assertNotIn('INSERT', result.output)
        self.assertEqual(self.count(User), 0)
        self.assertEqual(self.count(Post), 0)


class VerboseTests(ImportLegacyCliCase):
    def test_created_rows_are_listed_only_with_verbose(self):
        path = self.write_csv(user_row('cara', 'cara@example.com'),
                              user_row('cara', 'cara@example.com'),
                              post_row('cara', 'hello'))
        quiet = self.run_cli(path, '--dry-run')
        self.assertEqual(quiet.exit_code, 0, quiet.output)
        self.assertNotIn('line 2', quiet.output)
        self.assertNotIn('line 4', quiet.output)
        self.assertIn('line 3  user  skipped  same user as line 2',
                      quiet.output)
        verbose = self.run_cli(path, '--dry-run', '--verbose')
        self.assertEqual(verbose.exit_code, 0, verbose.output)
        self.assertEqual(verbose.output.splitlines()[3:], [
            'line 2  user  created',
            'line 3  user  skipped  same user as line 2',
            'line 4  post  created'])


class BadFileTests(ImportLegacyCliCase):
    def test_a_bad_header_exits_2_and_writes_nothing(self):
        path = self.write_csv(
            user_row('cara', 'cara@example.com'),
            header='kind,username,email,about_me,author_username,timestamp')
        for args in ((path,), (path, '--dry-run')):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.exit_code, 2, result.output)
                self.assertIn('missing header column: body', result.output)
                self.assertNotIn('users:', result.output)
        self.assertEqual(self.count(User), 0)

    def test_a_missing_or_empty_file_exits_2(self):
        empty = os.path.join(self.directory.name, 'empty.csv')
        open(empty, 'w').close()
        missing = os.path.join(self.directory.name, 'absent.csv')
        for path in (empty, missing):
            with self.subTest(path=os.path.basename(path)):
                result = self.run_cli(path)
                self.assertEqual(result.exit_code, 2, result.output)
                self.assertIn('Error:', result.output)
        self.assertEqual(self.count(User), 0)


class SampleFileTests(ImportLegacyCliCase):
    def test_the_sample_csv_imports_with_nothing_rejected(self):
        dry = self.run_cli(SAMPLE_CSV, '--dry-run')
        self.assertEqual(dry.exit_code, 0, dry.output)
        self.assertEqual(dry.output.splitlines(), [
            DRY_RUN_TITLE,
            'users: 3 created, 0 skipped, 0 rejected',
            'posts: 4 created, 0 skipped, 0 rejected'])
        self.assertEqual(self.count(User), 0)
        real = self.run_cli(SAMPLE_CSV)
        self.assertEqual(real.exit_code, 0, real.output)
        self.assertEqual(real.output.splitlines()[1:],
                         dry.output.splitlines()[1:])
        self.assertEqual(self.usernames(), {'alice', 'bruno', 'carla'})
        self.assertEqual(self.count(Post), 4)


if __name__ == '__main__':
    unittest.main(verbosity=2)
