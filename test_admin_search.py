#!/usr/bin/env python
from datetime import datetime, timedelta
import unittest
from unittest import mock
from app import create_app, db
from app.creator import gating
from app.models import User, Post
from app.search import OPEN_TIER
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


HIDDEN_ONLY = {'term': {'hidden': True}}


def multi_match(query):
    if 'bool' in query:
        return query['bool']['must'][0]['multi_match']
    return query['multi_match']


def must_not(query):
    return query.get('bool', {}).get('must_not', [])


class AdminSearchCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            author = User(username='alice', email='alice@example.com')
            db.session.add(author)
            db.session.commit()
            self.author = author.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_posts(self, count, hidden=()):
        started = datetime(2026, 1, 1)
        with self.app.app_context():
            posts = [Post(body='post %02d' % n, user_id=self.author,
                          language='en', hidden=n in hidden,
                          timestamp=started + timedelta(minutes=n))
                     for n in range(count)]
            db.session.add_all(posts)
            db.session.commit()
            return [post.id for post in posts]

    def use_index(self, documents):
        # A term query on hidden only matches a document that carries the
        # field, as it does in a real index; documents are keyed by post id.
        def fake_search(index, query, from_, size):
            hits = [post_id for post_id, document in documents.items()
                    if HIDDEN_ONLY not in must_not(query)
                    or document.get('hidden') is not True]
            window = hits[from_:from_ + size]
            return {'hits': {'total': {'value': len(hits)},
                             'hits': [{'_id': str(post_id)}
                                      for post_id in window]}}

        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.side_effect = fake_search
        return self.app.elasticsearch

    def search(self, expression, page, per_page, include_hidden):
        with self.app.app_context():
            posts, total = Post.search(expression, page, per_page,
                                       include_hidden=include_hidden)
            return [post.id for post in posts], total


class IndexedPayloadCase(AdminSearchCase):
    def indexed(self, post_id):
        return [call.kwargs['document']
                for call in self.app.elasticsearch.index.call_args_list
                if call.kwargs['id'] == post_id]

    def test_new_post_is_indexed_with_hidden_false(self):
        self.app.elasticsearch = mock.Mock()
        post_id, = self.make_posts(1)
        self.assertEqual(self.indexed(post_id), [{
            'body': 'post 00', 'hidden': False,
            'required_tier_id': OPEN_TIER, 'user_id': self.author}])

    def test_post_created_hidden_is_indexed_with_hidden_true(self):
        self.app.elasticsearch = mock.Mock()
        post_id, = self.make_posts(1, hidden=(0,))
        self.assertEqual(self.indexed(post_id), [{
            'body': 'post 00', 'hidden': True,
            'required_tier_id': OPEN_TIER, 'user_id': self.author}])

    def set_hidden(self, post_id, hidden):
        with self.app.app_context():
            db.session.get(Post, post_id).hidden = hidden
            db.session.commit()

    def test_hiding_and_unhiding_a_post_reindexes_it(self):
        post_id, = self.make_posts(1)
        self.app.elasticsearch = mock.Mock()
        self.set_hidden(post_id, True)
        self.set_hidden(post_id, False)
        self.assertEqual([document['hidden']
                          for document in self.indexed(post_id)],
                         [True, False])

    def test_reindex_carries_hidden(self):
        post_ids = self.make_posts(2, hidden=(1,))
        self.app.elasticsearch = mock.Mock()
        with self.app.app_context():
            Post.reindex()
        self.assertEqual(
            [self.indexed(post_id)[0]['hidden'] for post_id in post_ids],
            [False, True])

    def test_hidden_is_not_a_searchable_field(self):
        self.assertEqual(Post.__searchable__, ['body'])


class SearchRequestCase(AdminSearchCase):
    def setUp(self):
        super().setUp()
        post_ids = self.make_posts(30)
        self.elasticsearch = self.use_index(
            {post_id: {'body': 'post'} for post_id in post_ids})

    def request(self, include_hidden, page=1):
        self.elasticsearch.search.reset_mock()
        self.search('post', page, 10, include_hidden)
        call, = self.elasticsearch.search.call_args_list
        return call.kwargs

    def test_non_admin_request_excludes_hidden_documents(self):
        query = self.request(include_hidden=False)['query']
        self.assertEqual(must_not(query), [HIDDEN_ONLY])
        self.assertEqual(query['bool']['must'],
                         [{'multi_match': {'query': 'post',
                                           'fields': ['body']}}])

    def test_search_hides_by_default(self):
        with self.app.app_context():
            Post.search('post', 1, 10)
        query = self.elasticsearch.search.call_args.kwargs['query']
        self.assertEqual(must_not(query), [HIDDEN_ONLY])

    def test_admin_request_carries_no_hidden_filter(self):
        query = self.request(include_hidden=True)['query']
        self.assertEqual(query, {'bool': {
            'must': [{'multi_match': {'query': 'post', 'fields': ['body']}}],
            'filter': [gating.search_filter(None)]}})
        self.assertEqual(must_not(query), [])

    def test_multi_match_fields_are_the_searchable_fields(self):
        for include_hidden in (False, True):
            with self.subTest(include_hidden=include_hidden):
                fields = multi_match(
                    self.request(include_hidden)['query'])['fields']
                self.assertEqual(fields, Post.__searchable__)
                self.assertNotIn('hidden', fields)
                self.assertNotIn('*', fields)

    def test_request_targets_the_index_and_window_of_the_page(self):
        for include_hidden in (False, True):
            with self.subTest(include_hidden=include_hidden):
                kwargs = self.request(include_hidden, page=3)
                self.assertEqual(kwargs['index'], Post.__tablename__)
                self.assertEqual((kwargs['from_'], kwargs['size']),
                                 (20, 10))


