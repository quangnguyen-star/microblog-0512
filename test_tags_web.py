#!/usr/bin/env python
from datetime import datetime
import json
import os
import re
import shutil
import subprocess
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.feed.linkify import linkify_tags, tag_mentions
from app.feed import summary as feed_summary
from app.feed.mutes import add_mute, mute_user
from app.feed.serialize import post_dicts
from app.feed.summary import Summary
from app.feed.tags import follow_tag
from app.feed.timelines import home_query
from app.feed.trending import block_tag, trending_job
from app.models import (
    AuditLog, MutedTerm, Post, Tag, TagFollow, User, UserMute)
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = None
    POSTS_PER_PAGE = 3


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


HOSTILE = '<b>x</b>'
ESCAPED_HOSTILE = '&lt;b&gt;x&lt;/b&gt;'

# Runs static/tag_summary.js against a stand-in page and a stand-in fetch, and
# prints what the box looked like before the answer and after it.
SUMMARY_SCRIPT_HARNESS = r'''
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const element = (fields) => Object.assign(
  {hidden: false, textContent: '', dataset: {}}, fields);
const root = element({hidden: true, dataset: {
  endpoint: '/tag/python/summary', unavailable: 'Summary unavailable right now'
}});
const text = element({textContent: 'Thinking...'});
const time = element({hidden: true});
const elements = {
  'tag-summary': root, 'tag-summary-text': text, 'tag-summary-time': time,
  'tag-summary-stamp': element()
};
let ready;
const page = {
  getElementById: (id) => elements[id] || null,
  addEventListener: (name, callback) => { ready = callback; }
};
const timers = [];
const fakeSetTimeout = (callback, delay) => {
  timers.push({callback, delay, cleared: false});
  return timers.length;
};
const fakeClearTimeout = (id) => { timers[id - 1].cleared = true; };
const fakeFetch = (url, options) => new Promise((resolve, reject) => {
  if (input.fetch === 'never') {
    options.signal.addEventListener('abort', () => reject(new Error('aborted')));
  } else if (input.fetch === 'network') {
    reject(new TypeError('network down'));
  } else {
    resolve({ok: input.status === 200, status: input.status,
             json: async () => input.body});
  }
});
const snapshot = () => ({hidden: root.hidden, text: text.textContent});
const flush = () => new Promise((resolve) => setImmediate(resolve));
(async () => {
  const run = new Function('document', 'fetch', 'setTimeout', 'clearTimeout',
                           'AbortController', fs.readFileSync(input.path, 'utf8'));
  run(page, fakeFetch, fakeSetTimeout, fakeClearTimeout, AbortController);
  ready();
  const waiting = snapshot();
  await flush();
  if (input.fetch === 'never') {
    timers[0].callback();
    await flush();
  }
  console.log(JSON.stringify({
    waiting, after: snapshot(), delay: timers[0].delay,
    cleared: timers[0].cleared
  }));
})();
'''


class TagCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.root = self.make_user('root', admin=True)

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

    def make_post(self, user_id, body, **fields):
        with self.app.app_context():
            post = Post(body=body, user_id=user_id, language='en', **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def tag_id(self, name):
        with self.app.app_context():
            return db.session.scalar(sa.select(Tag.id).where(Tag.name == name))

    def run_as(self, user_id, call, *args):
        with self.app.app_context():
            return call(db.session.get(User, user_id), *args)

    def mute_word(self, user_id, word):
        self.run_as(user_id, add_mute, 'word', word)

    def mute_tag(self, user_id, name):
        self.run_as(user_id, add_mute, 'tag', name)

    def mute_person(self, user_id, target_id):
        with self.app.app_context():
            mute_user(db.session.get(User, user_id),
                      db.session.get(User, target_id))

    def mute_rows(self, user_id):
        with self.app.app_context():
            return sorted(tuple(row) for row in db.session.execute(
                sa.select(MutedTerm.kind, MutedTerm.value)
                .where(MutedTerm.user_id == user_id)))

    def muted_user_ids(self, user_id):
        with self.app.app_context():
            return sorted(db.session.scalars(sa.select(
                UserMute.muted_user_id).where(UserMute.user_id == user_id)))

    def followed_names(self, user_id):
        with self.app.app_context():
            return sorted(db.session.scalars(
                sa.select(Tag.name).join(TagFollow, TagFollow.tag_id == Tag.id)
                .where(TagFollow.user_id == user_id)))

    def run_trending(self):
        with self.app.app_context():
            trending_job()


class WebCase(TagCase):
    def setUp(self):
        super().setUp()
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        self.root_client = self.sign_in('root')

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def get_html(self, url, client=None):
        response = (client or self.alice_client).get(url)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def submit(self, url, data=None, client=None):
        """POST a form and follow the redirect, so the flashed message is in
        the page that comes back."""
        response = (client or self.alice_client).post(
            url, data=data or {}, follow_redirects=True)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)


class LinkifyTests(TagCase):
    def link(self, text):
        with self.app.test_request_context():
            return str(linkify_tags(text))

    def test_a_tag_becomes_a_link_to_its_lower_case_page(self):
        self.assertEqual(
            self.link('Hello #Python world'),
            'Hello <a href="/tag/python">#Python</a> world')

    def test_every_tag_is_linked_whatever_its_case(self):
        html = self.link('#Cat #cat #CAT')
        self.assertEqual(html.count('<a href="/tag/cat">'), 3)

    def test_the_text_is_escaped_before_it_is_linked(self):
        html = self.link('<script>#x1</script> & more')
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertIn('<a href="/tag/x1">#x1</a>', html)
        self.assertIn('&amp; more', html)

    def test_an_apostrophe_is_not_read_as_a_tag(self):
        html = self.link("it's #ok")
        self.assertIn('it&#39;s', html)
        self.assertEqual(html.count('<a '), 1)
        self.assertNotIn('/tag/39', html)

    def test_what_is_not_a_tag_stays_text(self):
        for text in ('#a', 'a#bc', '##bc', '#' + 'x' * 31, 'no tags'):
            self.assertNotIn('<a ', self.link(text), text)

    def test_nothing_in_is_nothing_out(self):
        self.assertEqual(self.link(None), '')
        self.assertEqual(self.link(''), '')

    def test_the_mentions_are_each_tag_once_as_first_typed(self):
        self.assertEqual(tag_mentions('#Cat and #cat and #dog, #CAT'),
                         ['#Cat', '#dog'])
        self.assertEqual(tag_mentions('nothing'), [])
        self.assertEqual(tag_mentions(None), [])


