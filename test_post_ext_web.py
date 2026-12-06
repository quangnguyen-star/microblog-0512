#!/usr/bin/env python
from datetime import timedelta
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db, gemini
from app.models import (
    Article, AuditLog, Bookmark, Notice, Post, PostEdit, PostTranslation, User)
from app.moderation import utcnow
from config import Config

GIF = 'https://media.giphy.com/media/x/giphy.gif'
SECRET = 'the butler did it'
UNAVAILABLE = 'Translation unavailable right now'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = None


def gemini_answer(text):
    return gemini.GeminiResult(text=text, http_status=200, prompt_tokens=None,
                               output_tokens=None)


def fake_gemini(text='hola amigos'):
    return mock.patch('app.gemini.call', return_value=gemini_answer(text))


class PostExtCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.root = self.make_user('root', is_admin=True)
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        self.root_client = self.sign_in('root')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_user(self, username, **fields):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com',
                        **fields)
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

    def make_post(self, user_id, body, **fields):
        fields.setdefault('language', 'en')
        with self.app.app_context():
            post = Post(body=body, user_id=user_id, **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def get_post(self, post_id):
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            return {'body': post.body, 'content_warning': post.content_warning,
                    'edited_at': post.edited_at, 'language': post.language}

    def get_user(self, user_id):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            return {'preferred_language': user.preferred_language,
                    'show_cw_always': user.show_cw_always}

    def set_user(self, user_id, **fields):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            for name, value in fields.items():
                setattr(user, name, value)
            db.session.commit()

    def count(self, model, *where):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model).where(*where))

    def get_html(self, client, url, status=200):
        response = client.get(url)
        self.assertEqual(response.status_code, status, url)
        return response.get_data(as_text=True)

    def tag_of(self, html, testid):
        match = re.search(r'<[^<>]*data-testid="%s"[^<>]*>' % testid, html)
        return match.group(0) if match else None


class ContentWarningGateTests(PostExtCase):
    def setUp(self):
        super().setUp()
        self.warned = self.make_post(
            self.bob, SECRET, content_warning='spoilers', gif_url=GIF)
        self.plain = self.make_post(self.bob, 'nothing to hide here')

    def listings(self):
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            alice.follow(db.session.get(User, self.bob))
            db.session.add(Bookmark(user_id=self.alice, post_id=self.warned))
            db.session.commit()
        return ('/index', '/explore', '/user/bob', '/bookmarks',
                '/post/%d' % self.warned)

    def test_no_listing_renders_the_text_or_gif_of_a_warned_post(self):
        for url in self.listings():
            html = self.get_html(self.alice_client, url)
            self.assertNotIn(SECRET, html, url)
            self.assertNotIn(GIF, html, url)
            self.assertNotIn('data-testid="post-gif-%d"' % self.warned, html)
            self.assertIn('<span id="post%d"></span>' % self.warned, html)
            self.assertIn('data-testid="content-warning-%d"' % self.warned,
                          html, url)
            self.assertIn('spoilers', html, url)

    def test_the_warning_offers_a_real_show_post_button(self):
        html = self.get_html(self.alice_client, '/explore')
        button = self.tag_of(html, 'show-post-%d' % self.warned)
        self.assertTrue(button.startswith('<button type="button"'), button)
        self.assertIn('data-url="/posts/%d/reveal"' % self.warned, button)
        self.assertIn('post_ext.js', html)

    def test_the_script_is_included_once_per_page(self):
        self.make_post(self.bob, 'another one', content_warning='more')
        html = self.get_html(self.alice_client, '/explore')
        self.assertEqual(html.count('post_ext.js'), 1)

    def test_a_post_without_a_warning_renders_as_always(self):
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('<span id="post%d">nothing to hide here</span>'
                      % self.plain, html)
        self.assertNotIn('data-testid="content-warning-%d"' % self.plain,
                         html)
        self.assertNotIn('data-testid="show-post-%d"' % self.plain, html)

    def test_a_viewer_who_turned_the_warnings_off_gets_the_text_and_gif(self):
        self.set_user(self.alice, show_cw_always=True)
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('<span id="post%d">%s</span>' % (self.warned, SECRET),
                      html)
        self.assertIn(GIF, html)
        self.assertIn('data-testid="content-warning-text-%d"' % self.warned,
                      html)
        self.assertNotIn('data-testid="show-post-%d"' % self.warned, html)

    def test_the_author_sees_the_gate_on_their_own_post_too(self):
        html = self.get_html(self.bob_client, '/user/bob')
        self.assertNotIn(SECRET, html)
        self.assertIn('data-testid="show-post-%d"' % self.warned, html)

    def test_reveal_answers_with_the_text_and_gif(self):
        response = self.alice_client.get('/posts/%d/reveal' % self.warned)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual((data['body'], data['gif_url']), (SECRET, GIF))
        self.assertIn('tags_html', data)

    def test_reveal_without_a_gif_has_none(self):
        data = self.alice_client.get(
            '/posts/%d/reveal' % self.plain).get_json()
        self.assertEqual(
            (data['body'], data['gif_url']), ('nothing to hide here', None))

    def test_reveal_needs_a_signed_in_viewer(self):
        response = self.app.test_client().get('/posts/%d/reveal' % self.warned)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_reveal_of_a_hidden_post_is_404_except_for_an_admin(self):
        hidden = self.make_post(self.bob, 'taken down', hidden=True,
                                content_warning='x')
        self.assertEqual(
            self.alice_client.get('/posts/%d/reveal' % hidden).status_code,
            404)
        self.assertEqual(
            self.root_client.get('/posts/%d/reveal' % hidden).status_code,
            200)

    def test_reveal_of_a_missing_or_oversize_id_is_404(self):
        for post_id in (999999, 2 ** 63, 0):
            self.assertEqual(
                self.alice_client.get(
                    '/posts/%d/reveal' % post_id).status_code, 404, post_id)

    def test_the_translate_control_waits_for_the_reveal(self):
        with self.app.app_context():
            db.session.get(Post, self.warned).language = 'es'
            db.session.commit()
        html = self.get_html(self.alice_client, '/explore')
        tag = self.tag_of(html, 'translate-post-%d' % self.warned)
        self.assertIsNotNone(tag)
        container = re.search(
            r'<span class="post-translate" data-post-translate="%d"[^>]*>'
            % self.warned, html).group(0)
        self.assertIn('hidden', container)


