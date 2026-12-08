#!/usr/bin/env python
from datetime import datetime, timedelta
import html
import re
import unittest
from unittest import mock
from flask import url_for
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    Bookmark, Conversation, ConversationParticipant, DirectMessage, Post, User)
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


LISTS = [
    ('index', 'main.index', {}),
    ('explore', 'main.explore', {}),
    ('profile', 'main.user', {'username': 'alice'}),
    ('messages', 'main.messages', {}),
    ('bookmarks', 'main.bookmarks', {}),
]


def rendered_post_ids(body):
    return [int(post_id) for post_id in
            re.findall(r'<span id="post(\d+)">', body)]


def rendered_ids(name, body):
    """The ids of the rows a list shows: conversations on the Messages page,
    posts on every other list."""
    if name == 'messages':
        return [int(row_id) for row_id in re.findall(
            r'data-testid="conversation-row-(\d+)"', body)]
    return rendered_post_ids(body)


POST_COUNT = re.compile(r'count\(\*\) AS count_1\s+FROM \(SELECT post\.')


def pager_labels(name):
    noun = 'messages' if name == 'messages' else 'posts'
    return 'Newer ' + noun, 'Older ' + noun


def pager_href(body, label):
    match = re.search(
        r'<a class="page-link" href="([^"]*)">\s*'
        r'(?:<span[^>]*>[^<]*</span>)?\s*%s' % label, body)
    return html.unescape(match.group(1)) if match else None


class PagingSearchCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.client = self.sign_in('alice')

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

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def make_posts(self, user_id, count):
        started = datetime(2026, 1, 1)
        with self.app.app_context():
            posts = [Post(body='post %02d' % n, user_id=user_id,
                          language='en',
                          timestamp=started + timedelta(minutes=n))
                     for n in range(count)]
            db.session.add_all(posts)
            db.session.commit()
            return [post.id for post in posts]

    def make_messages(self, count):
        """`count` conversations with alice, each holding one message from
        its own sender, newest last."""
        started = datetime(2026, 1, 1)
        with self.app.app_context():
            for n in range(count):
                moment = started + timedelta(minutes=n)
                sender = User(username='sender%02d' % n,
                              email='sender%02d@example.com' % n)
                db.session.add(sender)
                db.session.flush()
                low, high = Conversation.pair_ids(self.alice, sender.id)
                conversation = Conversation(
                    user_low_id=low, user_high_id=high,
                    created_by_id=sender.id, created_at=moment,
                    last_message_at=moment)
                conversation.participants.append(
                    ConversationParticipant(user_id=low))
                conversation.participants.append(
                    ConversationParticipant(user_id=high))
                db.session.add(conversation)
                db.session.flush()
                db.session.add(DirectMessage(
                    conversation_id=conversation.id, sender_id=sender.id,
                    body='message %02d' % n, created_at=moment))
            db.session.commit()

    def make_bookmarks(self, user_id, post_ids):
        started = datetime(2026, 1, 1)
        with self.app.app_context():
            db.session.add_all([
                Bookmark(user_id=user_id, post_id=post_id,
                         timestamp=started + timedelta(minutes=n))
                for n, post_id in enumerate(post_ids)])
            db.session.commit()

    def seed_lists(self, count):
        post_ids = self.make_posts(self.alice, count)
        self.make_messages(count)
        self.make_bookmarks(self.alice, post_ids)
        return post_ids

    def url(self, endpoint, **values):
        with self.app.test_request_context():
            return url_for(endpoint, **values)

    def get(self, url, status=200):
        response = self.client.get(url)
        self.assertEqual(response.status_code, status)
        return response

    def get_html(self, url):
        return self.get(url).get_data(as_text=True)

    def use_elasticsearch(self, post_ids):
        def fake_search(index, query, from_, size):
            window = post_ids[from_:from_ + size]
            return {'hits': {'total': {'value': len(post_ids)},
                             'hits': [{'_id': str(post_id)}
                                      for post_id in window]}}

        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.side_effect = fake_search
        return self.app.elasticsearch


