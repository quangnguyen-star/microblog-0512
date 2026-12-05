#!/usr/bin/env python
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.models import User
from config import Config

DB_DETAIL = 'connection to server at db.internal refused'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class HealthCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            user = User(username='susan', email='susan@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def database_down(self):
        error = sa.exc.OperationalError('SELECT 1', {}, Exception(DB_DETAIL))
        return mock.patch.object(db.session, 'execute', side_effect=error)

    def test_anonymous_get_reports_everything_up(self):
        response = self.client.get('/health')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'status': 'ok', 'app': 'up', 'database': 'up'})
        self.assertEqual(response.mimetype, 'application/json')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    def test_anonymous_get_is_not_redirected(self):
        response = self.client.get('/health')
        self.assertIsNone(response.headers.get('Location'))

    def test_database_down_returns_503(self):
        with self.database_down():
            response = self.client.get('/health')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {
            'status': 'error', 'app': 'up', 'database': 'down'})
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    def test_database_down_leaks_no_exception_text(self):
        with self.database_down():
            response = self.client.get('/health')
        body = response.get_data(as_text=True)
        self.assertNotIn(DB_DETAIL, body)
        self.assertNotIn('OperationalError', body)
        self.assertNotIn('SELECT', body)

    def test_database_down_rolls_the_session_back(self):
        with self.database_down(), \
                mock.patch.object(db.session, 'rollback') as rollback:
            self.client.get('/health')
        rollback.assert_called_once_with()

    def test_database_recovers_after_an_outage(self):
        with self.database_down():
            self.assertEqual(self.client.get('/health').status_code, 503)
        self.assertEqual(self.client.get('/health').status_code, 200)

    def test_only_get_and_head_are_allowed(self):
        for method in ('post', 'put', 'patch', 'delete', 'options'):
            response = getattr(self.client, method)('/health')
            self.assertEqual(response.status_code, 405, method)

    def test_head_works(self):
        response = self.client.head('/health')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(), b'')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    def test_signed_in_get_does_not_fail(self):
        response = self.client.post('/auth/login', data={
            'username': 'susan', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        response = self.client.get('/health')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'status': 'ok', 'app': 'up', 'database': 'up'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
