#!/usr/bin/env python
from datetime import datetime, timedelta, timezone
import os
import re
import tempfile
import threading
import unittest
from flask_migrate import upgrade, downgrade
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post
from app.ttl_cache import TTLCache
from config import Config

ROOT = os.path.dirname(os.path.abspath(__file__))
MIGRATIONS = os.path.join(ROOT, 'migrations')
PREVIOUS_HEAD = 'a7c3e91d4b06'
FOUNDATION_HEAD = 'd3f1a8b25c70'
GUNICORN_FLAGS = '--workers 1 --threads 16 --timeout 120'
# boot.sh waits longer than the others: see docs/article-planner.md.
BOOT_GUNICORN_FLAGS = '--workers 1 --threads 16 --timeout 135'
LIVE = 'Your post is now live!'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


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

    def columns(self, table):
        with self.app.app_context():
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            return {c['name']: c for c in inspector.get_columns(table)}

    def test_upgrade_adds_both_nullable_columns(self):
        self.migrate_to(PREVIOUS_HEAD)
        self.assertNotIn('country', self.columns('user'))
        self.assertNotIn('gif_url', self.columns('post'))
        self.migrate_to(FOUNDATION_HEAD)
        country = self.columns('user')['country']
        gif_url = self.columns('post')['gif_url']
        self.assertTrue(country['nullable'])
        self.assertTrue(gif_url['nullable'])
        self.assertEqual(country['type'].length, 2)
        self.assertEqual(gif_url['type'].length, 512)

    def test_downgrade_drops_both_columns(self):
        self.migrate_to(FOUNDATION_HEAD)
        self.migrate_down_to(PREVIOUS_HEAD)
        self.assertNotIn('country', self.columns('user'))
        self.assertNotIn('gif_url', self.columns('post'))

    def test_existing_rows_get_null_country_and_gif_url(self):
        self.migrate_to(PREVIOUS_HEAD)
        with self.app.app_context():
            db.session.execute(sa.text(
                'INSERT INTO "user" (id, username, email) '
                "VALUES (1, 'old', 'old@example.com')"))
            db.session.execute(sa.text(
                'INSERT INTO post (id, body, timestamp, user_id) '
                "VALUES (1, 'old post', '2026-01-01 00:00:00', 1)"))
            db.session.commit()
        self.migrate_to(FOUNDATION_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            country = db.session.scalar(
                sa.text('SELECT country FROM "user" WHERE id = 1'))
            gif_url = db.session.scalar(
                sa.text('SELECT gif_url FROM post WHERE id = 1'))
        self.assertIsNone(country)
        self.assertIsNone(gif_url)


class ModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_bookmark(self):
        user = User(username='john', email='john@example.com')
        post = Post(body='post from john', author=user, language='en',
                    timestamp=datetime(2026, 1, 2, 3, 4, 5,
                                       tzinfo=timezone.utc))
        db.session.add_all([user, post])
        db.session.commit()
        return user, post, user.add_bookmark(post)

    def test_country_and_gif_url_default_to_null(self):
        with self.app.app_context(), self.app.test_request_context():
            user, post, bookmark = self.make_bookmark()
            self.assertIsNone(user.country)
            self.assertIsNone(post.gif_url)
            self.assertIn('country', user.to_dict())
            self.assertIsNone(user.to_dict()['country'])
            self.assertIsNone(bookmark.to_dict()['post']['gif_url'])

    def test_to_dict_reports_stored_values(self):
        with self.app.app_context(), self.app.test_request_context():
            user, post, bookmark = self.make_bookmark()
            user.country = 'DE'
            post.gif_url = 'https://media.example.com/cat.gif'
            db.session.commit()
            self.assertEqual(user.to_dict()['country'], 'DE')
            self.assertEqual(bookmark.to_dict()['post']['gif_url'],
                             'https://media.example.com/cat.gif')

    def test_country_is_read_only_over_the_api(self):
        with self.app.app_context():
            user = User(username='john', email='john@example.com')
            user.from_dict({'country': 'DE', 'about_me': 'hello'})
            self.assertIsNone(user.country)
            self.assertEqual(user.about_me, 'hello')


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TTLCacheCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()

    def make(self, ttl=60, **kwargs):
        return TTLCache(ttl, clock=self.clock, **kwargs)

    def test_get_returns_the_value_until_the_ttl_runs_out(self):
        cache = self.make(ttl=60)
        cache.set('a', 1)
        self.clock.advance(59)
        self.assertEqual(cache.get('a'), 1)
        self.clock.advance(1)
        self.assertIsNone(cache.get('a'))

    def test_get_returns_the_default_when_absent_or_expired(self):
        cache = self.make(ttl=60)
        self.assertEqual(cache.get('missing', 'fallback'), 'fallback')
        cache.set('a', 1)
        self.clock.advance(61)
        self.assertEqual(cache.get('a', 'fallback'), 'fallback')

    def test_get_stale_ignores_expiry(self):
        cache = self.make(ttl=60)
        cache.set('a', 1)
        self.clock.advance(600)
        self.assertIsNone(cache.get('a'))
        self.assertEqual(cache.get_stale('a'), 1)
        self.assertEqual(cache.get_stale('missing', 'fallback'), 'fallback')

    def test_set_ttl_overrides_the_default(self):
        cache = self.make(ttl=60)
        cache.set('short', 1, ttl=5)
        cache.set('long', 2, ttl=600)
        self.clock.advance(10)
        self.assertIsNone(cache.get('short'))
        self.assertEqual(cache.get('long'), 2)
        self.clock.advance(100)
        self.assertEqual(cache.get('long'), 2)

    def test_set_again_restarts_the_clock(self):
        cache = self.make(ttl=60)
        cache.set('a', 1)
        self.clock.advance(50)
        cache.set('a', 2)
        self.clock.advance(50)
        self.assertEqual(cache.get('a'), 2)

    def test_oldest_entry_is_evicted_past_max_entries(self):
        cache = self.make(max_entries=3)
        for key in 'abcd':
            cache.set(key, key.upper())
        self.assertIsNone(cache.get('a'))
        self.assertIsNone(cache.get_stale('a'))
        for key in 'bcd':
            self.assertEqual(cache.get(key), key.upper())

    def test_writing_a_key_again_makes_it_the_newest(self):
        cache = self.make(max_entries=3)
        for key in 'abc':
            cache.set(key, key.upper())
        cache.set('a', 'A2')
        cache.set('d', 'D')
        self.assertIsNone(cache.get('b'))
        self.assertEqual(cache.get('a'), 'A2')

    def test_default_bound_is_500_entries(self):
        cache = self.make()
        for number in range(501):
            cache.set(number, number)
        self.assertIsNone(cache.get(0))
        self.assertEqual(cache.get(1), 1)
        self.assertEqual(cache.get(500), 500)

    def test_clear_drops_everything_including_stale_values(self):
        cache = self.make()
        cache.set('a', 1)
        cache.clear()
        self.assertIsNone(cache.get('a'))
        self.assertIsNone(cache.get_stale('a'))

    def test_concurrent_writers_keep_it_bounded(self):
        cache = self.make(max_entries=50)

        def write(worker):
            for number in range(200):
                cache.set((worker, number), number)

        threads = [threading.Thread(target=write, args=(worker,))
                   for worker in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        missing = object()
        kept = [(worker, number) for worker in range(8)
                for number in range(200)
                if cache.get_stale((worker, number), missing) is not missing]
        self.assertEqual(len(kept), 50)


class HomePageCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            user = User(username='alice', email='alice@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
        self.client = self.app.test_client()
        response = self.client.post('/auth/login', data={
            'username': 'alice', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def home(self):
        response = self.client.get('/index')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def count_posts(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(Post))

    def test_textarea_keeps_its_label_and_name(self):
        html = self.home()
        self.assertRegex(
            html, r'<label[^>]*for="post"[^>]*>Say something</label>')
        textarea = re.search(r'<textarea[^>]*>', html).group(0)
        self.assertIn('name="post"', textarea)
        self.assertIn('id="post"', textarea)
        self.assertIn('autofocus', textarea)

    def test_submit_button_keeps_its_label(self):
        html = self.home()
        submit = re.search(r'<input[^>]*value="Submit"[^>]*>', html).group(0)
        self.assertIn('type="submit"', submit)
        self.assertIn('name="submit"', submit)

    def test_tools_row_sits_between_the_textarea_and_the_button(self):
        html = self.home()
        self.assertEqual(html.count('data-testid="post-tools"'), 1)
        textarea = html.index('<textarea')
        tools = html.index('data-testid="post-tools"')
        submit = html.index('value="Submit"')
        self.assertLess(textarea, tools)
        self.assertLess(tools, submit)

    def test_form_carries_the_hidden_gif_url_field(self):
        html = self.home()
        field = re.search(r'<input[^>]*name="gif_url"[^>]*>', html).group(0)
        self.assertIn('type="hidden"', field)

    def test_valid_post_is_published(self):
        response = self.client.post('/index', data={'post': 'hello there'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count_posts(), 1)
        self.assertIn(LIVE, self.client.get('/index').get_data(as_text=True))

    def test_empty_post_is_refused_with_the_form_error(self):
        response = self.client.post('/index', data={'post': ''})
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('This field is required.', html)
        self.assertIn('is-invalid', html)
        self.assertEqual(self.count_posts(), 0)

    def test_post_longer_than_140_characters_is_refused(self):
        response = self.client.post('/index', data={'post': 'x' * 141})
        self.assertEqual(response.status_code, 200)
        self.assertIn('is-invalid', response.get_data(as_text=True))
        self.assertEqual(self.count_posts(), 0)


class LastSeenCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            user = User(username='alice', email='alice@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            self.user_id = user.id
        self.client = self.app.test_client()
        response = self.client.post('/auth/login', data={
            'username': 'alice', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def last_seen(self):
        with self.app.app_context():
            db.session.expire_all()
            return db.session.scalar(
                sa.select(User.last_seen).where(User.id == self.user_id))

    def set_last_seen(self, value):
        with self.app.app_context():
            db.session.execute(sa.update(User).where(
                User.id == self.user_id).values(last_seen=value))
            db.session.commit()

    def test_a_recent_last_seen_is_not_written_again(self):
        recent = (datetime.now(timezone.utc) - timedelta(seconds=10)
                  ).replace(tzinfo=None)
        self.set_last_seen(recent)
        self.assertEqual(self.client.get('/index').status_code, 200)
        self.assertEqual(self.last_seen(), recent)

    def test_a_stale_last_seen_is_written(self):
        stale = (datetime.now(timezone.utc) - timedelta(hours=2)
                 ).replace(tzinfo=None)
        self.set_last_seen(stale)
        self.assertEqual(self.client.get('/index').status_code, 200)
        self.assertGreater(self.last_seen(), stale + timedelta(hours=1))

    def test_a_missing_last_seen_is_written(self):
        self.set_last_seen(None)
        self.assertEqual(self.client.get('/index').status_code, 200)
        self.assertIsNotNone(self.last_seen())

    def test_a_last_seen_in_the_future_is_written(self):
        future = (datetime.now(timezone.utc) + timedelta(days=1)
                  ).replace(tzinfo=None)
        self.set_last_seen(future)
        self.assertEqual(self.client.get('/index').status_code, 200)
        self.assertLess(self.last_seen(), future)


class StartCommandCase(unittest.TestCase):
    def start_line(self, name, prefix):
        with open(os.path.join(ROOT, name)) as handle:
            lines = handle.read().splitlines()
        return next(line for line in lines if line.startswith(prefix))

    def test_boot_script_carries_the_gunicorn_flags(self):
        line = self.start_line('boot.sh', 'exec gunicorn')
        self.assertIn(BOOT_GUNICORN_FLAGS, line)
        self.assertIn('--access-logfile -', line)
        self.assertTrue(line.endswith('microblog:app'))

    def test_procfile_carries_the_gunicorn_flags(self):
        line = self.start_line('Procfile', 'web:')
        self.assertIn('gunicorn ' + GUNICORN_FLAGS, line)
        self.assertTrue(line.endswith('microblog:app'))

    def test_fleet_start_command_carries_the_gunicorn_flags(self):
        line = self.start_line('fleet.conf', 'START_CMD=')
        self.assertIn(GUNICORN_FLAGS, line)
        self.assertIn('--access-logformat', line)
        self.assertTrue(line.endswith("microblog:app'"))


if __name__ == '__main__':
    unittest.main(verbosity=2)
