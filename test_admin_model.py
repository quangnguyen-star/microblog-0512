#!/usr/bin/env python
from datetime import datetime, timezone, timedelta
import inspect
import os
import tempfile
import unittest
from unittest import mock
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask_login import AnonymousUserMixin
from flask_migrate import upgrade, downgrade
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post, Bookmark, SearchableMixin
from config import Config

MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations')
PREVIOUS_HEAD = '5d2f8a1c9e47'
ADMIN_HEAD = 'a7c3e91d4b06'
COUNTRY_GIF_HEAD = 'd3f1a8b25c70'
MODERATION_HEAD = 'b4e7c1d92f58'
EVENTS_HEAD = 'c2f6a9d83e15'
DM_HEAD = 'e8a4d1f6b392'
AI_HEAD = 'f3b8c2e47a19'
FEED_HEAD = 'a5c9e2b73d18'
CREATOR_HEAD = 'b6d1f3a89c24'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class FirstAdminCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def admin_flags(self):
        with self.app.app_context():
            rows = db.session.execute(
                sa.select(User.username, User.is_admin).order_by(User.id)
            ).all()
        return {username: is_admin for username, is_admin in rows}

    def register_on_web(self, username):
        response = self.client.post('/auth/register', data={
            'username': username, 'email': username + '@example.com',
            'password': 'cat', 'password2': 'cat'})
        self.assertEqual(response.status_code, 302)

    def register_on_api(self, username):
        response = self.client.post('/api/users', json={
            'username': username, 'email': username + '@example.com',
            'password': 'cat'})
        self.assertEqual(response.status_code, 201)
        return response

    def test_first_web_registration_is_admin(self):
        self.register_on_web('john')
        self.register_on_web('susan')
        self.assertEqual(self.admin_flags(), {'john': True, 'susan': False})

    def test_first_api_registration_is_admin(self):
        response = self.register_on_api('john')
        self.assertNotIn('is_admin', response.get_json())
        self.register_on_api('susan')
        self.assertEqual(self.admin_flags(), {'john': True, 'susan': False})

    def test_first_registration_is_admin_across_both_entry_points(self):
        self.register_on_api('john')
        self.register_on_web('susan')
        self.register_on_api('mary')
        self.assertEqual(self.admin_flags(),
                         {'john': True, 'susan': False, 'mary': False})

    def test_new_user_is_not_admin_by_default(self):
        with self.app.app_context():
            user = User(username='john', email='john@example.com')
            db.session.add(user)
            db.session.commit()
            self.assertIs(user.is_admin, False)

    def test_claim_first_admin_does_not_commit(self):
        with self.app.app_context():
            user = User(username='john', email='john@example.com')
            db.session.add(user)
            user.claim_first_admin()
            self.assertTrue(user.is_admin)
            db.session.rollback()
            self.assertIsNone(db.session.scalar(sa.select(User.id)))

    def test_claim_first_admin_is_refused_when_another_user_exists(self):
        with self.app.app_context():
            db.session.add(User(username='john', email='john@example.com'))
            db.session.commit()
            user = User(username='susan', email='susan@example.com')
            db.session.add(user)
            user.claim_first_admin()
            db.session.commit()
            self.assertFalse(user.is_admin)


class HiddenPostsCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            alice = User(username='alice', email='alice@example.com')
            bob = User(username='bob', email='bob@example.com')
            carol = User(username='carol', email='carol@example.com',
                         is_admin=True)
            db.session.add_all([alice, bob, carol])
            now = datetime.now(timezone.utc)
            shown = Post(body='shown post', author=alice, language='en',
                         timestamp=now + timedelta(seconds=1))
            hidden = Post(body='hidden post', author=alice, language='en',
                          timestamp=now + timedelta(seconds=2),
                          hidden=True)
            later = Post(body='later post', author=alice, language='en',
                         timestamp=now + timedelta(seconds=3))
            db.session.add_all([shown, hidden, later])
            db.session.flush()
            for viewer in (bob, carol):
                viewer.follow(alice)
                db.session.add_all([
                    Bookmark(user=viewer, post=shown,
                             timestamp=now + timedelta(seconds=10)),
                    Bookmark(user=viewer, post=hidden,
                             timestamp=now + timedelta(seconds=11)),
                    Bookmark(user=viewer, post=later,
                             timestamp=now + timedelta(seconds=12))])
            db.session.commit()
            self.ids = {'shown': shown.id, 'hidden': hidden.id,
                        'later': later.id}

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def viewer(self, username):
        return db.session.scalar(
            sa.select(User).where(User.username == username))

    def post_ids(self, query):
        return [post.id for post in db.session.scalars(query)]

    def test_posts_are_visible_by_default(self):
        with self.app.app_context():
            post = db.session.get(Post, self.ids['shown'])
            self.assertIs(post.hidden, False)

    def test_following_posts_hide_hidden_for_a_non_admin(self):
        with self.app.app_context():
            bob = self.viewer('bob')
            self.assertEqual(self.post_ids(bob.following_posts()),
                             [self.ids['later'], self.ids['shown']])
            self.assertEqual(
                self.post_ids(bob.following_posts(include_hidden=False)),
                [self.ids['later'], self.ids['shown']])

    def test_following_posts_include_hidden_for_an_admin(self):
        with self.app.app_context():
            carol = self.viewer('carol')
            self.assertEqual(
                self.post_ids(carol.following_posts(include_hidden=True)),
                [self.ids['later'], self.ids['hidden'], self.ids['shown']])

    def test_bookmarked_posts_hide_hidden_for_a_non_admin(self):
        with self.app.app_context():
            bob = self.viewer('bob')
            self.assertEqual(self.post_ids(bob.bookmarked_posts()),
                             [self.ids['later'], self.ids['shown']])

    def test_bookmarked_posts_include_hidden_for_an_admin(self):
        with self.app.app_context():
            carol = self.viewer('carol')
            self.assertEqual(
                self.post_ids(carol.bookmarked_posts(include_hidden=True)),
                [self.ids['later'], self.ids['hidden'], self.ids['shown']])

    def test_search_drops_hidden_posts_for_a_non_admin(self):
        index_hits = [self.ids['hidden'], self.ids['shown'],
                      self.ids['later']]
        with self.app.app_context(), mock.patch(
                'app.models.query_index', return_value=(index_hits, 3)):
            posts, _ = Post.search('post', 1, 10)
            self.assertEqual([post.id for post in posts],
                             [self.ids['shown'], self.ids['later']])
            posts, _ = Post.search('post', 1, 10, include_hidden=False)
            self.assertEqual([post.id for post in posts],
                             [self.ids['shown'], self.ids['later']])

    def test_search_keeps_hidden_posts_for_an_admin(self):
        index_hits = [self.ids['hidden'], self.ids['shown'],
                      self.ids['later']]
        with self.app.app_context(), mock.patch(
                'app.models.query_index', return_value=(index_hits, 3)):
            posts, total = Post.search('post', 1, 10, include_hidden=True)
            self.assertEqual([post.id for post in posts], index_hits)
            self.assertEqual(total, 3)

    def test_visible_to_is_a_sql_clause(self):
        with self.app.app_context():
            visible_ids = {
                name: set(self.post_ids(
                    sa.select(Post).where(Post.visible_to(viewer))))
                for name, viewer in (
                    ('bob', self.viewer('bob')),
                    ('carol', self.viewer('carol')),
                    ('anonymous', AnonymousUserMixin()))}
        self.assertEqual(visible_ids['bob'],
                         {self.ids['shown'], self.ids['later']})
        self.assertEqual(visible_ids['anonymous'], visible_ids['bob'])
        self.assertEqual(visible_ids['carol'], set(self.ids.values()))

    def test_helper_signatures_default_to_hiding(self):
        for helper in (User.following_posts, User.bookmarked_posts,
                       SearchableMixin.search):
            with self.subTest(helper=helper.__qualname__):
                parameter = inspect.signature(helper).parameters[
                    'include_hidden']
                self.assertIs(parameter.default, False)
        self.assertEqual(
            list(inspect.signature(SearchableMixin.search).parameters),
            ['expression', 'page', 'per_page', 'include_hidden'])
        self.assertTrue(callable(User.claim_first_admin))
        self.assertTrue(callable(Post.visible_to))

    def test_to_dict_outputs_gain_no_key(self):
        with self.app.app_context(), self.app.test_request_context():
            bob = self.viewer('bob')
            self.assertEqual(
                set(bob.to_dict()),
                {'id', 'username', 'last_seen', 'about_me', 'country',
                 'post_count', 'follower_count', 'following_count', '_links'})
            self.assertEqual(
                set(bob.to_dict(include_email=True)),
                {'id', 'username', 'last_seen', 'about_me', 'country',
                 'post_count', 'follower_count', 'following_count', '_links',
                 'email'})
            bookmark = bob.get_bookmark(self.ids['shown'])
            data = bookmark.to_dict()
            self.assertEqual(set(data),
                             {'post_id', 'bookmarked_at', 'post'})
            # content_warning is the one key added on purpose (M0N-119): the
            # post object of the API always carries it, null when there is none
            self.assertEqual(
                set(data['post']),
                {'id', 'body', 'timestamp', 'language', 'gif_url', 'user_id',
                 'username', 'sponsored_by', 'content_warning'})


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

    def insert_user_rows(self, ids):
        with self.app.app_context():
            for user_id in ids:
                db.session.execute(
                    sa.text('INSERT INTO "user" (id, username, email) '
                            'VALUES (:id, :username, :email)'),
                    {'id': user_id, 'username': f'user{user_id}',
                     'email': f'user{user_id}@example.com'})
            db.session.commit()

    def admin_ids(self):
        with self.app.app_context():
            db.engine.dispose()
            rows = db.session.execute(
                sa.text('SELECT id, is_admin FROM "user" ORDER BY id')).all()
        return {user_id: bool(is_admin) for user_id, is_admin in rows}

    def test_there_is_a_single_head(self):
        config = AlembicConfig()
        config.set_main_option('script_location', MIGRATIONS)
        script = ScriptDirectory.from_config(config)
        self.assertEqual(script.get_heads(), [CREATOR_HEAD])
        self.assertEqual(script.get_revision(CREATOR_HEAD).down_revision,
                         FEED_HEAD)
        self.assertEqual(script.get_revision(FEED_HEAD).down_revision,
                         AI_HEAD)
        self.assertEqual(script.get_revision(AI_HEAD).down_revision, DM_HEAD)
        self.assertEqual(script.get_revision(DM_HEAD).down_revision,
                         EVENTS_HEAD)
        self.assertEqual(script.get_revision(EVENTS_HEAD).down_revision,
                         MODERATION_HEAD)
        self.assertEqual(
            script.get_revision(MODERATION_HEAD).down_revision,
            COUNTRY_GIF_HEAD)
        self.assertEqual(
            script.get_revision(COUNTRY_GIF_HEAD).down_revision, ADMIN_HEAD)
        self.assertEqual(script.get_revision(ADMIN_HEAD).down_revision,
                         PREVIOUS_HEAD)

    def test_upgrade_promotes_the_lowest_user_id(self):
        self.migrate_to(PREVIOUS_HEAD)
        self.insert_user_rows([5, 3, 9])
        self.migrate_to(ADMIN_HEAD)
        self.assertEqual(self.admin_ids(), {3: True, 5: False, 9: False})

    def test_upgrade_on_an_empty_database_promotes_nobody(self):
        self.migrate_to(PREVIOUS_HEAD)
        self.migrate_to(ADMIN_HEAD)
        self.assertEqual(self.admin_ids(), {})

    def test_upgrade_leaves_existing_posts_visible(self):
        self.migrate_to(PREVIOUS_HEAD)
        self.insert_user_rows([1])
        with self.app.app_context():
            db.session.execute(sa.text(
                'INSERT INTO post (id, body, timestamp, user_id) '
                "VALUES (1, 'old post', '2026-01-01 00:00:00', 1)"))
            db.session.commit()
        self.migrate_to(ADMIN_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            hidden = db.session.scalar(
                sa.text('SELECT hidden FROM post WHERE id = 1'))
        self.assertFalse(hidden)

    def test_downgrade_drops_both_columns(self):
        self.migrate_to(ADMIN_HEAD)
        with self.app.app_context():
            downgrade(directory=MIGRATIONS, revision=PREVIOUS_HEAD)
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            user_columns = {c['name'] for c in inspector.get_columns('user')}
            post_columns = {c['name'] for c in inspector.get_columns('post')}
        self.assertNotIn('is_admin', user_columns)
        self.assertNotIn('hidden', post_columns)


if __name__ == '__main__':
    unittest.main(verbosity=2)