class AdminWarningTests(PostExtCase):
    def setUp(self):
        super().setUp()
        self.post = self.make_post(self.bob, 'a post that needs a label')

    def add(self, client, post_id, text, **data):
        return client.post('/post/%d/warning' % post_id,
                           data=dict(warning=text, **data))

    def remove(self, client, post_id, **data):
        return client.post('/post/%d/warning/remove' % post_id, data=data)

    def test_an_admin_adds_a_warning_and_the_author_is_told(self):
        response = self.add(self.root_client, self.post, '  graphic  ',
                            next='/explore')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/explore#post%d' % self.post)
        self.assertEqual(self.get_post(self.post)['content_warning'],
                         'graphic')
        with self.app.app_context():
            notice = db.session.scalar(
                sa.select(Notice).where(Notice.user_id == self.bob))
            self.assertEqual(notice.kind, 'content_warning_added')
            self.assertEqual(notice.post_id, self.post)
            actions = db.session.scalars(sa.select(AuditLog.action)).all()
            self.assertIn('content_warning_added', actions)

    def test_an_admin_removes_a_warning_and_the_author_is_told(self):
        self.add(self.root_client, self.post, 'graphic')
        response = self.remove(self.root_client, self.post, next='/explore')
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.get_post(self.post)['content_warning'])
        with self.app.app_context():
            kinds = db.session.scalars(
                sa.select(Notice.kind).where(Notice.user_id == self.bob)).all()
        self.assertEqual(sorted(kinds), ['content_warning_added',
                                         'content_warning_removed'])

    def test_a_blank_warning_is_refused_with_a_message(self):
        response = self.add(self.root_client, self.post, '   ')
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.get_post(self.post)['content_warning'])
        self.assertEqual(self.count(Notice), 0)
        html = self.get_html(self.root_client, '/explore')
        self.assertIn('Write a content warning first.', html)

    def test_a_warning_over_sixty_characters_is_refused_with_a_message(self):
        self.add(self.root_client, self.post, 'x' * 61)
        self.assertIsNone(self.get_post(self.post)['content_warning'])
        html = self.get_html(self.root_client, '/explore')
        self.assertIn('A content warning can be at most 60 characters.', html)

    def test_only_an_admin_may_change_a_warning(self):
        for client in (self.alice_client, self.bob_client):
            self.assertEqual(
                self.add(client, self.post, 'graphic').status_code, 403)
            self.assertEqual(
                self.remove(client, self.post).status_code, 403)
        self.assertIsNone(self.get_post(self.post)['content_warning'])

    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.app.test_client().post(
            '/post/%d/warning' % self.post, data={'warning': 'x'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_a_missing_post_is_404(self):
        self.assertEqual(self.add(self.root_client, 999999, 'x').status_code,
                         404)
        self.assertEqual(self.remove(self.root_client, 2 ** 63).status_code,
                         404)

    def test_an_admin_own_post_notifies_nobody(self):
        own = self.make_post(self.root, 'admin post')
        self.add(self.root_client, own, 'graphic')
        self.assertEqual(self.get_post(own)['content_warning'], 'graphic')
        self.assertEqual(self.count(Notice), 0)

    def test_the_admin_sees_the_controls_and_a_member_does_not(self):
        html = self.get_html(self.root_client, '/explore')
        self.assertIn('data-testid="add-warning-%d"' % self.post, html)
        self.assertIn('data-testid="warning-input-%d"' % self.post, html)
        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('add-warning-%d' % self.post, html)
        self.add(self.root_client, self.post, 'graphic')
        html = self.get_html(self.root_client, '/explore')
        self.assertIn('data-testid="remove-warning-%d"' % self.post, html)
        self.assertNotIn('add-warning-%d' % self.post, html)
        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('remove-warning-%d' % self.post, html)

    def test_an_unsafe_next_goes_home(self):
        response = self.add(self.root_client, self.post, 'graphic',
                            next='//evil.example')
        self.assertEqual(response.headers['Location'],
                         '/index#post%d' % self.post)


class TranslateWebTests(PostExtCase):
    def setUp(self):
        super().setUp()
        self.foreign = self.make_post(self.bob, 'hola mundo', language='es')

    def translate(self, client, post_id, lang='en'):
        return client.post('/post/%d/translate' % post_id, json={'lang': lang})

    def test_a_foreign_post_offers_a_translate_button(self):
        html = self.get_html(self.alice_client, '/explore')
        button = self.tag_of(html, 'translate-post-%d' % self.foreign)
        self.assertTrue(button.startswith('<button type="button"'), button)
        container = re.search(
            r'<span class="post-translate" data-post-translate="%d"[^>]*>'
            % self.foreign, html).group(0)
        self.assertIn('data-lang="en"', container)
        self.assertNotIn('hidden', container)
        self.assertIn('data-url="/post/%d/translate"' % self.foreign,
                      container)
        self.assertIn('Translating...', html)
        self.assertIn('Translated by AI', html)
        self.assertIn('Show original', container)
        self.assertIn(UNAVAILABLE, container)

    def test_the_old_microsoft_link_is_gone(self):
        self.app.config['MS_TRANSLATOR_KEY'] = 'test-token'
        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('javascript:translate(', html)

    def test_no_button_for_a_post_in_the_target_language(self):
        self.make_post(self.bob, 'hello world', language='en')
        html = self.get_html(self.alice_client, '/explore')
        self.assertEqual(html.count('data-post-translate='), 1)

    def test_no_button_for_a_post_without_a_language(self):
        self.make_post(self.bob, 'x', language='')
        html = self.get_html(self.alice_client, '/explore')
        self.assertEqual(html.count('data-post-translate='), 1)

    def test_no_button_on_your_own_post(self):
        mine = self.make_post(self.alice, 'mi publicacion', language='es')
        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('translate-post-%d' % mine, html)

    def test_the_preferred_language_is_the_target(self):
        self.set_user(self.alice, preferred_language='vi')
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('data-lang="vi"', html)
        self.set_user(self.alice, preferred_language='es')
        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('translate-post-%d' % self.foreign, html)

    def test_translating_answers_with_the_text_and_caches_it(self):
        with fake_gemini('hello world') as call:
            first = self.translate(self.alice_client, self.foreign)
            second = self.translate(self.alice_client, self.foreign)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json(), {
            'text': 'hello world', 'cached': False, 'lang': 'en'})
        self.assertEqual(second.get_json()['cached'], True)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.count(PostTranslation), 1)
        self.assertEqual(self.get_post(self.foreign)['body'], 'hola mundo')

    def test_without_a_key_the_answer_is_unavailable_and_the_original_stays(
            self):
        response = self.translate(self.alice_client, self.foreign)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {'error': UNAVAILABLE})
        self.assertEqual(self.count(PostTranslation), 0)
        self.assertEqual(self.get_post(self.foreign)['body'], 'hola mundo')
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('<span id="post%d">hola mundo</span>' % self.foreign,
                      html)

    def test_a_gemini_failure_is_unavailable_too(self):
        with mock.patch('app.gemini.call',
                        side_effect=gemini.GeminiError('timeout')):
            response = self.translate(self.alice_client, self.foreign)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {'error': UNAVAILABLE})

    def test_the_thirty_first_request_in_an_hour_is_429(self):
        with fake_gemini('hello world'):
            for _ in range(30):
                self.assertEqual(
                    self.translate(self.alice_client,
                                   self.foreign).status_code, 200)
            response = self.translate(self.alice_client, self.foreign)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json(), {'error': 'Slow down'})
        with fake_gemini('hello world'):
            other = self.translate(self.bob_client,
                                   self.make_post(self.alice, 'hola',
                                                  language='es'))
        self.assertEqual(other.status_code, 200)

    def test_an_own_post_is_400(self):
        mine = self.make_post(self.alice, 'mi publicacion', language='es')
        with fake_gemini() as call:
            response = self.translate(self.alice_client, mine)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(call.call_count, 0)

    def test_an_unsupported_or_missing_language_is_400(self):
        with fake_gemini() as call:
            for lang in ('de', 'EN', '', None):
                response = self.alice_client.post(
                    '/post/%d/translate' % self.foreign, json={'lang': lang})
                self.assertEqual(response.status_code, 400, lang)
                self.assertIn('error', response.get_json())
            empty = self.alice_client.post(
                '/post/%d/translate' % self.foreign, json={})
            self.assertEqual(empty.status_code, 400)
        self.assertEqual(call.call_count, 0)

    def test_a_hidden_post_is_404_even_for_an_admin(self):
        hidden = self.make_post(self.bob, 'taken down', language='es',
                                hidden=True)
        with fake_gemini() as call:
            for client in (self.alice_client, self.root_client):
                self.assertEqual(
                    self.translate(client, hidden).status_code, 404)
        self.assertEqual(call.call_count, 0)

    def test_a_missing_or_oversize_post_is_404(self):
        for post_id in (999999, 2 ** 63, 0):
            self.assertEqual(
                self.translate(self.alice_client, post_id).status_code, 404,
                post_id)

    def test_a_subscriber_only_post_is_not_translated(self):
        with mock.patch('app.creator.gating.locked_for', return_value=True), \
                fake_gemini() as call:
            response = self.translate(self.alice_client, self.foreign)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(call.call_count, 0)

    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.translate(self.app.test_client(), self.foreign)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_only_post_is_allowed(self):
        response = self.alice_client.get('/post/%d/translate' % self.foreign)
        self.assertEqual(response.status_code, 405)


