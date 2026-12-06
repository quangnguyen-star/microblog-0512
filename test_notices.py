#!/usr/bin/env python
from datetime import datetime, timedelta
import html
import re
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post, Notice
from app.moderation import utcnow
from config import Config

GENERIC = 'You have a new notification.'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    POSTS_PER_PAGE = 3


def notice_ids(page_html):
    return [int(n) for n in
            re.findall(r'data-testid="notice-(\d+)"', page_html)]


def new_badge_ids(page_html):
    return [int(n) for n in
            re.findall(r'data-testid="notice-new-(\d+)"', page_html)]


def notice_text(page_html, notice_id):
    """The visible text of one notice row, tags removed, spaces collapsed."""
    match = re.search(
        r'<li[^>]*data-testid="notice-%d"[^>]*>(.*?)</li>' % notice_id,
        page_html, re.DOTALL)
    assert match, f'notice {notice_id} is not on the page'
    text = html.unescape(re.sub(r'<[^>]+>', ' ', match.group(1)))
    return ' '.join(text.split())


class NoticesCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            alice = User(username='alice', email='alice@example.com')
            alice.set_password('cat')
            bob = User(username='bob', email='bob@example.com')
            bob.set_password('cat')
            db.session.add_all([alice, bob])
            db.session.commit()
            post = Post(body='secret post body', author=bob, language='en')
            db.session.add(post)
            db.session.commit()
            self.alice = alice.id
            self.bob = bob.id
            self.post = post.id
            self.alice_token = alice.get_token()
            self.bob_token = bob.get_token()
            db.session.commit()
        self.base = datetime(2026, 1, 1, 12, 0, 0)
        self.client = self.sign_in('alice')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def seed(self, user_id, kind='user_warned', seconds=0, read=False,
             post_id=None, **data):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            post = db.session.get(Post, post_id) if post_id else None
            notice = Notice.send(user, kind, post=post, **data)
            notice.created_at = self.base + timedelta(seconds=seconds)
            if read:
                notice.read_at = self.base
            db.session.commit()
            return notice.id

    def seed_raw(self, user_id, kind, data_json, seconds=0):
        with self.app.app_context():
            notice = Notice(user_id=user_id, kind=kind, data_json=data_json,
                            created_at=self.base + timedelta(seconds=seconds))
            db.session.add(notice)
            db.session.commit()
            return notice.id

    def read_flags(self, user_id):
        with self.app.app_context():
            rows = db.session.execute(
                sa.select(Notice.id, Notice.read_at).where(
                    Notice.user_id == user_id).order_by(Notice.id)).all()
            return {row.id: row.read_at is not None for row in rows}

    def get_inbox(self, url='/inbox', client=None):
        response = (client or self.client).get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def auth(self, token):
        return {'Authorization': f'Bearer {token}'}

    def test_signed_out_visitor_is_sent_to_login(self):
        self.seed(self.alice)
        response = self.app.test_client().get('/inbox')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_empty_state(self):
        page = self.get_inbox()
        self.assertIn('<h1>Notifications</h1>', page)
        self.assertIn('data-testid="notices-empty"', page)
        self.assertIn('No notifications yet.', page)
        self.assertEqual(notice_ids(page), [])

    def test_list_is_not_empty_state(self):
        self.seed(self.alice)
        page = self.get_inbox()
        self.assertNotIn('notices-empty', page)
        self.assertNotIn('No notifications yet.', page)

    def test_newest_first_and_paging(self):
        ids = [self.seed(self.alice, seconds=n) for n in range(7)]
        newest_first = list(reversed(ids))

        page1 = self.get_inbox()
        self.assertEqual(notice_ids(page1), newest_first[:3])
        self.assertIn('href="/inbox?page=2"', page1)
        self.assertIn('Newer notifications', page1)
        self.assertIn('Older notifications', page1)

        page2 = self.get_inbox('/inbox?page=2')
        self.assertEqual(notice_ids(page2), newest_first[3:6])
        self.assertIn('href="/inbox?page=1"', page2)
        self.assertIn('href="/inbox?page=3"', page2)

        page3 = self.get_inbox('/inbox?page=3')
        self.assertEqual(notice_ids(page3), newest_first[6:])
        self.assertNotIn('href="/inbox?page=4"', page3)

    def test_equal_timestamps_fall_back_to_newest_id_first(self):
        ids = [self.seed(self.alice, seconds=5) for _ in range(3)]
        self.assertEqual(notice_ids(self.get_inbox()), list(reversed(ids)))

    def test_page_past_the_end_goes_to_the_last_page(self):
        for n in range(4):
            self.seed(self.alice, seconds=n)
        response = self.client.get('/inbox?page=99')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/inbox?page=2')

    def test_junk_page_numbers_do_not_fail(self):
        self.seed(self.alice)
        for page in ('0', '-4', 'abc', '99999999999999999999'):
            response = self.client.get('/inbox?page=' + page)
            self.assertIn(response.status_code, (200, 302), page)
        self.assertEqual(len(notice_ids(self.get_inbox('/inbox?page=0'))), 1)

    def test_text_of_all_nine_kinds(self):
        until = datetime(2026, 12, 7, 9, 5, 30).isoformat()
        cases = [
            ('post_removed', {'reason': 'spam'},
             'Your post was removed. Reason: Spam.'),
            ('post_removed', {'reason': 'harassment', 'note': 'Be kind'},
             'Your post was removed. Reason: Harassment. Note: Be kind'),
            ('post_removed', {'reason': 'false_information', 'note': ''},
             'Your post was removed. Reason: False information.'),
            ('post_removed', {'reason': 'other', 'note': None},
             'Your post was removed. Reason: Other.'),
            ('post_restored', {},
             'Your post was restored after your appeal.'),
            ('appeal_upheld', {},
             'Your appeal was reviewed and the removal stands.'),
            ('user_warned', {}, 'You received a warning about your post.'),
            ('posting_blocked', {'until': until},
             'You cannot post until 2026-12-07 09:05 UTC.'),
            ('posting_unblocked', {}, 'You can post again.'),
            ('report_actioned', {},
             'Action was taken on a post you reported.'),
            ('report_dismissed', {},
             'No action was taken on a post you reported.'),
            ('report_overdue', {},
             'A reported post is past the 48-hour review target.'),
        ]
        self.assertEqual({kind for kind, _, _ in cases}, {
            'post_removed', 'post_restored', 'appeal_upheld', 'user_warned',
            'posting_blocked', 'posting_unblocked', 'report_actioned',
            'report_dismissed', 'report_overdue'})
        for seconds, (kind, data, expected) in enumerate(cases):
            notice_id = self.seed(self.alice, kind, seconds=seconds, **data)
            page = self.get_inbox()
            text = notice_text(page, notice_id)
            self.assertIn(expected, text, kind)
            self.assertNotIn(GENERIC, text, kind)
            if 'Note:' not in expected:
                self.assertNotIn('Note:', text, kind)

    def test_a_note_is_escaped(self):
        notice_id = self.seed(self.alice, 'post_removed', reason='spam',
                              note='<b>loud</b>')
        page = self.get_inbox()
        self.assertIn('Note: &lt;b&gt;loud&lt;/b&gt;', page)
        self.assertNotIn('<b>loud</b>', page)
        self.assertIn('Note: <b>loud</b>', notice_text(page, notice_id))

    def test_a_row_never_shows_post_text_or_a_name(self):
        ids = [
            self.seed(self.alice, 'post_removed', post_id=self.post,
                      reason='spam'),
            self.seed(self.alice, 'post_restored', post_id=self.post),
            self.seed(self.alice, 'report_actioned', post_id=self.post),
        ]
        page = self.get_inbox()
        for notice_id in ids:
            text = notice_text(page, notice_id).lower()
            self.assertNotIn('secret post body', text)
            self.assertNotIn('bob', text)
            self.assertNotIn('alice', text)

    def test_unknown_kind_and_unreadable_data_do_not_fail(self):
        ids = [
            self.seed_raw(self.alice, 'made_up', '{}', 1),
            self.seed_raw(self.alice, 'post_removed', 'not json', 2),
            self.seed_raw(self.alice, 'post_removed', '[1, 2]', 3),
            self.seed_raw(self.alice, 'post_removed', 'null', 4),
            self.seed_raw(self.alice, 'post_removed', '{}', 5),
            self.seed_raw(self.alice, 'post_removed',
                          '{"reason": "nonsense"}', 6),
            self.seed_raw(self.alice, 'post_removed', '{"reason": 7}', 7),
            self.seed_raw(self.alice, 'posting_blocked', '{}', 8),
            self.seed_raw(self.alice, 'posting_blocked',
                          '{"until": "yesterday"}', 9),
            self.seed_raw(self.alice, 'posting_blocked', '{"until": 5}', 10),
        ]
        shown = {}
        for url in ('/inbox', '/inbox?page=2', '/inbox?page=3',
                    '/inbox?page=4'):
            page = self.get_inbox(url)
            for notice_id in notice_ids(page):
                shown[notice_id] = notice_text(page, notice_id)
        self.assertEqual(sorted(shown), sorted(ids))
        for notice_id, text in shown.items():
            self.assertIn(GENERIC, text)

    def test_kinds_without_data_ignore_unreadable_data(self):
        notice_id = self.seed_raw(self.alice, 'user_warned', 'not json')
        text = notice_text(self.get_inbox(), notice_id)
        self.assertIn('You received a warning about your post.', text)

    def test_viewing_marks_read_and_badges_only_the_unread_rows(self):
        old = self.seed(self.alice, seconds=1, read=True)
        mid = self.seed(self.alice, seconds=2)
        new = self.seed(self.alice, seconds=3)
        self.assertEqual(self.read_flags(self.alice),
                         {old: True, mid: False, new: False})

        page = self.get_inbox()
        self.assertEqual(notice_ids(page), [new, mid, old])
        self.assertEqual(sorted(new_badge_ids(page)), [mid, new])
        self.assertIn('New', notice_text(page, new))
        self.assertNotIn('New', notice_text(page, old))
        self.assertEqual(self.read_flags(self.alice),
                         {old: True, mid: True, new: True})

        again = self.get_inbox()
        self.assertEqual(notice_ids(again), [new, mid, old])
        self.assertEqual(new_badge_ids(again), [])

    def test_a_notice_that_arrives_later_gets_its_own_badge(self):
        first = self.seed(self.alice, seconds=1)
        self.get_inbox()
        second = self.seed(self.alice, seconds=2)
        page = self.get_inbox()
        self.assertEqual(notice_ids(page), [second, first])
        self.assertEqual(new_badge_ids(page), [second])

    def test_viewing_marks_the_whole_unread_set_in_one_commit(self):
        ids = [self.seed(self.alice, seconds=n) for n in range(5)]
        page1 = self.get_inbox()
        self.assertEqual(sorted(new_badge_ids(page1)), sorted(ids[2:]))
        self.assertTrue(all(self.read_flags(self.alice).values()))
        self.assertEqual(new_badge_ids(self.get_inbox('/inbox?page=2')), [])

    def test_read_at_is_set_to_now(self):
        notice_id = self.seed(self.alice)
        self.get_inbox()
        with self.app.app_context():
            notice = db.session.get(Notice, notice_id)
            self.assertIsNotNone(notice.read_at)
            self.assertLess(abs(utcnow() - notice.read_at),
                            timedelta(minutes=1))

    def test_a_user_never_sees_or_reads_another_users_notices(self):
        mine = self.seed(self.alice, seconds=1)
        theirs = self.seed(self.bob, 'report_dismissed', seconds=2)

        page = self.get_inbox()
        self.assertEqual(notice_ids(page), [mine])
        self.assertEqual(new_badge_ids(page), [mine])
        self.assertNotIn('No action was taken', page)
        self.assertEqual(self.read_flags(self.bob), {theirs: False})

        bob_client = self.sign_in('bob')
        bob_page = self.get_inbox(client=bob_client)
        self.assertEqual(notice_ids(bob_page), [theirs])
        self.assertEqual(new_badge_ids(bob_page), [theirs])
        self.assertEqual(self.read_flags(self.alice), {mine: True})

    def test_someone_with_only_notices_of_others_sees_the_empty_state(self):
        theirs = self.seed(self.bob)
        page = self.get_inbox()
        self.assertIn('data-testid="notices-empty"', page)
        self.assertEqual(self.read_flags(self.bob), {theirs: False})

    def test_api_without_a_token_is_401(self):
        self.seed(self.alice)
        for headers in ({}, self.auth('not-a-token')):
            response = self.app.test_client().get('/api/notifications',
                                                  headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.get_json()['error'], 'Unauthorized')

    def test_api_shape(self):
        post_notice = self.seed(self.alice, 'post_removed', seconds=2,
                                post_id=self.post, reason='spam', note='x')
        plain = self.seed(self.alice, 'user_warned', seconds=1, read=True)
        self.seed(self.bob, 'user_warned', seconds=3)

        response = self.app.test_client().get(
            '/api/notifications', headers=self.auth(self.alice_token))
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(set(data), {'items', '_meta', '_links'})
        self.assertEqual([item['id'] for item in data['items']],
                         [post_notice, plain])
        self.assertEqual(data['items'][0], {
            'id': post_notice, 'kind': 'post_removed', 'post_id': self.post,
            'data': {'reason': 'spam', 'note': 'x'},
            'created_at': '2026-01-01T12:00:02+00:00', 'read': False})
        self.assertEqual(data['items'][1]['read'], True)
        self.assertIsNone(data['items'][1]['post_id'])
        self.assertEqual(data['_meta'], {'page': 1, 'per_page': 10,
                                         'total_pages': 1, 'total_items': 2})
        self.assertEqual(data['_links']['self'],
                         '/api/notifications?page=1&per_page=10')
        self.assertIsNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])

    def test_api_paging_and_limits(self):
        ids = [self.seed(self.alice, seconds=n) for n in range(5)]
        newest_first = list(reversed(ids))
        client = self.app.test_client()
        headers = self.auth(self.alice_token)

        page1 = client.get('/api/notifications?per_page=2',
                           headers=headers).get_json()
        self.assertEqual([i['id'] for i in page1['items']], newest_first[:2])
        self.assertEqual(page1['_meta'], {'page': 1, 'per_page': 2,
                                          'total_pages': 3, 'total_items': 5})
        self.assertEqual(page1['_links']['next'],
                         '/api/notifications?page=2&per_page=2')
        self.assertIsNone(page1['_links']['prev'])

        page3 = client.get('/api/notifications?page=3&per_page=2',
                           headers=headers).get_json()
        self.assertEqual([i['id'] for i in page3['items']], newest_first[4:])
        self.assertIsNone(page3['_links']['next'])
        self.assertEqual(page3['_links']['prev'],
                         '/api/notifications?page=2&per_page=2')

        past_the_end = client.get('/api/notifications?page=9&per_page=2',
                                  headers=headers).get_json()
        self.assertEqual(past_the_end['items'], [])

        capped = client.get('/api/notifications?per_page=1000',
                            headers=headers).get_json()
        self.assertEqual(capped['_meta']['per_page'], 100)

    def test_api_survives_junk_paging_values(self):
        self.seed(self.alice)
        client = self.app.test_client()
        headers = self.auth(self.alice_token)
        for query in ('page=0', 'page=-3', 'page=abc', 'per_page=0',
                      'per_page=-5', 'per_page=abc',
                      'page=99999999999999999999'):
            response = client.get('/api/notifications?' + query,
                                  headers=headers)
            self.assertEqual(response.status_code, 200, query)
            meta = response.get_json()['_meta']
            self.assertGreaterEqual(meta['page'], 1, query)
            self.assertGreaterEqual(meta['per_page'], 1, query)

    def test_api_only_lists_the_callers_notices(self):
        mine = self.seed(self.alice, seconds=1)
        theirs = self.seed(self.bob, seconds=2)
        client = self.app.test_client()
        alice = client.get('/api/notifications',
                           headers=self.auth(self.alice_token)).get_json()
        bob = client.get('/api/notifications',
                         headers=self.auth(self.bob_token)).get_json()
        self.assertEqual([i['id'] for i in alice['items']], [mine])
        self.assertEqual([i['id'] for i in bob['items']], [theirs])

    def test_api_does_not_mark_anything_read(self):
        ids = [self.seed(self.alice, seconds=n) for n in range(3)]
        client = self.app.test_client()
        response = client.get('/api/notifications',
                              headers=self.auth(self.alice_token))
        self.assertEqual([i['read'] for i in response.get_json()['items']],
                         [False, False, False])
        self.assertEqual(self.read_flags(self.alice),
                         {i: False for i in ids})

    def test_api_lists_an_unknown_kind(self):
        notice_id = self.seed_raw(self.alice, 'made_up', '{}')
        response = self.app.test_client().get(
            '/api/notifications', headers=self.auth(self.alice_token))
        self.assertEqual(response.status_code, 200)
        item = response.get_json()['items'][0]
        self.assertEqual((item['id'], item['kind']), (notice_id, 'made_up'))

    def test_api_reads_do_not_change_what_the_page_badges(self):
        notice_id = self.seed(self.alice)
        self.app.test_client().get('/api/notifications',
                                   headers=self.auth(self.alice_token))
        self.assertEqual(new_badge_ids(self.get_inbox()), [notice_id])
        response = self.app.test_client().get(
            '/api/notifications', headers=self.auth(self.alice_token))
        self.assertEqual(response.get_json()['items'][0]['read'], True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
