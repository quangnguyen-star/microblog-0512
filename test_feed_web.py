#!/usr/bin/env python
from datetime import datetime, timedelta
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.digest import DigestError, metrics, report
from app.feed.mutes import add_mute, mute_user
from app.models import (
    Affinity, Article, Digest, DigestClick, DigestLink, DigestOpen,
    ForYouEntry, ForYouRun, Post, Tag, User)
from app.moderation import utcnow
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


CSRF_REFUSED = 'The form has expired. Reload the page and try again.'
GIF_HEADER = b'GIF89a'
PINNED_NOW = datetime(2026, 12, 2, 12, 0)


class FeedWebCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.carol = self.make_user('carol')
        self.root = self.make_user('root', admin=True)
        self.digests = 0

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_user(self, username, admin=False, **fields):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com',
                        is_admin=admin, **fields)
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

    def set_list(self, user_id, post_ids, factors=None):
        """A stored For you list of `post_ids`, the first scoring highest.
        `factors` maps a post id to (factor, factor_ref); the others are
        'popular'."""
        factors = factors or {}
        with self.app.app_context():
            for rank, post_id in enumerate(post_ids, 1):
                factor, ref = factors.get(post_id, ('popular', None))
                db.session.add(ForYouEntry(
                    user_id=user_id, rank=rank, post_id=post_id,
                    score=float(len(post_ids) - rank + 1), factor=factor,
                    factor_ref=ref))
            run = db.session.get(ForYouRun, user_id)
            if run is None:
                db.session.add(ForYouRun(user_id=user_id,
                                         computed_at=utcnow()))
            db.session.commit()

    def listed_ids(self, user_id):
        with self.app.app_context():
            return list(db.session.scalars(
                sa.select(ForYouEntry.post_id)
                .where(ForYouEntry.user_id == user_id)
                .order_by(ForYouEntry.rank)))

    def run_as(self, user_id, call, *args):
        with self.app.app_context():
            return call(db.session.get(User, user_id), *args)

    def tag_id(self, name):
        with self.app.app_context():
            tag = db.session.scalar(sa.select(Tag).where(Tag.name == name))
            if tag is None:
                tag = Tag(name=name)
                db.session.add(tag)
                db.session.commit()
            return tag.id

    def user_row(self, user_id):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            return user.digest_enabled, user.digest_day, user.timezone

    def make_digest(self, user_id, week_key='2026-W49', post_ids=None,
                    **fields):
        """A digest of `user_id` with a token of its own, sent yesterday
        unless `fields` says otherwise. With `post_ids` it has a link to each
        of those posts and the For you link after them, as the service makes
        them; without, links 1 to 6 that name no post."""
        self.digests += 1
        sent = utcnow() - timedelta(days=1)
        fields.setdefault('status', 'sent')
        fields.setdefault('sent_at', sent)
        fields.setdefault('created_at', sent)
        fields.setdefault('token', 'token-%d' % self.digests)
        with self.app.app_context():
            digest = Digest(user_id=user_id, week_key=week_key, **fields)
            db.session.add(digest)
            db.session.flush()
            if post_ids is None:
                links = [(n, None) for n in range(1, 7)]
            else:
                links = list(enumerate(post_ids, 1))
                links.append((len(links) + 1, None))
            for n, post_id in links:
                db.session.add(DigestLink(
                    digest_id=digest.id, n=n, post_id=post_id,
                    url='http://localhost:5000/l%d' % n))
            db.session.commit()
            return digest.id, digest.token

    def add_clicks(self, digest_id, *links, counted=True):
        with self.app.app_context():
            for n in links:
                db.session.add(DigestClick(digest_id=digest_id, link_n=n,
                                           at=utcnow(), counted=counted))
            db.session.commit()

    def add_open(self, digest_id):
        with self.app.app_context():
            db.session.add(DigestOpen(digest_id=digest_id,
                                      opened_at=utcnow()))
            db.session.commit()

    def open_rows(self, digest_id):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(DigestOpen)
                .where(DigestOpen.digest_id == digest_id))

    def set_link_url(self, digest_id, n, url):
        with self.app.app_context():
            db.session.get(DigestLink, (digest_id, n)).url = url
            db.session.commit()

    def click_rows(self, digest_id):
        with self.app.app_context():
            return sorted(tuple(row) for row in db.session.execute(
                sa.select(DigestClick.link_n, DigestClick.counted)
                .where(DigestClick.digest_id == digest_id)))


class WebCase(FeedWebCase):
    def setUp(self):
        super().setUp()
        self.alice_client = self.sign_in('alice')
        self.root_client = self.sign_in('root')

    def sign_in(self, username):
        client = self.app.test_client()
        data = {'username': username, 'password': 'cat'}
        page = client.get('/auth/login').get_data(as_text=True)
        found = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page)
        if found:
            data['csrf_token'] = found.group(1)
        response = client.post('/auth/login', data=data)
        self.assertEqual(response.status_code, 302)
        return client

    def get_html(self, url, client=None, status=200):
        response = (client or self.alice_client).get(url)
        self.assertEqual(response.status_code, status, url)
        return response.get_data(as_text=True)

    def submit(self, url, data=None, client=None, status=200):
        """POST a form and follow the redirect, so the flashed message is in
        the page that comes back."""
        response = (client or self.alice_client).post(
            url, data=data or {}, follow_redirects=True)
        self.assertEqual(response.status_code, status, url)
        return response.get_data(as_text=True)

    def cell(self, html, testid):
        found = re.search(r'data-testid="%s">([^<]*)<' % testid, html)
        self.assertIsNotNone(found, testid)
        return found.group(1).strip()


class ApiCase(FeedWebCase):
    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        self.tokens = {}
        for name, user_id in (('alice', self.alice), ('bob', self.bob),
                              ('root', self.root)):
            with self.app.app_context():
                user = db.session.get(User, user_id)
                self.tokens[name] = user.get_token()
                db.session.commit()

    def headers(self, name='alice'):
        return {'Authorization': 'Bearer ' + self.tokens[name]}

    def get(self, url, name='alice'):
        return self.client.get(url, headers=self.headers(name))

    def put(self, url, body, name='alice'):
        return self.client.put(url, json=body, headers=self.headers(name))

    def post(self, url, name='alice'):
        return self.client.post(url, headers=self.headers(name))


