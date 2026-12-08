#!/usr/bin/env python
from datetime import date, timedelta
from html import unescape
import os
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db, gemini
from app.models import (
    Article, AuditLog, Bookmark, Campaign, Event, Notice, Offer, Post,
    PostEdit, PostTranslation, Subscription, Tier, UsageCounter, User)
from app.main.post_routes import translate_target
from app.moderation import utcnow
from config import Config

GIF = 'https://media.giphy.com/media/x/giphy.gif'
SECRET = 'the butler did it'
TAGGED_SECRET = SECRET + ' #whodunit'
UNAVAILABLE = 'Translation unavailable right now'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = None


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


def gemini_answer(text):
    return gemini.GeminiResult(text=text, http_status=200, prompt_tokens=None,
                               output_tokens=None)


def fake_gemini(text='hola amigos'):
    return mock.patch('app.gemini.call', return_value=gemini_answer(text))


class PostExtCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        enabled = mock.patch('app.gemini.gemini_enabled', return_value=True)
        enabled.start()
        self.addCleanup(enabled.stop)
        self.app = create_app(self.config)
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
        data = {'username': username, 'password': 'cat'}
        if self.app.config['WTF_CSRF_ENABLED']:
            data['csrf_token'] = self.token_of(
                self.get_html(client, '/auth/login'))
        response = client.post('/auth/login', data=data)
        self.assertEqual(response.status_code, 302)
        return client

    def make_post(self, user_id, body, **fields):
        fields.setdefault('language', 'en')
        with self.app.app_context():
            post = Post(body=body, user_id=user_id, **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def make_tier(self, creator_id, price_cents=500):
        with self.app.app_context():
            tier = Tier(creator_id=creator_id, name='Silver',
                        price_cents=price_cents, position=0)
            db.session.add(tier)
            db.session.commit()
            return tier.id

    def subscribe(self, subscriber_id, creator_id, tier_id):
        """A live subscription of `subscriber_id` to the tier."""
        with self.app.app_context():
            now = utcnow()
            tier = db.session.get(Tier, tier_id)
            db.session.add(Subscription(
                subscriber_id=subscriber_id, creator_id=creator_id,
                tier_id=tier_id, price_cents=tier.price_cents,
                status='active', cancel_at_period_end=False,
                current_period_start=now - timedelta(days=10),
                current_period_end=now + timedelta(days=20)))
            db.session.commit()

    def make_sponsored_post(self, creator_id, body='sponsored words'):
        """A post of `creator_id` that a brand's offer paid for."""
        brand = self.make_user('brand-of-%d' % creator_id)
        with self.app.app_context():
            campaign = Campaign(
                brand_id=brand, name='Spring', brief='Say hello',
                budget_cents=10000, daily_cap_cents=1000,
                starts_on=date(2026, 12, 7), ends_on=date(2027, 1, 7))
            db.session.add(campaign)
            db.session.flush()
            offer = Offer(campaign_id=campaign.id, brand_id=brand,
                          creator_id=creator_id, rate_cents=500,
                          expires_at=utcnow() + timedelta(hours=72))
            db.session.add(offer)
            db.session.flush()
            post = Post(body=body, user_id=creator_id, language='en',
                        sponsor_offer_id=offer.id)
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

    def input_of(self, html, name):
        """The input called `name`: its tag, and its value ('' when it has
        none)."""
        match = re.search(r'<input[^<>]*name="%s"[^<>]*>' % name, html)
        if match is None:
            return None, None
        value = re.search(r'value="([^"]*)"', match.group(0))
        return match.group(0), unescape(value.group(1)) if value else ''

    def token_of(self, html):
        return self.input_of(html, 'csrf_token')[1]

    def make_event(self, host, title='Rooftop meetup', place='The roof'):
        with self.app.app_context():
            start = utcnow().replace(second=0, microsecond=0) \
                + timedelta(days=2)
            event = Event(creator_id=host, title=title, place=place,
                          starts_at=start, ends_at=start + timedelta(hours=3),
                          status='published')
            db.session.add(event)
            db.session.commit()
            return event.id, start.strftime('%Y-%m-%d %H:%M')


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
            self.assertIn('<span id="post%d" tabindex="-1"></span>'
                          % self.warned, html)
            self.assertIn('data-testid="content-warning-%d"' % self.warned,
                          html, url)
            self.assertIn('spoilers', html, url)

    def test_the_warning_offers_a_real_show_post_button(self):
        html = self.get_html(self.alice_client, '/explore')
        button = self.tag_of(html, 'show-post-%d' % self.warned)
        self.assertTrue(button.startswith('<button type="button"'), button)
        self.assertIn('data-url="/posts/%d/reveal"' % self.warned, button)
        self.assertIn('post_ext.js', html)

    def test_the_button_is_named_by_the_warning_and_points_at_the_text(self):
        html = self.get_html(self.alice_client, '/explore')
        button = self.tag_of(html, 'show-post-%d' % self.warned)
        self.assertIn('aria-controls="post%d"' % self.warned, button)
        self.assertIn('aria-label="Show post: spoilers"', button)
        self.assertNotIn('aria-describedby', button)
        self.assertIn('<span id="content-warning-text-%d" '
                      'data-testid="content-warning-text-%d">spoilers</span>'
                      % (self.warned, self.warned), html)

    def test_the_warning_in_the_button_name_is_escaped(self):
        tricky = self.make_post(self.bob, 'x', content_warning='<i>"hi"</i>')
        html = self.get_html(self.alice_client, '/explore')
        button = self.tag_of(html, 'show-post-%d' % tricky)
        self.assertIn(
            'aria-label="Show post: &lt;i&gt;&#34;hi&#34;&lt;/i&gt;"', button)
        self.assertNotIn('<i>"hi"</i>', html)

    def test_the_text_span_is_only_focusable_while_it_is_gated(self):
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('<span id="post%d" tabindex="-1">' % self.warned, html)
        span = re.search(r'<span id="post%d"[^>]*>' % self.warned, html)
        self.assertNotIn('aria-live', span.group(0))
        self.assertIn('<span id="post%d">nothing to hide here</span>'
                      % self.plain, html)
        self.set_user(self.alice, show_cw_always=True)
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('<span id="post%d">%s</span>' % (self.warned, SECRET),
                      html)
        self.assertNotIn('<span id="post%d" tabindex' % self.warned, html)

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

    def test_a_subscriber_only_post_card_has_no_event_card(self):
        event, starts = self.make_event(self.bob)
        locked = self.make_post(self.bob, 'for subscribers only',
                                event_id=event)
        html = self.get_html(self.alice_client, '/post/%d' % locked)
        self.assertIn('event-card-post-%d' % locked, html)
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            html = self.get_html(self.alice_client, '/post/%d' % locked)
        self.assertIn('Subscribe to see this post', html)
        self.assertNotIn('event-card-post-%d' % locked, html)
        self.assertNotIn('Rooftop meetup', html)
        self.assertNotIn(starts, html)

    def test_reveal_of_a_missing_or_oversize_id_is_404(self):
        for post_id in (999999, 2 ** 63, 0):
            self.assertEqual(
                self.alice_client.get(
                    '/posts/%d/reveal' % post_id).status_code, 404, post_id)

    def test_the_event_card_of_a_warned_post_waits_for_the_reveal(self):
        event, starts = self.make_event(self.bob)
        warned = self.make_post(self.bob, 'see you there',
                                content_warning='spoilers', event_id=event)
        for url in ('/explore', '/user/bob', '/post/%d' % warned):
            html = self.get_html(self.alice_client, url)
            self.assertIn('data-testid="show-post-%d"' % warned, html, url)
            self.assertNotIn('Rooftop meetup', html, url)
            self.assertNotIn('The roof', html, url)
            self.assertNotIn(starts, html, url)
            self.assertNotIn('event-card-post-%d' % warned, html, url)
        data = self.alice_client.get('/posts/%d/reveal' % warned).get_json()
        self.assertIn('data-testid="event-card-post-%d"' % warned,
                      data['event_html'])
        self.assertIn('Rooftop meetup', data['event_html'])
        self.assertIn('The roof', data['event_html'])
        self.assertIn(starts, data['event_html'])

    def test_a_viewer_who_turned_the_warnings_off_gets_the_event_card(self):
        event, starts = self.make_event(self.bob)
        warned = self.make_post(self.bob, 'see you there',
                                content_warning='spoilers', event_id=event)
        self.set_user(self.alice, show_cw_always=True)
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('data-testid="event-card-post-%d"' % warned, html)
        self.assertIn(starts, html)

    def test_a_post_without_an_event_reveals_an_empty_event_card(self):
        data = self.alice_client.get(
            '/posts/%d/reveal' % self.warned).get_json()
        self.assertEqual(data['event_html'], '')

    def test_the_tag_links_of_a_warned_post_wait_for_the_reveal(self):
        tagged = self.make_post(self.bob, TAGGED_SECRET,
                                content_warning='spoilers')
        for url in ('/explore', '/user/bob', '/post/%d' % tagged):
            html = self.get_html(self.alice_client, url)
            self.assertNotIn('data-testid="post-tags-%d"' % tagged, html, url)
            self.assertNotIn(TAGGED_SECRET, html, url)
        data = self.alice_client.get('/posts/%d/reveal' % tagged).get_json()
        self.assertEqual(data['body'], TAGGED_SECRET)
        self.assertIn('data-testid="post-tags-%d"' % tagged, data['tags_html'])
        self.assertIn('<a href="/tag/whodunit">#whodunit</a>',
                      data['tags_html'])

    def test_a_viewer_who_turned_the_warnings_off_gets_the_tag_links(self):
        tagged = self.make_post(self.bob, TAGGED_SECRET,
                                content_warning='spoilers')
        self.set_user(self.alice, show_cw_always=True)
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('data-testid="post-tags-%d"' % tagged, html)

    def test_the_tag_page_keeps_a_warned_post_back(self):
        tagged = self.make_post(self.bob, TAGGED_SECRET,
                                content_warning='spoilers', gif_url=GIF)
        html = self.get_html(self.alice_client, '/tag/whodunit')
        self.assertIn('data-testid="show-post-%d"' % tagged, html)
        self.assertNotIn(SECRET, html)
        self.assertNotIn(GIF, html)
        self.assertNotIn('data-testid="post-tags-%d"' % tagged, html)
        self.set_user(self.alice, show_cw_always=True)
        html = self.get_html(self.alice_client, '/tag/whodunit')
        self.assertIn(TAGGED_SECRET, html)

    def test_the_search_page_keeps_a_warned_post_back(self):
        tagged = self.make_post(self.bob, TAGGED_SECRET,
                                content_warning='spoilers', gif_url=GIF)
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.return_value = {
            'hits': {'total': {'value': 1},
                     'hits': [{'_id': str(tagged)}]}}
        html = self.get_html(self.alice_client, '/search?q=mystery')
        self.assertIn('data-testid="show-post-%d"' % tagged, html)
        self.assertNotIn(SECRET, html)
        self.assertNotIn(GIF, html)
        self.assertNotIn('data-testid="post-tags-%d"' % tagged, html)
        self.set_user(self.alice, show_cw_always=True)
        html = self.get_html(self.alice_client, '/search?q=mystery')
        self.assertIn(TAGGED_SECRET, html)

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


class PostExtScriptTests(unittest.TestCase):
    """static/post_ext.js has no JavaScript runner here, so what it does with
    the server's answers is read from its source, whitespace folded."""

    def setUp(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'app', 'static', 'post_ext.js')
        with open(path, encoding='utf-8') as source:
            self.source = ' '.join(source.read().split())

    def test_the_servers_own_words_are_shown_for_403_404_and_429_only(self):
        listed = re.search(r'POST_EXT_SHOWN_STATUSES = \[([^\]]*)\];',
                           self.source)
        self.assertEqual(
            sorted(int(code) for code in listed.group(1).split(',')),
            [403, 404, 429])

    def test_a_message_is_shown_for_the_reload_flag_or_a_listed_status(self):
        self.assertIn(
            "if (data && typeof data.error === 'string' "
            "&& (data.reload === true "
            "|| POST_EXT_SHOWN_STATUSES.includes(response.status))) "
            "{ fail(data.error); return; }", self.source)

    def test_the_message_is_read_from_a_failed_answer_before_it_is_refused(
            self):
        self.assertIn('const data = await response.json().catch(() => null);',
                      self.source)
        self.assertLess(
            self.source.index('fail(data.error)'),
            self.source.index("throw new Error('Translation request failed"))

    def test_any_other_failure_shows_the_generic_label(self):
        self.assertIn("} catch (failure) { "
                      "fail(container.dataset.labelUnavailable); }",
                      self.source)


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

    def test_without_a_key_there_is_no_translate_button(self):
        with mock.patch('app.gemini.gemini_enabled', return_value=False):
            html = self.get_html(self.alice_client, '/explore')
            self.assertNotIn('translate-post-%d' % self.foreign, html)
            self.assertNotIn('data-post-translate=', html)
            with self.app.app_context():
                post = db.session.get(Post, self.foreign)
                alice = db.session.get(User, self.alice)
                self.assertIsNone(translate_target(post, alice))
        html = self.get_html(self.alice_client, '/explore')
        self.assertIn('translate-post-%d' % self.foreign, html)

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
        with mock.patch('app.gemini.gemini_enabled', return_value=False):
            response = self.translate(self.alice_client, self.foreign)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {'error': UNAVAILABLE})
        self.assertEqual(self.count(PostTranslation), 0)
        self.assertEqual(self.count(UsageCounter), 0)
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

    def test_a_body_that_is_not_a_json_object_is_400(self):
        url = '/post/%d/translate' % self.foreign
        with fake_gemini() as call:
            for text in ('5', '"x"', '[]', 'null', '{', ''):
                response = self.alice_client.post(
                    url, data=text, content_type='application/json')
                self.assertEqual(response.status_code, 400, text)
                self.assertEqual(
                    response.get_json(),
                    {'error': 'Your request could not be completed.'}, text)
        self.assertEqual(call.call_count, 0)

    def test_a_language_or_token_that_is_not_text_is_400(self):
        with fake_gemini() as call:
            for body in ({'lang': 5}, {'lang': ['en']}, {'lang': {}},
                         {'lang': 'en', 'csrf_token': 5},
                         {'lang': 'en', 'csrf_token': {'a': 1}}):
                response = self.alice_client.post(
                    '/post/%d/translate' % self.foreign, json=body)
                self.assertEqual(response.status_code, 400, body)
        self.assertEqual(call.call_count, 0)

    def test_the_errors_the_page_shows_come_with_the_servers_words(self):
        missing = self.alice_client.post('/post/999999/translate',
                                         json={'lang': 'en'})
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.get_json(), {'error': 'Post not found.'})
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            locked = self.translate(self.alice_client, self.foreign)
        self.assertEqual(locked.status_code, 403)
        self.assertEqual(locked.get_json(),
                         {'error': 'Subscribe to see this post'})

    def test_no_button_for_a_subscriber_only_post(self):
        with self.app.app_context():
            post = db.session.get(Post, self.foreign)
            alice = db.session.get(User, self.alice)
            self.assertEqual(translate_target(post, alice), 'en')
            with mock.patch('app.creator.gating.locked_for',
                            return_value=True):
                self.assertIsNone(translate_target(post, alice))

    def test_a_locked_post_renders_a_card_with_no_translate_button(self):
        html = self.get_html(self.alice_client, '/post/%d' % self.foreign)
        self.assertIn('translate-post-%d' % self.foreign, html)
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            html = self.get_html(self.alice_client,
                                 '/post/%d' % self.foreign)
        self.assertIn('Subscribe to see this post', html)
        self.assertNotIn('hola mundo', html)
        self.assertNotIn('translate-post-%d' % self.foreign, html)
        self.assertNotIn('data-post-translate=', html)

    def test_the_button_check_asks_the_gate_without_building_the_card_view(
            self):
        with self.app.app_context():
            post = db.session.get(Post, self.foreign)
            alice = db.session.get(User, self.alice)
            with mock.patch('app.main.post_routes.post_view',
                            side_effect=AssertionError('post_view')) as view:
                self.assertEqual(translate_target(post, alice), 'en')
            view.assert_not_called()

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

    def test_a_hidden_subscriber_only_post_is_404_not_403(self):
        hidden = self.make_post(self.bob, 'taken down', language='es',
                                hidden=True)
        with mock.patch('app.creator.gating.locked_for', return_value=True), \
                fake_gemini() as call:
            for client in (self.alice_client, self.root_client):
                self.assertEqual(
                    self.translate(client, hidden).status_code, 404)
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

    def test_a_control_character_is_400_and_the_form_is_kept(self):
        response = self.edit(self.alice_client, self.post, 'ring\x07 ring')
        self.assertEqual(response.status_code, 400)
        self.assertIn('Text cannot contain control characters.',
                      response.get_data(as_text=True))
        self.assertEqual(self.get_post(self.post)['body'], 'first draft')

    def admin_warned(self, body='a body', warning='spoilers'):
        post = self.make_post(self.alice, body)
        response = self.root_client.post('/post/%d/warning' % post,
                                         data={'warning': warning})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.get_post(post)['content_warning'], warning)
        return post

    def rendered_form(self, client, post_id):
        """The warning fields of the edit page as a browser would send them
        back."""
        html = self.get_html(client, '/post/%d/edit' % post_id)
        return {name: self.input_of(html, name)[1]
                for name in ('content_warning', 'shown_warning')}

    def submit(self, client, post_id, fields, body):
        return client.post('/post/%d/edit' % post_id,
                           data=dict(fields, body=body))

    def count_audit(self, action, post_id):
        return self.count(AuditLog, AuditLog.action == action,
                          AuditLog.post_id == post_id)

    def test_an_admin_set_warning_is_read_only_with_a_sentence_saying_so(self):
        post = self.admin_warned()
        html = self.get_html(self.alice_client, '/post/%d/edit' % post)
        field, value = self.input_of(html, 'content_warning')
        self.assertEqual(value, 'spoilers')
        self.assertIn('readonly', field)
        self.assertIn('data-testid="edit-content-warning"', field)
        self.assertIn('aria-describedby="edit-content-warning-locked"', field)
        self.assertIsNotNone(self.tag_of(html, 'edit-content-warning-locked'))
        self.assertIn('An admin added this content warning, so it cannot be '
                      'changed or removed here.', html)
        self.assertEqual(self.input_of(html, 'shown_warning')[1], 'spoilers')

    def test_a_warning_the_author_wrote_stays_editable(self):
        mine = self.make_post(self.alice, 'a body', content_warning='mild')
        html = self.get_html(self.alice_client, '/post/%d/edit' % mine)
        field, value = self.input_of(html, 'content_warning')
        self.assertEqual(value, 'mild')
        self.assertNotIn('readonly', field)
        self.assertIsNone(self.tag_of(html, 'edit-content-warning-locked'))
        self.assertEqual(self.input_of(html, 'shown_warning')[1], 'mild')

    def test_a_warning_an_admin_wrote_on_their_own_post_is_theirs_to_edit(
            self):
        mine = self.make_post(self.root, 'a body')
        self.root_client.post('/post/%d/warning' % mine,
                              data={'warning': 'mine'})
        html = self.get_html(self.root_client, '/post/%d/edit' % mine)
        self.assertNotIn('readonly', self.input_of(html, 'content_warning')[0])

    def test_editing_the_body_keeps_an_admin_set_warning(self):
        post = self.admin_warned()
        fields = self.rendered_form(self.alice_client, post)
        response = self.submit(self.alice_client, post, fields, 'a new body')
        self.assertEqual(response.status_code, 302)
        saved = self.get_post(post)
        self.assertEqual(saved['body'], 'a new body')
        self.assertEqual(saved['content_warning'], 'spoilers')
        self.assertEqual(self.count_audit('post_edited', post), 1)
        self.assertEqual(self.count_audit('content_warning_removed', post), 0)

    def test_a_blank_field_cannot_remove_a_warning_an_admin_added_meanwhile(
            self):
        post = self.make_post(self.alice, 'a body')
        fields = self.rendered_form(self.alice_client, post)
        self.assertEqual(fields, {'content_warning': '', 'shown_warning': ''})
        self.root_client.post('/post/%d/warning' % post,
                              data={'warning': 'spoilers'})
        response = self.submit(self.alice_client, post, fields, 'a new body')
        self.assertEqual(response.status_code, 302)
        saved = self.get_post(post)
        self.assertEqual(saved['body'], 'a new body')
        self.assertEqual(saved['content_warning'], 'spoilers')
        self.assertEqual(self.count_audit('content_warning_removed', post), 0)
        history = self.get_html(self.bob_client,
                                '/post/%d/history?show=1' % post)
        self.assertIn('a body', history)

    def test_a_forged_form_cannot_change_or_remove_an_admin_set_warning(self):
        post = self.admin_warned()
        forged = (
            ('no shown_warning', {'content_warning': ''}),
            ('no warning fields', {}),
            ('shown the admin text, blank field',
             {'content_warning': '', 'shown_warning': 'spoilers'}),
            ('shown the admin text, other field',
             {'content_warning': 'x', 'shown_warning': 'spoilers'}),
            ('blank, blank', {'content_warning': '', 'shown_warning': ''}),
            ('other, other', {'content_warning': 'x', 'shown_warning': 'x'}))
        for name, fields in forged:
            with self.subTest(name):
                response = self.submit(self.alice_client, post, fields,
                                       'a body: ' + name)
                self.assertEqual(response.status_code, 302)
                saved = self.get_post(post)
                self.assertEqual(saved['body'], 'a body: ' + name)
                self.assertEqual(saved['content_warning'], 'spoilers')
        self.assertEqual(self.count_audit('content_warning_removed', post), 0)
        self.assertEqual(self.count_audit('content_warning_added', post), 1)

    def test_a_form_opened_before_the_admin_replaced_the_warning_keeps_theirs(
            self):
        post = self.make_post(self.alice, 'a body', content_warning='mild')
        fields = self.rendered_form(self.alice_client, post)
        self.root_client.post('/post/%d/warning' % post,
                              data={'warning': 'graphic'})
        self.submit(self.alice_client, post,
                    dict(fields, content_warning='tamed'), 'a new body')
        self.assertEqual(self.get_post(post)['content_warning'], 'graphic')
        self.assertEqual(self.count_audit('content_warning_removed', post), 0)

    def test_an_untouched_field_keeps_a_warning_an_admin_replaced_meanwhile(
            self):
        post = self.make_post(self.alice, 'a body', content_warning='mild')
        fields = self.rendered_form(self.alice_client, post)
        self.root_client.post('/post/%d/warning' % post,
                              data={'warning': 'graphic'})
        self.submit(self.alice_client, post, fields, 'a new body')
        self.assertEqual(self.get_post(post)['content_warning'], 'graphic')

    def test_an_untouched_field_keeps_a_warning_an_admin_removed_meanwhile(
            self):
        post = self.make_post(self.alice, 'a body', content_warning='mild')
        fields = self.rendered_form(self.alice_client, post)
        self.root_client.post('/post/%d/warning/remove' % post)
        self.submit(self.alice_client, post, fields, 'a new body')
        self.assertIsNone(self.get_post(post)['content_warning'])

    def test_a_warning_the_author_wrote_survives_an_edit_of_the_body_only(
            self):
        mine = self.make_post(self.alice, 'a body', content_warning='mild')
        fields = self.rendered_form(self.alice_client, mine)
        self.submit(self.alice_client, mine, fields, 'a new body')
        saved = self.get_post(mine)
        self.assertEqual(saved['body'], 'a new body')
        self.assertEqual(saved['content_warning'], 'mild')

    def test_a_changed_field_is_an_explicit_edit(self):
        mine = self.make_post(self.alice, 'a body', content_warning='mild')
        fields = self.rendered_form(self.alice_client, mine)
        self.submit(self.alice_client, mine,
                    dict(fields, content_warning='spicy'), 'a body')
        self.assertEqual(self.get_post(mine)['content_warning'], 'spicy')
        fields = self.rendered_form(self.alice_client, mine)
        self.submit(self.alice_client, mine,
                    dict(fields, content_warning=''), 'a body')
        self.assertIsNone(self.get_post(mine)['content_warning'])

    def test_a_body_only_edit_keeps_a_stored_warning_that_would_not_pass_now(
            self):
        for warning in ('two\nlines', 'bell\x07'):
            with self.subTest(warning=warning):
                mine = self.make_post(self.alice, 'a body',
                                      content_warning=warning)
                fields = self.rendered_form(self.alice_client, mine)
                response = self.submit(self.alice_client, mine, fields,
                                       'a new body')
                self.assertEqual(response.status_code, 302)
                saved = self.get_post(mine)
                self.assertEqual(saved['body'], 'a new body')
                self.assertEqual(saved['content_warning'], warning)
                self.assertEqual(
                    self.count_audit('content_warning_removed', mine), 0)
                self.assertEqual(
                    self.count_audit('content_warning_added', mine), 0)

    def browser_fields(self, client, post_id):
        """The warning fields as a browser sends them back: the text input
        has lost the line breaks of its value, the hidden field kept them,
        and the submission writes each one as CR LF."""
        fields = self.rendered_form(client, post_id)
        return {
            'content_warning': re.sub(
                r'[\r\n]', '', fields['content_warning']),
            'shown_warning': re.sub(
                r'\r\n|\r|\n', '\r\n', fields['shown_warning'])}

    def test_a_browser_dropping_line_breaks_from_the_field_leaves_the_warning(
            self):
        for warning in ('two\nlines', 'two\rlines', 'a\r\nb\nc'):
            with self.subTest(warning=warning):
                mine = self.make_post(self.alice, 'a body',
                                      content_warning=warning)
                fields = self.browser_fields(self.alice_client, mine)
                self.assertNotEqual(fields['content_warning'],
                                    fields['shown_warning'])
                response = self.submit(self.alice_client, mine, fields,
                                       'a new body')
                self.assertEqual(response.status_code, 302)
                saved = self.get_post(mine)
                self.assertEqual(saved['body'], 'a new body')
                self.assertEqual(saved['content_warning'], warning)
                self.assertEqual(
                    self.count_audit('content_warning_removed', mine), 0)
                self.assertEqual(
                    self.count_audit('content_warning_added', mine), 0)

    def test_a_changed_field_is_still_an_edit_after_the_browser_dropped_breaks(
            self):
        mine = self.make_post(self.alice, 'a body',
                              content_warning='two\nlines')
        fields = self.browser_fields(self.alice_client, mine)
        response = self.submit(
            self.alice_client, mine, dict(fields, content_warning='twolinez'),
            'a body')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.get_post(mine)['content_warning'], 'twolinez')
        again = self.make_post(self.alice, 'a body',
                               content_warning='two\nlines')
        fields = self.browser_fields(self.alice_client, again)
        self.submit(self.alice_client, again,
                    dict(fields, content_warning=''), 'a body')
        self.assertIsNone(self.get_post(again)['content_warning'])

    def test_a_warning_with_a_line_break_or_tab_is_400_and_the_form_is_kept(
            self):
        for warning in ('two\nlines', 'tab\there'):
            with self.subTest(warning=warning):
                response = self.edit(self.alice_client, self.post, 'fine',
                                     warning)
                self.assertEqual(response.status_code, 400)
                self.assertIn(
                    'A content warning cannot contain line breaks or tabs.',
                    response.get_data(as_text=True))
                saved = self.get_post(self.post)
                self.assertEqual(saved['body'], 'first draft')
                self.assertIsNone(saved['content_warning'])

    def test_an_untouched_blank_field_adds_no_warning(self):
        fields = self.rendered_form(self.alice_client, self.post)
        self.submit(self.alice_client, self.post, fields, 'second draft')
        saved = self.get_post(self.post)
        self.assertEqual(saved['body'], 'second draft')
        self.assertIsNone(saved['content_warning'])

    def test_a_form_with_the_admin_warning_back_on_a_400_stays_read_only(self):
        post = self.admin_warned()
        fields = self.rendered_form(self.alice_client, post)
        response = self.submit(self.alice_client, post, fields, '   ')
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('A post cannot be empty.', html)
        self.assertIn('readonly', self.input_of(html, 'content_warning')[0])
        self.assertEqual(self.get_post(post)['content_warning'], 'spoilers')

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
        self.assertIn('data-testid="history-show-all"', html)
        shown = self.get_html(self.bob_client,
                              '/post/%d/history?show=1' % warned)
        self.assertIn(SECRET, shown)
        self.assertIn('a calmer second version', shown)
        self.assertNotIn('data-testid="history-show-all"', shown)

    def test_a_warning_on_any_version_hides_every_version(self):
        warned = self.make_post(self.alice, SECRET, content_warning='spoilers')
        self.alice_client.post('/post/%d/edit' % warned, data={
            'body': 'a calmer second version', 'content_warning': ''})
        html = self.get_html(self.bob_client, '/post/%d/history' % warned)
        self.assertNotIn('a calmer second version', html)
        for number in (1, 2):
            self.assertIn('data-testid="history-hidden-%d-%d"'
                          % (warned, number), html)
            self.assertNotIn('data-testid="history-body-%d-%d"'
                             % (warned, number), html)

    def test_a_version_stored_before_an_admin_added_a_warning_is_hidden(self):
        post = self.make_post(self.alice, SECRET)
        self.alice_client.post('/post/%d/edit' % post, data={
            'body': 'a second version', 'content_warning': ''})
        self.root_client.post('/post/%d/warning' % post,
                              data={'warning': 'spoilers'})
        html = self.get_html(self.bob_client, '/post/%d/history' % post)
        self.assertNotIn(SECRET, html)
        self.assertNotIn('a second version', html)
        self.assertIn('data-testid="history-show-all"', html)
        self.assertIn('data-testid="history-warning-%d-2"' % post, html)
        shown = self.get_html(self.bob_client,
                              '/post/%d/history?show=1' % post)
        self.assertIn(SECRET, shown)
        self.assertIn('a second version', shown)
        self.set_user(self.bob, show_cw_always=True)
        always = self.get_html(self.bob_client, '/post/%d/history' % post)
        self.assertIn(SECRET, always)
        self.assertIn('a second version', always)

    def test_a_post_that_never_had_a_warning_shows_every_version(self):
        html = self.get_html(self.bob_client, '/post/%d/history' % self.post)
        self.assertNotIn('data-testid="history-show-all"', html)
        for body in ('version one', 'version two', 'version three'):
            self.assertIn(body, html)

    def test_a_viewer_who_turned_the_warnings_off_gets_every_version(self):
        warned = self.make_post(self.alice, SECRET, content_warning='spoilers')
        self.alice_client.post('/post/%d/edit' % warned, data={
            'body': 'a calmer second version', 'content_warning': ''})
        self.set_user(self.bob, show_cw_always=True)
        html = self.get_html(self.bob_client, '/post/%d/history' % warned)
        self.assertIn(SECRET, html)
        self.assertIn('a calmer second version', html)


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

    def test_a_person_who_never_chose_sees_no_language_picked(self):
        html = self.get_html(self.alice_client, '/settings')
        self.assertRegex(html, r'<option[^>]*selected[^>]*value=""'
                         r'|<option[^>]*value=""[^>]*selected')
        self.assertRegex(
            html, r'<option[^>]*value=""[^>]*>Same as the page language')
        for code in ('en', 'vi', 'es', 'fr', 'ja'):
            self.assertNotRegex(
                html, r'<option[^>]*selected[^>]*value="%s"'
                r'|<option[^>]*value="%s"[^>]*selected' % (code, code))

    def test_the_stored_language_is_what_the_form_shows(self):
        self.set_user(self.alice, preferred_language='vi')
        html = self.get_html(self.alice_client, '/settings')
        self.assertRegex(html, r'<option[^>]*selected[^>]*value="vi"'
                         r'|<option[^>]*value="vi"[^>]*selected')
        self.assertNotRegex(html, r'<option[^>]*selected[^>]*value=""'
                            r'|<option[^>]*value=""[^>]*selected')

    def test_a_page_in_another_language_does_not_pre_pick_one(self):
        response = self.alice_client.get(
            '/settings', headers={'Accept-Language': 'es'})
        html = response.get_data(as_text=True)
        self.assertRegex(html, r'<option[^>]*selected[^>]*value=""'
                         r'|<option[^>]*value=""[^>]*selected')

    def test_saving_only_the_switch_pins_no_language(self):
        self.assertEqual(self.save(language='', show_cw_always='y'
                                   ).status_code, 302)
        self.assertEqual(self.get_user(self.alice), {
            'preferred_language': None, 'show_cw_always': True})

    def test_a_save_without_a_language_leaves_the_stored_one(self):
        self.set_user(self.alice, preferred_language='fr')
        self.save(show_cw_always='y')
        self.assertEqual(self.get_user(self.alice), {
            'preferred_language': 'fr', 'show_cw_always': True})

    def test_a_blank_language_is_cleared_not_stored(self):
        for blank in (' ', '   '):
            with self.subTest(blank=repr(blank)):
                self.set_user(self.alice, preferred_language='fr')
                self.assertEqual(self.save(language=blank).status_code, 302)
                self.assertIsNone(
                    self.get_user(self.alice)['preferred_language'])

    def test_choosing_the_empty_option_clears_the_language(self):
        self.set_user(self.alice, preferred_language='fr')
        self.save(language='')
        self.assertIsNone(self.get_user(self.alice)['preferred_language'])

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


