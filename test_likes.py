#!/usr/bin/env python
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from flask import render_template
from flask_login import login_user
from sqlalchemy.exc import IntegrityError
from app import create_app, db
from app.feed import FeedError
from app.feed.likes import (
    like_count, like_counts, like_post, liked_ids, unlike_post)
from app.feed.serialize import post_dict
from app.models import Affinity, Article, Bookmark, Post, PostLike, User
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


class LikeCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.carol = self.make_user('carol')
        self.post_id = self.make_post(self.bob, 'bob says hello')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_user(self, username, admin=False):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com',
                        is_admin=admin)
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            return user.id

    def make_post(self, user_id, body, **kwargs):
        with self.app.app_context():
            post = Post(body=body, user_id=user_id, language='en', **kwargs)
            db.session.add(post)
            db.session.commit()
            return post.id

    def hide(self, post_id):
        with self.app.app_context():
            db.session.get(Post, post_id).hidden = True
            db.session.commit()

    def plant(self, user_id, post_id):
        with self.app.app_context():
            db.session.add(PostLike(user_id=user_id, post_id=post_id))
            db.session.commit()

    def like_rows(self):
        with self.app.app_context():
            return sorted(tuple(row) for row in db.session.execute(
                sa.select(PostLike.user_id, PostLike.post_id)))

    def unpublished_companion(self):
        """The id of the companion post of a draft article: no one sees it."""
        companion = self.make_post(self.bob, 'a title')
        with self.app.app_context():
            db.session.add(Article(
                author_id=self.bob, title='a title', slug='a', status='draft',
                companion_post_id=companion))
            db.session.commit()
        return companion