class ForYouPageTests(WebCase):
    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.app.test_client().get('/for-you')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_the_page_lists_the_stored_posts_best_first(self):
        first = self.make_post(self.bob, 'bob first')
        second = self.make_post(self.carol, 'carol second')
        self.set_list(self.alice, [second, first])
        html = self.get_html('/for-you')
        self.assertIn('<h1>For you</h1>', html)
        self.assertLess(html.index('carol second'), html.index('bob first'))
        for post_id in (first, second):
            self.assertIn('data-testid="for-you-item-%d"' % post_id, html)
        self.assertNotIn('data-testid="for-you-empty"', html)

    def test_each_post_says_why_it_is_there(self):
        liked = self.make_post(self.bob, 'by a liked author')
        tagged = self.make_post(self.carol, 'about #python')
        popular = self.make_post(self.carol, 'plain and popular')
        python = self.tag_id('python')
        self.set_list(self.alice, [liked, tagged, popular], {
            liked: ('author', self.bob), tagged: ('tag', python)})
        html = self.get_html('/for-you')
        self.assertEqual(self.cell(html, 'why-text-%d' % liked),
                         'You often like posts from @bob')
        self.assertEqual(self.cell(html, 'why-text-%d' % tagged),
                         'You often like posts tagged #python')
        self.assertEqual(self.cell(html, 'why-text-%d' % popular),
                         'Popular this week')
        self.assertEqual(html.count('Why am I seeing this?'), 3)

    def test_each_post_has_a_show_less_button_in_a_form_of_its_own(self):
        shown = self.make_post(self.bob, 'bob says hello')
        self.set_list(self.alice, [shown])
        html = self.get_html('/for-you')
        form = re.search(
            r'<form[^>]*action="/post/%d/show-less".*?</form>' % shown,
            html, re.S).group(0)
        self.assertIn('data-testid="show-less-%d"' % shown, form)
        self.assertIn('Show less like this', form)
        self.assertIn('name="next" value="/for-you"', form)

    def test_each_show_less_button_names_the_author(self):
        by_bob = self.make_post(self.bob, 'bob says hello')
        by_carol = self.make_post(self.carol, 'carol says hello')
        self.set_list(self.alice, [by_bob, by_carol])
        html = self.get_html('/for-you')
        for post_id, author in ((by_bob, 'bob'), (by_carol, 'carol')):
            button = re.search(
                r'<button[^>]*data-testid="show-less-%d"[^>]*>' % post_id,
                html).group(0)
            self.assertIn(
                'aria-label="Show less like this: post by %s"' % author,
                button)

    def test_a_post_of_your_own_has_no_show_less_button(self):
        own = self.make_post(self.alice, 'alice says hello')
        self.set_list(self.alice, [own])
        html = self.get_html('/for-you')
        self.assertIn('data-testid="why-%d"' % own, html)
        self.assertNotIn('show-less-%d' % own, html)

    def test_a_hidden_post_is_not_listed_even_for_an_admin(self):
        shown = self.make_post(self.bob, 'bob stays')
        hidden = self.make_post(self.bob, 'bob is hidden', hidden=True)
        self.set_list(self.root, [hidden, shown])
        self.set_list(self.alice, [hidden, shown])
        for client in (self.alice_client, self.root_client):
            html = self.get_html('/for-you', client)
            self.assertIn('bob stays', html)
            self.assertNotIn('bob is hidden', html)

    def test_muted_words_tags_and_people_are_not_listed(self):
        kept = self.make_post(self.bob, 'a kept post')
        spoiler = self.make_post(self.bob, 'a Spoiler inside')
        cats = self.make_post(self.bob, 'about #cats')
        carols = self.make_post(self.carol, 'from the muted one')
        self.set_list(self.alice, [carols, cats, spoiler, kept])
        self.run_as(self.alice, add_mute, 'word', 'spoiler')
        self.run_as(self.alice, add_mute, 'tag', 'cats')
        self.run_as(self.alice, mute_user, 'carol')
        html = self.get_html('/for-you')
        self.assertIn('a kept post', html)
        for gone in ('a Spoiler inside', 'about #cats',
                     'from the muted one'):
            self.assertNotIn(gone, html)

    def test_an_empty_list_says_what_to_do(self):
        self.set_list(self.alice, [])
        html = self.get_html('/for-you')
        self.assertIn('data-testid="for-you-empty"', html)
        self.assertIn('href="/explore"', html)
        self.assertNotIn('data-testid="for-you-item-', html)

    def test_a_new_user_gets_a_first_list_built(self):
        self.make_post(self.bob, 'bob says hello')
        html = self.get_html('/for-you')
        self.assertIn('<h1>For you</h1>', html)
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(ForYouRun, self.alice))

    def test_the_pages_follow_one_another_by_cursor(self):
        posts = [self.make_post(self.bob, 'post number %d' % n)
                 for n in range(5)]
        self.set_list(self.alice, posts)
        first = self.get_html('/for-you')
        for post_id in posts[:3]:
            self.assertIn('data-testid="for-you-item-%d"' % post_id, first)
        for post_id in posts[3:]:
            self.assertNotIn('data-testid="for-you-item-%d"' % post_id,
                             first)
        older = re.search(r'href="(/for-you\?cursor=[^"]+)"', first)
        self.assertIsNotNone(older)
        second = self.get_html(older.group(1).replace('&amp;', '&'))
        for post_id in posts[3:]:
            self.assertIn('data-testid="for-you-item-%d"' % post_id, second)
        for post_id in posts[:3]:
            self.assertNotIn('data-testid="for-you-item-%d"' % post_id,
                             second)
        self.assertNotRegex(second, r'href="/for-you\?cursor=')
        self.assertRegex(
            second, r'<a class="page-link" href="/for-you">\s*'
                    r'<span aria-hidden="true">&larr;</span> Back to the top')

    def test_a_cursor_that_is_not_ours_is_the_first_page(self):
        post_id = self.make_post(self.bob, 'bob says hello')
        self.set_list(self.alice, [post_id])
        html = self.get_html('/for-you?cursor=not-a-cursor')
        self.assertIn('data-testid="for-you-item-%d"' % post_id, html)

    def test_the_tab_is_on_the_home_page_and_marked_on_its_own_page(self):
        home = self.get_html('/index')
        self.assertIn('data-testid="tab-for-you"', home)
        self.assertIn('href="/for-you"', home)
        self.assertIn('data-testid="tab-lists"', home)
        self.assertNotRegex(home, r'class="nav-link active" href="/for-you"')
        self.set_list(self.alice, [])
        page = self.get_html('/for-you')
        self.assertEqual(page.count('data-testid="tab-for-you"'), 1)
        self.assertRegex(
            page, r'class="nav-link active" href="/for-you" '
                  r'data-testid="tab-for-you" aria-current="page"')

    def test_the_home_page_shows_no_why_line(self):
        self.make_post(self.alice, 'alice says hello')
        html = self.get_html('/index')
        self.assertIn('alice says hello', html)
        self.assertNotIn('Why am I seeing this?', html)
        self.assertNotIn('Show less like this', html)


