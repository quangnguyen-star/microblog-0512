#!/usr/bin/env python
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import User
from config import Config

TAKEN = 'Please use a different username.'
SAVED = 'Your changes have been saved.'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class EditProfileCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.friend = self.make_user('friend')
        self.testuser = self.make_user('testuser')
        self.client = self.app.test_client()
        response = self.client.post('/auth/login', data={
            'username': 'testuser', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_user(self, username):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            return user.id

    def username_of(self, user_id):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(User.username).where(User.id == user_id))

    def save(self, username, about_me=''):
        response = self.client.post('/edit_profile', data={
            'username': username, 'about_me': about_me},
            follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def assert_rejected(self, username):
        html = self.save(username)
        self.assertIn(TAKEN, html)
        self.assertNotIn(SAVED, html)
        self.assertEqual(self.username_of(self.testuser), 'testuser')
        self.assertEqual(self.username_of(self.friend), 'friend')

    def test_exact_duplicate_is_rejected(self):
        self.assert_rejected('friend')

    def test_duplicate_differing_in_case_is_rejected(self):
        self.assert_rejected('Friend')
        self.assert_rejected('FRIEND')

    def test_duplicate_with_trailing_space_is_rejected(self):
        self.assert_rejected('friend ')

    def test_duplicate_with_surrounding_space_and_case_is_rejected(self):
        self.assert_rejected('  FrIeNd\t')

    def test_whitespace_only_username_is_rejected(self):
        html = self.save('   ')
        self.assertNotIn(SAVED, html)
        self.assertEqual(self.username_of(self.testuser), 'testuser')

    def test_unchanged_username_is_saved(self):
        html = self.save('testuser', about_me='hello there')
        self.assertIn(SAVED, html)
        self.assertEqual(self.username_of(self.testuser), 'testuser')

    def test_changing_own_capitalisation_is_saved(self):
        html = self.save('TestUser')
        self.assertIn(SAVED, html)
        self.assertNotIn(TAKEN, html)
        self.assertEqual(self.username_of(self.testuser), 'TestUser')

    def test_free_username_is_saved_without_surrounding_space(self):
        html = self.save('  newname ')
        self.assertIn(SAVED, html)
        self.assertEqual(self.username_of(self.testuser), 'newname')

    def test_unchanged_username_with_trailing_space_is_saved_stripped(self):
        html = self.save('testuser ')
        self.assertIn(SAVED, html)
        self.assertEqual(self.username_of(self.testuser), 'testuser')


if __name__ == '__main__':
    unittest.main(verbosity=2)