class StaleIndexCase(AdminSearchCase):
    def test_hidden_post_from_a_stale_index_is_dropped_for_a_non_admin(self):
        post_ids = self.make_posts(3, hidden=(1,))
        self.use_index({post_id: {'body': 'post', 'hidden': False}
                        for post_id in post_ids})
        ids, _ = self.search('post', 1, 10, include_hidden=False)
        self.assertEqual(ids, [post_ids[0], post_ids[2]])

    def test_hidden_post_from_a_stale_index_is_kept_for_an_admin(self):
        post_ids = self.make_posts(3, hidden=(1,))
        self.use_index({post_id: {'body': 'post', 'hidden': False}
                        for post_id in post_ids})
        ids, total = self.search('post', 1, 10, include_hidden=True)
        self.assertEqual(ids, post_ids)
        self.assertEqual(total, 3)

    def test_document_without_a_hidden_field_still_matches(self):
        post_ids = self.make_posts(3)
        self.use_index({post_id: {'body': 'post'} for post_id in post_ids})
        ids, total = self.search('post', 1, 10, include_hidden=False)
        self.assertEqual((ids, total), (post_ids, 3))


class FilteredPagingCase(AdminSearchCase):
    HIDDEN = (2, 3, 5, 8, 13, 21, 22)

    def setUp(self):
        super().setUp()
        self.post_ids = self.make_posts(30, hidden=self.HIDDEN)
        legacy = (0, 1, 4, 6)
        self.elasticsearch = self.use_index({
            post_id: ({'body': 'post'} if n in legacy
                      else {'body': 'post', 'hidden': n in self.HIDDEN})
            for n, post_id in enumerate(self.post_ids)})
        self.shown = [post_id for n, post_id in enumerate(self.post_ids)
                      if n not in self.HIDDEN]

    def from_values(self):
        return [call.kwargs['from_']
                for call in self.elasticsearch.search.call_args_list]

    def test_non_admin_total_and_pages_come_from_the_filtered_query(self):
        for page, window in ((1, self.shown[:10]), (2, self.shown[10:20]),
                             (3, self.shown[20:])):
            with self.subTest(page=page):
                ids, total = self.search('post', page, 10,
                                         include_hidden=False)
                self.assertEqual((ids, total), (window, 23))

    def test_admin_total_and_pages_cover_every_post(self):
        for page, window in ((1, self.post_ids[:10]),
                             (2, self.post_ids[10:20]),
                             (3, self.post_ids[20:])):
            with self.subTest(page=page):
                ids, total = self.search('post', page, 10,
                                         include_hidden=True)
                self.assertEqual((ids, total), (window, 30))

    def test_non_admin_page_past_the_end_requeries_the_filtered_last_page(
            self):
        ids, total = self.search('post', 9, 10, include_hidden=False)
        self.assertEqual((ids, total), (self.shown[20:], 23))
        self.assertEqual(self.from_values(), [80, 20])
        first, second = [call.kwargs['query'] for call in
                         self.elasticsearch.search.call_args_list]
        self.assertEqual(first, second)
        self.assertEqual(must_not(second), [HIDDEN_ONLY])

    def test_admin_page_past_the_end_requeries_the_unfiltered_last_page(self):
        ids, total = self.search('post', 9, 10, include_hidden=True)
        self.assertEqual((ids, total), (self.post_ids[20:], 30))
        self.assertEqual(self.from_values(), [80, 20])
        for call in self.elasticsearch.search.call_args_list:
            self.assertEqual(must_not(call.kwargs['query']), [])

    def test_page_that_is_full_when_filtered_is_not_followed_by_a_blank_one(
            self):
        ids, total = self.search('post', 4, 23, include_hidden=False)
        self.assertEqual((ids, total), (self.shown, 23))
        self.assertEqual(self.from_values(), [69, 0])


class FailureCase(AdminSearchCase):
    def test_elasticsearch_failure_is_logged_for_both_audiences(self):
        self.make_posts(3)
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.side_effect = ConnectionError(
            'Elasticsearch is unreachable')
        for include_hidden in (False, True):
            with self.subTest(include_hidden=include_hidden):
                with self.assertLogs(self.app.logger, level='ERROR') as logs:
                    ids, total = self.search('post', 1, 10, include_hidden)
                self.assertEqual((ids, total), ([], 0))
                self.assertIn('Elasticsearch search on index %s failed'
                              % Post.__tablename__, logs.output[0])

    def test_count_without_hits_requeries_the_last_page_with_the_filter(self):
        self.make_posts(3)
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.return_value = {
            'hits': {'total': {'value': 30}, 'hits': []}}
        ids, total = self.search('post', 3, 10, include_hidden=False)
        self.assertEqual((ids, total), ([], 0))
        for call in self.app.elasticsearch.search.call_args_list:
            self.assertEqual(must_not(call.kwargs['query']), [HIDDEN_ONLY])
        self.assertEqual([call.kwargs['from_'] for call in
                          self.app.elasticsearch.search.call_args_list],
                         [20, 20])

    def test_no_elasticsearch_shows_no_results(self):
        self.make_posts(3)
        for include_hidden in (False, True):
            with self.subTest(include_hidden=include_hidden):
                self.assertEqual(
                    self.search('post', 1, 10, include_hidden), ([], 0))


if __name__ == '__main__':
    unittest.main(verbosity=2)