class ShowLessWebTests(WebCase):
    def setUp(self):
        super().setUp()
        self.shown = self.make_post(self.bob, 'bob says hello #python')
        self.kept = self.make_post(self.carol, 'carol says hello')
        self.set_list(self.alice, [self.shown, self.kept])

    def affinity(self, kind, ref_id):
        with self.app.app_context():
            row = db.session.get(Affinity, (self.alice, kind, ref_id))
            return None if row is None else row.score

    def test_showing_less_takes_the_post_out_and_lowers_the_pull(self):
        html = self.submit('/post/%d/show-less' % self.shown,
                           {'next': '/for-you'})
        self.assertIn('You will see less like this.', html)
        self.assertNotIn('bob says hello', html)
        self.assertIn('carol says hello', html)
        self.assertEqual(self.listed_ids(self.alice), [self.kept])
        self.assertLess(self.affinity('author', self.bob), 0)
        self.assertLess(self.affinity('tag', self.tag_id('python')), 0)

    def test_without_a_next_page_the_user_lands_on_for_you(self):
        response = self.alice_client.post('/post/%d/show-less' % self.shown)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/for-you')

    def test_a_next_page_that_leaves_the_site_is_not_followed(self):
        response = self.alice_client.post(
            '/post/%d/show-less' % self.shown,
            data={'next': 'https://evil.example/x'})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('evil.example', response.headers['Location'])

    def test_a_post_of_your_own_is_refused_with_a_message(self):
        own = self.make_post(self.alice, 'alice says hello')
        html = self.submit('/post/%d/show-less' % own)
        self.assertIn('You cannot show less of your own posts.', html)
        self.assertNotIn('You will see less like this.', html)
        self.assertIsNone(self.affinity('author', self.alice))

    def test_a_missing_hidden_or_oversize_post_is_404(self):
        hidden = self.make_post(self.bob, 'bob is hidden', hidden=True)
        for post_id in (999, hidden, 2 ** 63, 0):
            response = self.alice_client.post(
                '/post/%d/show-less' % post_id)
            self.assertEqual(response.status_code, 404, post_id)

    def test_a_get_is_not_allowed(self):
        response = self.alice_client.get('/post/%d/show-less' % self.shown)
        self.assertEqual(response.status_code, 405)

    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.app.test_client().post(
            '/post/%d/show-less' % self.shown)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.assertEqual(self.listed_ids(self.alice),
                         [self.shown, self.kept])


