#!/usr/bin/env python
from datetime import datetime, timezone, timedelta
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import create_app, db
from app.models import User, Post, Bookmark
from config import Config


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


class BookmarksApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            john = User(username='john', email='john@example.com')
            susan = User(username='susan', email='susan@example.com')
            db.session.add_all([john, susan])
            now = datetime.now(timezone.utc)
            posts = [Post(body=f'post {n}', author=john, language='en',
                          timestamp=now + timedelta(seconds=n))
                     for n in range(1, 6)]
            db.session.add_all(posts)
            db.session.commit()
            self.john_id = john.id
            self.susan_id = susan.id
            self.post_ids = [p.id for p in posts]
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

    def bookmark_keys(self):
        with self.app.app_context():
            rows = db.session.execute(
                sa.select(Bookmark.user_id, Bookmark.post_id)).all()
            return sorted(tuple(row) for row in rows)

    def list_url(self, user_id=None):
        return f'/api/users/{user_id or self.john_id}/bookmarks'

    def item_url(self, post_id, user_id=None):
        return f'{self.list_url(user_id)}/{post_id}'

    def test_no_token_is_401(self):
        p = self.post_ids[0]
        self.plant(self.john_id, p, 10)
        responses = [
            self.client.get(self.list_url()),
            self.client.post(self.list_url(), json={'post_id': p}),
            self.client.delete(self.item_url(p)),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 401)
        self.assertEqual(self.bookmark_keys(), [(self.john_id, p)])

    def test_invalid_token_is_401(self):
        headers = self.auth('not-a-real-token')
        p = self.post_ids[0]
        responses = [
            self.client.get(self.list_url(), headers=headers),
            self.client.post(self.list_url(), json={'post_id': p},
                             headers=headers),
            self.client.delete(self.item_url(p), headers=headers),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 401)
        self.assertEqual(self.bookmark_keys(), [])

    def test_other_users_token_is_403_on_all_verbs(self):
        p = self.post_ids[0]
        self.plant(self.john_id, p, 10)
        headers = self.auth(self.susan_token)
        responses = [
            self.client.get(self.list_url(), headers=headers),
            self.client.post(self.list_url(), json={'post_id': p},
                             headers=headers),
            self.client.delete(self.item_url(p), headers=headers),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.get_json(), {'error': 'Forbidden'})
        self.assertEqual(self.bookmark_keys(), [(self.john_id, p)])

    def test_forbidden_before_any_lookup(self):
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        headers = self.auth(self.susan_token)
        unknown_post = max(self.post_ids) + 100
        with self.app.app_context():
            engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            responses = [
                self.client.get(self.list_url(9999), headers=headers),
                self.client.post(self.list_url(9999),
                                 json={'post_id': unknown_post},
                                 headers=headers),
                self.client.post(self.list_url(), json={'post_id': 'x'},
                                 headers=headers),
                self.client.delete(self.item_url(unknown_post, 9999),
                                   headers=headers),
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

    def test_unknown_post_is_404(self):
        headers = self.auth(self.john_token)
        unknown = max(self.post_ids) + 100
        response = self.client.post(self.list_url(), json={'post_id': unknown},
                                    headers=headers)
        self.assertEqual(response.status_code, 404)
        response = self.client.delete(self.item_url(unknown), headers=headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.bookmark_keys(), [])

    def test_post_id_beyond_integer_range_is_404(self):
        headers = self.auth(self.john_token)
        huge = 2 ** 70
        for post_id in (0, -1, huge):
            response = self.client.post(self.list_url(),
                                        json={'post_id': post_id},
                                        headers=headers)
            self.assertEqual(response.status_code, 404, post_id)
        response = self.client.delete(self.item_url(huge), headers=headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.bookmark_keys(), [])

    def test_bad_body_is_400(self):
        headers = self.auth(self.john_token)
        bodies = [
            {'json': {}},
            {'json': {'other': 1}},
            {'json': {'post_id': None}},
            {'json': {'post_id': 'abc'}},
            {'json': {'post_id': str(self.post_ids[0])}},
            {'json': {'post_id': 1.5}},
            {'json': {'post_id': True}},
            {'json': {'post_id': [self.post_ids[0]]}},
            {'json': [self.post_ids[0]]},
            {'json': 'text'},
            {'data': 'not json at all'},
            {'data': '{"post_id": ', 'content_type': 'application/json'},
            {},
        ]
        for body in bodies:
            response = self.client.post(self.list_url(), headers=headers,
                                        **body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json()['error'], 'Bad Request')
        self.assertEqual(self.bookmark_keys(), [])

    def test_add_is_201_then_200(self):
        headers = self.auth(self.john_token)
        p = self.post_ids[1]
        first = self.client.post(self.list_url(), json={'post_id': p},
                                 headers=headers)
        self.assertEqual(first.status_code, 201)
        item = first.get_json()
        self.assertEqual(item['post_id'], p)
        self.assertEqual(item['post']['id'], p)
        self.assertEqual(item['post']['body'], 'post 2')
        self.assertEqual(item['post']['username'], 'john')
        self.assertEqual(item['post']['user_id'], self.john_id)
        self.assertEqual(item['post']['language'], 'en')
        self.assertIn('bookmarked_at', item)
        second = self.client.post(self.list_url(), json={'post_id': p},
                                  headers=headers)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json(), item)
        self.assertEqual(self.bookmark_keys(), [(self.john_id, p)])

    def test_concurrent_double_add_is_200(self):
        headers = self.auth(self.john_token)
        p = self.post_ids[0]
        self.plant(self.john_id, p, 10)
        real_get_bookmark = User.get_bookmark
        lookups = []

        def blind_first_lookup(user, post_id):
            lookups.append(post_id)
            if len(lookups) == 1:
                return None
            return real_get_bookmark(user, post_id)

        with mock.patch.object(User, 'get_bookmark', blind_first_lookup):
            response = self.client.post(self.list_url(), json={'post_id': p},
                                        headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['post_id'], p)
        self.assertEqual(len(lookups), 2)
        self.assertEqual(self.bookmark_keys(), [(self.john_id, p)])

    def test_integrity_error_without_a_row_is_404(self):
        headers = self.auth(self.john_token)
        p = self.post_ids[0]
        error = IntegrityError('INSERT INTO bookmark', {}, Exception('failed'))
        with mock.patch.object(db.session, 'commit', side_effect=error):
            response = self.client.post(self.list_url(), json={'post_id': p},
                                        headers=headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.bookmark_keys(), [])

    def test_remove_is_204_then_404(self):
        headers = self.auth(self.john_token)
        p1, p2 = self.post_ids[:2]
        self.plant(self.john_id, p1, 10)
        self.plant(self.john_id, p2, 20)
        first = self.client.delete(self.item_url(p1), headers=headers)
        self.assertEqual(first.status_code, 204)
        self.assertEqual(first.data, b'')
        second = self.client.delete(self.item_url(p1), headers=headers)
        self.assertEqual(second.status_code, 404)
        self.assertEqual(self.bookmark_keys(), [(self.john_id, p2)])

    def test_list_is_newest_bookmarked_first(self):
        headers = self.auth(self.john_token)
        p1, p2, p3, p4 = self.post_ids[:4]
        self.plant(self.john_id, p2, 10)
        self.plant(self.john_id, p3, 20)
        self.plant(self.john_id, p1, 30)
        self.plant(self.john_id, p4, 20)
        response = self.client.get(self.list_url(), headers=headers)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual([i['post_id'] for i in data['items']],
                         [p1, p4, p3, p2])
        self.assertEqual(data['items'][0]['post']['body'], 'post 1')
        self.assertEqual(data['items'][0]['post']['username'], 'john')
        self.assertEqual(data['_meta'], {'page': 1, 'per_page': 10,
                                         'total_pages': 1, 'total_items': 4})
        self.assertEqual(data['_links']['self'],
                         f'{self.list_url()}?page=1&per_page=10')
        self.assertIsNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])

    def test_list_pagination(self):
        headers = self.auth(self.john_token)
        for seconds, p in enumerate(self.post_ids, start=1):
            self.plant(self.john_id, p, seconds)
        newest_first = list(reversed(self.post_ids))

        page1 = self.client.get(self.list_url() + '?page=1&per_page=2',
                                headers=headers).get_json()
        self.assertEqual([i['post_id'] for i in page1['items']],
                         newest_first[:2])
        self.assertEqual(page1['_meta'], {'page': 1, 'per_page': 2,
                                          'total_pages': 3, 'total_items': 5})
        self.assertEqual(page1['_links']['next'],
                         f'{self.list_url()}?page=2&per_page=2')
        self.assertIsNone(page1['_links']['prev'])

        page3 = self.client.get(self.list_url() + '?page=3&per_page=2',
                                headers=headers).get_json()
        self.assertEqual([i['post_id'] for i in page3['items']],
                         newest_first[4:])
        self.assertIsNone(page3['_links']['next'])
        self.assertEqual(page3['_links']['prev'],
                         f'{self.list_url()}?page=2&per_page=2')

        past_the_end = self.client.get(self.list_url() + '?page=9&per_page=2',
                                       headers=headers).get_json()
        self.assertEqual(past_the_end['items'], [])

    def test_list_per_page_is_capped_at_100(self):
        headers = self.auth(self.john_token)
        response = self.client.get(self.list_url() + '?per_page=1000',
                                   headers=headers)
        self.assertEqual(response.get_json()['_meta']['per_page'], 100)

    def test_list_is_empty_without_bookmarks(self):
        response = self.client.get(self.list_url(),
                                   headers=self.auth(self.john_token))
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta']['total_items'], 0)

    def test_lists_never_mix_users(self):
        p1, p2, p3 = self.post_ids[:3]
        self.plant(self.john_id, p1, 10)
        self.plant(self.susan_id, p2, 20)
        self.plant(self.susan_id, p3, 30)
        self.plant(self.susan_id, p1, 40)

        john = self.client.get(self.list_url(self.john_id),
                               headers=self.auth(self.john_token)).get_json()
        susan = self.client.get(self.list_url(self.susan_id),
                                headers=self.auth(self.susan_token)).get_json()
        self.assertEqual([i['post_id'] for i in john['items']], [p1])
        self.assertEqual(john['_meta']['total_items'], 1)
        self.assertEqual([i['post_id'] for i in susan['items']],
                         [p1, p3, p2])
        self.assertEqual(susan['_meta']['total_items'], 3)

    def test_add_and_remove_only_touch_own_rows(self):
        p = self.post_ids[0]
        self.plant(self.susan_id, p, 10)
        response = self.client.post(self.list_url(), json={'post_id': p},
                                    headers=self.auth(self.john_token))
        self.assertEqual(response.status_code, 201)
        response = self.client.delete(self.item_url(p),
                                      headers=self.auth(self.john_token))
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.bookmark_keys(), [(self.susan_id, p)])


if __name__ == '__main__':
    unittest.main(verbosity=2)