class EditWebTests(PostExtCase):
    def setUp(self):
        super().setUp()
        self.post = self.make_post(self.alice, 'first draft')

    def edit(self, client, post_id, body, warning='', **data):
        return client.post('/post/%d/edit' % post_id, data=dict(
            body=body, content_warning=warning, **data))

    def test_the_author_sees_the_form_filled_in(self):
        html = self.get_html(self.alice_client, '/post/%d/edit' % self.post)
        self.assertIn('data-testid="edit-body"', html)
        self.assertIn('first draft', html)
        self.assertIn('data-testid="edit-content-warning"', html)
        self.assertIn('data-testid="edit-save"', html)

    def test_the_warning_field_carries_the_current_warning(self):
        warned = self.make_post(self.alice, 'x', content_warning='mild')
        html = self.get_html(self.alice_client, '/post/%d/edit' % warned)
        self.assertIn('value="mild"', html)

    def test_someone_else_gets_403_on_the_page_and_the_post(self):
        self.assertEqual(
            self.bob_client.get('/post/%d/edit' % self.post).status_code, 403)
        self.assertEqual(
            self.edit(self.bob_client, self.post, 'hijacked').status_code,
            403)
        self.assertEqual(
            self.root_client.get('/post/%d/edit' % self.post).status_code, 403)
        self.assertEqual(self.get_post(self.post)['body'], 'first draft')

    def test_a_missing_hidden_or_oversize_post_is_404(self):
        hidden = self.make_post(self.alice, 'gone', hidden=True)
        for post_id in (999999, hidden, 2 ** 63):
            self.assertEqual(
                self.alice_client.get(
                    '/post/%d/edit' % post_id).status_code, 404, post_id)

    def test_saving_updates_the_post_and_goes_to_it(self):
        response = self.edit(self.alice_client, self.post, '  second draft  ',
                             'spoilers')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/post/%d' % self.post)
        post = self.get_post(self.post)
        self.assertEqual(post['body'], 'second draft')
        self.assertEqual(post['content_warning'], 'spoilers')
        self.assertIsNotNone(post['edited_at'])
        self.assertEqual(self.count(PostEdit), 1)
        html = self.get_html(self.alice_client, '/post/%d' % self.post)
        self.assertIn('Your post was updated.', html)

    def test_an_edited_post_carries_the_edited_label_linking_to_history(self):
        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('post-edited-%d' % self.post, html)
        self.edit(self.alice_client, self.post, 'second draft')
        for client in (self.alice_client, self.bob_client):
            html = self.get_html(client, '/explore')
            label = self.tag_of(html, 'post-edited-%d' % self.post)
            self.assertTrue(label.startswith('<a '), label)
            self.assertIn('href="/post/%d/history"' % self.post, label)

    def test_the_edit_link_is_the_authors_and_within_the_window(self):
        html = self.get_html(self.alice_client, '/explore')
        link = self.tag_of(html, 'edit-post-%d' % self.post)
        self.assertIn('href="/post/%d/edit"' % self.post, link)
        html = self.get_html(self.bob_client, '/explore')
        self.assertNotIn('edit-post-%d' % self.post, html)
        old = self.make_post(self.alice, 'an old one',
                             timestamp=utcnow() - timedelta(minutes=31))
        html = self.get_html(self.alice_client, '/explore')
        self.assertNotIn('edit-post-%d' % old, html)

    def test_after_thirty_minutes_the_page_and_the_save_are_409(self):
        old = self.make_post(self.alice, 'an old one',
                             timestamp=utcnow() - timedelta(minutes=31))
        html = self.get_html(self.alice_client, '/post/%d/edit' % old,
                             status=409)
        self.assertIn('A post can only be edited within 30 minutes.', html)
        self.assertNotIn('data-testid="edit-body"', html)
        response = self.edit(self.alice_client, old, 'too late')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.get_post(old)['body'], 'an old one')
        self.assertEqual(self.count(PostEdit), 0)

    def test_an_edit_just_inside_the_window_is_allowed(self):
        recent = self.make_post(self.alice, 'nearly late',
                                timestamp=utcnow() - timedelta(minutes=29))
        self.assertEqual(
            self.edit(self.alice_client, recent, 'just in time').status_code,
            302)
        self.assertEqual(self.get_post(recent)['body'], 'just in time')

    def test_an_empty_body_is_400_and_keeps_the_form(self):
        response = self.edit(self.alice_client, self.post, '   ', 'keep me')
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('A post cannot be empty.', html)
        self.assertIn('data-testid="edit-error"', html)
        self.assertIn('value="keep me"', html)
        self.assertEqual(self.get_post(self.post)['body'], 'first draft')

    def test_a_body_over_140_characters_is_400_and_kept_in_the_form(self):
        long_body = 'word ' * 29
        response = self.edit(self.alice_client, self.post, long_body)
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('A post can be at most 140 characters.', html)
        self.assertIn(long_body.strip(), html)
        self.assertEqual(self.get_post(self.post)['body'], 'first draft')

    def test_a_warning_over_sixty_characters_is_400(self):
        response = self.edit(self.alice_client, self.post, 'fine', 'x' * 61)
        self.assertEqual(response.status_code, 400)
        self.assertIn('A content warning can be at most 60 characters.',
                      response.get_data(as_text=True))

    def test_a_blank_warning_removes_it(self):
        warned = self.make_post(self.alice, 'a body', content_warning='mild')
        self.edit(self.alice_client, warned, 'a body', '')
        self.assertIsNone(self.get_post(warned)['content_warning'])

    def test_a_post_that_announces_an_article_is_409(self):
        announced = self.make_post(self.alice, 'new article', article_id=None)
        with self.app.app_context():
            article = Article(author_id=self.alice, title='t', slug='t',
                              status='published')
            db.session.add(article)
            db.session.flush()
            db.session.get(Post, announced).article_id = article.id
            db.session.commit()
        response = self.edit(self.alice_client, announced, 'changed')
        self.assertEqual(response.status_code, 409)
        self.assertIn('Edit the article instead.',
                      response.get_data(as_text=True))

    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.app.test_client().get('/post/%d/edit' % self.post)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