class CsrfTests(PostExtCase):
    """With CSRF protection on, each state-changing route of the pages needs
    the token of the signed-in session."""
    config = CsrfConfig

    def setUp(self):
        super().setUp()
        self.post = self.make_post(self.alice, 'first draft')
        self.foreign = self.make_post(self.bob, 'hola mundo', language='es')

    def token(self, client):
        return self.token_of(self.get_html(client, '/settings'))

    def test_translate_without_a_token_is_refused(self):
        url = '/post/%d/translate' % self.foreign
        with fake_gemini() as call:
            missing = self.alice_client.post(url, json={'lang': 'en'})
            wrong = self.alice_client.post(
                url, json={'lang': 'en', 'csrf_token': 'nope'})
        for response in (missing, wrong):
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json(), {
                'error': 'Reload the page and try again.', 'reload': True})
        self.assertEqual(call.call_count, 0)
        self.assertEqual(self.count(PostTranslation), 0)

    def test_translate_with_the_token_goes_through(self):
        with fake_gemini('hello world'):
            response = self.alice_client.post(
                '/post/%d/translate' % self.foreign,
                json={'lang': 'en',
                      'csrf_token': self.token(self.alice_client)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['text'], 'hello world')

    def test_the_translate_card_carries_the_token_the_script_sends(self):
        html = self.get_html(self.alice_client, '/explore')
        container = html[html.index(
            'data-post-translate="%d"' % self.foreign):]
        self.assertIn('name="csrf_token"', container.split('</span>')[0])

    def test_editing_without_a_token_is_refused(self):
        response = self.alice_client.post('/post/%d/edit' % self.post, data={
            'body': 'hijacked', 'content_warning': 'x'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('The CSRF token is missing.',
                      response.get_data(as_text=True))
        saved = self.get_post(self.post)
        self.assertEqual((saved['body'], saved['content_warning']),
                         ('first draft', None))
        self.assertEqual(self.count(PostEdit), 0)

    def test_editing_with_the_token_saves(self):
        html = self.get_html(self.alice_client, '/post/%d/edit' % self.post)
        response = self.alice_client.post('/post/%d/edit' % self.post, data={
            'body': 'second draft', 'content_warning': '',
            'csrf_token': self.token_of(html)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.get_post(self.post)['body'], 'second draft')

    def test_adding_a_warning_without_a_token_is_refused(self):
        response = self.root_client.post(
            '/post/%d/warning' % self.foreign, data={'warning': 'spoilers'})
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.get_post(self.foreign)['content_warning'])
        self.assertEqual(self.count(Notice), 0)
        self.assertEqual(
            self.count(AuditLog, AuditLog.post_id == self.foreign), 0)
        self.assertIn('Your change could not be saved.',
                      self.get_html(self.root_client, '/settings'))

    def test_removing_a_warning_without_a_token_is_refused(self):
        warned = self.make_post(self.bob, 'a post', content_warning='x')
        response = self.root_client.post('/post/%d/warning/remove' % warned)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.get_post(warned)['content_warning'], 'x')
        self.assertEqual(self.count(Notice), 0)

    def test_the_warning_controls_with_the_token_work(self):
        token = self.token(self.root_client)
        self.root_client.post('/post/%d/warning' % self.foreign,
                              data={'warning': 'spoilers',
                                    'csrf_token': token})
        self.assertEqual(self.get_post(self.foreign)['content_warning'],
                         'spoilers')
        self.root_client.post('/post/%d/warning/remove' % self.foreign,
                              data={'csrf_token': token})
        self.assertIsNone(self.get_post(self.foreign)['content_warning'])

    def test_the_language_settings_without_a_token_are_refused(self):
        response = self.alice_client.post(
            '/settings/language', data={'language': 'ja',
                                        'show_cw_always': 'y'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.get_user(self.alice), {
            'preferred_language': None, 'show_cw_always': False})
        self.assertIn('Your settings could not be saved.',
                      self.get_html(self.alice_client, '/settings'))

    def test_the_language_settings_with_the_token_are_saved(self):
        self.alice_client.post('/settings/language', data={
            'language': 'ja', 'show_cw_always': 'y',
            'csrf_token': self.token(self.alice_client)})
        self.assertEqual(self.get_user(self.alice), {
            'preferred_language': 'ja', 'show_cw_always': True})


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
        with mock.patch('app.gemini.gemini_enabled', return_value=False):
            response = self.client.get(self.url(), headers=self.auth('alice'))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {'error': UNAVAILABLE})
        self.assertEqual(self.count(PostTranslation), 0)
        self.assertEqual(self.count(UsageCounter), 0)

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

    def test_a_hidden_subscriber_only_post_is_404_not_403(self):
        hidden = self.make_post(self.bob, 'gone', language='es', hidden=True)
        with mock.patch('app.creator.gating.locked_for', return_value=True), \
                fake_gemini() as call:
            for name in ('alice', 'root'):
                response = self.client.get(
                    self.url(hidden), headers=self.auth(name))
                self.assertEqual(response.status_code, 404, name)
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

    def test_leaving_the_warning_out_keeps_one_the_author_wrote(self):
        warned = self.make_post(self.alice, 'a body', content_warning='mild')
        for json in ({'body': 'a new body'},
                     {'body': 'another body', 'content_warning': None}):
            response = self.put('alice', warned, **json)
            self.assertEqual(response.status_code, 200, json)
            self.assertEqual(response.get_json()['content_warning'], 'mild')
        self.assertEqual(self.get_post(warned)['body'], 'another body')
        self.assertEqual(self.count(
            AuditLog, AuditLog.post_id == warned,
            AuditLog.action.in_(('content_warning_added',
                                 'content_warning_removed'))), 0)

    def test_a_blank_warning_removes_one_the_author_wrote(self):
        warned = self.make_post(self.alice, 'a body', content_warning='mild')
        data = self.put('alice', warned, body='a body',
                        content_warning='').get_json()
        self.assertIsNone(data['content_warning'])

    def admin_warned(self):
        post = self.make_post(self.alice, 'a body')
        self.root_client.post('/post/%d/warning' % post,
                              data={'warning': 'spoilers'})
        self.assertEqual(self.get_post(post)['content_warning'], 'spoilers')
        return post

    def test_an_edit_that_leaves_the_warning_out_keeps_one_an_admin_set(self):
        post = self.admin_warned()
        for json in ({'body': 'a new body'},
                     {'body': 'another body', 'content_warning': None}):
            response = self.put('alice', post, **json)
            self.assertEqual(response.status_code, 200, json)
            self.assertEqual(response.get_json()['content_warning'],
                             'spoilers')
        self.assertEqual(self.get_post(post)['body'], 'another body')
        self.assertEqual(self.count(
            AuditLog, AuditLog.action == 'content_warning_removed'), 0)

    def audit_of_the_author(self, post):
        return self.count(
            AuditLog, AuditLog.post_id == post,
            AuditLog.actor_id == self.alice,
            AuditLog.action.in_(('content_warning_added',
                                 'content_warning_removed')))

    def test_a_blank_warning_cannot_remove_one_an_admin_set(self):
        post = self.admin_warned()
        for blank in ('', '   '):
            response = self.put('alice', post, body='a body %s' % len(blank),
                                content_warning=blank)
            self.assertEqual(response.status_code, 200, blank)
            self.assertEqual(response.get_json()['content_warning'],
                             'spoilers')
        saved = self.get_post(post)
        self.assertEqual(saved['content_warning'], 'spoilers')
        self.assertEqual(saved['body'], 'a body 3')
        self.assertEqual(self.audit_of_the_author(post), 0)

    def test_a_new_warning_cannot_replace_one_an_admin_set(self):
        post = self.admin_warned()
        for warning in ('mine', 'w' * 61):
            response = self.put('alice', post, body='a new body',
                                content_warning=warning)
            self.assertEqual(response.status_code, 200, warning)
            self.assertEqual(response.get_json()['content_warning'],
                             'spoilers')
        self.assertEqual(self.get_post(post)['content_warning'], 'spoilers')
        self.assertEqual(self.audit_of_the_author(post), 0)

    def test_the_web_page_and_the_api_answer_the_same_for_an_admin_warning(
            self):
        post = self.admin_warned()
        page = self.alice_client.post('/post/%d/edit' % post, data={
            'body': 'from the page', 'content_warning': ''})
        self.assertEqual(page.status_code, 302)
        self.assertEqual(self.get_post(post)['content_warning'], 'spoilers')
        response = self.put('alice', post, body='from the api',
                            content_warning='')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.get_post(post)['content_warning'], 'spoilers')
        self.assertEqual(self.get_post(post)['body'], 'from the api')

    def test_a_warning_set_after_the_admin_removed_theirs_is_the_authors(self):
        post = self.admin_warned()
        self.root_client.post('/post/%d/warning/remove' % post)
        self.assertIsNone(self.get_post(post)['content_warning'])
        response = self.put('alice', post, body='a body',
                            content_warning='mine')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['content_warning'], 'mine')
        self.assertEqual(self.audit_of_the_author(post), 1)
        html = self.get_html(self.alice_client, '/post/%d/edit' % post)
        field, value = self.input_of(html, 'content_warning')
        self.assertEqual(value, 'mine')
        self.assertNotIn('readonly', field)
        self.assertIsNone(self.tag_of(html, 'edit-content-warning-locked'))
        data = self.put('alice', post, body='another body').get_json()
        self.assertEqual(data['content_warning'], 'mine')
        data = self.put('alice', post, body='another body',
                        content_warning='').get_json()
        self.assertIsNone(data['content_warning'])

    def test_a_lone_surrogate_is_400_not_a_server_error(self):
        warned = self.make_post(self.alice, 'a body', content_warning='mild')
        for json in ({'body': 'broken \ud800 text'},
                     {'body': 'fine', 'content_warning': 'broken \udfff'}):
            response = self.put('alice', warned, **json)
            self.assertEqual(response.status_code, 400, json)
            self.assertEqual(response.get_json(),
                             {'error': 'Text must be valid Unicode.'})
        saved = self.get_post(warned)
        self.assertEqual((saved['body'], saved['content_warning']),
                         ('a body', 'mild'))
        self.assertEqual(self.count(PostEdit), 0)
        self.assertEqual(
            self.put('alice', warned, body='still works').status_code, 200)

    def test_a_control_character_is_400(self):
        for json in ({'body': 'ring\x07 ring'}, {'body': 'esc\x1b[0m'},
                     {'body': 'fine', 'content_warning': 'tab\x7f'},
                     {'body': 'fine', 'content_warning': 'c1\x85'}):
            response = self.put('alice', **json)
            self.assertEqual(response.status_code, 400, json)
            self.assertEqual(response.get_json(),
                             {'error': 'Text cannot contain control '
                                       'characters.'})
        self.assertEqual(self.get_post(self.post)['body'], 'first draft')

    def test_a_null_character_is_still_400(self):
        response = self.put('alice', body='nul\x00 here')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(),
                         {'error': 'Text cannot contain a null character.'})

    def test_line_breaks_and_tabs_are_kept(self):
        data = self.put('alice', body='one\ntwo\r\n\tthree').get_json()
        self.assertEqual(data['body'], 'one\ntwo\r\n\tthree')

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


