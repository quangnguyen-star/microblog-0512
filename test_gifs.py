#!/usr/bin/env python
import io
import logging
import re
import unittest
from unittest import mock
import requests
import sqlalchemy as sa
from flask import url_for
from app import create_app, db, gifs
from app.models import User, Post, Bookmark
from app.ttl_cache import TTLCache
from config import Config

KEY = 'test-token'
LIVE = 'Your post is now live!'
GIF = 'https://media3.giphy.com/media/abc123/200.gif'
GIF_ERROR = 'That GIF cannot be used.'
UPSTREAM_BODY = 'upstream body'

REJECTED_URLS = [
    'javascript:alert(1)',
    'data:image/gif;base64,R0lGODlhAQABAAAAACw=',
    'http://media.giphy.com/media/abc123/200.gif',
    '//media.giphy.com/media/abc123/200.gif',
    'https://example.com/media/abc123/200.gif',
    'https://evilgiphy.com/media/abc123/200.gif',
    'https://giphy.com.example.com/media/abc123/200.gif',
    'https://example.com/giphy.com/200.gif',
    'https://media.giphy.com@example.com/200.gif',
    'https://example.com@media.giphy.com/200.gif',
    'https://example.com\\@media.giphy.com/200.gif',
    'https://example.com\\.giphy.com/200.gif',
    'https://media.giphy.com:8443/200.gif',
    'https://media.giphy.com/a b.gif',
    'https://media.giphy.com/200.gif\n',
    ' https://media.giphy.com/200.gif',
    'https://media.giphy.com/'.ljust(513, 'a'),
]
ACCEPTED_URLS = [
    'https://giphy.com/200.gif',
    GIF,
    'https://i.giphy.com/media/abc123/giphy.gif?cid=1&ep=v1#top',
    'https://media.giphy.com/'.ljust(512, 'a'),
]


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GIPHY_API_KEY = KEY


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def gif_url(n):
    return 'https://media%d.giphy.com/media/gif%d/200.gif' % (n % 5, n)


def gif_item(n, url=None):
    return {'id': 'gif%d' % n, 'title': 'Cat %d' % n,
            'images': {'fixed_height': {'url': url or gif_url(n)}}}


def gif_payload(count):
    return {'data': [gif_item(n) for n in range(count)]}


def upstream(status_code=200, payload=None, json_error=None):
    response = mock.Mock(status_code=status_code,
                         text=UPSTREAM_BODY + ' ' + KEY)
    response.raise_for_status.side_effect = requests.HTTPError(
        '%s error for url: https://upstream.example/?api_key=%s'
        % (status_code, KEY))
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = payload
    return response


def gif_images(html):
    return re.findall(r'<img [^>]*alt="GIF"[^>]*>', html)


class GifTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.patch('app.gifs.results_cache',
                   TTLCache(600, clock=self.clock))
        self.patch('app.gifs.rate_limit_pause',
                   TTLCache(60, clock=self.clock, max_entries=1))
        self.get = self.patch('app.gifs.requests.get')
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.make_user('alice')
        self.client = self.sign_in('alice')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def patch(self, target, *args):
        patcher = mock.patch(target, *args)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def make_user(self, username):
        user = User(username=username, email=username + '@example.com')
        user.set_password('cat')
        db.session.add(user)
        db.session.commit()
        return user

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def search(self, word):
        return self.client.get('/gifs/search', query_string={'q': word})

    def get_html(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def count_posts(self):
        return db.session.scalar(sa.select(sa.func.count()).select_from(Post))

    def latest_post(self):
        return db.session.scalars(
            sa.select(Post).order_by(Post.id.desc())).first()

    def failing_upstreams(self):
        leaky = 'GET https://upstream.example/?api_key=%s&q=cat' % KEY
        return {
            'timeout': {'side_effect': requests.Timeout(leaky)},
            'connection error': {
                'side_effect': requests.ConnectionError(leaky)},
            'unexpected error': {'side_effect': RuntimeError(leaky)},
            'status 429': {'return_value': upstream(429)},
            'status 500': {'return_value': upstream(500)},
            'status 403': {'return_value': upstream(403)},
            'invalid json': {
                'return_value': upstream(json_error=ValueError(leaky))},
            'payload is a list': {'return_value': upstream(payload=[])},
            'payload is null': {'return_value': upstream(payload=None)},
            'no data': {'return_value': upstream(payload={})},
            'data is not a list': {
                'return_value': upstream(payload={'data': 'oops'})},
            'item without images': {
                'return_value': upstream(payload={'data': [{'id': '1'}]})},
            'item that is not an object': {
                'return_value': upstream(payload={'data': ['oops']})},
        }

    def reset_upstream(self):
        self.get.reset_mock(return_value=True, side_effect=True)
        self.app.config['GIPHY_API_KEY'] = KEY
        gifs.results_cache.clear()
        gifs.rate_limit_pause.clear()


class SearchCase(GifTestBase):
    def test_returns_at_most_eight_items(self):
        self.get.return_value = upstream(payload=gif_payload(12))
        response = self.search('cat')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.get_json()['gifs']), 8)

    def test_maps_id_url_and_title(self):
        self.get.return_value = upstream(payload=gif_payload(3))
        found = self.search('cat').get_json()['gifs']
        self.assertEqual(found[0], {'id': 'gif0', 'url': gif_url(0),
                                    'title': 'Cat 0'})
        self.assertEqual([g['id'] for g in found], ['gif0', 'gif1', 'gif2'])

    def test_missing_title_becomes_an_empty_string(self):
        item = gif_item(0)
        item['title'] = None
        self.get.return_value = upstream(payload={'data': [item]})
        found = self.search('cat').get_json()['gifs']
        self.assertEqual(found[0]['title'], '')

    def test_upstream_request_follows_the_contract(self):
        self.get.return_value = upstream(payload=gif_payload(1))
        self.search('  Big   CAT ')
        args, kwargs = self.get.call_args
        self.assertEqual(args[0], self.app.config['GIPHY_API_URL'])
        self.assertEqual(kwargs['params'], {
            'api_key': KEY, 'q': 'big cat', 'limit': 8, 'rating': 'g'})
        self.assertEqual(kwargs['timeout'], 5)

    def test_upstream_url_comes_from_the_config(self):
        self.app.config['GIPHY_API_URL'] = 'http://127.0.0.1:9/stub'
        self.get.return_value = upstream(payload=gif_payload(1))
        self.search('cat')
        self.assertEqual(self.get.call_args.args[0],
                         'http://127.0.0.1:9/stub')

    def test_urls_outside_giphy_are_dropped(self):
        items = [gif_item(0, 'http://media.giphy.com/x.gif'),
                 gif_item(1, 'https://example.com/x.gif'),
                 gif_item(2, 'javascript:alert(1)'),
                 gif_item(3, 'https://evilgiphy.com/x.gif'),
                 gif_item(4)]
        self.get.return_value = upstream(payload={'data': items})
        found = self.search('cat').get_json()['gifs']
        self.assertEqual([g['id'] for g in found], ['gif4'])

    def test_dropped_urls_do_not_use_up_the_eight_slots(self):
        items = [gif_item(n, 'https://example.com/x.gif') for n in range(10)]
        items += [gif_item(n) for n in range(10, 22)]
        self.get.return_value = upstream(payload={'data': items})
        found = self.search('cat').get_json()['gifs']
        self.assertEqual([g['id'] for g in found],
                         ['gif%d' % n for n in range(10, 18)])

    def test_no_hits_gives_an_empty_list(self):
        self.get.return_value = upstream(payload={'data': []})
        response = self.search('zzzz')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'gifs': []})

    def test_blank_word_makes_no_upstream_call(self):
        for url in ('/gifs/search', '/gifs/search?q=', '/gifs/search?q=%20%20',
                    '/gifs/search?q=%09%0A'):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {'gifs': []})
        self.get.assert_not_called()

    def test_search_needs_a_signed_in_user(self):
        response = self.app.test_client().get('/gifs/search?q=cat')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.get.assert_not_called()