class PostCardTests(WebCase):
    def test_the_card_lists_the_tags_of_a_post_as_links(self):
        post_id = self.make_post(self.bob, 'learning #Python and #flask')
        plain_id = self.make_post(self.bob, 'no tags here')
        html = self.get_html('/explore')
        self.assertIn('data-testid="post-tags-%d"' % post_id, html)
        self.assertIn('<a href="/tag/python">#Python</a>', html)
        self.assertIn('<a href="/tag/flask">#flask</a>', html)
        self.assertNotIn('data-testid="post-tags-%d"' % plain_id, html)

    def test_a_tag_typed_twice_is_listed_once(self):
        self.make_post(self.bob, '#Cat then #cat')
        html = self.get_html('/explore')
        self.assertEqual(html.count('<a href="/tag/cat">'), 1)

    def test_a_post_without_tags_adds_nothing_to_the_card(self):
        self.make_post(self.bob, 'no tags here')
        self.assertNotIn('post-tags-', self.get_html('/explore'))


class TagPageTests(WebCase):
    def setUp(self):
        super().setUp()
        self.tagged = self.make_post(self.bob, 'learning #Python today')
        self.plain = self.make_post(self.bob, 'nothing to see')

    def test_the_page_lists_the_posts_with_the_tag(self):
        html = self.get_html('/tag/python')
        self.assertIn('data-testid="tag-title">#python<', html)
        self.assertIn('learning', html)
        self.assertNotIn('nothing to see', html)

    def test_the_name_is_case_insensitive_and_may_carry_its_hash(self):
        for url in ('/tag/PYTHON', '/tag/Python', '/tag/%23python'):
            html = self.get_html(url)
            self.assertIn('data-testid="tag-title">#python<', html, url)
            self.assertIn('learning', html, url)

    def test_a_name_that_cannot_be_a_tag_has_no_page(self):
        for name in ('a', 'x' * 31, 'bad-name', 'with space'):
            for suffix in ('', '/summary'):
                response = self.alice_client.get(
                    '/tag/%s%s' % (name, suffix))
                self.assertEqual(response.status_code, 404, (name, suffix))

    def test_a_tag_nobody_used_shows_an_empty_page(self):
        html = self.get_html('/tag/nobody')
        self.assertIn('data-testid="tag-empty"', html)
        self.assertIn('data-testid="tag-follow"', html)

    def test_a_signed_out_visitor_is_sent_to_login(self):
        for url in ('/tag/python', '/tag/python/summary', '/trending'):
            response = self.app.test_client().get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn('/auth/login', response.headers['Location'])

    def test_a_hidden_post_is_left_out_even_for_an_admin(self):
        with self.app.app_context():
            db.session.get(Post, self.tagged).hidden = True
            db.session.commit()
        for client in (self.alice_client, self.root_client):
            self.assertNotIn('learning',
                             self.get_html('/tag/python', client))

    def test_the_page_is_paged_newest_first(self):
        ids = [self.make_post(self.bob, 'more #python %d' % n)
               for n in range(4)]
        first = self.get_html('/tag/python')
        for post_id in (ids[3], ids[2], ids[1]):
            self.assertIn('id="post%d"' % post_id, first)
        self.assertNotIn('id="post%d"' % ids[0], first)
        self.assertIn('href="/tag/python?page=2"', first)
        second = self.get_html('/tag/python?page=2')
        for post_id in (ids[0], self.tagged):
            self.assertIn('id="post%d"' % post_id, second)
        self.assertIn('href="/tag/python?page=1"', second)

    def test_a_page_past_the_end_goes_to_the_last_page(self):
        response = self.alice_client.get('/tag/python?page=99')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers['Location'].endswith('/tag/python?page=1'))

    def test_a_muted_word_hides_the_posts_for_that_user_only(self):
        self.mute_word(self.alice, 'LEARNING')
        self.assertNotIn('learning', self.get_html('/tag/python'))
        self.assertIn('learning', self.get_html('/tag/python',
                                                self.root_client))

    def test_a_muted_user_hides_the_posts_of_that_user(self):
        self.mute_person(self.alice, self.bob)
        self.assertNotIn('learning', self.get_html('/tag/python'))

    def test_a_muted_tag_page_says_so_and_offers_to_unmute(self):
        self.mute_tag(self.alice, 'python')
        html = self.get_html('/tag/python')
        self.assertIn('data-testid="tag-muted-note"', html)
        self.assertIn('data-testid="tag-unmute"', html)
        self.assertNotIn('learning', html)

    def test_a_tag_nobody_used_says_so_when_the_viewer_muted_nothing(self):
        html = self.get_html('/tag/nobody')
        self.assertIn('No posts use #nobody yet.', html)
        self.assertNotIn('data-testid="tag-mute-settings"', html)

    def test_a_muted_word_that_hides_every_post_does_not_say_nobody_used_it(
            self):
        self.mute_word(self.alice, 'learning')
        html = self.get_html('/tag/python')
        self.assertIn('data-testid="tag-empty"', html)
        self.assertIn('No posts to show', html)
        self.assertNotIn('No posts use', html)
        self.assertNotIn('data-testid="tag-muted-note"', html)
        self.assertIn('href="/settings" data-testid="tag-mute-settings"',
                      html)
        html = self.get_html('/tag/python', self.root_client)
        self.assertNotIn('data-testid="tag-empty"', html)
        self.assertIn('learning', html)

    def test_a_muted_author_that_hides_every_post_links_to_the_settings(self):
        self.mute_person(self.alice, self.bob)
        html = self.get_html('/tag/python')
        self.assertIn('No posts to show', html)
        self.assertIn('data-testid="tag-mute-settings"', html)

    def test_a_viewer_with_mutes_still_reads_the_posts_that_remain(self):
        self.mute_word(self.alice, 'nothing')
        html = self.get_html('/tag/python')
        self.assertIn('learning', html)
        self.assertNotIn('data-testid="tag-empty"', html)

    def test_a_subscriber_only_post_is_left_out_of_the_listing(self):
        open_post = self.make_post(self.bob, 'open post #python')
        locked_post = self.make_post(self.bob, 'locked post #python')
        with mock.patch('app.creator.gating.locked_for',
                        side_effect=lambda post, viewer:
                        post.id == locked_post):
            html = self.get_html('/tag/python')
        self.assertIn('id="post%d"' % open_post, html)
        self.assertNotIn('id="post%d"' % locked_post, html)
        self.assertNotIn('locked post', html)
        self.assertNotIn('Subscribe to see this post', html)

    def test_a_page_of_locked_posts_is_neutral_and_not_about_mutes(self):
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            html = self.get_html('/tag/python')
        self.assertNotIn('learning', html)
        self.assertNotIn('Subscribe to see this post', html)
        self.assertIn('No posts to show', html)
        self.assertNotIn('No posts use', html)
        self.assertNotIn('data-testid="tag-mute-settings"', html)

    def test_an_unlocked_post_is_listed_as_before(self):
        with mock.patch('app.creator.gating.locked_for',
                        return_value=False) as locked_for:
            html = self.get_html('/tag/python')
        self.assertIn('learning', html)
        self.assertTrue(locked_for.called)