class PastTheLastPageCase(PagingSearchCase):
    def test_page_past_the_end_redirects_to_the_last_page(self):
        self.seed_lists(30)
        for name, endpoint, values in LISTS:
            with self.subTest(list=name):
                newer, older = pager_labels(name)
                response = self.get(self.url(endpoint, page=999, **values),
                                    302)
                last_url = self.url(endpoint, page=2, **values)
                self.assertEqual(response.headers['Location'], last_url)

                last = self.get_html(last_url)
                self.assertEqual(len(rendered_ids(name, last)), 5)
                newer_url = pager_href(last, newer)
                self.assertEqual(newer_url,
                                 self.url(endpoint, page=1, **values))
                self.assertIsNone(pager_href(last, older))

                first = self.get_html(newer_url)
                self.assertEqual(len(rendered_ids(name, first)), 25)
                self.assertTrue(set(rendered_ids(name, first)).isdisjoint(
                    rendered_ids(name, last)))
                self.assertEqual(pager_href(first, older), last_url)
                self.assertIsNone(pager_href(first, newer))

    def statements_of(self, url, status=200):
        """The SQL the app runs to answer a GET of `url`."""
        statements = []

        def record(connection, cursor, statement, *args):
            statements.append(statement)

        with self.app.app_context():
            sa.event.listen(db.engine, 'before_cursor_execute', record)
            try:
                self.get(url, status)
            finally:
                sa.event.remove(db.engine, 'before_cursor_execute', record)
        return statements

    def test_explore_counts_its_posts_only_for_a_page_past_the_end(self):
        self.make_posts(self.bob, 30)
        for page, status in ((1, 200), (2, 200), (999, 302)):
            with self.subTest(page=page):
                counts = [statement for statement in self.statements_of(
                    self.url('main.explore', page=page), status)
                    if POST_COUNT.search(statement)]
                self.assertEqual(len(counts), 1 if page == 999 else 0)

    def test_explore_queries_do_not_grow_with_the_authors_on_the_page(self):
        self.make_posts(self.bob, 10)
        url = self.url('main.explore')
        self.get(url)
        one_author = self.statements_of(url)
        for number in range(10):
            self.make_posts(self.make_user('writer%02d' % number), 1)
        self.get(url)
        many_authors = self.statements_of(url)
        self.assertEqual(len(rendered_post_ids(self.get_html(url))), 20)
        self.assertEqual(len(many_authors), len(one_author))

    def test_pager_wording_is_messages_on_messages_and_posts_elsewhere(self):
        self.seed_lists(30)
        for name, endpoint, values in LISTS:
            with self.subTest(list=name):
                body = self.get_html(self.url(endpoint, page=2, **values))
                other = 'posts' if name == 'messages' else 'messages'
                for label in pager_labels(name):
                    self.assertIn(label, body)
                for label in ('Newer ' + other, 'Older ' + other):
                    self.assertNotIn(label, body)
                self.assertNotIn('href="#"', body)
                self.assertNotIn('href="None"', body)

    def test_full_last_page_is_not_followed_by_an_empty_one(self):
        self.seed_lists(25)
        for name, endpoint, values in LISTS:
            with self.subTest(list=name):
                response = self.get(self.url(endpoint, page=2, **values), 302)
                first_url = self.url(endpoint, page=1, **values)
                self.assertEqual(response.headers['Location'], first_url)

                first = self.get_html(first_url)
                self.assertEqual(len(rendered_ids(name, first)), 25)
                self.assertIsNone(pager_href(first, pager_labels(name)[1]))

    def test_empty_list_past_page_one_redirects_to_page_one(self):
        for name, endpoint, values in LISTS:
            with self.subTest(list=name):
                response = self.get(self.url(endpoint, page=3, **values), 302)
                first_url = self.url(endpoint, page=1, **values)
                self.assertEqual(response.headers['Location'], first_url)
                self.assertEqual(
                    rendered_ids(name, self.get_html(first_url)), [])

    def test_bookmarks_empty_state_is_the_landing_page(self):
        self.get(self.url('main.bookmarks', page=4), 302)
        body = self.get_html(self.url('main.bookmarks', page=1))
        self.assertIn('You have no bookmarks yet.', body)

    def test_non_positive_or_non_numeric_page_shows_the_first_page(self):
        self.seed_lists(30)
        for page in ('0', '-4', 'abc', ''):
            for name, endpoint, values in LISTS:
                with self.subTest(page=page, list=name):
                    url = self.url(endpoint, **values) + '?page=' + page
                    body = self.get_html(url)
                    self.assertEqual(len(rendered_ids(name, body)), 25)

    def test_huge_page_number_redirects_instead_of_failing(self):
        self.seed_lists(30)
        for name, endpoint, values in LISTS:
            with self.subTest(list=name):
                url = self.url(endpoint, **values) + '?page=' + '9' * 30
                response = self.get(url, 302)
                self.assertEqual(response.headers['Location'],
                                 self.url(endpoint, page=2, **values))

    def test_failed_post_to_index_is_not_redirected(self):
        self.make_posts(self.alice, 30)
        response = self.client.post(self.url('main.index', page=999),
                                    data={'post': ''})
        self.assertEqual(response.status_code, 200)