class SubscriberOnlyPostTests(PostExtCase):
    """The page, the reveal, the history and the API of a post limited to a
    tier, through the real gating: bob wrote it, carol subscribes to its tier,
    and alice and the admin do not. Whoever may not read it gets the
    placeholder or a 404 and nothing the post holds, its content warning
    included."""

    TEXT = 'for subscribers only'
    WARNING = 'quokka-warning'

    def setUp(self):
        super().setUp()
        self.carol = self.make_user('carol')
        self.carol_client = self.sign_in('carol')
        self.client = self.app.test_client()
        event, self.starts = self.make_event(self.bob)
        self.tier = self.make_tier(self.bob)
        self.locked = self.make_post(
            self.bob, self.TEXT, content_warning=self.WARNING, event_id=event,
            required_tier_id=self.tier)
        self.subscribe(self.carol, self.bob, self.tier)
        self.secrets = (self.TEXT, self.WARNING, 'Rooftop meetup', 'The roof',
                        self.starts)

    def auth(self, user_id):
        with self.app.app_context():
            token = db.session.get(User, user_id).get_token()
            db.session.commit()
        return {'Authorization': 'Bearer ' + token}

    def assert_holds_no_secret(self, text, where):
        for secret in self.secrets:
            self.assertNotIn(secret, text, where)

    def test_a_stranger_gets_the_placeholder_and_nothing_of_the_post(self):
        for client in (self.alice_client, self.root_client):
            for url in ('/post/%d' % self.locked, '/user/bob', '/explore'):
                html = self.get_html(client, url)
                self.assertIn('Subscribe to see this post', html, url)
                self.assert_holds_no_secret(html, url)
                for testid in ('show-post', 'content-warning',
                               'remove-warning', 'warning-controls',
                               'translate-post'):
                    self.assertNotIn(
                        'data-testid="%s-%d"' % (testid, self.locked), html,
                        url)

    def test_a_stranger_who_turned_the_warnings_off_still_sees_nothing(self):
        self.set_user(self.alice, show_cw_always=True)
        for url in ('/post/%d' % self.locked, '/user/bob', '/explore'):
            html = self.get_html(self.alice_client, url)
            self.assertIn('Subscribe to see this post', html, url)
            self.assert_holds_no_secret(html, url)
            self.assertNotIn('data-testid="content-warning-%d"' % self.locked,
                             html, url)
        response = self.alice_client.get('/posts/%d/reveal' % self.locked)
        self.assertEqual(response.status_code, 404)
        self.assert_holds_no_secret(response.get_data(as_text=True), 'reveal')

    def test_a_subscriber_who_turned_the_warnings_off_gets_the_text(self):
        self.set_user(self.carol, show_cw_always=True)
        html = self.get_html(self.carol_client, '/post/%d' % self.locked)
        self.assertNotIn('Subscribe to see this post', html)
        self.assertIn(self.TEXT, html)
        self.assertIn(self.WARNING, html)

    def test_a_subscriber_gets_the_content_warning_gate_not_the_placeholder(
            self):
        html = self.get_html(self.carol_client, '/post/%d' % self.locked)
        self.assertNotIn('Subscribe to see this post', html)
        self.assertIn(self.WARNING, html)
        self.assertIn('data-testid="show-post-%d"' % self.locked, html)
        self.assertNotIn(self.TEXT, html)

    def test_reveal_is_a_404_for_a_stranger_with_nothing_of_the_post(self):
        for client in (self.alice_client, self.root_client):
            response = client.get('/posts/%d/reveal' % self.locked)
            self.assertEqual(response.status_code, 404)
            self.assert_holds_no_secret(response.get_data(as_text=True),
                                        'reveal')

    def test_reveal_answers_the_author_and_a_subscriber(self):
        for client in (self.bob_client, self.carol_client):
            response = client.get('/posts/%d/reveal' % self.locked)
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertEqual(data['body'], self.TEXT)
            self.assertIn('Rooftop meetup', data['event_html'])

    def test_a_subscription_opens_the_reveal_for_that_viewer_only(self):
        self.assertEqual(
            self.alice_client.get(
                '/posts/%d/reveal' % self.locked).status_code, 404)
        self.subscribe(self.alice, self.bob, self.tier)
        self.assertEqual(
            self.alice_client.get(
                '/posts/%d/reveal' % self.locked).status_code, 200)
        self.assertEqual(
            self.root_client.get(
                '/posts/%d/reveal' % self.locked).status_code, 404)

    def test_the_history_page_is_a_404_for_a_stranger_never_the_text(self):
        for client in (self.alice_client, self.root_client):
            for query in ('', '?show=1'):
                response = client.get(
                    '/post/%d/history%s' % (self.locked, query))
                self.assertEqual(response.status_code, 404, query)
                self.assert_holds_no_secret(response.get_data(as_text=True),
                                            'history' + query)

    def test_the_history_page_is_open_to_the_author_and_a_subscriber(self):
        for client in (self.bob_client, self.carol_client):
            html = self.get_html(
                client, '/post/%d/history?show=1' % self.locked)
            self.assertIn(self.TEXT, html)
            self.assertIn(self.WARNING, html)

    def test_the_history_api_is_a_404_for_a_stranger_never_the_text(self):
        for user in (self.alice, self.root):
            response = self.client.get(
                '/api/posts/%d/history' % self.locked,
                headers=self.auth(user))
            self.assertEqual(response.status_code, 404)
            self.assert_holds_no_secret(response.get_data(as_text=True),
                                        'history api')

    def test_the_history_api_is_open_to_the_author_and_a_subscriber(self):
        for user in (self.bob, self.carol):
            response = self.client.get(
                '/api/posts/%d/history' % self.locked,
                headers=self.auth(user))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                [item['body'] for item in response.get_json()['items']],
                [self.TEXT])

    def test_the_translate_route_still_refuses_a_stranger(self):
        with fake_gemini() as call:
            response = self.alice_client.post(
                '/post/%d/translate' % self.locked, json={'lang': 'es'})
        self.assertEqual(response.status_code, 403)
        self.assert_holds_no_secret(response.get_data(as_text=True),
                                    'translate')
        self.assertEqual(call.call_count, 0)

    def test_a_bookmark_of_a_locked_post_carries_no_content_warning(self):
        with self.app.app_context():
            db.session.add_all([
                Bookmark(user_id=self.alice, post_id=self.locked),
                Bookmark(user_id=self.carol, post_id=self.locked)])
            db.session.commit()
        stranger = self.client.get('/api/users/%d/bookmarks' % self.alice,
                                   headers=self.auth(self.alice))
        self.assertEqual(stranger.status_code, 200)
        self.assert_holds_no_secret(stranger.get_data(as_text=True),
                                    'bookmarks')
        self.assertIsNone(
            stranger.get_json()['items'][0]['post']['content_warning'])
        reader = self.client.get('/api/users/%d/bookmarks' % self.carol,
                                 headers=self.auth(self.carol))
        self.assertEqual(
            reader.get_json()['items'][0]['post']['content_warning'],
            self.WARNING)