class CacheCase(GifTestBase):
    def test_same_word_in_any_case_or_spacing_makes_one_call(self):
        self.get.return_value = upstream(payload=gif_payload(3))
        for word in ('big cat', 'Big Cat', '  BIG   cat ', 'big\tcat'):
            with self.subTest(word=word):
                response = self.search(word)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(response.get_json()['gifs']), 3)
        self.assertEqual(self.get.call_count, 1)

    def test_different_words_are_searched_separately(self):
        self.get.return_value = upstream(payload=gif_payload(1))
        self.search('cat')
        self.search('dog')
        self.assertEqual(self.get.call_count, 2)

    def test_word_is_searched_again_after_ten_minutes(self):
        self.get.return_value = upstream(payload=gif_payload(1))
        self.search('cat')
        self.clock.advance(599)
        self.search('cat')
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(1)
        self.search('cat')
        self.assertEqual(self.get.call_count, 2)

    def test_word_is_capped_at_fifty_characters(self):
        self.get.return_value = upstream(payload=gif_payload(1))
        self.search('a' * 50 + 'b')
        self.search('a' * 50 + 'c')
        self.assertEqual(self.get.call_count, 1)
        self.assertEqual(self.get.call_args.kwargs['params']['q'], 'a' * 50)

    def test_failed_search_is_not_cached(self):
        self.get.return_value = upstream(500)
        self.assertEqual(self.search('cat').status_code, 503)
        self.get.return_value = upstream(payload=gif_payload(2))
        response = self.search('cat')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.get_json()['gifs']), 2)
        self.assertEqual(self.get.call_count, 2)


class UnavailableCase(GifTestBase):
    def test_every_failure_gives_503_and_no_error_page(self):
        for name, setup in self.failing_upstreams().items():
            with self.subTest(failure=name):
                self.reset_upstream()
                self.get.configure_mock(**setup)
                response = self.search('cat')
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.get_json(),
                                 {'error': 'unavailable'})

    def test_missing_key_gives_503_without_an_upstream_call(self):
        for key in ('', None, '   '):
            with self.subTest(key=key):
                self.app.config['GIPHY_API_KEY'] = key
                response = self.search('cat')
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.get_json(),
                                 {'error': 'unavailable'})
        self.get.assert_not_called()

    def test_after_a_429_every_search_is_unavailable_for_a_minute(self):
        self.get.return_value = upstream(429)
        self.assertEqual(self.search('cat').status_code, 503)
        self.assertEqual(self.get.call_count, 1)
        self.get.return_value = upstream(payload=gif_payload(2))
        for word in ('cat', 'dog'):
            with self.subTest(word=word):
                self.assertEqual(self.search(word).status_code, 503)
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(59)
        self.assertEqual(self.search('cat').status_code, 503)
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(1)
        self.assertEqual(self.search('cat').status_code, 200)
        self.assertEqual(self.get.call_count, 2)

    def test_the_pause_covers_a_word_that_was_cached_before_it(self):
        self.get.return_value = upstream(payload=gif_payload(2))
        self.assertEqual(self.search('dog').status_code, 200)
        self.get.return_value = upstream(429)
        self.assertEqual(self.search('cat').status_code, 503)
        self.assertEqual(self.search('dog').status_code, 503)
        self.clock.advance(60)
        self.assertEqual(self.search('dog').status_code, 200)
        self.assertEqual(self.get.call_count, 2)

    def test_other_failures_do_not_start_a_pause(self):
        self.get.return_value = upstream(500)
        self.assertEqual(self.search('cat').status_code, 503)
        self.assertEqual(self.search('cat').status_code, 503)
        self.assertEqual(self.get.call_count, 2)