class LikeServiceTests(LikeCase):
    def call(self, service, user_id, post_id=None):
        with self.app.app_context():
            return service(db.session.get(User, user_id),
                           db.session.get(Post, post_id or self.post_id))

    def refused(self, service, user_id, post_id=None):
        with self.assertRaises(FeedError) as caught:
            self.call(service, user_id, post_id)
        return caught.exception.status

    def test_a_like_returns_the_count_and_is_idempotent(self):
        self.assertEqual(self.call(like_post, self.alice), 1)
        self.assertEqual(self.call(like_post, self.alice), 1)
        self.assertEqual(self.call(like_post, self.carol), 2)
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id),
                                            (self.carol, self.post_id)])

    def test_an_unlike_returns_the_count_and_is_idempotent(self):
        self.plant(self.alice, self.post_id)
        self.plant(self.carol, self.post_id)
        self.assertEqual(self.call(unlike_post, self.alice), 1)
        self.assertEqual(self.call(unlike_post, self.alice), 1)
        self.assertEqual(self.call(unlike_post, self.bob), 1)
        self.assertEqual(self.like_rows(), [(self.carol, self.post_id)])

    def test_the_first_like_records_one_signal_and_a_repeat_none(self):
        seen = []

        def record(user_id, kind, *, post):
            seen.append((user_id, kind, post.id))

        with mock.patch('app.feed.likes.record_signal', side_effect=record):
            self.call(like_post, self.alice)
            self.call(like_post, self.alice)
        self.assertEqual(seen, [(self.alice, 'like', self.post_id)])

    def test_an_unlike_records_no_signal(self):
        self.plant(self.alice, self.post_id)
        with mock.patch('app.feed.likes.record_signal') as record:
            self.call(unlike_post, self.alice)
        record.assert_not_called()

    def stage_affinity(self, user_id, kind, *, post):
        """Like the ranking card's record_signal: it adds its row to the
        caller's transaction and never commits."""
        db.session.add(Affinity(user_id=user_id, kind='author',
                                ref_id=post.user_id, score=2.0))

    def affinity_rows(self):
        with self.app.app_context():
            return sorted(tuple(row) for row in db.session.execute(
                sa.select(Affinity.user_id, Affinity.kind, Affinity.ref_id)))

    def test_a_staged_signal_is_saved_with_the_like(self):
        with self.app.app_context():
            user = db.session.get(User, self.alice)
            post = db.session.get(Post, self.post_id)
            with mock.patch('app.feed.likes.record_signal',
                            side_effect=self.stage_affinity) as record:
                self.assertEqual(like_post(user, post), 1)
            record.assert_called_once()
            db.session.remove()
        self.assertEqual(self.affinity_rows(),
                         [(self.alice, 'author', self.bob)])
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id)])

    def test_a_repeat_like_stages_no_signal(self):
        self.plant(self.alice, self.post_id)
        with mock.patch('app.feed.likes.record_signal',
                        side_effect=self.stage_affinity) as record:
            self.assertEqual(self.call(like_post, self.alice), 1)
        record.assert_not_called()
        self.assertEqual(self.affinity_rows(), [])

    def test_a_like_that_lost_a_race_stages_no_signal(self):
        self.plant(self.alice, self.post_id)
        with self.app.app_context():
            user = db.session.get(User, self.alice)
            post = db.session.get(Post, self.post_id)
            db.session.expunge_all()
            real_get = db.session.get
            looked = []

            def get(model, key, *args, **kwargs):
                if model is PostLike and not looked:
                    looked.append(key)
                    return None
                return real_get(model, key, *args, **kwargs)

            with mock.patch.object(db.session, 'get', get), \
                    mock.patch('app.feed.likes.record_signal',
                               side_effect=self.stage_affinity) as record:
                self.assertEqual(like_post(user, post), 1)
            record.assert_not_called()
            db.session.remove()
        self.assertEqual(self.affinity_rows(), [])

    def test_a_failing_signal_leaves_no_like_row(self):
        def fail(user_id, kind, *, post):
            self.stage_affinity(user_id, kind, post=post)
            raise RuntimeError('the signal could not be recorded')

        with self.app.app_context():
            user = db.session.get(User, self.alice)
            post = db.session.get(Post, self.post_id)
            # pysqlite begins its transaction lazily, and a SAVEPOINT taken
            # with none open is committed when it is released: a real
            # statement first makes the like and the signal one transaction
            db.session.execute(sa.update(User).where(User.id == self.alice)
                               .values(username='alice'))
            with mock.patch('app.feed.likes.record_signal', side_effect=fail):
                with self.assertRaises(RuntimeError):
                    like_post(user, post)
            db.session.rollback()
            self.assertEqual(db.session.scalar(
                sa.select(sa.func.count()).select_from(PostLike)), 0)
            db.session.remove()
        self.assertEqual(self.like_rows(), [])
        self.assertEqual(self.affinity_rows(), [])

    def test_unliking_your_own_post_changes_nothing(self):
        self.plant(self.alice, self.post_id)
        self.assertEqual(self.call(unlike_post, self.bob), 1)
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id)])

    def test_your_own_post_is_a_403(self):
        with mock.patch('app.feed.likes.record_signal') as record:
            self.assertEqual(self.refused(like_post, self.bob), 403)
        record.assert_not_called()
        self.assertEqual(self.like_rows(), [])

    def test_a_hidden_post_is_a_404(self):
        self.hide(self.post_id)
        with mock.patch('app.feed.likes.record_signal') as record:
            self.assertEqual(self.refused(like_post, self.alice), 404)
        record.assert_not_called()
        self.assertEqual(self.like_rows(), [])

    def test_an_admin_cannot_like_a_hidden_post_either(self):
        admin = self.make_user('root', admin=True)
        self.hide(self.post_id)
        self.assertEqual(self.refused(like_post, admin), 404)

    def test_the_companion_of_an_unpublished_article_is_a_404(self):
        companion = self.unpublished_companion()
        self.assertEqual(self.refused(like_post, self.alice, companion), 404)
        with self.app.app_context():
            article = db.session.scalar(sa.select(Article))
            article.status = 'published'
            db.session.commit()
        self.assertEqual(self.call(like_post, self.alice, companion), 1)

    def test_a_like_can_be_taken_back_from_a_post_hidden_since(self):
        self.plant(self.alice, self.post_id)
        self.hide(self.post_id)
        self.assertEqual(self.call(unlike_post, self.alice), 0)
        self.assertEqual(self.like_rows(), [])

    def test_an_unlike_of_a_hidden_post_never_liked_is_a_404(self):
        self.hide(self.post_id)
        self.assertEqual(self.refused(unlike_post, self.alice), 404)

    def test_a_like_that_lost_a_race_answers_as_if_it_existed(self):
        self.plant(self.alice, self.post_id)
        looked = []
        with self.app.app_context():
            user = db.session.get(User, self.alice)
            post = db.session.get(Post, self.post_id)
            db.session.expunge_all()
            real_get = db.session.get

            def get(model, key, *args, **kwargs):
                if model is PostLike and not looked:
                    looked.append(key)
                    return None
                return real_get(model, key, *args, **kwargs)

            with mock.patch.object(db.session, 'get', get), \
                    mock.patch('app.feed.likes.record_signal') as record:
                self.assertEqual(like_post(user, post), 1)
            record.assert_not_called()
            self.assertEqual(like_post(db.session.get(User, self.carol),
                                       post), 2)
        self.assertEqual(looked, [(self.alice, self.post_id)])
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id),
                                            (self.carol, self.post_id)])

    def test_a_like_of_a_post_deleted_meanwhile_is_a_404(self):
        error = IntegrityError('insert', {}, Exception('constraint failed'))
        with mock.patch('app.feed.likes.db.session.flush',
                        side_effect=error):
            self.assertEqual(self.refused(like_post, self.alice), 404)
        self.assertEqual(self.like_rows(), [])

    def test_like_counts_has_every_id_and_zero_for_none(self):
        other = self.make_post(self.bob, 'a second post')
        self.plant(self.alice, self.post_id)
        self.plant(self.carol, self.post_id)
        with self.app.app_context():
            self.assertEqual(like_counts([self.post_id, other]),
                             {self.post_id: 2, other: 0})
            self.assertEqual(like_counts(iter([other])), {other: 0})
            self.assertEqual(like_counts([]), {})
            self.assertEqual(like_count(db.session.get(Post, self.post_id)), 2)
            self.assertEqual(like_count(db.session.get(Post, other)), 0)

    def test_liked_ids_are_the_users_own_among_those_asked_about(self):
        other = self.make_post(self.bob, 'a second post')
        third = self.make_post(self.bob, 'a third post')
        self.plant(self.alice, self.post_id)
        self.plant(self.carol, other)
        ids = (self.post_id, other, third)
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            carol = db.session.get(User, self.carol)
            self.assertEqual(liked_ids(alice, ids), {self.post_id})
            self.assertEqual(liked_ids(carol, iter(ids)), {other})
            self.assertEqual(liked_ids(alice, []), set())

    def test_an_anonymous_user_liked_nothing(self):
        self.plant(self.alice, self.post_id)
        with self.app.app_context():
            self.assertEqual(liked_ids(None, [self.post_id]), set())

    def test_post_dict_carries_the_like_count(self):
        def count():
            with self.app.app_context():
                return post_dict(db.session.get(Post, self.post_id))[
                    'like_count']

        self.assertEqual(count(), 0)
        self.call(like_post, self.alice)
        self.call(like_post, self.carol)
        self.assertEqual(count(), 2)