class HistoryWebTests(PostExtCase):
    def setUp(self):
        super().setUp()
        self.post = self.make_post(self.alice, 'version one')
        for body in ('version two', 'version three'):
            self.assertEqual(
                self.alice_client.post('/post/%d/edit' % self.post, data={
                    'body': body, 'content_warning': ''}).status_code, 302)

    def test_every_version_is_listed_in_order_with_the_last_marked_current(
            self):
        html = self.get_html(self.bob_client, '/post/%d/history' % self.post)
        positions = []
        for number, body in enumerate(
                ('version one', 'version two', 'version three'), start=1):
            self.assertIn('data-testid="history-version-%d-%d"'
                          % (self.post, number), html)
            self.assertIn(body, html)
            positions.append(html.index(body))
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn('history-current-%d-1' % self.post, html)
        self.assertNotIn('history-current-%d-2' % self.post, html)
        self.assertIn('data-testid="history-current-%d-3"' % self.post, html)

    def test_anyone_signed_in_can_open_the_history(self):
        for client in (self.alice_client, self.bob_client, self.root_client):
            self.assertEqual(
                client.get('/post/%d/history' % self.post).status_code, 200)

    def test_a_post_never_edited_has_one_current_version(self):
        plain = self.make_post(self.bob, 'untouched')
        html = self.get_html(self.alice_client, '/post/%d/history' % plain)
        self.assertIn('data-testid="history-current-%d-1"' % plain, html)
        self.assertIn('untouched', html)

    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.app.test_client().get(
            '/post/%d/history' % self.post)
        self.assertEqual(response.status_code, 302)

    def test_a_hidden_or_missing_post_has_no_history(self):
        hidden = self.make_post(self.alice, 'gone', hidden=True)
        for post_id in (hidden, 999999, 2 ** 63):
            for client in (self.bob_client, self.root_client):
                self.assertEqual(
                    client.get('/post/%d/history' % post_id).status_code,
                    404, post_id)

    def test_versions_with_a_warning_keep_their_text_back_until_asked(self):
        warned = self.make_post(self.alice, SECRET, content_warning='spoilers')
        self.alice_client.post('/post/%d/edit' % warned, data={
            'body': 'a calmer second version', 'content_warning': ''})
        html = self.get_html(self.bob_client, '/post/%d/history' % warned)
        self.assertNotIn(SECRET, html)
        self.assertIn('spoilers', html)
        self.assertIn('a calmer second version', html)
        self.assertIn('data-testid="history-show-all"', html)
        shown = self.get_html(self.bob_client,
                              '/post/%d/history?show=1' % warned)
        self.assertIn(SECRET, shown)
        self.assertNotIn('data-testid="history-show-all"', shown)

    def test_a_viewer_who_turned_the_warnings_off_gets_every_version(self):
        warned = self.make_post(self.alice, SECRET, content_warning='spoilers')
        self.alice_client.post('/post/%d/edit' % warned, data={
            'body': 'a calmer second version', 'content_warning': ''})
        self.set_user(self.bob, show_cw_always=True)
        html = self.get_html(self.bob_client, '/post/%d/history' % warned)
        self.assertIn(SECRET, html)

    def test_a_subscriber_only_post_has_no_history_for_a_non_subscriber(self):
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            response = self.bob_client.get('/post/%d/history' % self.post)
        self.assertEqual(response.status_code, 403)