class SecretCase(GifTestBase):
    def capture_logs(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter('%(levelname)s %(message)s'))
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)
        return stream

    def test_key_and_upstream_text_never_reach_a_response_or_a_log(self):
        logs = self.capture_logs()
        bodies = []
        for name, setup in self.failing_upstreams().items():
            with self.subTest(failure=name):
                self.reset_upstream()
                self.get.configure_mock(**setup)
                response = self.search('cat')
                bodies.append(response.get_data(as_text=True))
        output = logs.getvalue()
        self.assertTrue(output)
        for text in bodies + [output]:
            self.assertNotIn(KEY, text)
            self.assertNotIn('upstream.example', text)
            self.assertNotIn(UPSTREAM_BODY, text)
        self.assertNotIn('Traceback', output)

    def test_log_names_the_exception_class_and_the_status_code(self):
        logs = self.capture_logs()
        self.get.side_effect = requests.Timeout('detail-text')
        self.search('cat')
        self.assertIn('Timeout', logs.getvalue())
        self.assertNotIn('detail-text', logs.getvalue())
        self.reset_upstream()
        self.get.return_value = upstream(500)
        self.search('cat')
        self.assertIn('status 500', logs.getvalue())

    def test_key_is_absent_from_a_good_search_and_from_the_pages(self):
        logs = self.capture_logs()
        self.get.return_value = upstream(payload=gif_payload(3))
        response = self.search('cat')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(KEY, response.get_data(as_text=True))
        for url in ('/index', '/explore', '/user/alice'):
            with self.subTest(url=url):
                self.assertNotIn(KEY, self.get_html(url))
        self.assertNotIn(KEY, logs.getvalue())


class PostFormCase(GifTestBase):
    def publish(self, body='hello there', **fields):
        data = {'post': body}
        data.update(fields)
        return self.client.post('/index', data=data)

    def assert_form_error(self, response, message):
        self.assertEqual(response.status_code, 200)
        self.assertIn(message, response.get_data(as_text=True))
        self.assertEqual(self.count_posts(), 0)

    def test_valid_gif_is_stored_with_the_post(self):
        response = self.publish(gif_url=GIF)
        self.assertEqual(response.status_code, 302)
        with self.app.test_request_context():
            self.assertEqual(response.headers['Location'],
                             url_for('main.index'))
        post = self.latest_post()
        self.assertEqual(post.body, 'hello there')
        self.assertEqual(post.gif_url, GIF)
        self.assertIn(LIVE, self.get_html('/index'))

    def test_every_giphy_url_form_is_accepted(self):
        for url in ACCEPTED_URLS:
            with self.subTest(url=url):
                response = self.publish(gif_url=url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.latest_post().gif_url, url)

    def test_post_without_a_gif_stores_null(self):
        for fields in ({}, {'gif_url': ''}):
            with self.subTest(fields=fields):
                response = self.publish(**fields)
                self.assertEqual(response.status_code, 302)
                self.assertIsNone(self.latest_post().gif_url)

    def test_other_urls_create_no_post_and_give_a_form_error(self):
        for url in REJECTED_URLS:
            with self.subTest(url=url):
                response = self.publish(gif_url=url)
                self.assert_form_error(response, GIF_ERROR)
                self.assertIn('data-testid="gif-error"',
                              response.get_data(as_text=True))

    def test_gif_without_text_creates_no_post(self):
        for body in ('', '   '):
            with self.subTest(body=body):
                response = self.publish(body=body, gif_url=GIF)
                self.assert_form_error(response, 'This field is required.')

    def test_gif_does_not_lift_the_140_character_limit(self):
        response = self.publish(body='x' * 141, gif_url=GIF)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.count_posts(), 0)

    def test_chosen_gif_survives_a_refused_post(self):
        response = self.publish(body='', gif_url=GIF)
        html = response.get_data(as_text=True)
        field = re.search(r'<input[^>]*name="gif_url"[^>]*>', html).group(0)
        self.assertIn('type="hidden"', field)
        self.assertIn('value="%s"' % GIF, field)

    def test_stored_url_cannot_break_out_of_the_src_attribute(self):
        evil = 'https://media.giphy.com/x"onerror="alert(1)'
        self.assertEqual(self.publish(gif_url=evil).status_code, 302)
        html = self.get_html('/index')
        self.assertNotIn('"onerror=', html)
        self.assertIn('&#34;onerror=&#34;', html)