class LikeApiTests(LikeCase):
    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        self.alice_headers = self.auth(self.alice)
        self.bob_headers = self.auth(self.bob)

    def auth(self, user_id):
        with self.app.app_context():
            token = db.session.get(User, user_id).get_token()
            db.session.commit()
        return {'Authorization': 'Bearer ' + token}

    def url(self, post_id=None):
        return '/api/posts/%d/like' % (
            self.post_id if post_id is None else post_id)

    def test_anonymous_requests_are_401_with_only_an_error_key(self):
        for method in (self.client.post, self.client.delete):
            response = method(self.url())
            self.assertEqual(response.status_code, 401)
            self.assertEqual(list(response.get_json()), ['error'])
        response = self.client.post(
            self.url(), headers={'Authorization': 'Bearer not-a-token'})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(list(response.get_json()), ['error'])
        self.assertEqual(self.like_rows(), [])

    def test_post_likes_and_returns_the_count(self):
        response = self.client.post(self.url(), headers=self.alice_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'like_count': 1, 'liked': True})
        again = self.client.post(self.url(), headers=self.alice_headers)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json(), {'like_count': 1, 'liked': True})
        carol = self.client.post(self.url(),
                                 headers=self.auth(self.carol))
        self.assertEqual(carol.get_json(), {'like_count': 2, 'liked': True})
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id),
                                            (self.carol, self.post_id)])

    def test_delete_unlikes_and_returns_the_count(self):
        self.plant(self.alice, self.post_id)
        self.plant(self.carol, self.post_id)
        response = self.client.delete(self.url(), headers=self.alice_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'like_count': 1, 'liked': False})
        again = self.client.delete(self.url(), headers=self.alice_headers)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json(), {'like_count': 1, 'liked': False})
        self.assertEqual(self.like_rows(), [(self.carol, self.post_id)])

    def test_the_signal_is_recorded_once_per_new_like(self):
        with mock.patch('app.feed.likes.record_signal') as record:
            self.client.post(self.url(), headers=self.alice_headers)
            self.client.post(self.url(), headers=self.alice_headers)
        record.assert_called_once()
        self.assertEqual(record.call_args.args, (self.alice, 'like'))

    def test_your_own_post_is_a_403_with_a_message(self):
        response = self.client.post(self.url(), headers=self.bob_headers)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json(),
                         {'error': 'You cannot like your own post.'})
        self.assertEqual(self.like_rows(), [])

    def test_a_hidden_post_is_a_404_for_everyone(self):
        admin = self.make_user('root', admin=True)
        self.hide(self.post_id)
        for user_id in (self.alice, admin):
            headers = self.auth(user_id)
            response = self.client.post(self.url(), headers=headers)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.get_json(),
                             {'error': 'That post does not exist.'})
            response = self.client.delete(self.url(), headers=headers)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.like_rows(), [])

    def test_a_like_on_a_post_hidden_since_can_still_be_removed(self):
        self.plant(self.alice, self.post_id)
        self.hide(self.post_id)
        response = self.client.delete(self.url(), headers=self.alice_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'like_count': 0, 'liked': False})
        self.assertEqual(self.like_rows(), [])

    def test_unliking_your_own_post_is_a_200_that_changes_nothing(self):
        self.plant(self.alice, self.post_id)
        for _ in range(2):
            response = self.client.delete(self.url(),
                                          headers=self.bob_headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(),
                             {'like_count': 1, 'liked': False})
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id)])

    def test_the_companion_of_an_unpublished_article_is_a_404(self):
        companion = self.unpublished_companion()
        for method in (self.client.post, self.client.delete):
            response = method(self.url(companion),
                              headers=self.alice_headers)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.get_json(),
                             {'error': 'That post does not exist.'})
        self.assertEqual(self.like_rows(), [])
        with self.app.app_context():
            db.session.scalar(sa.select(Article)).status = 'published'
            db.session.commit()
        response = self.client.post(self.url(companion),
                                    headers=self.alice_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'like_count': 1, 'liked': True})

    def test_a_missing_or_oversize_id_is_a_404(self):
        for post_id in (self.post_id + 100, 0, 2 ** 63, 2 ** 63 - 1):
            for method in (self.client.post, self.client.delete):
                response = method(self.url(post_id),
                                  headers=self.alice_headers)
                self.assertEqual(response.status_code, 404, post_id)

    def test_get_is_not_allowed(self):
        response = self.client.get(self.url(), headers=self.alice_headers)
        self.assertEqual(response.status_code, 405)