class SearchCase(PagingSearchCase):
    def test_blank_search_shows_no_results(self):
        for url in ('/search', '/search?q=', '/search?q=%20%20%20',
                    '/search?q=%09', '/search?q=%20&page=7'):
            with self.subTest(url=url):
                body = self.get_html(url)
                self.assertIn('Search Results', body)
                self.assertIn('No results found', body)

    def test_query_without_a_match_shows_no_results(self):
        self.make_posts(self.bob, 3)
        body = self.get_html('/search?q=nothing')
        self.assertIn('Search Results', body)
        self.assertIn('No results found', body)

    def test_navbar_search_box_keeps_its_placeholder(self):
        body = self.get_html('/search?q=')
        self.assertIn('placeholder="Search"', body)

    def test_page_past_the_end_without_elasticsearch_goes_to_page_one(self):
        response = self.get('/search?q=post&page=999', 302)
        self.assertEqual(response.headers['Location'],
                         self.url('main.search', q='post', page=1))
        self.assertIn('No results found', self.get_html(
            response.headers['Location']))

    def test_page_past_the_end_redirects_to_the_last_page(self):
        post_ids = self.make_posts(self.bob, 30)
        elasticsearch = self.use_elasticsearch(post_ids)

        response = self.get('/search?q=post&page=999', 302)
        last_url = self.url('main.search', q='post', page=2)
        self.assertEqual(response.headers['Location'], last_url)
        self.assertEqual(
            [call.kwargs['from_']
             for call in elasticsearch.search.call_args_list], [24950, 25])

        last = self.get_html(last_url)
        self.assertEqual(rendered_post_ids(last), post_ids[25:])
        newer_url = pager_href(last, 'Newer posts')
        self.assertEqual(newer_url, self.url('main.search', q='post', page=1))
        self.assertIsNone(pager_href(last, 'Older posts'))

        first = self.get_html(newer_url)
        self.assertEqual(rendered_post_ids(first), post_ids[:25])
        self.assertEqual(pager_href(first, 'Older posts'), last_url)
        self.assertIsNone(pager_href(first, 'Newer posts'))

    def test_full_last_page_is_not_followed_by_an_empty_one(self):
        post_ids = self.make_posts(self.bob, 25)
        self.use_elasticsearch(post_ids)

        response = self.get('/search?q=post&page=2', 302)
        self.assertEqual(response.headers['Location'],
                         self.url('main.search', q='post', page=1))
        first = self.get_html(response.headers['Location'])
        self.assertEqual(rendered_post_ids(first), post_ids)
        self.assertIsNone(pager_href(first, 'Older posts'))

    def test_count_without_hits_does_not_break_the_search(self):
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.return_value = {
            'hits': {'total': {'value': 30}, 'hits': []}}

        response = self.get('/search?q=post&page=3', 302)
        self.assertEqual(response.headers['Location'],
                         self.url('main.search', q='post', page=1))
        self.assertIn('No results found', self.get_html('/search?q=post'))

    def test_elasticsearch_failure_is_logged_and_shows_no_results(self):
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.side_effect = ConnectionError(
            'Elasticsearch is unreachable')

        with self.assertLogs(self.app.logger, level='ERROR') as logs:
            body = self.get_html('/search?q=post')
        self.assertIn('Search Results', body)
        self.assertIn('No results found', body)
        self.assertIn('Elasticsearch search on index %s failed'
                      % Post.__tablename__, logs.output[0])

        with self.assertLogs(self.app.logger, level='ERROR'):
            response = self.get('/search?q=post&page=999', 302)
        self.assertEqual(response.headers['Location'],
                         self.url('main.search', q='post', page=1))


if __name__ == '__main__':
    unittest.main(verbosity=2)