class TagSummaryTests(WebCase):
    def setUp(self):
        super().setUp()
        self.make_post(self.bob, 'learning #python today')

    def test_the_page_never_waits_for_the_summary(self):
        with mock.patch('app.main.tag_routes.get_summary') as get:
            html = self.get_html('/tag/python')
        get.assert_not_called()
        self.assertIn('data-testid="tag-summary"', html)
        self.assertIn("What&#39;s going on?", html)
        self.assertIn('>Thinking...<', html)
        self.assertIn('data-endpoint="/tag/python/summary"', html)
        self.assertIn('data-unavailable="Summary unavailable right now"', html)
        self.assertIn('tag_summary.js', html)
        self.assertIn('learning', html)

    def test_the_box_is_hidden_until_the_script_runs(self):
        html = self.get_html('/tag/python')
        box = re.search(r'<section[^>]*id="tag-summary"[^>]*>', html, re.S)
        self.assertRegex(box.group(0), r'\shidden[\s>]')

    def test_the_summary_comes_with_the_time_it_was_made(self):
        made = Summary('People are learning Python.',
                       datetime(2026, 12, 6, 10, 30, 15))
        with mock.patch('app.main.tag_routes.get_summary',
                        return_value=made) as get:
            response = self.alice_client.get('/tag/Python/summary')
        get.assert_called_once_with('python')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'text': 'People are learning Python.',
            'generated_at': '2026-12-06T10:30:15Z'})

    def test_with_no_key_the_summary_is_null_and_the_page_still_lists(self):
        response = self.alice_client.get('/tag/python/summary')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'text': None, 'generated_at': None})
        self.assertIn('learning', self.get_html('/tag/python'))

    def test_a_summary_that_could_not_be_made_is_null(self):
        with mock.patch('app.main.tag_routes.get_summary',
                        return_value=None):
            response = self.alice_client.get('/tag/python/summary')
        self.assertEqual(response.get_json(),
                         {'text': None, 'generated_at': None})

    def test_a_failure_of_the_summary_is_logged_and_answered_as_null(self):
        with mock.patch('app.main.tag_routes.get_summary',
                        side_effect=RuntimeError('boom')):
            with self.assertLogs(self.app.logger, level='ERROR'):
                response = self.alice_client.get('/tag/python/summary')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'text': None, 'generated_at': None})

    def test_a_user_gets_twenty_summary_requests_an_hour(self):
        with mock.patch('app.main.tag_routes.get_summary',
                        return_value=None) as get:
            for _ in range(20):
                response = self.alice_client.get('/tag/python/summary')
                self.assertEqual(response.get_json(),
                                 {'text': None, 'generated_at': None})
            response = self.alice_client.get('/tag/python/summary')
            refused = response.get_json()
            other_tag = self.alice_client.get('/tag/cats/summary')
            another_user = self.bob_client.get('/tag/python/summary')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(refused), {'text', 'retry_after'})
        self.assertIsNone(refused['text'])
        self.assertTrue(1 <= refused['retry_after'] <= 3600)
        self.assertIsNone(other_tag.get_json()['text'])
        self.assertIn('retry_after', other_tag.get_json())
        self.assertEqual(another_user.get_json(),
                         {'text': None, 'generated_at': None})
        self.assertEqual(get.call_count, 21)

    def test_a_name_that_cannot_be_a_tag_does_not_spend_a_request(self):
        for _ in range(25):
            self.assertEqual(
                self.alice_client.get('/tag/a/summary').status_code, 404)
        made = Summary('People are learning Python.',
                       datetime(2026, 12, 6, 10, 30, 15))
        with mock.patch('app.main.tag_routes.get_summary',
                        return_value=made):
            data = self.alice_client.get('/tag/python/summary').get_json()
        self.assertEqual(data['text'], 'People are learning Python.')

    def test_a_refused_request_does_not_reach_the_summary(self):
        with mock.patch('app.main.tag_routes.SUMMARY_PER_HOUR', 1), \
                mock.patch('app.main.tag_routes.get_summary',
                           return_value=None) as get:
            self.alice_client.get('/tag/python/summary')
            self.alice_client.get('/tag/python/summary')
        self.assertEqual(get.call_count, 1)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class SummaryScriptTests(TagCase):
    def run_script(self, **case):
        case['path'] = os.path.join(self.app.static_folder, 'tag_summary.js')
        done = subprocess.run(
            ['node', '-e', SUMMARY_SCRIPT_HARNESS], input=json.dumps(case),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def answer(self, body, status=200):
        return self.run_script(fetch='answer', status=status, body=body)

    def test_the_box_shows_thinking_while_it_waits(self):
        result = self.answer({'text': 'x', 'generated_at': None})
        self.assertEqual(result['waiting'],
                         {'hidden': False, 'text': 'Thinking...'})

    def test_a_summary_is_shown(self):
        result = self.answer({'text': 'People are learning Python.',
                              'generated_at': '2026-12-06T10:30:15Z'})
        self.assertEqual(result['after'], {
            'hidden': False, 'text': 'People are learning Python.'})
        self.assertTrue(result['cleared'])

    def test_no_summary_hides_the_whole_box(self):
        for body in ({'text': None, 'generated_at': None},
                     {'text': None, 'retry_after': 120}):
            result = self.answer(body)
            self.assertTrue(result['after']['hidden'], body)
            self.assertTrue(result['cleared'], body)

    def test_a_failed_request_says_so_in_the_box(self):
        unavailable = {'hidden': False,
                       'text': 'Summary unavailable right now'}
        self.assertEqual(self.answer({}, status=500)['after'], unavailable)
        self.assertEqual(self.answer({'text': 5})['after'], unavailable)
        self.assertEqual(self.run_script(fetch='network')['after'],
                         unavailable)

    def test_the_script_waits_longer_than_the_server_does(self):
        result = self.run_script(fetch='never')
        self.assertEqual(result['waiting']['text'], 'Thinking...')
        self.assertGreater(result['delay'], feed_summary.WAIT_TIMEOUT * 1000)
        self.assertEqual(result['after'], {
            'hidden': False, 'text': 'Summary unavailable right now'})


class FollowAndMuteControlTests(WebCase):
    def setUp(self):
        super().setUp()
        self.make_post(self.bob, 'learning #python today')

    def test_following_from_the_tag_page_and_unfollowing(self):
        html = self.submit('/tag/python/follow')
        self.assertIn('You now follow #python.', html)
        self.assertIn('data-testid="tag-unfollow"', html)
        self.assertEqual(self.followed_names(self.alice), ['python'])
        html = self.submit('/tag/python/unfollow')
        self.assertIn('You no longer follow #python.', html)
        self.assertIn('data-testid="tag-follow"', html)
        self.assertEqual(self.followed_names(self.alice), [])

    def test_following_twice_changes_nothing(self):
        self.submit('/tag/python/follow')
        self.submit('/tag/python/follow')
        self.assertEqual(self.followed_names(self.alice), ['python'])

    def test_unfollowing_an_unknown_tag_says_so(self):
        html = self.submit('/tag/nobody/unfollow')
        self.assertIn('There is no such tag.', html)

    def test_muting_a_tag_from_the_tag_page_and_unmuting(self):
        html = self.submit('/tag/python/mute')
        self.assertIn('You muted #python.', html)
        self.assertIn('data-testid="tag-unmute"', html)
        self.assertEqual(self.mute_rows(self.alice), [('tag', 'python')])
        html = self.submit('/tag/python/unmute')
        self.assertIn('You unmuted #python.', html)
        self.assertEqual(self.mute_rows(self.alice), [])

    def test_a_name_that_cannot_be_a_tag_is_a_404(self):
        for action in ('follow', 'unfollow', 'mute', 'unmute'):
            response = self.alice_client.post('/tag/a/%s' % action)
            self.assertEqual(response.status_code, 404, action)

    def test_the_controls_only_take_post(self):
        for action in ('follow', 'unfollow', 'mute', 'unmute'):
            response = self.alice_client.get('/tag/python/%s' % action)
            self.assertEqual(response.status_code, 405, action)

    def test_next_must_stay_on_the_site(self):
        response = self.alice_client.post(
            '/tag/python/follow', data={'next': '//evil.example'})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('evil.example', response.headers['Location'])
        response = self.alice_client.post(
            '/tag/python/unfollow', data={'next': '/settings'})
        self.assertTrue(response.headers['Location'].endswith('/settings'))


class CsrfTests(TagCase):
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
        for url, message in (
                ('/tag/python/follow',
                 'You could not follow the tag. Please try again.'),
                ('/tag/python/mute',
                 'You could not mute the tag. Please try again.'),
                ('/user/bob/mute',
                 'You could not mute the user. Please try again.'),
                ('/settings/mute',
                 'Your mute could not be saved. Please try again.')):
            response = self.client.post(
                url, data={'kind': 'word', 'value': 'x'},
                follow_redirects=True)
            self.assertIn(message, response.get_data(as_text=True), url)
        self.assertEqual(self.followed_names(self.alice), [])
        self.assertEqual(self.mute_rows(self.alice), [])
        self.assertEqual(self.muted_user_ids(self.alice), [])

    def test_the_buttons_carry_tokens_that_work(self):
        html = self.client.get('/tag/python').get_data(as_text=True)
        form = self.form_of(html, '/tag/python/follow')
        response = self.client.post('/tag/python/follow', data={
            'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.followed_names(self.alice), ['python'])
        html = self.client.get('/settings').get_data(as_text=True)
        form = self.form_of(html, '/settings/mute')
        response = self.client.post('/settings/mute', data={
            'kind': 'word', 'value': 'spoiler',
            'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.mute_rows(self.alice), [('word', 'spoiler')])
        html = self.client.get('/user/bob').get_data(as_text=True)
        form = self.form_of(html, '/user/bob/mute')
        response = self.client.post('/user/bob/mute', data={
            'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.muted_user_ids(self.alice), [self.bob])


class SettingsTests(WebCase):
    def test_the_section_is_there_with_its_forms_and_empty_states(self):
        html = self.get_html('/settings')
        self.assertIn('data-testid="settings-mute"', html)
        self.assertNotIn('data-testid="settings-empty"', html)
        for testid in ('follow-tag-form', 'mute-word-form', 'mute-tag-form',
                       'mute-user-form', 'followed-tags-empty',
                       'muted-empty', 'mute-count'):
            self.assertIn('data-testid="%s"' % testid, html, testid)
        self.assertIn('You muted 0 of 100 words and tags.', html)

    def test_muting_a_word_a_tag_and_a_person(self):
        self.submit('/settings/mute', {'kind': 'word', 'value': ' Spoiler '})
        self.submit('/settings/mute', {'kind': 'tag', 'value': '#Cats'})
        html = self.submit('/settings/mute',
                           {'kind': 'user', 'value': '@bob'})
        self.assertEqual(self.mute_rows(self.alice),
                         [('tag', 'cats'), ('word', 'spoiler')])
        self.assertEqual(self.muted_user_ids(self.alice), [self.bob])
        with self.app.app_context():
            ids = {(row.kind, row.value): row.id for row in
                   db.session.scalars(sa.select(MutedTerm))}
        self.assertIn('data-testid="muted-word-%d"' % ids[('word', 'spoiler')],
                      html)
        self.assertIn('data-testid="muted-tag-%d"' % ids[('tag', 'cats')],
                      html)
        self.assertIn('data-testid="muted-user-%d"' % self.bob, html)
        self.assertIn('You muted 2 of 100 words and tags.', html)

    def test_each_muted_thing_reads_as_one_phrase(self):
        self.mute_word(self.alice, 'spoiler')
        self.mute_tag(self.alice, 'cats')
        self.mute_person(self.alice, self.bob)
        html = self.get_html('/settings')
        self.assertIn('Word: spoiler</span>', html)
        self.assertIn('Tag: #cats</span>', html)
        self.assertIn('Person: <a href="/user/bob">bob</a></span>', html)

    def test_unmuting_each_of_them(self):
        self.mute_word(self.alice, 'spoiler')
        self.mute_tag(self.alice, 'cats')
        self.submit('/settings/mute', {'kind': 'user', 'value': 'bob'})
        self.submit('/settings/unmute', {'kind': 'word', 'value': 'spoiler'})
        self.submit('/settings/unmute', {'kind': 'tag', 'value': 'cats'})
        html = self.submit('/settings/unmute',
                           {'kind': 'user', 'value': 'bob'})
        self.assertEqual(self.mute_rows(self.alice), [])
        self.assertEqual(self.muted_user_ids(self.alice), [])
        self.assertIn('data-testid="muted-empty"', html)

    def test_a_refusal_of_the_service_is_the_message(self):
        cases = (
            ({'kind': 'word', 'value': '   '}, 'Enter a word to mute.'),
            ({'kind': 'word', 'value': 'x' * 51},
             'A muted word is at most 50 characters.'),
            ({'kind': 'tag', 'value': 'a'},
             'A tag is 2 to 30 letters, digits or underscores.'),
            ({'kind': 'user', 'value': 'nobody'}, 'There is no such user.'),
            ({'kind': 'user', 'value': 'alice'},
             'You cannot mute yourself.'),
            ({'kind': 'thing', 'value': 'x'},
             'Choose a word, a tag or a person.'),
            ({'value': 'x'}, 'Choose a word, a tag or a person.'))
        for data, message in cases:
            self.assertIn(message, self.submit('/settings/mute', data), data)
        self.assertEqual(self.mute_rows(self.alice), [])
        self.assertEqual(self.muted_user_ids(self.alice), [])

    def test_the_limit_of_terms_is_the_message(self):
        with self.app.app_context():
            db.session.add_all([
                MutedTerm(user_id=self.alice, kind='word', value='w%d' % n)
                for n in range(100)])
            db.session.commit()
        html = self.submit('/settings/mute', {'kind': 'word', 'value': 'more'})
        self.assertIn('You can mute at most 100 words and tags.', html)
        self.assertEqual(len(self.mute_rows(self.alice)), 100)

    def test_following_a_tag_and_unfollowing_it_from_the_list(self):
        html = self.submit('/settings/follow-tag', {'value': '#Python'})
        self.assertIn('You now follow #python.', html)
        self.assertEqual(self.followed_names(self.alice), ['python'])
        tag_id = self.tag_id('python')
        self.assertIn('data-testid="followed-tag-%d"' % tag_id, html)
        self.assertIn('data-testid="unfollow-tag-%d"' % tag_id, html)
        response = self.alice_client.post(
            '/tag/python/unfollow', data={'next': '/settings'})
        self.assertTrue(response.headers['Location'].endswith('/settings'))
        self.assertEqual(self.followed_names(self.alice), [])

    def test_a_bad_tag_to_follow_is_the_message(self):
        html = self.submit('/settings/follow-tag', {'value': 'x'})
        self.assertIn('A tag is 2 to 30 letters, digits or underscores.',
                      html)
        self.assertEqual(self.followed_names(self.alice), [])

    def test_the_mutes_of_one_user_are_not_listed_for_another(self):
        self.mute_word(self.alice, 'spoiler')
        html = self.get_html('/settings', self.bob_client)
        self.assertNotIn('spoiler', html)

    def test_a_signed_out_visitor_is_sent_to_login(self):
        for url in ('/settings/mute', '/settings/unmute',
                    '/settings/follow-tag'):
            response = self.app.test_client().post(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn('/auth/login', response.headers['Location'])


class ProfileMuteTests(WebCase):
    def setUp(self):
        super().setUp()
        self.post_id = self.make_post(self.bob, 'bob says something')

    def test_the_profile_of_another_user_offers_mute(self):
        self.assertIn('data-testid="mute-user"',
                      self.get_html('/user/bob'))

    def test_the_buttons_are_named_after_the_user(self):
        self.assertIn('aria-label="Mute bob"', self.get_html('/user/bob'))
        self.mute_person(self.alice, self.bob)
        html = self.get_html('/user/bob')
        self.assertIn('aria-label="Unmute bob"', html)
        self.assertNotIn('aria-label="Mute bob"', html)

    def test_your_own_profile_does_not(self):
        html = self.get_html('/user/alice')
        self.assertNotIn('data-testid="mute-user"', html)
        self.assertNotIn('data-testid="unmute-user"', html)

    def test_muting_hides_the_posts_but_not_the_profile(self):
        self.assertIn('bob says something', self.get_html('/explore'))
        html = self.submit('/user/bob/mute')
        self.assertIn('You muted bob.', html)
        self.assertIn('data-testid="unmute-user"', html)
        self.assertEqual(self.muted_user_ids(self.alice), [self.bob])
        self.assertNotIn('bob says something', self.get_html('/explore'))
        self.assertIn('bob says something', self.get_html('/user/bob'))
        self.assertIn('bob says something',
                      self.get_html('/explore', self.root_client))

    def test_unmuting_brings_the_posts_back(self):
        self.submit('/user/bob/mute')
        html = self.submit('/user/bob/unmute')
        self.assertIn('You unmuted bob.', html)
        self.assertIn('data-testid="mute-user"', html)
        self.assertEqual(self.muted_user_ids(self.alice), [])
        self.assertIn('bob says something', self.get_html('/explore'))

    def test_you_cannot_mute_yourself(self):
        html = self.submit('/user/alice/mute')
        self.assertIn('You cannot mute yourself.', html)
        self.assertEqual(self.muted_user_ids(self.alice), [])

    def test_an_unknown_user_is_a_404(self):
        for action in ('mute', 'unmute'):
            response = self.alice_client.post('/user/nobody/%s' % action)
            self.assertEqual(response.status_code, 404, action)


class TimelineTests(WebCase):
    def test_home_shows_the_posts_of_followed_tags(self):
        self.make_post(self.bob, 'cats are great #cats')
        self.make_post(self.bob, 'dogs are great')
        self.assertNotIn('cats are great', self.get_html('/index'))
        self.run_as(self.alice, follow_tag, 'cats')
        html = self.get_html('/index')
        self.assertIn('cats are great', html)
        self.assertNotIn('dogs are great', html)

    def test_a_muted_word_hides_posts_on_home_and_explore(self):
        self.make_post(self.alice, 'my own SPOILER post')
        self.make_post(self.alice, 'a fine post')
        self.mute_word(self.alice, 'spoiler')
        for url in ('/index', '/explore'):
            html = self.get_html(url)
            self.assertNotIn('SPOILER', html, url)
            self.assertIn('a fine post', html, url)
        self.assertIn('SPOILER', self.get_html('/explore', self.bob_client))

    def test_a_muted_tag_hides_posts_on_explore(self):
        self.make_post(self.bob, 'about cats #cats')
        self.mute_tag(self.alice, 'cats')
        self.assertNotIn('about cats', self.get_html('/explore'))

    def test_an_admin_still_sees_a_hidden_post_on_explore(self):
        post_id = self.make_post(self.bob, 'hidden by an admin', hidden=True)
        self.assertIn('id="post%d"' % post_id,
                      self.get_html('/explore', self.root_client))
        self.assertNotIn('id="post%d"' % post_id, self.get_html('/explore'))


class MutedPaginationTests(WebCase):
    """A mute leaves posts out of the query, so a page is full and the next
    link follows the posts that remain."""

    def setUp(self):
        super().setUp()
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            alice.follow(db.session.get(User, self.bob))
            db.session.commit()
        for body in ('keep 0', 'SPOILER 0', 'keep 1', 'SPOILER 1', 'keep 2',
                     'SPOILER 2', 'keep 3', 'keep 4'):
            self.make_post(self.bob, body)
        self.mute_word(self.alice, 'spoiler')

    def test_every_page_is_full_and_has_no_gap(self):
        for url in ('/index', '/explore'):
            first = self.get_html(url)
            for kept in ('keep 4', 'keep 3', 'keep 2'):
                self.assertIn(kept, first, url)
            for gone in ('keep 1', 'keep 0', 'SPOILER'):
                self.assertNotIn(gone, first, url)
            self.assertIn('page=2', first, url)
            second = self.get_html(url + '?page=2')
            for kept in ('keep 1', 'keep 0'):
                self.assertIn(kept, second, url)
            for gone in ('keep 4', 'keep 3', 'keep 2', 'SPOILER'):
                self.assertNotIn(gone, second, url)
            self.assertNotIn('page=3', second, url)
            self.assertIn('page=1', second, url)

    def test_a_page_past_the_posts_that_remain_goes_to_the_last_page(self):
        for url in ('/index', '/explore'):
            response = self.alice_client.get(url + '?page=3')
            self.assertEqual(response.status_code, 302, url)
            self.assertTrue(response.headers['Location'].endswith('page=2'),
                            url)


class SearchTests(WebCase):
    def search(self, ids, client=None, total=None):
        total = len(ids) if total is None else total
        with mock.patch('app.models.query_index',
                        return_value=(ids, total)):
            return self.get_html('/search?q=great', client)

    def test_a_page_the_mutes_emptied_offers_no_older_posts(self):
        ids = [self.make_post(self.bob, 'dogs are great %d' % n)
               for n in range(3)]
        self.mute_word(self.alice, 'dogs')
        html = self.search(ids, total=10)
        self.assertIn('No results found', html)
        self.assertNotIn('page=2', html)

    def test_a_page_with_a_hit_left_keeps_its_older_posts_link(self):
        ids = [self.make_post(self.bob, 'dogs are great'),
               self.make_post(self.bob, 'cats are great')]
        self.mute_word(self.alice, 'dogs')
        html = self.search(ids, total=10)
        self.assertIn('cats are great', html)
        self.assertIn('page=2', html)

    def test_a_page_the_mutes_emptied_still_links_to_newer_posts(self):
        ids = [self.make_post(self.bob, 'dogs are great')]
        self.mute_word(self.alice, 'dogs')
        with mock.patch('app.models.query_index', return_value=(ids, 10)):
            html = self.get_html('/search?q=great&page=2')
        self.assertIn('No results found', html)
        self.assertIn('page=1', html)
        self.assertNotIn('page=3', html)

    def test_a_muted_word_hides_a_hit_for_that_user_only(self):
        cats = self.make_post(self.bob, 'cats are great')
        dogs = self.make_post(self.bob, 'dogs are great')
        self.mute_word(self.alice, 'dogs')
        html = self.search([cats, dogs])
        self.assertIn('cats are great', html)
        self.assertNotIn('dogs are great', html)
        html = self.search([cats, dogs], self.root_client)
        self.assertIn('dogs are great', html)

    def test_a_muted_user_and_a_muted_tag_hide_a_hit(self):
        by_bob = self.make_post(self.bob, 'bob finds it great')
        tagged = self.make_post(self.root, 'great #cats')
        shown = self.make_post(self.root, 'a great one')
        self.mute_tag(self.alice, 'cats')
        self.mute_person(self.alice, self.bob)
        html = self.search([by_bob, tagged, shown])
        self.assertIn('a great one', html)
        self.assertNotIn('bob finds it great', html)
        self.assertNotIn('great #cats', html)

    def test_the_hits_keep_their_ranked_order(self):
        first = self.make_post(self.bob, 'first great')
        second = self.make_post(self.bob, 'second great')
        html = self.search([second, first])
        self.assertLess(html.index('second great'), html.index('first great'))


class HostileTextTests(WebCase):
    """Text a user typed is escaped wherever it comes back."""

    def assertEscaped(self, html, where):
        self.assertNotIn(HOSTILE, html, where)
        self.assertIn(ESCAPED_HOSTILE, html, where)

    def test_a_muted_word_is_escaped_in_the_settings(self):
        self.mute_word(self.alice, HOSTILE)
        self.assertEscaped(self.get_html('/settings'), 'settings')

    def test_a_muted_word_added_from_the_settings_is_escaped_after_it(self):
        html = self.submit('/settings/mute',
                           {'kind': 'word', 'value': HOSTILE})
        self.assertEscaped(html, 'settings')
        html = self.submit('/settings/unmute',
                           {'kind': 'word', 'value': HOSTILE})
        self.assertNotIn(HOSTILE, html)
        self.assertEqual(self.mute_rows(self.alice), [])

    def test_what_is_refused_on_the_admin_page_is_escaped(self):
        html = self.submit('/admin/tags/block', {'name': HOSTILE},
                           self.root_client)
        self.assertNotIn(HOSTILE, html)
        self.assertIn('data-testid="blocked-tags-empty"', html)

    def test_a_post_with_the_text_is_escaped_on_the_tag_page(self):
        self.make_post(self.bob, '%s #python' % HOSTILE)
        self.assertEscaped(self.get_html('/tag/python'), 'tag page')

    def test_a_muted_word_that_empties_the_tag_page_is_not_echoed(self):
        self.make_post(self.bob, '%s #python' % HOSTILE)
        self.mute_word(self.alice, HOSTILE)
        html = self.get_html('/tag/python')
        self.assertIn('No posts to show', html)
        self.assertNotIn(HOSTILE, html)


class TrendingPageTests(WebCase):
    def setUp(self):
        super().setUp()
        for body in ('#alpha one', '#alpha two', '#beta one'):
            self.make_post(self.bob, body)

    def test_before_the_first_run_the_page_says_so(self):
        html = self.get_html('/trending')
        self.assertIn('data-testid="trending-not-computed"', html)
        self.assertNotIn('data-testid="trending-list"', html)

    def test_the_last_computed_list_shows_with_its_time(self):
        self.run_trending()
        html = self.get_html('/trending')
        self.assertIn('data-testid="trending-computed-at"', html)
        self.assertIn('data-testid="trending-list"', html)
        alpha, beta = self.tag_id('alpha'), self.tag_id('beta')
        self.assertIn('data-testid="trending-tag-%d"' % alpha, html)
        self.assertIn('data-testid="trending-tag-%d"' % beta, html)
        self.assertLess(html.index('#alpha'), html.index('#beta'))
        self.assertIn('href="/tag/alpha"', html)
        self.assertIn('2 posts', html)

    def test_the_list_is_the_last_computed_one_not_a_live_count(self):
        self.run_trending()
        self.make_post(self.bob, '#gamma one')
        self.assertNotIn('#gamma', self.get_html('/trending'))
        self.run_trending()
        self.assertIn('#gamma', self.get_html('/trending'))

    def test_a_computed_empty_list_says_so_with_its_time(self):
        with self.app.app_context():
            db.session.execute(sa.delete(Post))
            db.session.commit()
        self.run_trending()
        html = self.get_html('/trending')
        self.assertIn('data-testid="trending-computed-at"', html)
        self.assertIn('data-testid="trending-empty"', html)

    def test_a_muted_tag_or_word_is_left_out_for_that_user_only(self):
        self.run_trending()
        self.mute_tag(self.alice, 'alpha')
        self.mute_word(self.alice, 'bet')
        html = self.get_html('/trending')
        self.assertNotIn('#alpha', html)
        self.assertNotIn('#beta', html)
        html = self.get_html('/trending', self.bob_client)
        self.assertIn('#alpha', html)
        self.assertIn('#beta', html)

    def test_only_an_admin_is_offered_the_block_page(self):
        self.assertNotIn('data-testid="trending-manage"',
                         self.get_html('/trending'))
        self.assertIn('data-testid="trending-manage"',
                      self.get_html('/trending', self.root_client))


class TrendingBoxTests(WebCase):
    def test_home_and_explore_show_the_box(self):
        for url in ('/index', '/explore'):
            html = self.get_html(url)
            self.assertIn('data-testid="trending-box"', html, url)
            self.assertIn('data-testid="trending-box-empty"', html, url)
            self.assertIn('href="/trending"', html, url)

    def test_the_box_shows_the_last_list_with_its_time(self):
        self.make_post(self.bob, '#alpha one')
        self.run_trending()
        html = self.get_html('/explore')
        self.assertIn('data-testid="trending-box-tag-%d"'
                      % self.tag_id('alpha'), html)
        self.assertIn('data-testid="trending-box-computed-at"', html)
        self.assertNotIn('data-testid="trending-box-empty"', html)

    def test_a_blocked_tag_leaves_the_box(self):
        self.make_post(self.bob, '#alpha one')
        self.run_trending()
        self.run_as(self.root, block_tag, 'alpha')
        self.assertNotIn('data-testid="trending-box-tag-%d"'
                         % self.tag_id('alpha'), self.get_html('/explore'))

    def test_other_pages_do_not_show_the_box(self):
        for url in ('/user/bob', '/settings', '/trending'):
            self.assertNotIn('trending-box"', self.get_html(url), url)


class AdminTagsTests(WebCase):
    def setUp(self):
        super().setUp()
        self.make_post(self.bob, '#alpha one')
        self.run_trending()

    def test_only_an_admin_may_use_the_page(self):
        for client in (self.alice_client, self.bob_client):
            self.assertEqual(client.get('/admin/tags').status_code, 403)
            response = client.post('/admin/tags/block', data={'name': 'alpha'})
            self.assertEqual(response.status_code, 403)
            response = client.post('/admin/tags/1/unblock')
            self.assertEqual(response.status_code, 403)
        response = self.app.test_client().get('/admin/tags')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.assertIsNone(self.blocked_at('alpha'))

    def blocked_at(self, name):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(Tag.trend_blocked_at).where(Tag.name == name))

    def test_the_admin_sees_the_form_and_an_empty_list(self):
        html = self.get_html('/admin/tags', self.root_client)
        self.assertIn('data-testid="block-tag-form"', html)
        self.assertIn('data-testid="blocked-tags-empty"', html)
        self.assertIn('data-testid="nav-admin-tags"', html)

    def test_blocking_removes_the_tag_from_trending_and_unblocking_returns_it(
            self):
        html = self.submit('/admin/tags/block', {'name': '#Alpha'},
                           self.root_client)
        self.assertIn('#alpha is blocked from trending.', html)
        tag_id = self.tag_id('alpha')
        self.assertIn('data-testid="blocked-tag-%d"' % tag_id, html)
        self.assertIsNotNone(self.blocked_at('alpha'))
        self.assertNotIn('#alpha', self.get_html('/trending'))
        self.assertNotIn('data-testid="trending-box-tag-%d"' % tag_id,
                         self.get_html('/explore'))
        with self.app.app_context():
            actions = db.session.scalars(
                sa.select(AuditLog.action).where(
                    AuditLog.action.like('tag_%'))).all()
        self.assertEqual(actions, ['tag_blocked'])
        html = self.submit('/admin/tags/%d/unblock' % tag_id, {},
                           self.root_client)
        self.assertIn('#alpha can trend again.', html)
        self.assertIn('data-testid="blocked-tags-empty"', html)
        self.assertIsNone(self.blocked_at('alpha'))
        self.assertIn('#alpha', self.get_html('/trending'))

    def test_a_blocked_tag_stays_out_after_the_next_run(self):
        self.submit('/admin/tags/block', {'name': 'alpha'}, self.root_client)
        self.run_trending()
        self.assertNotIn('#alpha', self.get_html('/trending'))
        self.assertNotIn(
            'trending-tag-%d' % self.tag_id('alpha'),
            self.get_html('/trending'))

    def test_a_bad_name_is_the_message(self):
        html = self.submit('/admin/tags/block', {'name': 'x'},
                           self.root_client)
        self.assertIn('A tag is 2 to 30 letters, digits or underscores.',
                      html)

    def test_a_missing_or_oversize_tag_id_is_a_404(self):
        for tag_id in (self.tag_id('alpha') + 100, 0, 2 ** 63):
            response = self.root_client.post(
                '/admin/tags/%d/unblock' % tag_id)
            self.assertEqual(response.status_code, 404, tag_id)

    def test_the_nav_link_is_for_admins_only(self):
        self.assertNotIn('nav-admin-tags', self.get_html('/explore'))
        self.assertIn('nav-admin-tags',
                      self.get_html('/explore', self.root_client))


class ApiCase(TagCase):
    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        self.alice_headers = self.auth(self.alice)
        self.bob_headers = self.auth(self.bob)
        self.root_headers = self.auth(self.root)

    def auth(self, user_id):
        with self.app.app_context():
            token = db.session.get(User, user_id).get_token()
            db.session.commit()
        return {'Authorization': 'Bearer ' + token}

    def get(self, url, headers=None):
        return self.client.get(url, headers=headers or self.alice_headers)


class TagPostsApiTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.ids = [self.make_post(self.bob, 'item %d #python' % n)
                    for n in range(3)]

    def bodies(self, response):
        return [item['body'] for item in response.get_json()['items']]

    def test_anonymous_requests_are_401_with_only_an_error_key(self):
        for url in ('/api/tags/python/posts', '/api/trending'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 401, url)
            self.assertEqual(list(response.get_json()), ['error'], url)
        for method in (self.client.post, self.client.delete):
            response = method('/api/tags/python/follow')
            self.assertEqual(response.status_code, 401)

    def test_the_posts_come_newest_first_in_the_collection_shape(self):
        response = self.get('/api/tags/Python/posts')
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(
            [item['id'] for item in data['items']], self.ids[::-1])
        self.assertEqual(data['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 1, 'total_items': 3})
        self.assertEqual(data['_links']['self'],
                         '/api/tags/python/posts?page=1&per_page=10')
        self.assertIsNone(data['_links']['next'])
        self.assertEqual(data['items'][0]['tags'], ['python'])

    def test_paging(self):
        response = self.get('/api/tags/python/posts?per_page=2')
        data = response.get_json()
        self.assertEqual(len(data['items']), 2)
        self.assertEqual(data['_meta']['total_pages'], 2)
        self.assertEqual(data['_links']['next'],
                         '/api/tags/python/posts?page=2&per_page=2')
        response = self.get(data['_links']['next'])
        self.assertEqual([item['id'] for item in response.get_json()['items']],
                         [self.ids[0]])

    def test_a_silly_page_or_size_is_clamped(self):
        response = self.get('/api/tags/python/posts?page=-4&per_page=0')
        self.assertEqual(response.status_code, 200)
        meta = response.get_json()['_meta']
        self.assertEqual((meta['page'], meta['per_page']), (1, 1))
        response = self.get('/api/tags/python/posts?per_page=5000')
        self.assertEqual(response.get_json()['_meta']['per_page'], 100)

    def test_a_tag_nobody_used_has_no_posts(self):
        response = self.get('/api/tags/nobody/posts')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['items'], [])

    def test_a_name_that_cannot_be_a_tag_is_a_404(self):
        for name in ('a', 'x' * 31, 'bad-name'):
            self.assertEqual(
                self.get('/api/tags/%s/posts' % name).status_code, 404, name)

    def test_hidden_posts_are_left_out_even_for_an_admin(self):
        with self.app.app_context():
            db.session.get(Post, self.ids[0]).hidden = True
            db.session.commit()
        for headers in (self.alice_headers, self.root_headers):
            response = self.get('/api/tags/python/posts', headers)
            self.assertEqual(len(response.get_json()['items']), 2)

    def test_the_mutes_of_the_user_apply_and_only_theirs(self):
        self.mute_word(self.alice, 'item 1')
        response = self.get('/api/tags/python/posts')
        self.assertEqual(sorted(self.bodies(response)),
                         ['item 0 #python', 'item 2 #python'])
        response = self.get('/api/tags/python/posts', self.bob_headers)
        self.assertEqual(len(self.bodies(response)), 3)

    def test_a_subscriber_only_post_is_left_out_for_a_viewer_who_cannot_read_it(
            self):
        with mock.patch('app.creator.gating.locked_for',
                        side_effect=lambda post, viewer:
                        post.id == self.ids[1]):
            response = self.get('/api/tags/python/posts')
        self.assertEqual([item['id'] for item in response.get_json()['items']],
                         [self.ids[2], self.ids[0]])
        self.assertNotIn('Subscribe to see this post', self.bodies(response))

    def test_every_post_locked_is_an_empty_page(self):
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            response = self.get('/api/tags/python/posts')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['items'], [])

    def test_a_locked_post_in_a_listing_carries_no_tags(self):
        with self.app.test_request_context():
            post = db.session.get(Post, self.ids[0])
            viewer = db.session.get(User, self.alice)
            with mock.patch('app.creator.gating.locked_for',
                            return_value=True):
                locked = post_dicts([post], viewer)[0]
            readable = post_dicts([post], viewer)[0]
        self.assertEqual(locked['tags'], [])
        self.assertEqual(locked['body'], 'Subscribe to see this post')
        self.assertEqual(readable['tags'], ['python'])
        self.assertEqual(readable['body'], 'item 0 #python')

    def test_a_muted_tag_and_a_muted_user_empty_the_list(self):
        self.mute_tag(self.alice, 'python')
        self.assertEqual(
            self.get('/api/tags/python/posts').get_json()['items'], [])
        self.assertEqual(
            len(self.get('/api/tags/python/posts',
                         self.bob_headers).get_json()['items']), 3)


class TagFollowApiTests(ApiCase):
    def test_following_creates_the_tag_and_is_idempotent(self):
        for _ in range(2):
            response = self.client.post('/api/tags/Fresh/follow',
                                        headers=self.alice_headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(),
                             {'name': 'fresh', 'following': True})
        self.assertEqual(self.followed_names(self.alice), ['fresh'])
        self.assertEqual(self.followed_names(self.bob), [])

    def test_unfollowing_is_idempotent(self):
        self.client.post('/api/tags/fresh/follow', headers=self.alice_headers)
        for _ in range(2):
            response = self.client.delete('/api/tags/fresh/follow',
                                          headers=self.alice_headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(),
                             {'name': 'fresh', 'following': False})
        self.assertEqual(self.followed_names(self.alice), [])

    def test_unfollowing_a_tag_that_does_not_exist_is_a_404(self):
        response = self.client.delete('/api/tags/nobody/follow',
                                      headers=self.alice_headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(),
                         {'error': 'There is no such tag.'})

    def test_a_name_that_cannot_be_a_tag_is_a_404(self):
        for method in (self.client.post, self.client.delete):
            for name in ('a', 'x' * 31, 'bad-name'):
                response = method('/api/tags/%s/follow' % name,
                                  headers=self.alice_headers)
                self.assertEqual(response.status_code, 404, name)
        self.assertEqual(self.followed_names(self.alice), [])

    def test_the_followed_tag_brings_its_posts_home(self):
        self.make_post(self.bob, 'cats are great #cats')
        self.client.post('/api/tags/cats/follow', headers=self.alice_headers)
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            bodies = [post.body for post in
                      db.session.scalars(home_query(alice))]
        self.assertEqual(bodies, ['cats are great #cats'])

    def test_get_is_not_allowed(self):
        response = self.client.get('/api/tags/cats/follow',
                                   headers=self.alice_headers)
        self.assertEqual(response.status_code, 405)


class TrendingApiTests(ApiCase):
    def setUp(self):
        super().setUp()
        for body in ('#alpha one', '#alpha two', '#beta one'):
            self.make_post(self.bob, body)

    def test_before_the_first_run_the_list_is_empty_and_has_no_time(self):
        response = self.get('/api/trending')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'items': [], 'computed_at': None})

    def test_the_last_computed_list_with_its_time(self):
        self.run_trending()
        data = self.get('/api/trending').get_json()
        self.assertEqual([item['name'] for item in data['items']],
                         ['alpha', 'beta'])
        self.assertEqual([item['rank'] for item in data['items']], [1, 2])
        self.assertEqual([item['post_count'] for item in data['items']],
                         [2, 1])
        self.assertEqual(set(data['items'][0]),
                         {'rank', 'name', 'score', 'post_count'})
        self.assertRegex(data['computed_at'],
                         r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$')

    def test_the_mutes_of_the_user_apply_and_only_theirs(self):
        self.run_trending()
        self.mute_tag(self.alice, 'alpha')
        names = [item['name'] for item in
                 self.get('/api/trending').get_json()['items']]
        self.assertEqual(names, ['beta'])
        names = [item['name'] for item in self.get(
            '/api/trending', self.bob_headers).get_json()['items']]
        self.assertEqual(names, ['alpha', 'beta'])

    def test_a_muted_word_in_a_tag_name_leaves_it_out(self):
        self.run_trending()
        self.mute_word(self.alice, 'bet')
        names = [item['name'] for item in
                 self.get('/api/trending').get_json()['items']]
        self.assertEqual(names, ['alpha'])

    def test_a_blocked_tag_is_gone_at_once(self):
        self.run_trending()
        self.run_as(self.root, block_tag, 'alpha')
        names = [item['name'] for item in
                 self.get('/api/trending').get_json()['items']]
        self.assertEqual(names, ['beta'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