class CsrfTests(WebCase):
    config = CsrfConfig

    def token_of(self, html):
        return re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                         html).group(1)

    def form_of(self, html, action):
        return re.search(r'<form[^>]*action="%s".*?</form>' % action,
                         html, re.S).group(0)

    def test_show_less_without_the_token_changes_nothing_and_says_so(self):
        shown = self.make_post(self.bob, 'bob says hello')
        self.set_list(self.alice, [shown])
        html = self.submit('/post/%d/show-less' % shown, status=400)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn(CSRF_REFUSED, html)
        self.assertEqual(self.listed_ids(self.alice), [shown])

    def test_the_show_less_button_carries_a_token_that_works(self):
        shown = self.make_post(self.bob, 'bob says hello')
        self.set_list(self.alice, [shown])
        page = self.get_html('/for-you')
        form = self.form_of(page, '/post/%d/show-less' % shown)
        response = self.alice_client.post(
            '/post/%d/show-less' % shown,
            data={'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.listed_ids(self.alice), [])

    def test_the_digest_settings_without_the_token_change_nothing(self):
        data = {'enabled': 'y', 'day': '3', 'timezone': 'Europe/London'}
        html = self.submit('/settings/digest', data, status=400)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn(CSRF_REFUSED, html)
        self.assertEqual(self.user_row(self.alice), (False, 1, 'UTC'))

    def test_the_digest_form_carries_a_token_that_works(self):
        page = self.get_html('/settings')
        form = self.form_of(page, '/settings/digest')
        response = self.alice_client.post('/settings/digest', data={
            'enabled': 'y', 'day': '3', 'timezone': 'Europe/London',
            'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.user_row(self.alice),
                         (True, 3, 'Europe/London'))

    def test_unsubscribing_needs_the_token_of_the_page_but_no_sign_in(self):
        reader = self.make_user('reader', digest_enabled=True)
        _, token = self.make_digest(reader)
        address = '/d/%s/unsubscribe' % token
        client = self.app.test_client()
        refused = client.post(address)
        self.assertEqual(refused.status_code, 400)
        self.assertIn('data-testid="csrf-error"',
                      refused.get_data(as_text=True))
        self.assertTrue(self.user_row(reader)[0])
        page = client.get(address)
        self.assertEqual(page.headers['Referrer-Policy'], 'same-origin')
        form = self.form_of(page.get_data(as_text=True), address)
        response = client.post(address, data={'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-testid="unsubscribe-done"',
                      response.get_data(as_text=True))
        self.assertFalse(self.user_row(reader)[0])

    def test_a_token_of_another_session_does_not_unsubscribe(self):
        reader = self.make_user('reader', digest_enabled=True)
        _, token = self.make_digest(reader)
        address = '/d/%s/unsubscribe' % token
        page = self.app.test_client().get(address).get_data(as_text=True)
        response = self.app.test_client().post(
            address, data={'csrf_token': self.token_of(
                self.form_of(page, address))})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.user_row(reader)[0])


class PermalinkTests(WebCase):
    def test_a_post_has_a_page(self):
        post_id = self.make_post(self.bob, 'bob says hello')
        html = self.get_html('/post/%d' % post_id)
        self.assertIn('bob says hello', html)

    def test_a_hidden_post_is_404_for_a_member(self):
        post_id = self.make_post(self.bob, 'bob hides this', hidden=True)
        self.get_html('/post/%d' % post_id, status=404)

    def test_the_announcement_of_an_unpublished_article_is_404(self):
        post_id = self.make_post(self.bob, 'a draft article')
        with self.app.app_context():
            db.session.add(Article(author_id=self.bob, slug='a-draft',
                                   status='draft',
                                   companion_post_id=post_id))
            db.session.commit()
        self.get_html('/post/%d' % post_id, status=404)
        self.get_html('/post/%d' % post_id, self.root_client, status=404)

    def test_a_muted_authors_post_still_has_its_page(self):
        post_id = self.make_post(self.bob, 'bob says hello')
        self.run_as(self.alice, mute_user, 'bob')
        self.assertIn('bob says hello', self.get_html('/post/%d' % post_id))


class DigestSettingsWebTests(WebCase):
    def test_the_section_shows_the_stored_settings(self):
        html = self.get_html('/settings')
        self.assertIn('data-testid="settings-digest"', html)
        self.assertIn('Weekly digest', html)
        self.assertIn('data-testid="digest-form"', html)
        self.assertNotIn('data-testid="digest-enabled" checked', html)
        self.assertIn('<option value="1" selected>Monday</option>', html)
        self.assertIn('<option value="UTC" selected>UTC</option>', html)
        self.assertIn('<option value="7">Sunday</option>', html)
        self.assertIn('data-testid="digest-save"', html)

    def test_saving_changes_the_user_and_the_form_shows_it(self):
        html = self.submit('/settings/digest', {
            'enabled': 'y', 'day': '3', 'timezone': 'Europe/London'})
        self.assertIn('Your digest settings are saved.', html)
        self.assertEqual(self.user_row(self.alice),
                         (True, 3, 'Europe/London'))
        self.assertIn('data-testid="digest-enabled" checked', html)
        self.assertIn('<option value="3" selected>Wednesday</option>', html)
        self.assertIn(
            '<option value="Europe/London" selected>Europe/London</option>',
            html)

    def test_an_unticked_box_turns_the_digest_off(self):
        self.submit('/settings/digest', {
            'enabled': 'y', 'day': '2', 'timezone': 'UTC'})
        html = self.submit('/settings/digest', {
            'day': '2', 'timezone': 'UTC'})
        self.assertIn('Your digest settings are saved.', html)
        self.assertEqual(self.user_row(self.alice), (False, 2, 'UTC'))
        self.assertNotIn('data-testid="digest-enabled" checked', html)

    def test_a_wrong_value_changes_nothing_and_says_which(self):
        cases = (
            ({'enabled': 'y', 'day': '8', 'timezone': 'UTC'},
             'day must be a whole number from 1 (Monday) to 7 (Sunday).'),
            ({'enabled': 'y', 'day': '0', 'timezone': 'UTC'},
             'day must be a whole number'),
            ({'enabled': 'y', 'day': 'soon', 'timezone': 'UTC'},
             'day must be a whole number'),
            ({'enabled': 'y', 'day': '3', 'timezone': 'Mars/Olympus'},
             'timezone must be a time zone name'),
            ({'enabled': 'y', 'day': '3', 'timezone': ''},
             'timezone must be a time zone name'))
        for data, message in cases:
            html = self.submit('/settings/digest', data)
            self.assertIn(message, html, data)
            self.assertEqual(self.user_row(self.alice), (False, 1, 'UTC'),
                             data)

    def test_a_zone_outside_the_common_list_is_still_offered(self):
        with self.app.app_context():
            db.session.get(User, self.alice).timezone = 'Etc/GMT+5'
            db.session.commit()
        html = self.get_html('/settings')
        self.assertIn(
            '<option value="Etc/GMT+5" selected>Etc/GMT+5</option>', html)

    def set_timezone(self, name):
        with self.app.app_context():
            db.session.get(User, self.alice).timezone = name
            db.session.commit()

    def selected_zones(self, html):
        select = re.search(
            r'<select[^>]*data-testid="digest-timezone">(.*?)</select>',
            html, re.S).group(1)
        return re.findall(r'<option value="([^"]*)" selected>', select)

    def test_a_zone_pytz_does_not_know_is_shown_as_utc(self):
        for stored in ('', 'Mars/Olympus', 'utc'):
            with self.subTest(stored=stored):
                self.set_timezone(stored)
                zones = self.selected_zones(self.get_html('/settings'))
                self.assertEqual(zones, ['UTC'])

    def test_saving_only_the_day_keeps_the_zone_the_form_showed(self):
        self.set_timezone('Mars/Olympus')
        zone = self.selected_zones(self.get_html('/settings'))[0]
        html = self.submit('/settings/digest', {
            'enabled': 'y', 'day': '5', 'timezone': zone})
        self.assertIn('Your digest settings are saved.', html)
        self.assertEqual(self.user_row(self.alice), (True, 5, 'UTC'))

    def test_a_known_zone_is_the_one_preselected(self):
        self.set_timezone('Asia/Tokyo')
        self.assertEqual(self.selected_zones(self.get_html('/settings')),
                         ['Asia/Tokyo'])

    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.app.test_client().post('/settings/digest', data={
            'enabled': 'y', 'day': '3', 'timezone': 'UTC'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.assertEqual(self.user_row(self.alice), (False, 1, 'UTC'))


class DigestLinkTests(FeedWebCase):
    def setUp(self):
        super().setUp()
        self.reader = self.make_user('reader', digest_enabled=True)
        self.digest_id, self.token = self.make_digest(self.reader)
        self.client = self.app.test_client()

    def test_a_click_redirects_and_is_counted_without_a_sign_in(self):
        response = self.client.get('/d/%s/2' % self.token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         'http://localhost:5000/l2')
        self.assertEqual(self.click_rows(self.digest_id), [(2, True)])

    def test_every_click_is_kept(self):
        for _ in range(2):
            self.client.get('/d/%s/1' % self.token)
        self.client.get('/d/%s/6' % self.token)
        self.assertEqual(self.click_rows(self.digest_id),
                         [(1, True), (1, True), (6, True)])

    def test_a_click_after_30_days_redirects_but_does_not_count(self):
        old = utcnow() - timedelta(days=31)
        digest_id, token = self.make_digest(
            self.make_user('late'), sent_at=old, created_at=old)
        response = self.client.get('/d/%s/3' % token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         'http://localhost:5000/l3')
        self.assertEqual(self.click_rows(digest_id), [(3, False)])

    def test_an_unknown_token_or_link_is_404_and_counts_nothing(self):
        for url in ('/d/nope/1', '/d/%s/0' % self.token,
                    '/d/%s/7' % self.token, '/d/%s/99999999999999999999'
                    % self.token, '/d/%s/-1' % self.token):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertEqual(self.click_rows(self.digest_id), [])

    def test_a_token_that_cannot_be_one_is_404_before_any_lookup(self):
        for token in ('x' * 65, 'a%00b', 'a.b', 'a%20b'):
            for suffix in ('1', 'open.gif', 'unsubscribe'):
                url = '/d/%s/%s' % (token, suffix)
                self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertEqual(
            self.client.post('/d/%s/unsubscribe' % ('x' * 65)).status_code,
            404)
        self.assertTrue(self.user_row(self.reader)[0])

    def test_the_pixel_is_a_gif_and_the_first_fetch_is_the_open(self):
        for _ in range(2):
            response = self.client.get('/d/%s/open.gif' % self.token)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'image/gif')
            self.assertTrue(response.data.startswith(GIF_HEADER))
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        with self.app.app_context():
            opens = db.session.scalar(
                sa.select(sa.func.count()).select_from(DigestOpen)
                .where(DigestOpen.digest_id == self.digest_id))
        self.assertEqual(opens, 1)

    def test_the_pixel_of_an_unknown_token_is_404(self):
        self.assertEqual(
            self.client.get('/d/nope/open.gif').status_code, 404)
        with self.app.app_context():
            self.assertEqual(db.session.scalar(
                sa.select(sa.func.count()).select_from(DigestOpen)), 0)

    def test_a_head_gets_the_answer_of_a_get_and_writes_nothing(self):
        head = self.client.head('/d/%s/2' % self.token)
        self.assertEqual(self.click_rows(self.digest_id), [])
        got = self.client.get('/d/%s/2' % self.token)
        self.assertEqual(self.click_rows(self.digest_id), [(2, True)])
        self.assertEqual(head.status_code, 302)
        self.assertEqual(head.status_code, got.status_code)
        self.assertEqual(head.headers['Location'], 'http://localhost:5000/l2')
        self.assertEqual(dict(head.headers), dict(got.headers))

    def test_a_prefetch_gets_the_answer_of_a_get_and_writes_nothing(self):
        for headers in ({'Purpose': 'prefetch'},
                        {'Sec-Purpose': 'prefetch;prerender'}):
            response = self.client.get('/d/%s/2' % self.token,
                                       headers=headers)
            self.assertEqual(response.status_code, 302, headers)
            self.assertEqual(response.headers['Location'],
                             'http://localhost:5000/l2')
        self.assertEqual(self.click_rows(self.digest_id), [])
        self.client.get('/d/%s/2' % self.token)
        self.assertEqual(self.click_rows(self.digest_id), [(2, True)])

    def test_a_probe_of_an_unknown_token_or_link_is_404(self):
        for url in ('/d/nope/1', '/d/%s/0' % self.token,
                    '/d/%s/7' % self.token):
            self.assertEqual(self.client.head(url).status_code, 404, url)
            self.assertEqual(self.client.get(
                url, headers={'Purpose': 'prefetch'}).status_code, 404, url)
        self.assertEqual(self.click_rows(self.digest_id), [])

    def test_a_head_or_prefetch_of_the_pixel_does_not_use_up_the_open(self):
        url = '/d/%s/open.gif' % self.token
        head = self.client.head(url)
        prefetched = self.client.get(url, headers={'Purpose': 'prefetch'})
        self.assertEqual(self.open_rows(self.digest_id), 0)
        got = self.client.get(url)
        self.assertEqual(self.open_rows(self.digest_id), 1)
        for response in (head, prefetched):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'image/gif')
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(dict(head.headers), dict(got.headers))
        self.assertEqual(self.client.head('/d/nope/open.gif').status_code,
                         404)

    def test_a_stored_url_that_cannot_be_sent_is_404_and_counts_nothing(self):
        for url in ('http://[::1/x', 'http://%s.example/' % ('a' * 64)):
            self.set_link_url(self.digest_id, 3, url)
            for call in (self.client.get, self.client.head):
                response = call('/d/%s/3' % self.token)
                self.assertEqual(response.status_code, 404, url)
        self.assertEqual(self.click_rows(self.digest_id), [])
        response = self.client.get('/d/%s/2' % self.token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.click_rows(self.digest_id), [(2, True)])

    def test_a_get_only_asks_and_changes_nothing(self):
        response = self.client.get('/d/%s/unsubscribe' % self.token)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('data-testid="unsubscribe-confirm"', html)
        self.assertIn('action="/d/%s/unsubscribe"' % self.token, html)
        self.assertNotIn('data-testid="unsubscribe-done"', html)
        self.assertEqual(response.headers['Referrer-Policy'], 'same-origin')
        self.assertTrue(self.user_row(self.reader)[0])
        with self.app.app_context():
            self.assertIsNone(db.session.get(
                Digest, self.digest_id).unsubscribed_at)

    def test_a_post_unsubscribes_without_signing_in(self):
        response = self.client.post('/d/%s/unsubscribe' % self.token)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-testid="unsubscribe-done"',
                      response.get_data(as_text=True))
        self.assertFalse(self.user_row(self.reader)[0])
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(
                Digest, self.digest_id).unsubscribed_at)

    def test_an_expired_digest_still_unsubscribes(self):
        old = utcnow() - timedelta(days=400)
        digest_id, token = self.make_digest(
            self.make_user('late', digest_enabled=True), sent_at=old,
            created_at=old)
        html = self.client.get('/d/%s/unsubscribe' % token).get_data(
            as_text=True)
        self.assertIn('data-testid="unsubscribe-confirm"', html)
        response = self.client.post('/d/%s/unsubscribe' % token)
        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            digest = db.session.get(Digest, digest_id)
            self.assertFalse(db.session.get(User, digest.user_id)
                             .digest_enabled)

    def test_unsubscribing_twice_keeps_the_first_time(self):
        self.client.post('/d/%s/unsubscribe' % self.token)
        with self.app.app_context():
            first = db.session.get(Digest, self.digest_id).unsubscribed_at
        response = self.client.post('/d/%s/unsubscribe' % self.token)
        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            self.assertEqual(
                db.session.get(Digest, self.digest_id).unsubscribed_at,
                first)

    def test_a_get_after_unsubscribing_says_it_is_already_off(self):
        self.client.post('/d/%s/unsubscribe' % self.token)
        html = self.client.get('/d/%s/unsubscribe' % self.token).get_data(
            as_text=True)
        self.assertIn('data-testid="unsubscribe-already"', html)
        self.assertNotIn('data-testid="unsubscribe-confirm"', html)

    def test_an_unknown_token_is_404_for_both_methods(self):
        self.assertEqual(
            self.client.get('/d/nope/unsubscribe').status_code, 404)
        self.assertEqual(
            self.client.post('/d/nope/unsubscribe').status_code, 404)
        self.assertTrue(self.user_row(self.reader)[0])

    def test_one_digest_unsubscribes_only_its_own_reader(self):
        other = self.make_user('other', digest_enabled=True)
        self.client.post('/d/%s/unsubscribe' % self.token)
        self.assertTrue(self.user_row(other)[0])


class AdminDigestCase(FeedWebCase):
    """The rows of week 2026-W49 and of the week before it."""

    def setUp(self):
        super().setUp()
        readers = [self.make_user('reader%d' % n) for n in range(1, 6)]
        sent_1, _ = self.make_digest(readers[0], summary_status='ok')
        sent_2, _ = self.make_digest(
            readers[1], summary_status='dropped',
            unsubscribed_at=utcnow())
        sent_3, _ = self.make_digest(readers[2], summary_status='failed')
        self.make_digest(readers[3], status='failed',
                         summary_status='unavailable')
        self.make_digest(readers[4], status='skipped')
        earlier, _ = self.make_digest(readers[0], week_key='2026-W48')
        self.add_open(sent_1)
        self.add_open(sent_2)
        self.add_clicks(sent_1, 1, 1, 3)
        self.add_clicks(sent_2, 1, 6)
        self.add_clicks(sent_3, 2, counted=False)
        self.add_clicks(earlier, 1, 2, 3)
        self.add_open(earlier)


class AdminDigestWebTests(AdminDigestCase, WebCase):
    def test_the_figures_are_the_stored_rows(self):
        html = self.get_html('/admin/digest?week=2026-W49', self.root_client)
        self.assertIn('Week 2026-W49', html)
        for testid, value in (
                ('digest-sent', '3'), ('digest-opened', '2'),
                ('digest-clicked', '2'), ('digest-clicks', '5'),
                ('digest-unsubscribes', '1'),
                ('digest-summaries-dropped', '1'),
                ('digest-summaries-failed', '1'), ('digest-failed', '1'),
                ('digest-skipped', '1')):
            self.assertEqual(self.cell(html, testid), value, testid)

    def test_the_click_through_of_each_position(self):
        html = self.get_html('/admin/digest?week=2026-W49', self.root_client)
        expected = {1: ('2', '3', '66.7%'), 2: ('0', '0', '0.0%'),
                    3: ('1', '1', '33.3%'), 4: ('0', '0', '0.0%'),
                    5: ('0', '0', '0.0%')}
        for n, (clicked, clicks, rate) in expected.items():
            row = 'digest-position-%d' % n
            self.assertEqual(self.cell(html, row + '-clicked'), clicked, n)
            self.assertEqual(self.cell(html, row + '-clicks'), clicks, n)
            self.assertEqual(self.cell(html, row + '-rate'), rate, n)
        self.assertEqual(self.cell(html, 'digest-for-you-clicked'), '1')
        self.assertEqual(self.cell(html, 'digest-for-you-clicks'), '1')
        self.assertEqual(self.cell(html, 'digest-for-you-rate'), '33.3%')
        self.assertNotIn('digest-position-6', html)

    def test_another_week_shows_its_own_rows(self):
        html = self.get_html('/admin/digest?week=2026-W48', self.root_client)
        self.assertEqual(self.cell(html, 'digest-sent'), '1')
        self.assertEqual(self.cell(html, 'digest-opened'), '1')
        self.assertEqual(self.cell(html, 'digest-clicks'), '3')
        self.assertEqual(self.cell(html, 'digest-position-2-clicked'), '1')

    def test_a_week_with_nothing_sent_says_so(self):
        html = self.get_html('/admin/digest?week=2025-W01', self.root_client)
        self.assertEqual(self.cell(html, 'digest-sent'), '0')
        self.assertEqual(self.cell(html, 'digest-position-1-rate'),
                         'No digests sent')
        self.assertEqual(self.cell(html, 'digest-for-you-rate'),
                         'No digests sent')

    def test_with_no_week_it_is_this_week(self):
        with mock.patch('app.digest.report.utcnow', return_value=PINNED_NOW):
            html = self.get_html('/admin/digest', self.root_client)
            blank = self.get_html('/admin/digest?week=', self.root_client)
            spaces = self.get_html('/admin/digest?week=%20%20',
                                   self.root_client)
        self.assertEqual(self.cell(html, 'digest-sent'), '3')
        self.assertEqual(blank, html)
        self.assertEqual(spaces, html)

    def test_the_weeks_either_side_are_linked(self):
        html = self.get_html('/admin/digest?week=2026-W49', self.root_client)
        self.assertIn('href="/admin/digest?week=2026-W48"', html)
        self.assertIn('href="/admin/digest?week=2026-W50"', html)

    def test_a_bad_week_is_a_400_with_this_weeks_figures(self):
        with mock.patch('app.digest.report.utcnow', return_value=PINNED_NOW):
            for week in ('2026-49', '2026-W54', '2027-W53', 'soon',
                         '٢٠٢٦-W49'):
                response = self.root_client.get(
                    '/admin/digest', query_string={'week': week})
                self.assertEqual(response.status_code, 400, week)
                html = response.get_data(as_text=True)
                self.assertIn('data-testid="digest-week-error"', html, week)
                self.assertIn('week must be an ISO week such as 2026-W49.',
                              html, week)

    def test_only_an_admin_may_read_it(self):
        self.assertEqual(
            self.alice_client.get('/admin/digest').status_code, 403)
        response = self.app.test_client().get('/admin/digest')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_the_nav_links_it_for_an_admin_only(self):
        self.assertIn('data-testid="nav-admin-digest"',
                      self.get_html('/index', self.root_client))
        self.assertNotIn('nav-admin-digest', self.get_html('/index'))

    def test_the_page_shows_what_week_metrics_returns(self):
        with self.app.app_context():
            stored = metrics.week_metrics('2026-W49')
        html = self.get_html('/admin/digest?week=2026-W49', self.root_client)
        for key, testid in (
                ('sent', 'digest-sent'), ('opened', 'digest-opened'),
                ('clicked', 'digest-clicked'), ('clicks', 'digest-clicks'),
                ('unsubscribes', 'digest-unsubscribes'),
                ('failed', 'digest-failed')):
            self.assertEqual(self.cell(html, testid), str(stored[key]), key)


class WeekReportTests(AdminDigestCase):
    def test_the_report_adds_the_click_through_to_the_metrics(self):
        with self.app.app_context():
            found = report.week_report('2026-W49')
            stored = metrics.week_metrics('2026-W49')
        self.assertEqual({key: found[key] for key in stored}, stored)
        self.assertEqual(found['click_through'], 66.7)
        self.assertEqual(
            [(p['n'], p['clicked'], p['clicks'], p['click_through'])
             for p in found['positions']],
            [(1, 2, 3, 66.7), (2, 0, 0, 0.0), (3, 1, 1, 33.3),
             (4, 0, 0, 0.0), (5, 0, 0, 0.0)])
        self.assertEqual(found['for_you'], {
            'clicked': 1, 'clicks': 1, 'click_through': 33.3})

    def test_a_week_with_nothing_sent_has_no_rates(self):
        with self.app.app_context():
            found = report.week_report('2025-W01')
        self.assertIsNone(found['click_through'])
        self.assertEqual({p['click_through'] for p in found['positions']},
                         {None})
        self.assertEqual(len(found['positions']), 5)
        self.assertEqual(found['for_you'], {
            'clicked': 0, 'clicks': 0, 'click_through': None})

    def test_the_default_week_is_the_current_one(self):
        with self.app.app_context():
            self.assertEqual(
                report.week_report(now=PINNED_NOW)['week'], '2026-W49')
            self.assertEqual(report.current_week(PINNED_NOW), '2026-W49')

    def test_weeks_are_found_across_the_new_year(self):
        self.assertEqual(report.neighbour_week('2026-W53', 1), '2027-W01')
        self.assertEqual(report.neighbour_week('2027-W01', -1), '2026-W53')
        self.assertEqual(report.neighbour_week('2026-W49', 1), '2026-W50')

    def test_a_week_that_does_not_exist_is_refused(self):
        for week in ('2026-W00', '2026-W54', '2027-W53', '0000-W01',
                     '26-W01', '2026W49', '2026-w49', '', None, 49):
            with self.assertRaises(DigestError, msg=week) as raised:
                report.week_start(week)
            self.assertEqual(raised.exception.status, 400)
        self.assertEqual(report.week_start('2026-W53').isoformat(),
                         '2026-12-28')


class FewPostsCase(FeedWebCase):
    """Week 2026-W49 with three digests: one of 3 posts, whose For you link is
    number 4, one of 5 posts, where it is 6, and one of 5 posts of which the
    second was deleted, leaving its link with no post."""

    def setUp(self):
        super().setUp()
        posts = [self.make_post(self.bob, 'post %d' % n) for n in range(5)]
        three, _ = self.make_digest(
            self.make_user('reader1'), post_ids=posts[:3])
        five, _ = self.make_digest(
            self.make_user('reader2'), post_ids=posts)
        deleted, _ = self.make_digest(
            self.make_user('reader3'),
            post_ids=[posts[0], None, posts[2], posts[3], posts[4]])
        self.add_clicks(three, 1, 4, 4)
        self.add_clicks(three, 4, counted=False)
        self.add_clicks(five, 2, 6)
        self.add_clicks(deleted, 2)

    expected_positions = [(1, 1, 1, 33.3), (2, 2, 2, 66.7), (3, 0, 0, 0.0),
                          (4, 0, 0, 0.0), (5, 0, 0, 0.0)]
    expected_for_you = {'clicked': 2, 'clicks': 3, 'click_through': 66.7}


class FewPostsReportTests(FewPostsCase):
    def test_the_for_you_link_is_found_by_having_no_post(self):
        with self.app.app_context():
            found = report.week_report('2026-W49')
        self.assertEqual(
            [(p['n'], p['clicked'], p['clicks'], p['click_through'])
             for p in found['positions']], self.expected_positions)
        self.assertEqual(found['for_you'], self.expected_for_you)

    def test_a_link_whose_post_was_deleted_is_still_a_post_position(self):
        with self.app.app_context():
            found = report.week_report('2026-W49')
        second = found['positions'][1]
        self.assertEqual((second['clicked'], second['clicks']), (2, 2))


class FewPostsWebTests(FewPostsCase, WebCase):
    def test_the_page_counts_the_for_you_link_apart_from_the_posts(self):
        html = self.get_html('/admin/digest?week=2026-W49', self.root_client)
        for n, clicked, clicks, rate in (
                (1, '1', '1', '33.3%'), (2, '2', '2', '66.7%'),
                (3, '0', '0', '0.0%'), (4, '0', '0', '0.0%'),
                (5, '0', '0', '0.0%')):
            row = 'digest-position-%d' % n
            self.assertEqual(self.cell(html, row + '-clicked'), clicked, n)
            self.assertEqual(self.cell(html, row + '-clicks'), clicks, n)
            self.assertEqual(self.cell(html, row + '-rate'), rate, n)
        self.assertEqual(self.cell(html, 'digest-for-you-clicked'), '2')
        self.assertEqual(self.cell(html, 'digest-for-you-clicks'), '3')
        self.assertEqual(self.cell(html, 'digest-for-you-rate'), '66.7%')


class FewPostsApiTests(FewPostsCase, ApiCase):
    def test_the_api_counts_the_for_you_link_apart_from_the_posts(self):
        data = self.get('/api/admin/digest?week=2026-W49', 'root').get_json()
        self.assertEqual(
            [(p['n'], p['clicked'], p['clicks'], p['click_through'])
             for p in data['positions']], self.expected_positions)
        self.assertEqual(data['for_you'], self.expected_for_you)


class ForYouApiTests(ApiCase):
    def test_it_needs_a_token(self):
        for call in (lambda: self.client.get('/api/feed/for-you'),
                     lambda: self.client.post('/api/posts/1/show-less')):
            self.assertEqual(call().status_code, 401)

    def test_a_page_has_items_with_a_why_line_and_a_cursor(self):
        liked = self.make_post(self.bob, 'by a liked author #python')
        popular = self.make_post(self.carol, 'plain and popular')
        self.set_list(self.alice, [liked, popular],
                      {liked: ('author', self.bob)})
        data = self.get('/api/feed/for-you').get_json()
        self.assertEqual([item['id'] for item in data['items']],
                         [liked, popular])
        self.assertEqual(data['items'][0]['why'],
                         'You often like posts from @bob')
        self.assertEqual(data['items'][1]['why'], 'Popular this week')
        self.assertEqual(data['items'][0]['username'], 'bob')
        self.assertEqual(data['items'][0]['tags'], ['python'])
        self.assertIsNone(data['next_cursor'])

    def test_the_cursor_pages_through_the_list_once(self):
        posts = [self.make_post(self.bob, 'post %d' % n) for n in range(5)]
        self.set_list(self.alice, posts)
        seen = []
        cursor = None
        sizes = []
        for _ in range(5):
            url = '/api/feed/for-you?per_page=2'
            if cursor:
                url += '&cursor=' + cursor
            data = self.get(url).get_json()
            sizes.append(len(data['items']))
            seen += [item['id'] for item in data['items']]
            cursor = data['next_cursor']
            if cursor is None:
                break
        self.assertEqual(sizes, [2, 2, 1])
        self.assertEqual(seen, posts)

    def test_a_cursor_that_is_not_ours_is_the_first_page(self):
        posts = [self.make_post(self.bob, 'post %d' % n) for n in range(3)]
        self.set_list(self.alice, posts)
        data = self.get('/api/feed/for-you?cursor=garbage').get_json()
        self.assertEqual([item['id'] for item in data['items']], posts)

    def test_a_hidden_or_muted_post_is_absent(self):
        kept = self.make_post(self.bob, 'a kept post')
        hidden = self.make_post(self.bob, 'a hidden post', hidden=True)
        spoiler = self.make_post(self.bob, 'a spoiler inside')
        carols = self.make_post(self.carol, 'from the muted one')
        self.set_list(self.alice, [hidden, spoiler, carols, kept])
        self.run_as(self.alice, add_mute, 'word', 'spoiler')
        self.run_as(self.alice, mute_user, 'carol')
        data = self.get('/api/feed/for-you').get_json()
        self.assertEqual([item['id'] for item in data['items']], [kept])

    def test_an_empty_list_is_an_empty_page(self):
        self.set_list(self.alice, [])
        data = self.get('/api/feed/for-you').get_json()
        self.assertEqual(data, {'items': [], 'next_cursor': None})

    def test_showing_less_takes_the_post_out_of_the_list(self):
        shown = self.make_post(self.bob, 'bob says hello')
        kept = self.make_post(self.carol, 'carol says hello')
        self.set_list(self.alice, [shown, kept])
        response = self.post('/api/posts/%d/show-less' % shown)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'shown_less': True})
        data = self.get('/api/feed/for-you').get_json()
        self.assertEqual([item['id'] for item in data['items']], [kept])

    def test_a_post_of_your_own_is_a_400_with_the_services_message(self):
        own = self.make_post(self.alice, 'alice says hello')
        response = self.post('/api/posts/%d/show-less' % own)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(),
                         {'error': 'You cannot show less of your own posts.'})

    def test_a_missing_hidden_or_oversize_post_is_404(self):
        hidden = self.make_post(self.bob, 'bob is hidden', hidden=True)
        for post_id in (999, hidden, 2 ** 63, 0):
            response = self.post('/api/posts/%d/show-less' % post_id)
            self.assertEqual(response.status_code, 404, post_id)
            self.assertIn('error', response.get_json(), post_id)