class LanguageSettingsTests(PostExtCase):
    def save(self, client=None, **data):
        return (client or self.alice_client).post(
            '/settings/language', data=data)

    def test_the_settings_page_offers_the_five_languages_and_the_switch(self):
        html = self.get_html(self.alice_client, '/settings')
        self.assertIn('data-testid="settings-language"', html)
        for code, name in (('en', 'English'), ('vi', 'Vietnamese'),
                           ('es', 'Spanish'), ('fr', 'French'),
                           ('ja', 'Japanese')):
            self.assertRegex(
                html, r'<option[^>]*value="%s"[^>]*>%s</option>' % (code, name))
        self.assertIn('Always show posts with content warnings', html)
        self.assertIn('data-testid="settings-show-cw-always"', html)
        self.assertIn('data-testid="settings-language-save"', html)

    def test_saving_stores_both_settings(self):
        response = self.save(language='ja', show_cw_always='y')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/settings')
        self.assertEqual(self.get_user(self.alice), {
            'preferred_language': 'ja', 'show_cw_always': True})
        html = self.get_html(self.alice_client, '/settings')
        self.assertIn('Your settings are saved.', html)
        self.assertRegex(html, r'<option[^>]*selected[^>]*value="ja"'
                         r'|<option[^>]*value="ja"[^>]*selected')
        self.assertRegex(
            self.tag_of(html, 'settings-show-cw-always'), r'\schecked')

    def test_an_unchecked_switch_turns_it_off_again(self):
        self.save(language='en', show_cw_always='y')
        self.save(language='en')
        self.assertFalse(self.get_user(self.alice)['show_cw_always'])

    def test_an_unknown_language_is_refused_and_nothing_changes(self):
        response = self.save(language='de', show_cw_always='y')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.get_user(self.alice), {
            'preferred_language': None, 'show_cw_always': False})
        html = self.get_html(self.alice_client, '/settings')
        self.assertIn('Your settings could not be saved.', html)

    def test_each_person_saves_their_own(self):
        self.save(language='fr')
        self.assertIsNone(self.get_user(self.bob)['preferred_language'])

    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.app.test_client().post(
            '/settings/language', data={'language': 'fr'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


class ApiCase(PostExtCase):
    def setUp(self):
        super().setUp()
        with self.app.app_context():
            self.tokens = {}
            for name, user_id in (('alice', self.alice), ('bob', self.bob),
                                  ('root', self.root)):
                self.tokens[name] = db.session.get(User, user_id).get_token()
            db.session.commit()
        self.client = self.app.test_client()

    def auth(self, name):
        return {'Authorization': 'Bearer ' + self.tokens[name]}


class TranslationApiTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.foreign = self.make_post(self.bob, 'hola mundo', language='es')

    def url(self, post_id=None, lang='en'):
        return '/api/posts/%d/translation?lang=%s' % (
            post_id or self.foreign, lang)

    def test_it_needs_a_token(self):
        self.assertEqual(self.client.get(self.url()).status_code, 401)
        self.assertEqual(
            self.client.get(self.url(), headers={
                'Authorization': 'Bearer nope'}).status_code, 401)

    def test_it_answers_with_the_translation(self):
        with fake_gemini('hello world') as call:
            first = self.client.get(self.url(), headers=self.auth('alice'))
            second = self.client.get(self.url(), headers=self.auth('alice'))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json(), {
            'post_id': self.foreign, 'lang': 'en', 'text': 'hello world',
            'cached': False})
        self.assertTrue(second.get_json()['cached'])
        self.assertEqual(call.call_count, 1)

    def test_with_no_key_it_is_a_503_with_the_message(self):
        response = self.client.get(self.url(), headers=self.auth('alice'))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {'error': UNAVAILABLE})
        self.assertEqual(self.count(PostTranslation), 0)

    def test_the_thirty_first_request_in_an_hour_is_429(self):
        with fake_gemini('hello world'):
            for _ in range(30):
                self.assertEqual(
                    self.client.get(self.url(), headers=self.auth(
                        'alice')).status_code, 200)
            response = self.client.get(self.url(), headers=self.auth('alice'))
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json(), {'error': 'Slow down'})

    def test_a_bad_language_is_400_and_so_is_none(self):
        for lang in ('de', 'EN'):
            response = self.client.get(self.url(lang=lang),
                                       headers=self.auth('alice'))
            self.assertEqual(response.status_code, 400, lang)
            self.assertEqual(response.get_json(),
                             {'error': 'That language is not supported.'})
        response = self.client.get('/api/posts/%d/translation' % self.foreign,
                                   headers=self.auth('alice'))
        self.assertEqual(response.status_code, 400)

    def test_your_own_post_is_400(self):
        response = self.client.get(self.url(), headers=self.auth('bob'))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(),
                         {'error': 'You cannot translate your own post.'})

    def test_a_hidden_missing_or_oversize_post_is_404(self):
        hidden = self.make_post(self.bob, 'gone', language='es', hidden=True)
        for post_id in (hidden, 999999, 2 ** 63, 0):
            for name in ('alice', 'root'):
                response = self.client.get(
                    self.url(post_id), headers=self.auth(name))
                self.assertEqual(response.status_code, 404, (post_id, name))

    def test_a_subscriber_only_post_is_403(self):
        with mock.patch('app.creator.gating.locked_for', return_value=True), \
                fake_gemini() as call:
            response = self.client.get(self.url(), headers=self.auth('alice'))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(call.call_count, 0)


class EditApiTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.post = self.make_post(self.alice, 'first draft')

    def put(self, name, post_id=None, **json):
        return self.client.put('/api/posts/%d' % (post_id or self.post),
                               json=json, headers=self.auth(name))

    def test_it_needs_a_token(self):
        response = self.client.put('/api/posts/%d' % self.post,
                                   json={'body': 'x'})
        self.assertEqual(response.status_code, 401)

    def test_the_author_edits_the_post_and_gets_it_back(self):
        response = self.put('alice', body='second draft',
                            content_warning='spoilers')
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['id'], self.post)
        self.assertEqual(data['body'], 'second draft')
        self.assertEqual(data['content_warning'], 'spoilers')
        self.assertIsNotNone(data['edited_at'])
        self.assertEqual(self.get_post(self.post)['body'], 'second draft')
        self.assertEqual(self.count(PostEdit), 1)

    def test_leaving_the_warning_out_removes_one_the_author_wrote(self):
        warned = self.make_post(self.alice, 'a body', content_warning='mild')
        data = self.put('alice', warned, body='a new body').get_json()
        self.assertIsNone(data['content_warning'])

    def test_someone_else_gets_403(self):
        for name in ('bob', 'root'):
            self.assertEqual(
                self.put(name, body='hijacked').status_code, 403, name)
        self.assertEqual(self.get_post(self.post)['body'], 'first draft')

    def test_after_thirty_minutes_it_is_409(self):
        old = self.make_post(self.alice, 'an old one',
                             timestamp=utcnow() - timedelta(minutes=31))
        response = self.put('alice', old, body='too late')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(),
                         {'error': 'A post can only be edited within 30 '
                                   'minutes.'})
        self.assertEqual(self.get_post(old)['body'], 'an old one')

    def test_an_empty_or_missing_body_is_400(self):
        for json in ({'body': '  '}, {}, {'body': 5}):
            response = self.put('alice', **json)
            self.assertEqual(response.status_code, 400, json)
            self.assertEqual(response.get_json(),
                             {'error': 'A post cannot be empty.'})

    def test_a_long_body_and_a_long_warning_are_400(self):
        self.assertEqual(self.put('alice', body='x' * 141).status_code, 400)
        self.assertEqual(
            self.put('alice', body='fine', content_warning='x' * 61
                     ).status_code, 400)

    def test_a_body_that_is_not_a_json_object_is_400(self):
        for kwargs in ({'json': [1, 2]}, {'data': 'not json'}):
            response = self.client.put(
                '/api/posts/%d' % self.post, headers=self.auth('alice'),
                **kwargs)
            self.assertEqual(response.status_code, 400, kwargs)

    def test_a_missing_or_oversize_post_is_404(self):
        for post_id in (999999, 2 ** 63, 0):
            response = self.client.put(
                '/api/posts/%d' % post_id, json={'body': 'x'},
                headers=self.auth('alice'))
            self.assertEqual(response.status_code, 404, post_id)

    def test_a_hidden_post_is_409(self):
        hidden = self.make_post(self.alice, 'gone', hidden=True)
        self.assertEqual(self.put('alice', hidden, body='x').status_code, 409)


class HistoryApiTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.post = self.make_post(self.alice, 'version one')

    def history(self, name='bob', post_id=None):
        return self.client.get('/api/posts/%d/history' % (post_id or self.post),
                               headers=self.auth(name))

    def test_it_needs_a_token(self):
        response = self.client.get('/api/posts/%d/history' % self.post)
        self.assertEqual(response.status_code, 401)

    def test_it_lists_every_version_in_order(self):
        for body, warning in (('version two', 'spoilers'),
                              ('version three', 'spoilers')):
            self.assertEqual(self.client.put(
                '/api/posts/%d' % self.post,
                json={'body': body, 'content_warning': warning},
                headers=self.auth('alice')).status_code, 200)
        response = self.history()
        self.assertEqual(response.status_code, 200)
        items = response.get_json()['items']
        self.assertEqual([item['version'] for item in items], [1, 2, 3])
        self.assertEqual([item['body'] for item in items],
                         ['version one', 'version two', 'version three'])
        self.assertEqual([item['content_warning'] for item in items],
                         [None, 'spoilers', 'spoilers'])
        self.assertEqual([item['current'] for item in items],
                         [False, False, True])
        for item in items:
            self.assertRegex(item['timestamp'], r'Z$')

    def test_a_post_never_edited_is_one_current_version(self):
        items = self.history().get_json()['items']
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]['version'], items[0]['current']), (1, True))

    def test_anyone_with_a_token_can_open_it(self):
        for name in ('alice', 'bob', 'root'):
            self.assertEqual(self.history(name).status_code, 200, name)

    def test_a_hidden_missing_or_oversize_post_is_404(self):
        hidden = self.make_post(self.alice, 'gone', hidden=True)
        for post_id in (hidden, 999999, 2 ** 63, 0):
            self.assertEqual(self.history(post_id=post_id).status_code, 404,
                             post_id)

    def test_a_subscriber_only_post_is_403(self):
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            self.assertEqual(self.history().status_code, 403)


class PostObjectTests(ApiCase):
    def test_the_bookmarks_embedded_post_carries_the_content_warning(self):
        warned = self.make_post(self.bob, 'a body', content_warning='mild')
        plain = self.make_post(self.bob, 'another body')
        with self.app.app_context():
            db.session.add_all([Bookmark(user_id=self.alice, post_id=warned),
                                Bookmark(user_id=self.alice, post_id=plain)])
            db.session.commit()
        response = self.client.get('/api/users/%d/bookmarks' % self.alice,
                                   headers=self.auth('alice'))
        self.assertEqual(response.status_code, 200)
        warnings = {item['post_id']: item['post']['content_warning']
                    for item in response.get_json()['items']}
        self.assertEqual(warnings, {warned: 'mild', plain: None})


if __name__ == '__main__':
    unittest.main(verbosity=2)