class LikeWebTests(LikeCase):
    def setUp(self):
        super().setUp()
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def get_html(self, url, client=None):
        response = (client or self.alice_client).get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def toggle(self, html, post_id):
        match = re.search(
            r'<button[^>]*data-testid="like-toggle-%d"[^>]*>' % post_id, html)
        return match.group(0) if match else None

    def count_text(self, html, post_id):
        match = re.search(
            r'data-testid="like-count-%d">([^<]*)<' % post_id, html)
        return match.group(1) if match else None

    def test_the_button_toggles_a_like_on_and_off(self):
        html = self.get_html('/explore')
        button = self.toggle(html, self.post_id)
        self.assertIn('aria-label="Like post"', button)
        self.assertIn('aria-pressed="false"', button)
        self.assertEqual(self.count_text(html, self.post_id), '0 likes')
        self.assertIn('action="/post/%d/like"' % self.post_id, html)

        response = self.alice_client.post(
            '/post/%d/like' % self.post_id, data={'next': '/explore'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/explore#post%d' % self.post_id)
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id)])
        html = self.get_html('/explore')
        button = self.toggle(html, self.post_id)
        self.assertIn('aria-label="Unlike post"', button)
        self.assertIn('aria-pressed="true"', button)
        self.assertEqual(self.count_text(html, self.post_id), '1 like')
        self.assertIn('action="/post/%d/unlike"' % self.post_id, html)

        response = self.alice_client.post(
            '/post/%d/unlike' % self.post_id, data={'next': '/explore'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.like_rows(), [])
        html = self.get_html('/explore')
        self.assertIn('aria-label="Like post"',
                      self.toggle(html, self.post_id))
        self.assertEqual(self.count_text(html, self.post_id), '0 likes')

    def test_a_double_submit_does_not_flip_the_state(self):
        for _ in range(2):
            response = self.alice_client.post('/post/%d/like' % self.post_id)
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id)])
        for _ in range(2):
            response = self.alice_client.post(
                '/post/%d/unlike' % self.post_id)
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.like_rows(), [])

    def test_the_count_adds_up_across_users(self):
        self.plant(self.carol, self.post_id)
        self.alice_client.post('/post/%d/like' % self.post_id)
        html = self.get_html('/explore')
        self.assertEqual(self.count_text(html, self.post_id), '2 likes')
        html = self.get_html('/user/bob')
        self.assertIn('aria-label="Unlike post"',
                      self.toggle(html, self.post_id))
        self.assertEqual(self.count_text(html, self.post_id), '2 likes')

    def test_there_is_no_button_on_your_own_post_but_the_count_shows(self):
        html = self.get_html('/explore', self.bob_client)
        self.assertIsNone(self.toggle(html, self.post_id))
        self.assertIsNone(self.count_text(html, self.post_id))
        self.plant(self.alice, self.post_id)
        html = self.get_html('/explore', self.bob_client)
        self.assertIsNone(self.toggle(html, self.post_id))
        self.assertEqual(self.count_text(html, self.post_id), '1 like')

    def test_a_hidden_post_has_no_button_even_for_an_admin(self):
        self.make_user('root', admin=True)
        self.hide(self.post_id)
        self.plant(self.carol, self.post_id)
        client = self.sign_in('root')
        html = self.get_html('/explore', client)
        self.assertIn('data-testid="unhide-post-%d"' % self.post_id, html)
        self.assertIsNone(self.toggle(html, self.post_id))
        self.assertIsNone(self.count_text(html, self.post_id))
        response = client.post('/post/%d/like' % self.post_id)
        self.assertEqual(response.status_code, 404)

    def test_the_button_shows_on_the_profile_search_and_bookmarks_pages(self):
        self.plant(self.carol, self.post_id)
        with self.app.app_context():
            db.session.add(Bookmark(user_id=self.alice, post_id=self.post_id))
            db.session.commit()
        with mock.patch('app.models.query_index',
                        return_value=([self.post_id], 1)):
            for page in ('/user/bob', '/search?q=hello', '/bookmarks'):
                html = self.get_html(page)
                self.assertIn('aria-label="Like post"',
                              self.toggle(html, self.post_id), page)
                self.assertEqual(self.count_text(html, self.post_id),
                                 '1 like', page)
                form = re.search(
                    r'<form[^>]*action="/post/%d/like".*?</form>'
                    % self.post_id, html, re.S)
                self.assertIn('name="next" value="%s"' % page,
                              form.group(0), page)
        response = self.alice_client.post(
            '/post/%d/like' % self.post_id, data={'next': '/search?q=hello'})
        self.assertEqual(response.headers['Location'],
                         '/search?q=hello#post%d' % self.post_id)
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id),
                                            (self.carol, self.post_id)])

    def test_a_card_with_nothing_to_show_renders_nothing(self):
        hidden = self.make_post(self.bob, 'hidden one', hidden=True)
        self.plant(self.carol, hidden)
        with self.app.test_request_context('/'):
            login_user(db.session.get(User, self.bob))
            for post_id, counts in ((self.post_id, {}), (hidden, {hidden: 1})):
                html = render_template(
                    'post/actions/_like.html',
                    post=db.session.get(Post, post_id),
                    like_counts=counts, liked_post_ids=set())
                self.assertEqual(html, '', post_id)

    def test_an_anonymous_viewer_gets_the_count_and_no_button(self):
        self.plant(self.carol, self.post_id)
        with self.app.test_request_context('/'):
            html = render_template(
                'post/actions/_like.html',
                post=db.session.get(Post, self.post_id),
                like_counts={self.post_id: 1}, liked_post_ids=set())
        self.assertIsNone(self.toggle(html, self.post_id))
        self.assertEqual(self.count_text(html, self.post_id), '1 like')
        with self.app.test_request_context('/'):
            html = render_template(
                'post/actions/_like.html',
                post=db.session.get(Post, self.post_id),
                like_counts={}, liked_post_ids=set())
        self.assertEqual(html, '')

    def test_a_page_reads_the_likes_in_two_queries(self):
        for n in range(4):
            self.plant(self.carol, self.make_post(self.bob, 'post %d' % n))
        seen = []

        def count(conn, cursor, statement, *rest):
            if 'post_like' in statement:
                seen.append(statement)

        with self.app.app_context():
            engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', count)
        try:
            self.get_html('/explore')
        finally:
            sa.event.remove(engine, 'before_cursor_execute', count)
        self.assertEqual(len(seen), 2, seen)

    def test_a_signed_out_post_goes_to_the_sign_in_page(self):
        anonymous = self.app.test_client()
        for suffix in ('like', 'unlike'):
            response = anonymous.post('/post/%d/%s' % (self.post_id, suffix))
            self.assertEqual(response.status_code, 302)
            self.assertIn('/auth/login', response.headers['Location'])
        self.assertEqual(self.like_rows(), [])

    def test_the_routes_take_post_only(self):
        for suffix in ('like', 'unlike'):
            response = self.alice_client.get(
                '/post/%d/%s' % (self.post_id, suffix))
            self.assertEqual(response.status_code, 405)

    def test_your_own_post_is_a_403(self):
        response = self.bob_client.post('/post/%d/like' % self.post_id)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.like_rows(), [])

    def test_unliking_your_own_post_is_idempotent(self):
        self.plant(self.alice, self.post_id)
        for _ in range(2):
            response = self.bob_client.post('/post/%d/unlike' % self.post_id)
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id)])

    def test_a_like_on_a_post_hidden_since_can_still_be_removed(self):
        self.plant(self.alice, self.post_id)
        self.hide(self.post_id)
        response = self.alice_client.post('/post/%d/unlike' % self.post_id,
                                          data={'next': '/explore'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/explore#post%d' % self.post_id)
        self.assertEqual(self.like_rows(), [])
        response = self.alice_client.post('/post/%d/unlike' % self.post_id)
        self.assertEqual(response.status_code, 404)

    def test_a_hidden_missing_or_oversize_post_is_a_404(self):
        hidden = self.make_post(self.bob, 'hidden one', hidden=True)
        for post_id in (hidden, self.post_id + 100, 2 ** 63):
            for suffix in ('like', 'unlike'):
                response = self.alice_client.post(
                    '/post/%d/%s' % (post_id, suffix))
                self.assertEqual(response.status_code, 404, (post_id, suffix))
        self.assertEqual(self.like_rows(), [])

    def test_next_must_stay_on_the_site(self):
        response = self.alice_client.post(
            '/post/%d/like' % self.post_id, data={'next': '//evil.example'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '#post%d' % self.post_id))
        self.assertNotIn('evil.example', response.headers['Location'])


class LikeCsrfTests(LikeCase):
    config = CsrfConfig

    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        html = self.client.get('/auth/login').get_data(as_text=True)
        response = self.client.post('/auth/login', data={
            'username': 'alice', 'password': 'cat',
            'csrf_token': self.token_of(html)})
        self.assertEqual(response.status_code, 302)

    def token_of(self, html):
        return re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                         html).group(1)

    def form_of(self, html, action):
        return re.search(r'<form[^>]*action="%s".*?</form>' % action,
                         html, re.S).group(0)

    def test_a_post_without_the_token_changes_nothing_and_says_so(self):
        response = self.client.post('/post/%d/like' % self.post_id)
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn('The form has expired. Reload the page and try again.',
                      html)
        self.assertEqual(self.like_rows(), [])

    def test_the_button_carries_a_token_that_works(self):
        html = self.client.get('/explore').get_data(as_text=True)
        form = self.form_of(html, '/post/%d/like' % self.post_id)
        response = self.client.post('/post/%d/like' % self.post_id, data={
            'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.like_rows(), [(self.alice, self.post_id)])
        html = self.client.get('/explore').get_data(as_text=True)
        form = self.form_of(html, '/post/%d/unlike' % self.post_id)
        response = self.client.post('/post/%d/unlike' % self.post_id, data={
            'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.like_rows(), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
