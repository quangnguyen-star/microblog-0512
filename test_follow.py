#!/usr/bin/env python
import unittest
import sqlalchemy as sa
from flask import url_for
from app import create_app, db
from app.models import User, Post, followers
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class FollowCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.carol = self.make_user('carol')
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        with self.app.test_request_context():
            self.index_url = url_for('main.index')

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

    def make_post(self, user_id, body):
        with self.app.app_context():
            post = Post(body=body, user_id=user_id, language='en')
            db.session.add(post)
            db.session.commit()
            return post.id

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def plant_follow(self, follower_id, followed_id):
        with self.app.app_context():
            follower = db.session.get(User, follower_id)
            follower.follow(db.session.get(User, followed_id))
            db.session.commit()

    def follow(self, client, username, follow_redirects=True):
        return client.post('/follow/' + username,
                           follow_redirects=follow_redirects)

    def unfollow(self, client, username, follow_redirects=True):
        return client.post('/unfollow/' + username,
                           follow_redirects=follow_redirects)

    def html(self, response):
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def follow_rows(self):
        with self.app.app_context():
            rows = db.session.execute(
                sa.select(followers.c.follower_id,
                          followers.c.followed_id)).all()
            return sorted(tuple(row) for row in rows)

    def counts(self, user_id):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            return user.followers_count(), user.following_count()

    def timeline_post_ids(self, user_id):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            return sorted(post.id for post in
                          db.session.scalars(user.following_posts()))

    def home(self, client):
        return self.html(client.get(self.index_url))

    def token_of(self, user_id):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            token = user.get_token()
            db.session.commit()
            return token

    def api_get(self, path, token):
        return self.app.test_client().get(
            path, headers={'Authorization': f'Bearer {token}'})

    def api_usernames(self, user_id, relation, token):
        response = self.api_get(f'/api/users/{user_id}/{relation}', token)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['_meta']['total_items'], len(data['items']))
        return sorted(item['username'] for item in data['items'])

    def test_follow_adds_the_follow_and_flashes(self):
        html = self.html(self.follow(self.alice_client, 'bob'))
        self.assertIn('You are following bob!', html)
        self.assertEqual(self.follow_rows(), [(self.alice, self.bob)])

    def test_follow_redirects_to_the_profile(self):
        response = self.follow(self.alice_client, 'bob',
                               follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/bob')

    def test_follow_is_one_way(self):
        self.follow(self.alice_client, 'bob')
        self.assertEqual(self.follow_rows(), [(self.alice, self.bob)])
        self.assertEqual(self.counts(self.bob), (1, 0))

    def test_unfollow_removes_the_follow(self):
        self.follow(self.alice_client, 'bob')
        html = self.html(self.unfollow(self.alice_client, 'bob'))
        self.assertIn('You are not following bob.', html)
        self.assertEqual(self.follow_rows(), [])

    def test_unfollow_redirects_to_the_profile(self):
        self.plant_follow(self.alice, self.bob)
        response = self.unfollow(self.alice_client, 'bob',
                                 follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/bob')

    def test_unfollow_leaves_other_follows_alone(self):
        self.plant_follow(self.alice, self.bob)
        self.plant_follow(self.alice, self.carol)
        self.plant_follow(self.carol, self.bob)
        self.plant_follow(self.bob, self.alice)
        self.unfollow(self.alice_client, 'bob')
        self.assertEqual(self.follow_rows(), sorted([
            (self.alice, self.carol),
            (self.carol, self.bob),
            (self.bob, self.alice)]))

    def test_repeat_follow_is_idempotent(self):
        first = self.html(self.follow(self.alice_client, 'bob'))
        second = self.html(self.follow(self.alice_client, 'bob'))
        self.assertIn('You are following bob!', first)
        self.assertIn('You are following bob!', second)
        self.assertEqual(self.follow_rows(), [(self.alice, self.bob)])
        self.assertEqual(self.counts(self.bob), (1, 0))
        self.assertEqual(self.counts(self.alice), (0, 1))

    def test_repeat_unfollow_is_harmless(self):
        self.plant_follow(self.alice, self.bob)
        self.unfollow(self.alice_client, 'bob')
        html = self.html(self.unfollow(self.alice_client, 'bob'))
        self.assertIn('You are not following bob.', html)
        self.assertEqual(self.follow_rows(), [])

    def test_unfollow_without_following_changes_nothing(self):
        self.plant_follow(self.carol, self.bob)
        html = self.html(self.unfollow(self.alice_client, 'bob'))
        self.assertIn('You are not following bob.', html)
        self.assertEqual(self.follow_rows(), [(self.carol, self.bob)])

    def test_follow_after_unfollow_works_again(self):
        self.follow(self.alice_client, 'bob')
        self.unfollow(self.alice_client, 'bob')
        html = self.html(self.follow(self.alice_client, 'bob'))
        self.assertIn('You are following bob!', html)
        self.assertEqual(self.follow_rows(), [(self.alice, self.bob)])

    def test_following_yourself_is_refused(self):
        response = self.follow(self.alice_client, 'alice',
                               follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/alice')
        html = self.html(self.follow(self.alice_client, 'alice'))
        self.assertIn('You cannot follow yourself!', html)
        self.assertNotIn('You are following', html)
        self.assertEqual(self.follow_rows(), [])
        self.assertEqual(self.counts(self.alice), (0, 0))

    def test_unfollowing_yourself_is_refused(self):
        response = self.unfollow(self.alice_client, 'alice',
                                 follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/alice')
        html = self.html(self.unfollow(self.alice_client, 'alice'))
        self.assertIn('You cannot unfollow yourself!', html)
        self.assertNotIn('You are not following', html)
        self.assertEqual(self.follow_rows(), [])

    def test_following_unknown_user_flashes_not_found(self):
        response = self.follow(self.alice_client, 'ghost',
                               follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.index_url)
        html = self.html(self.follow(self.alice_client, 'ghost'))
        self.assertIn('User ghost not found.', html)
        self.assertNotIn('You are following', html)
        self.assertEqual(self.follow_rows(), [])

    def test_unfollowing_unknown_user_flashes_not_found(self):
        self.plant_follow(self.alice, self.bob)
        response = self.unfollow(self.alice_client, 'ghost',
                                 follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.index_url)
        html = self.html(self.unfollow(self.alice_client, 'ghost'))
        self.assertIn('User ghost not found.', html)
        self.assertNotIn('You are not following', html)
        self.assertEqual(self.follow_rows(), [(self.alice, self.bob)])

    def test_get_is_not_allowed(self):
        self.plant_follow(self.bob, self.carol)
        for path in ('/follow/bob', '/unfollow/bob', '/follow/carol',
                     '/unfollow/carol'):
            response = self.alice_client.get(path)
            self.assertEqual(response.status_code, 405, path)
        self.assertEqual(self.follow_rows(), [(self.bob, self.carol)])

    def test_anonymous_is_redirected_to_login(self):
        self.plant_follow(self.alice, self.bob)
        client = self.app.test_client()
        for response in (self.follow(client, 'carol', follow_redirects=False),
                         self.unfollow(client, 'bob',
                                       follow_redirects=False)):
            self.assertEqual(response.status_code, 302)
            self.assertTrue(
                response.headers['Location'].startswith('/auth/login'))
        self.assertEqual(self.follow_rows(), [(self.alice, self.bob)])

    def test_counts_match_the_follows(self):
        self.assertEqual(self.counts(self.bob), (0, 0))
        self.follow(self.alice_client, 'bob')
        self.follow(self.bob_client, 'carol')
        self.plant_follow(self.carol, self.bob)
        self.assertEqual(self.counts(self.alice), (0, 1))
        self.assertEqual(self.counts(self.bob), (2, 1))
        self.assertEqual(self.counts(self.carol), (1, 1))
        self.unfollow(self.alice_client, 'bob')
        self.assertEqual(self.counts(self.alice), (0, 0))
        self.assertEqual(self.counts(self.bob), (1, 1))
        self.assertEqual(self.counts(self.carol), (1, 1))

    def test_model_follow_and_unfollow_track_is_following(self):
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            bob = db.session.get(User, self.bob)
            self.assertFalse(alice.is_following(bob))
            alice.follow(bob)
            db.session.commit()
            self.assertTrue(alice.is_following(bob))
            self.assertFalse(bob.is_following(alice))
        self.unfollow(self.alice_client, 'bob')
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            bob = db.session.get(User, self.bob)
            self.assertFalse(alice.is_following(bob))

    def test_home_timeline_follows_the_follow(self):
        self.make_post(self.alice, 'alice wrote this')
        self.make_post(self.bob, 'bob wrote this')
        self.make_post(self.carol, 'carol wrote this')
        before = self.home(self.alice_client)
        self.assertIn('alice wrote this', before)
        self.assertNotIn('bob wrote this', before)
        self.assertNotIn('carol wrote this', before)
        self.follow(self.alice_client, 'bob')
        during = self.home(self.alice_client)
        self.assertIn('alice wrote this', during)
        self.assertIn('bob wrote this', during)
        self.assertNotIn('carol wrote this', during)
        self.unfollow(self.alice_client, 'bob')
        after = self.home(self.alice_client)
        self.assertIn('alice wrote this', after)
        self.assertNotIn('bob wrote this', after)
        self.assertNotIn('carol wrote this', after)

    def test_home_timeline_does_not_leak_to_the_followed_user(self):
        self.make_post(self.alice, 'alice wrote this')
        self.make_post(self.bob, 'bob wrote this')
        self.follow(self.alice_client, 'bob')
        html = self.home(self.bob_client)
        self.assertIn('bob wrote this', html)
        self.assertNotIn('alice wrote this', html)

    def test_following_posts_query_tracks_the_follow(self):
        mine = self.make_post(self.alice, 'alice wrote this')
        theirs = self.make_post(self.bob, 'bob wrote this')
        self.make_post(self.carol, 'carol wrote this')
        self.assertEqual(self.timeline_post_ids(self.alice), [mine])
        self.follow(self.alice_client, 'bob')
        self.assertEqual(self.timeline_post_ids(self.alice),
                         sorted([mine, theirs]))
        self.unfollow(self.alice_client, 'bob')
        self.assertEqual(self.timeline_post_ids(self.alice), [mine])

    def test_api_requires_a_token(self):
        self.plant_follow(self.alice, self.bob)
        for relation in ('followers', 'following'):
            path = f'/api/users/{self.bob}/{relation}'
            self.assertEqual(self.app.test_client().get(path).status_code,
                             401)
            self.assertEqual(self.api_get(path, 'bad-token').status_code, 401)

    def test_api_unknown_user_is_404(self):
        token = self.token_of(self.alice)
        for relation in ('followers', 'following'):
            response = self.api_get(f'/api/users/9999/{relation}', token)
            self.assertEqual(response.status_code, 404)

    def test_api_followers_and_following_reflect_the_follow(self):
        token = self.token_of(self.alice)
        self.assertEqual(self.api_usernames(self.bob, 'followers', token), [])
        self.assertEqual(self.api_usernames(self.alice, 'following', token),
                         [])
        self.follow(self.alice_client, 'bob')
        self.assertEqual(self.api_usernames(self.bob, 'followers', token),
                         ['alice'])
        self.assertEqual(self.api_usernames(self.alice, 'following', token),
                         ['bob'])
        self.assertEqual(self.api_usernames(self.bob, 'following', token), [])
        self.assertEqual(self.api_usernames(self.alice, 'followers', token),
                         [])
        self.unfollow(self.alice_client, 'bob')
        self.assertEqual(self.api_usernames(self.bob, 'followers', token), [])
        self.assertEqual(self.api_usernames(self.alice, 'following', token),
                         [])

    def test_api_lists_every_follower_and_followed_user(self):
        token = self.token_of(self.bob)
        self.follow(self.alice_client, 'bob')
        self.plant_follow(self.carol, self.bob)
        self.follow(self.bob_client, 'alice')
        self.assertEqual(self.api_usernames(self.bob, 'followers', token),
                         ['alice', 'carol'])
        self.assertEqual(self.api_usernames(self.bob, 'following', token),
                         ['alice'])
        self.assertEqual(self.api_usernames(self.alice, 'followers', token),
                         ['bob'])
        self.assertEqual(self.api_usernames(self.alice, 'following', token),
                         ['bob'])

    def test_api_user_counts_match_the_follows(self):
        token = self.token_of(self.alice)
        self.follow(self.alice_client, 'bob')
        self.plant_follow(self.carol, self.bob)
        bob = self.api_get(f'/api/users/{self.bob}', token).get_json()
        self.assertEqual(bob['follower_count'], 2)
        self.assertEqual(bob['following_count'], 0)
        alice = self.api_get(f'/api/users/{self.alice}', token).get_json()
        self.assertEqual(alice['follower_count'], 0)
        self.assertEqual(alice['following_count'], 1)
        self.unfollow(self.alice_client, 'bob')
        bob = self.api_get(f'/api/users/{self.bob}', token).get_json()
        self.assertEqual(bob['follower_count'], 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