class SponsoredPostEditTests(ApiCase):
    """A sponsored post is the text the brand approved and paid for, so
    edit_post refuses it with a 409: the page and the API go through it, and
    the card offers no Edit link."""

    MESSAGE = 'A sponsored post cannot be edited.'

    def setUp(self):
        super().setUp()
        self.sponsored = self.make_sponsored_post(self.alice)
        self.own = self.make_post(self.alice, 'my own words')

    def test_the_card_offers_edit_on_a_normal_post_only(self):
        html = self.get_html(self.alice_client, '/user/alice')
        self.assertIn('id="post%d"' % self.sponsored, html)
        self.assertIn('data-testid="edit-post-%d"' % self.own, html)
        self.assertNotIn('data-testid="edit-post-%d"' % self.sponsored, html)

    def test_the_edit_page_says_so_and_shows_no_form(self):
        response = self.alice_client.get('/post/%d/edit' % self.sponsored)
        self.assertEqual(response.status_code, 409)
        html = response.get_data(as_text=True)
        self.assertIn(self.MESSAGE, html)
        self.assertNotIn('data-testid="edit-body"', html)

    def test_saving_the_edit_page_is_a_409_and_changes_nothing(self):
        response = self.alice_client.post(
            '/post/%d/edit' % self.sponsored,
            data={'body': 'rewritten', 'content_warning': ''})
        self.assertEqual(response.status_code, 409)
        self.assertIn(self.MESSAGE, response.get_data(as_text=True))
        stored = self.get_post(self.sponsored)
        self.assertEqual(stored['body'], 'sponsored words')
        self.assertIsNone(stored['edited_at'])

    def test_the_api_is_a_409_and_changes_nothing(self):
        response = self.client.put(
            '/api/posts/%d' % self.sponsored, json={'body': 'rewritten'},
            headers=self.auth('alice'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(), {'error': self.MESSAGE})
        self.assertEqual(self.get_post(self.sponsored)['body'],
                         'sponsored words')


if __name__ == '__main__':
    unittest.main(verbosity=2)
