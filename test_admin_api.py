#!/usr/bin/env python
from datetime import datetime, timezone, timedelta
import re
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post, Bookmark
from config import Config


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


class AdminApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            admin = User(username='admin', email='admin@example.com',
                         is_admin=True)
            john = User(username='john', email='john@example.com')
            susan = User(username='susan', email='susan@example.com')
            db.session.add_all([admin, john, susan])
            now = datetime.now(timezone.utc)
            posts = [Post(body=f'post {n}', author=john, language='en',
                          timestamp=now + timedelta(seconds=n))
                     for n in range(1, 6)]
            db.session.add_all(posts)
            db.session.commit()
            self.admin_id = admin.id
            self.john_id = john.id
            self.susan_id = susan.id
            self.post_ids = [p.id for p in posts]
            self.admin_token = admin.get_token()
            self.john_token = john.get_token()
            self.susan_token = susan.get_token()
            db.session.commit()
        self.now = now

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def auth(self, token):
        return {'Authorization': f'Bearer {token}'}

    def plant(self, user_id, post_id, seconds):
        with self.app.app_context():
            db.session.add(Bookmark(
                user_id=user_id, post_id=post_id,
                timestamp=self.now + timedelta(seconds=seconds)))
            db.session.commit()

    def plant_all(self, user_id):
        for n, post_id in enumerate(self.post_ids):
            self.plant(user_id, post_id, n * 10)

    def set_hidden(self, *post_ids):
        with self.app.app_context():
            for post_id in post_ids:
                db.session.get(Post, post_id).hidden = True
            db.session.commit()

    def hidden_ids(self):
        with self.app.app_context():
            return sorted(db.session.scalars(
                sa.select(Post.id).where(Post.hidden == True)))

    def bookmark_keys(self):
        with self.app.app_context():
            rows = db.session.execute(
                sa.select(Bookmark.user_id, Bookmark.post_id)).all()
            return sorted(tuple(row) for row in rows)

    def hide(self, post_id, token=None):
        headers = self.auth(token) if token else None
        return self.client.post(f'/api/posts/{post_id}/hide', headers=headers)

    def unhide(self, post_id, token=None):
        headers = self.auth(token) if token else None
        return self.client.post(f'/api/posts/{post_id}/unhide',
                                headers=headers)

    def list_url(self, user_id=None):
        return f'/api/users/{user_id or self.john_id}/bookmarks'

    def item_url(self, post_id, user_id=None):
        return f'{self.list_url(user_id)}/{post_id}'

    def bookmarked_post_ids(self, token, **params):
        response = self.client.get(self.list_url(), query_string=params,
                                   headers=self.auth(token))
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        return [item['post_id'] for item in body['items']], body

    def test_no_token_is_401(self):
        p = self.post_ids[0]
        self.set_hidden(self.post_ids[1])
        for response in (self.hide(p), self.unhide(self.post_ids[1])):
            self.assertEqual(response.status_code, 401)
        self.assertEqual(self.hidden_ids(), [self.post_ids[1]])

    def test_invalid_token_is_401(self):
        p = self.post_ids[0]
        for response in (self.hide(p, 'not-a-real-token'),
                         self.unhide(p, 'not-a-real-token')):
            self.assertEqual(response.status_code, 401)
        self.assertEqual(self.hidden_ids(), [])

    def test_non_admin_is_403(self):
        p, q = self.post_ids[:2]
        self.set_hidden(q)
        for token in (self.john_token, self.susan_token):
            for response in (self.hide(p, token), self.unhide(q, token)):
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.get_json(), {'error': 'Forbidden'})
        self.assertEqual(self.hidden_ids(), [q])

    def test_non_admin_is_403_before_the_post_lookup(self):
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        unknown = max(self.post_ids) + 100
        with self.app.app_context():
            engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            responses = [
                self.hide(unknown, self.susan_token),
                self.unhide(unknown, self.susan_token),
                self.hide(0, self.susan_token),
                self.hide(2 ** 63, self.susan_token),
                self.unhide(2 ** 80, self.susan_token),
            ]
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        for response in responses:
            self.assertEqual(response.status_code, 403)
        self.assertTrue(statements)
        for statement in statements:
            self.assertIsNone(
                re.search(r'\b(post|bookmark)\b', statement, re.IGNORECASE),
                statement)

    def test_admin_unknown_or_out_of_range_id_is_404(self):
        unknown = max(self.post_ids) + 100
        for post_id in (unknown, 0, 2 ** 63, 2 ** 80):
            for response in (self.hide(post_id, self.admin_token),
                             self.unhide(post_id, self.admin_token)):
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.get_json(), {'error': 'Not Found'})
        self.assertEqual(self.hidden_ids(), [])

    def test_admin_hides_and_unhides(self):
        p = self.post_ids[0]
        response = self.hide(p, self.admin_token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'id': p, 'hidden': True})
        self.assertEqual(self.hidden_ids(), [p])
        response = self.unhide(p, self.admin_token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'id': p, 'hidden': False})
        self.assertEqual(self.hidden_ids(), [])

    def test_hide_and_unhide_are_idempotent(self):
        p = self.post_ids[0]
        for _ in range(2):
            response = self.hide(p, self.admin_token)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(), {'id': p, 'hidden': True})
            self.assertEqual(self.hidden_ids(), [p])
        for _ in range(2):
            response = self.unhide(p, self.admin_token)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(), {'id': p, 'hidden': False})
            self.assertEqual(self.hidden_ids(), [])

    def test_unhide_of_a_visible_post_is_200(self):
        p = self.post_ids[0]
        response = self.unhide(p, self.admin_token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'id': p, 'hidden': False})

    def test_hidden_post_leaves_a_non_admin_bookmark_list(self):
        self.plant_all(self.john_id)
        ids, body = self.bookmarked_post_ids(self.john_token)
        self.assertEqual(ids, list(reversed(self.post_ids)))
        self.assertEqual(body['_meta']['total_items'], 5)
        response = self.hide(self.post_ids[3], self.admin_token)
        self.assertEqual(response.status_code, 200)
        ids, body = self.bookmarked_post_ids(self.john_token)
        self.assertEqual(ids, [self.post_ids[i] for i in (4, 2, 1, 0)])
        self.assertEqual(body['_meta']['total_items'], 4)

    def test_hidden_posts_are_excluded_from_paging(self):
        self.plant_all(self.john_id)
        self.set_hidden(self.post_ids[3], self.post_ids[1])
        visible = [self.post_ids[i] for i in (4, 2, 0)]

        ids, body = self.bookmarked_post_ids(self.john_token, per_page=2)
        self.assertEqual(ids, visible[:2])
        self.assertEqual(body['_meta']['total_items'], 3)
        self.assertEqual(body['_meta']['total_pages'], 2)
        self.assertIsNotNone(body['_links']['next'])
        self.assertIsNone(body['_links']['prev'])

        ids, body = self.bookmarked_post_ids(self.john_token, per_page=2,
                                             page=2)
        self.assertEqual(ids, visible[2:])
        self.assertEqual(body['_meta']['total_items'], 3)
        self.assertIsNone(body['_links']['next'])
        self.assertIsNotNone(body['_links']['prev'])

        ids, body = self.bookmarked_post_ids(self.john_token, per_page=3)
        self.assertEqual(ids, visible)
        self.assertEqual(body['_meta']['total_pages'], 1)
        self.assertIsNone(body['_links']['next'])

    def test_admin_still_lists_hidden_bookmarks(self):
        self.plant_all(self.admin_id)
        self.set_hidden(self.post_ids[3], self.post_ids[1])
        response = self.client.get(self.list_url(self.admin_id),
                                   headers=self.auth(self.admin_token))
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual([item['post_id'] for item in body['items']],
                         list(reversed(self.post_ids)))
        self.assertEqual(body['_meta']['total_items'], 5)

    def test_unhide_brings_the_bookmark_back(self):
        self.plant_all(self.john_id)
        hidden = self.post_ids[2]
        self.hide(hidden, self.admin_token)
        ids, body = self.bookmarked_post_ids(self.john_token)
        self.assertNotIn(hidden, ids)
        self.assertEqual(body['_meta']['total_items'], 4)
        self.assertEqual(len(self.bookmark_keys()), 5)

        self.unhide(hidden, self.admin_token)
        ids, body = self.bookmarked_post_ids(self.john_token)
        self.assertEqual(ids, list(reversed(self.post_ids)))
        self.assertEqual(body['_meta']['total_items'], 5)

    def test_bookmark_post_on_a_hidden_post_is_404_for_a_non_admin(self):
        hidden = self.post_ids[0]
        self.set_hidden(hidden)
        response = self.client.post(self.list_url(), json={'post_id': hidden},
                                    headers=self.auth(self.john_token))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {'error': 'Not Found'})
        self.assertEqual(self.bookmark_keys(), [])

    def test_bookmark_delete_on_a_hidden_post_is_404_for_a_non_admin(self):
        hidden = self.post_ids[0]
        self.plant(self.john_id, hidden, 10)
        self.set_hidden(hidden)
        response = self.client.delete(self.item_url(hidden),
                                      headers=self.auth(self.john_token))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {'error': 'Not Found'})
        self.assertEqual(self.bookmark_keys(), [(self.john_id, hidden)])

    def test_admin_can_bookmark_and_unbookmark_a_hidden_post(self):
        hidden = self.post_ids[0]
        self.set_hidden(hidden)
        headers = self.auth(self.admin_token)
        response = self.client.post(self.list_url(self.admin_id),
                                    json={'post_id': hidden}, headers=headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['post_id'], hidden)
        self.assertEqual(self.bookmark_keys(), [(self.admin_id, hidden)])
        response = self.client.delete(self.item_url(hidden, self.admin_id),
                                      headers=headers)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.bookmark_keys(), [])

    def test_visible_posts_still_bookmark_for_a_non_admin(self):
        hidden, visible = self.post_ids[:2]
        self.set_hidden(hidden)
        headers = self.auth(self.john_token)
        response = self.client.post(self.list_url(), json={'post_id': visible},
                                    headers=headers)
        self.assertEqual(response.status_code, 201)
        response = self.client.delete(self.item_url(visible), headers=headers)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.bookmark_keys(), [])

    def test_owner_check_still_runs_before_the_hidden_check(self):
        hidden = self.post_ids[0]
        self.plant(self.john_id, hidden, 10)
        self.set_hidden(hidden)
        headers = self.auth(self.susan_token)
        responses = [
            self.client.get(self.list_url(), headers=headers),
            self.client.post(self.list_url(), json={'post_id': hidden},
                             headers=headers),
            self.client.delete(self.item_url(hidden), headers=headers),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.bookmark_keys(), [(self.john_id, hidden)])


if __name__ == '__main__':
    unittest.main(verbosity=2)