class RenderCase(GifTestBase):
    def setUp(self):
        super().setUp()
        gif_post = Post(body='giftoken hello', author=self.alice,
                        language='en', gif_url=GIF)
        plain_post = Post(body='giftoken plain', author=self.alice,
                          language='en')
        db.session.add_all([gif_post, plain_post])
        db.session.commit()
        self.gif_post_id = gif_post.id
        self.plain_post_id = plain_post.id
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.return_value = {
            'hits': {'total': {'value': 2},
                     'hits': [{'_id': str(self.gif_post_id)},
                              {'_id': str(self.plain_post_id)}]}}

    def test_image_shows_on_home_explore_profile_and_search(self):
        for url in ('/index', '/explore', '/user/alice',
                    '/search?q=giftoken'):
            with self.subTest(url=url):
                html = self.get_html(url)
                self.assertIn('giftoken plain', html)
                images = gif_images(html)
                self.assertEqual(len(images), 1)
                self.assertIn('src="%s"' % GIF, images[0])
                self.assertNotIn('loading="lazy"', images[0])

    def test_image_sits_under_the_text_outside_the_post_span(self):
        html = self.get_html('/index')
        span = re.search(r'<span id="post%d">(.*?)</span>' % self.gif_post_id,
                         html)
        self.assertEqual(span.group(1), 'giftoken hello')
        self.assertGreater(html.index('alt="GIF"'), span.end())

    def test_post_without_a_gif_has_no_image(self):
        db.session.get(Post, self.gif_post_id).gif_url = None
        db.session.commit()
        for url in ('/index', '/explore', '/user/alice',
                    '/search?q=giftoken'):
            with self.subTest(url=url):
                html = self.get_html(url)
                self.assertIn('giftoken plain', html)
                self.assertEqual(gif_images(html), [])

    def test_bookmark_api_reports_the_gif_url_or_null(self):
        db.session.add_all([
            Bookmark(user_id=self.alice.id, post_id=self.gif_post_id),
            Bookmark(user_id=self.alice.id, post_id=self.plain_post_id)])
        token = self.alice.get_token()
        db.session.commit()
        response = self.client.get(
            '/api/users/%d/bookmarks' % self.alice.id,
            headers={'Authorization': 'Bearer ' + token})
        self.assertEqual(response.status_code, 200)
        posts = {item['post_id']: item['post']
                 for item in response.get_json()['items']}
        self.assertEqual(posts[self.gif_post_id]['gif_url'], GIF)
        self.assertIn('gif_url', posts[self.plain_post_id])
        self.assertIsNone(posts[self.plain_post_id]['gif_url'])


class PickerMarkupCase(GifTestBase):
    def test_home_page_carries_the_picker_in_the_tools_row(self):
        html = self.get_html('/index')
        tools = html.index('data-testid="post-tools"')
        picker = html.index('data-testid="gif-picker"')
        submit = html.index('value="Submit"')
        self.assertLess(tools, picker)
        self.assertLess(picker, submit)
        self.assertRegex(
            html, r'<button type="button" id="gif-open"[^>]*>GIF</button>')
        self.assertRegex(html, r'<label[^>]*for="gif-query"[^>]*>Search GIFs')
        self.assertIn('Remove GIF', html)
        self.assertIn('src="/static/gif_picker.js"', html)

    def test_explore_has_no_post_form_and_no_picker(self):
        self.assertNotIn('gif-picker', self.get_html('/explore'))

    def test_unavailable_message_is_in_the_page(self):
        self.assertIn('GIFs unavailable right now', self.get_html('/index'))

    def test_picker_script_is_served(self):
        response = self.client.get('/static/gif_picker.js')
        self.assertEqual(response.status_code, 200)
        self.assertIn('event.key', response.get_data(as_text=True))
        response.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