class DigestApiTests(ApiCase):
    def test_it_needs_a_token(self):
        self.assertEqual(self.client.get('/api/me/digest').status_code, 401)
        self.assertEqual(
            self.client.put('/api/me/digest', json={}).status_code, 401)
        self.assertEqual(
            self.client.get('/api/admin/digest').status_code, 401)

    def test_the_defaults_are_off_on_monday_in_utc(self):
        self.assertEqual(self.get('/api/me/digest').get_json(),
                         {'enabled': False, 'day': 1, 'timezone': 'UTC'})

    def test_a_put_saves_and_a_get_reads_it_back(self):
        response = self.put('/api/me/digest', {
            'enabled': True, 'day': 7, 'timezone': 'Asia/Tokyo'})
        self.assertEqual(response.status_code, 200)
        saved = {'enabled': True, 'day': 7, 'timezone': 'Asia/Tokyo'}
        self.assertEqual(response.get_json(), saved)
        self.assertEqual(self.get('/api/me/digest').get_json(), saved)
        self.assertEqual(self.user_row(self.alice),
                         (True, 7, 'Asia/Tokyo'))

    def test_a_key_left_out_stays_as_it_was(self):
        self.put('/api/me/digest', {
            'enabled': True, 'day': 4, 'timezone': 'Europe/Paris'})
        response = self.put('/api/me/digest', {'day': 5})
        self.assertEqual(response.get_json(), {
            'enabled': True, 'day': 5, 'timezone': 'Europe/Paris'})
        self.assertEqual(self.get('/api/me/digest').get_json(), {
            'enabled': True, 'day': 5, 'timezone': 'Europe/Paris'})

    def test_a_key_that_is_not_a_setting_is_a_400_naming_it(self):
        for body, name in (({'timezoen': 'Asia/Tokyo'}, 'timezoen'),
                           ({'enabled': True, 'dya': 3}, 'dya'),
                           ({'day': 3, 'a': 1, 'b': 2}, 'a, b')):
            response = self.put('/api/me/digest', body)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn('Unknown digest setting: %s.' % name,
                          response.get_json()['error'], body)
            self.assertEqual(self.user_row(self.alice), (False, 1, 'UTC'),
                             body)

    def test_an_object_with_no_setting_in_it_is_a_400(self):
        response = self.put('/api/me/digest', {})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json(),
            {'error': 'Send at least one of enabled, day and timezone.'})
        self.assertEqual(self.user_row(self.alice), (False, 1, 'UTC'))

    def test_one_wrong_value_refuses_them_all(self):
        cases = (
            ({'enabled': 'yes'}, 'enabled must be true or false.'),
            ({'enabled': 1}, 'enabled must be true or false.'),
            ({'day': 0}, 'day must be a whole number'),
            ({'day': 8}, 'day must be a whole number'),
            ({'day': '3'}, 'day must be a whole number'),
            ({'day': True}, 'day must be a whole number'),
            ({'day': 2.5}, 'day must be a whole number'),
            ({'timezone': 'Mars/Olympus'}, 'timezone must be a time zone'),
            ({'timezone': 'utc'}, 'timezone must be a time zone'),
            ({'timezone': None}, 'timezone must be a time zone'))
        for body, message in cases:
            response = self.put('/api/me/digest', dict(
                body, **({'enabled': True} if 'enabled' not in body
                         else {})))
            self.assertEqual(response.status_code, 400, body)
            self.assertIn(message, response.get_json()['error'], body)
            self.assertEqual(self.user_row(self.alice), (False, 1, 'UTC'),
                             body)

    def test_a_body_that_is_not_an_object_is_a_400(self):
        for body in ([], 'text', 3, None):
            response = self.put('/api/me/digest', body)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn('error', response.get_json(), body)
        response = self.client.put(
            '/api/me/digest', data='not json', headers=self.headers())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.user_row(self.alice), (False, 1, 'UTC'))

    def test_the_admin_figures_are_the_stored_rows(self):
        readers = [self.make_user('reader%d' % n) for n in range(1, 4)]
        first, _ = self.make_digest(readers[0], summary_status='ok')
        second, _ = self.make_digest(
            readers[1], summary_status='dropped', unsubscribed_at=utcnow())
        self.make_digest(readers[2], status='failed')
        self.add_open(first)
        self.add_clicks(first, 1, 2)
        self.add_clicks(second, 1)
        data = self.get('/api/admin/digest?week=2026-W49', 'root').get_json()
        self.assertEqual(data['week'], '2026-W49')
        for key, value in (
                ('sent', 2), ('failed', 1), ('skipped', 0), ('opened', 1),
                ('clicked', 2), ('clicks', 3), ('unsubscribes', 1),
                ('summaries_dropped', 1), ('summaries_failed', 0),
                ('click_through', 100.0)):
            self.assertEqual(data[key], value, key)
        self.assertEqual(
            [(p['n'], p['clicked'], p['clicks'], p['click_through'])
             for p in data['positions']],
            [(1, 2, 2, 100.0), (2, 1, 1, 50.0), (3, 0, 0, 0.0),
             (4, 0, 0, 0.0), (5, 0, 0, 0.0)])
        self.assertEqual(data['for_you'], {
            'clicked': 0, 'clicks': 0, 'click_through': 0.0})

    def test_with_no_week_it_is_this_week(self):
        with mock.patch('app.digest.report.utcnow', return_value=PINNED_NOW):
            data = self.get('/api/admin/digest', 'root').get_json()
        self.assertEqual(data['week'], '2026-W49')

    def test_a_blank_week_is_this_week(self):
        with mock.patch('app.digest.report.utcnow', return_value=PINNED_NOW):
            for week in ('', '%20', '%20%20'):
                response = self.get('/api/admin/digest?week=' + week, 'root')
                self.assertEqual(response.status_code, 200, repr(week))
                self.assertEqual(response.get_json()['week'], '2026-W49')

    def test_a_bad_week_is_a_400(self):
        for week in ('2026-49', '2026-W54', '2027-W53', 'soon'):
            response = self.get('/api/admin/digest?week=' + week, 'root')
            self.assertEqual(response.status_code, 400, week)
            self.assertEqual(
                response.get_json(),
                {'error': 'week must be an ISO week such as 2026-W49.'})

    def test_only_an_admin_may_read_it(self):
        response = self.get('/api/admin/digest')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json(), {'error': 'Forbidden'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
