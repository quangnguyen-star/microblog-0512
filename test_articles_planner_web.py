#!/usr/bin/env python
import html as htmllib
import json
import os
import re
import shutil
import subprocess
import unittest
from datetime import datetime
from unittest import mock
from flask import url_for
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from werkzeug.routing import BuildError
from app import create_app, db
from app.articles import ArticleError, analytics as stats, planner, service
from app.main import plan_routes
from app.main.article_public_routes import SHARED_CACHE, VIEWER_CACHE
from app.models import (
    Article, ArticleCtaClick, ArticleRead, ArticleView, AuthorCadence,
    ContentPlan, CtaDomain, User)
from config import Config

FAKE_KEY = 'test-gemini-key'
POST_TARGET = 'app.gemini.requests.post'
RESET_NOW = 'app.creator.helper.utcnow'
FAILED = "Couldn't make a plan, try again"
OFF = 'The content planner is not available right now.'
BRIEF = 'Founders who want to write weekly and grow an audience'
CTA_URL = 'https://example.com/buy'
CONTROLS = ('\x01', '\x07', '\x0b', '\x0c', '\r', '\x1b', '\x1f', '\x7f',
            '\x80', '\x85', '\x9f')
CONTROLS_REFUSED = 'Remove the control characters.'
SCHEDULE_REFUSED = ('Its time is in the past, its text is blank or its '
                    'call-to-action link is not on the allowed list.')
LOGIN = '/auth/login'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'
    PUBLIC_BASE_URL = 'https://blog.example.com'


class NoKeyConfig(TestConfig):
    GEMINI_API_KEY = None


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


def answer(text):
    return {'candidates': [{'content': {'parts': [{'text': text}]}}],
            'usageMetadata': {'promptTokenCount': 11,
                              'candidatesTokenCount': 7}}


def upstream(status_code=200, payload=None):
    response = mock.Mock(status_code=status_code)
    response.json.return_value = payload
    return response


def serving(*responses):
    return mock.patch(POST_TARGET, side_effect=list(responses))


def idea(n=1, **changes):
    value = {
        'title': 'Idea %d' % n,
        'angle': 'Why idea %d is worth reading.' % n,
        'target_keyword': 'keyword %d' % n,
        'outline': ['Intro', 'Body', 'Wrap up'],
        'suggested_tags': ['writing', 'tips'],
    }
    value.update(changes)
    return value


def plan_answer(count=5):
    text = json.dumps({'ideas': [idea(n) for n in range(1, count + 1)]})
    return upstream(200, answer(text))


def text_of(response):
    return htmllib.unescape(response.get_data(as_text=True))


def cell(page, testid):
    """The text of the element with `testid`."""
    found = re.search(r'data-testid="%s"[^>]*>\s*([^<]*?)\s*<' % testid, page)
    return found.group(1) if found else None


def item(page, testid):
    """The text of the <li> with `testid`, its tags dropped and its spaces
    squeezed."""
    found = re.search(
        r'<li[^>]*data-testid="%s"[^>]*>(.*?)</li>' % testid, page, re.S)
    if not found:
        return None
    return ' '.join(re.sub(r'<[^>]+>', '', found.group(1)).split())


def visitor(number=1):
    return {'ip': '203.0.113.%d' % number, 'user_agent': 'Mozilla/5.0 test'}


class WebTestCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
            db.session.add(CtaDomain(domain='example.com'))
            db.session.commit()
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

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post(LOGIN, data={'username': username,
                                            'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def make_article(self, author_id, title='My article', url=CTA_URL,
                     publish=True):
        """(id, slug, cta token) of a new article, published by default,
        with a call to action when `url` is given."""
        with self.app.app_context():
            author = db.session.get(User, author_id)
            cta = {'label': 'Buy it', 'url': url} if url else None
            article = service.create_article(
                author, title=title, body_md='Some words.', cta=cta)
            if publish:
                article = service.publish_article(author, article)
            return article.id, article.slug, article.cta_token

    def count(self, model, *where):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model).where(*where))

    def insert_plan(self, user_id, count=5):
        """A plan row of open ideas, made without asking Gemini."""
        ideas = [dict(idea(n), n=n, state='open', article_id=None)
                 for n in range(1, count + 1)]
        with self.app.app_context():
            plan = ContentPlan(
                user_id=user_id, brief=BRIEF, status=planner.STATUS,
                ideas_json=json.dumps(ideas), prompt_version='p1')
            db.session.add(plan)
            db.session.commit()
            return plan.id

    def ideas_of(self, plan_id):
        with self.app.app_context():
            return planner.load_ideas(db.session.get(ContentPlan, plan_id))

    def status_of(self, plan_id):
        with self.app.app_context():
            return db.session.get(ContentPlan, plan_id).status

    def articles(self, author_id):
        with self.app.app_context():
            rows = db.session.scalars(
                sa.select(Article).where(Article.author_id == author_id)
                .order_by(Article.id)).all()
            return [{'id': row.id, 'title': row.title, 'status': row.status,
                     'body_md': row.body_md,
                     'scheduled_for': row.scheduled_for} for row in rows]

    def count_views(self, article_id):
        return self.count(ArticleView, ArticleView.article_id == article_id)

    def count_reads(self, article_id):
        return self.count(ArticleRead, ArticleRead.article_id == article_id)

    def count_clicks(self, article_id):
        return self.count(ArticleCtaClick,
                          ArticleCtaClick.article_id == article_id)


class PlanWebCase(WebTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.sign_in('alice')
        self.other = self.sign_in('bob')

    def ask(self, brief=BRIEF, client=None, follow=False):
        return (client or self.client).post(
            '/plan', data={'brief': brief}, follow_redirects=follow)

    def made_plan(self, count=5):
        """The id of a plan Gemini made for alice, through the page."""
        with serving(plan_answer(count)):
            response = self.ask()
        self.assertEqual(response.status_code, 302)
        return int(response.headers['Location'].rsplit('/', 1)[1])

    def cadence(self, per_week=2, weekdays=(1, 3), client=None):
        response = (client or self.client).post(
            '/plan/cadence', data={'per_week': str(per_week),
                                   'weekdays': [str(d) for d in weekdays]},
            follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return text_of(response)

    def act(self, plan_id, n, action, client=None):
        return (client or self.client).post(
            '/plan/%d/ideas/%d/%s' % (plan_id, n, action),
            follow_redirects=True)


class PlanPageTests(PlanWebCase):
    def test_the_page_needs_a_signed_in_user(self):
        client = self.app.test_client()
        for method, url in (('get', '/plan'), ('post', '/plan'),
                            ('get', '/plan/1'), ('post', '/plan/cadence'),
                            ('post', '/plan/1/schedule'),
                            ('post', '/plan/1/ideas/1/keep'),
                            ('get', '/plan/1/ideas/1/edit')):
            response = getattr(client, method)(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn(LOGIN, response.headers['Location'], url)

    def test_the_form_has_a_working_state_and_waits_longer_than_the_server(
            self):
        page = text_of(self.client.get('/plan'))
        self.assertIn('data-testid="plan-brief"', page)
        self.assertIn('data-testid="plan-submit"', page)
        self.assertRegex(page, r'id="plan-working"[^>]*\shidden')
        self.assertIn('Making your plan. This can take up to a minute.', page)
        self.assertIn('content_plan.js', page)
        self.assertIn('data-timeout-ms="%d"' % plan_routes.PLAN_TIMEOUT_MS,
                      page)
        self.assertGreater(plan_routes.PLAN_TIMEOUT_MS, 60 * 1000)
        self.assertIn(FAILED, page)
        self.assertNotIn('data-testid="plan-unavailable"', page)

    def test_the_page_sends_no_request_while_it_settles(self):
        page = text_of(self.client.get('/plan'))
        self.assertIn('const FIRST_POLL_MS = 30000;', page)
        self.assertIn('setTimeout(poll, FIRST_POLL_MS);', page)
        self.assertNotIn('setInterval(async', page)

    def test_a_listed_plan_shows_its_time_without_a_script(self):
        plan_id = self.made_plan()
        page = text_of(self.client.get('/plan'))
        self.assertRegex(
            cell(page, 'plan-time-%d' % plan_id),
            r'^\d{4}-\d\d-\d\d \d\d:\d\d UTC$')
        self.assertRegex(
            page, r'<time [^>]*datetime="\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"')
        self.assertNotIn('data-timestamp=', page)

    def test_a_new_user_sees_an_empty_state_and_no_slots(self):
        page = text_of(self.client.get('/plan'))
        self.assertIn('data-testid="plan-empty"', page)
        self.assertIn('data-testid="cadence-unset"', page)

    def test_a_plan_is_made_and_its_ideas_are_listed(self):
        with serving(plan_answer(6)) as post:
            response = self.ask()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(response.status_code, 302)
        location = response.headers['Location']
        plan_id = int(location.rsplit('/', 1)[1])
        self.assertTrue(location.endswith('/plan/%d' % plan_id))
        page = text_of(self.client.get(location))
        self.assertIn(BRIEF, page)
        for n in range(1, 7):
            self.assertIn('data-testid="idea-%d-%d"' % (plan_id, n), page)
            self.assertEqual(
                cell(page, 'idea-title-%d-%d' % (plan_id, n)), 'Idea %d' % n)
            self.assertEqual(
                cell(page, 'idea-state-%d-%d' % (plan_id, n)), 'Open')
        self.assertNotIn('data-testid="idea-%d-7"' % plan_id, page)
        listing = text_of(self.client.get('/plan'))
        self.assertIn('data-testid="plan-link-%d"' % plan_id, listing)

    def test_a_blank_or_long_brief_is_a_400_and_never_reaches_gemini(self):
        with serving() as post:
            for brief, message in (
                    ('   ', 'Describe your audience and your goal.'),
                    ('x' * 501, 'The brief can be at most 500 characters.')):
                response = self.ask(brief)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, text_of(response))
            self.assertEqual(post.call_count, 0)
        self.assertEqual(self.count(ContentPlan), 0)

    def test_the_brief_stays_in_the_form_after_a_refusal(self):
        with serving(upstream(500)):
            response = self.ask('Writers who ship <b>every</b> week')
        self.assertEqual(response.status_code, 503)
        page = response.get_data(as_text=True)
        self.assertIn('Writers who ship &lt;b&gt;every&lt;/b&gt; week', page)
        self.assertNotIn('<b>every</b>', page)

    def test_a_line_break_counts_as_one_character_of_the_brief(self):
        brief = 'abcd\r\n' * 100
        self.assertGreater(len(brief), planner.BRIEF_MAX)
        with serving(plan_answer()):
            response = self.ask(brief)
        self.assertEqual(response.status_code, 302)

    def test_a_failed_call_says_so_and_saves_nothing(self):
        with serving(upstream(500)):
            response = self.ask()
        self.assertEqual(response.status_code, 503)
        page = text_of(response)
        self.assertEqual(cell(page, 'plan-error'), FAILED)
        self.assertNotRegex(page, r'data-testid="plan-error"[^>]*\shidden')
        self.assertEqual(self.count(ContentPlan), 0)

    def test_an_answer_of_the_wrong_shape_is_never_saved(self):
        with serving(plan_answer(2), plan_answer(2)) as post:
            response = self.ask()
        self.assertEqual(post.call_count, 2)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(cell(text_of(response), 'plan-error'), FAILED)
        self.assertEqual(self.count(ContentPlan), 0)

    def test_the_sixth_plan_of_a_day_is_a_429_that_never_reaches_gemini(self):
        with serving(*[plan_answer() for _ in range(5)]) as post:
            for _ in range(5):
                self.assertEqual(self.ask().status_code, 302)
            response = self.ask()
        self.assertEqual(post.call_count, 5)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            cell(text_of(response), 'plan-error'),
            'You can ask for 5 plans a day. Try again tomorrow.')
        self.assertEqual(self.count(ContentPlan), 5)
        with serving(plan_answer()):
            self.assertEqual(self.ask(client=self.other).status_code, 302)

    def test_the_429_says_when_the_day_rolls_over(self):
        with serving(*[plan_answer() for _ in range(5)]):
            for _ in range(5):
                self.assertEqual(self.ask().status_code, 302)
            with mock.patch(RESET_NOW,
                            return_value=datetime(2026, 12, 7, 22, 30, 15)):
                response = self.ask()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['Retry-After'], '5385')

    def test_other_refusals_have_no_retry_after(self):
        with serving(upstream(500)):
            for brief in ('   ', BRIEF):
                response = self.ask(brief)
                self.assertIn(response.status_code, (400, 503))
                self.assertNotIn('Retry-After', response.headers)

    def test_a_control_character_in_the_brief_never_reaches_gemini(self):
        with serving() as post:
            for brief in ('a\x07b', 'a\x1bb', 'a\x7fb', 'a\x85b'):
                response = self.ask(brief)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(cell(text_of(response), 'plan-error'),
                                 CONTROLS_REFUSED)
            self.assertEqual(post.call_count, 0)
        self.assertEqual(self.count(ContentPlan), 0)

    def test_an_answer_with_a_control_character_is_never_saved(self):
        text = json.dumps(
            {'ideas': [idea(n, angle='a bell \x07') for n in range(1, 6)]})
        with serving(upstream(200, answer(text)),
                     upstream(200, answer(text))) as post:
            response = self.ask()
        self.assertEqual(post.call_count, 2)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(cell(text_of(response), 'plan-error'), FAILED)
        self.assertEqual(self.count(ContentPlan), 0)

    def test_a_line_break_in_the_answer_is_no_reason_to_refuse_it(self):
        text = json.dumps({'ideas': [
            idea(n, title='Idea %d\r\nof five' % n,
                 angle='First.\r\nSecond.\x0bThird.',
                 target_keyword='key\r\nword',
                 outline=['Intro\r\n', 'Body\r\nmore', 'Wrap up\x0c'])
            for n in range(1, 6)]})
        with serving(upstream(200, answer(text))) as post:
            response = self.ask()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(response.status_code, 302)
        plan_id = int(response.headers['Location'].rsplit('/', 1)[1])
        first = self.ideas_of(plan_id)[0]
        self.assertEqual(first['title'], 'Idea 1 of five')
        self.assertEqual(first['angle'], 'First. Second. Third.')
        self.assertEqual(first['target_keyword'], 'key word')
        self.assertEqual(first['outline'], ['Intro', 'Body more', 'Wrap up'])

    def test_only_the_author_can_open_a_plan(self):
        plan_id = self.made_plan()
        for url in ('/plan/%d' % plan_id, '/plan/%d/ideas/1/edit' % plan_id,
                    '/plan/999999', '/plan/%d' % 2 ** 63, '/plan/0'):
            self.assertEqual(self.other.get(url).status_code, 404, url)
        self.assertEqual(self.client.get('/plan/%d' % plan_id).status_code,
                         200)
        for action in ('keep', 'discard'):
            self.assertEqual(
                self.act(plan_id, 1, action, self.other).status_code, 404)
        self.assertEqual(
            self.other.post('/plan/%d/schedule' % plan_id).status_code, 404)
        self.assertEqual(self.ideas_of(plan_id)[0]['state'], 'open')

    def test_plans_are_listed_newest_first_for_their_author_only(self):
        first = self.made_plan()
        second = self.made_plan()
        page = text_of(self.client.get('/plan'))
        self.assertLess(page.index('data-testid="plan-link-%d"' % second),
                        page.index('data-testid="plan-link-%d"' % first))
        self.assertNotIn('data-testid="plan-list"',
                         text_of(self.other.get('/plan')))


class PlanWithoutKeyTests(PlanWebCase):
    config = NoKeyConfig

    def test_the_page_says_the_planner_is_off_and_asking_changes_nothing(self):
        page = text_of(self.client.get('/plan'))
        self.assertEqual(cell(page, 'plan-unavailable'), OFF)
        with serving() as post:
            response = self.ask()
        self.assertEqual(post.call_count, 0)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(cell(text_of(response), 'plan-error'), OFF)
        self.assertEqual(self.count(ContentPlan), 0)

    def test_ideas_drafts_and_scheduling_still_work(self):
        plan_id = self.insert_plan(self.alice)
        page = text_of(self.client.get('/plan/%d' % plan_id))
        self.assertEqual(cell(page, 'idea-title-%d-1' % plan_id), 'Idea 1')
        self.act(plan_id, 1, 'keep')
        self.act(plan_id, 2, 'keep')
        self.cadence()
        response = self.client.post('/plan/%d/schedule' % plan_id,
                                    follow_redirects=True)
        self.assertIn('Scheduled 2 drafts.', text_of(response))
        self.assertEqual([row['status'] for row in self.articles(self.alice)],
                         ['scheduled', 'scheduled'])


class IdeaTests(PlanWebCase):
    def setUp(self):
        super().setUp()
        self.plan_id = self.made_plan()

    def test_keeping_an_idea_makes_a_draft_with_the_outline_as_headings(self):
        response = self.act(self.plan_id, 1, 'keep')
        page = text_of(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Kept as a draft. Open it from the plan to write it.',
                      page)
        drafts = self.articles(self.alice)
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]['title'], 'Idea 1')
        self.assertEqual(drafts[0]['status'], 'draft')
        self.assertEqual(drafts[0]['body_md'],
                         '## Intro\n\n## Body\n\n## Wrap up\n')
        idea_one = self.ideas_of(self.plan_id)[0]
        self.assertEqual(idea_one['state'], 'kept')
        self.assertEqual(idea_one['article_id'], drafts[0]['id'])
        self.assertEqual(cell(page, 'idea-state-%d-1' % self.plan_id), 'Kept')
        self.assertNotIn('data-testid="idea-keep-%d-1"' % self.plan_id, page)
        self.assertRegex(
            page, r'href="/articles[^"]*"[^>]*data-testid="idea-draft-%d-1"'
            % self.plan_id)
        self.assertIn('data-testid="idea-keep-%d-2"' % self.plan_id, page)

    def test_keeping_an_idea_twice_makes_one_draft(self):
        self.act(self.plan_id, 1, 'keep')
        page = text_of(self.act(self.plan_id, 1, 'keep'))
        self.assertIn('This idea is already a draft.', page)
        self.assertEqual(len(self.articles(self.alice)), 1)

    def test_discarding_an_idea_keeps_the_numbers_of_the_others(self):
        page = text_of(self.act(self.plan_id, 2, 'discard'))
        self.assertIn('Idea discarded.', page)
        self.assertEqual(cell(page, 'idea-state-%d-2' % self.plan_id),
                         'Discarded')
        self.assertEqual(cell(page, 'idea-title-%d-3' % self.plan_id),
                         'Idea 3')
        self.assertNotIn('data-testid="idea-keep-%d-2"' % self.plan_id, page)
        self.assertIn('data-testid="idea-keep-%d-3"' % self.plan_id, page)
        self.assertEqual(self.articles(self.alice), [])

    def test_a_plan_is_done_once_every_idea_is_kept_or_discarded(self):
        for n in range(1, 5):
            self.act(self.plan_id, n, 'discard')
        self.assertEqual(self.status_of(self.plan_id), 'ready')
        page = text_of(self.act(self.plan_id, 5, 'keep'))
        self.assertEqual(self.status_of(self.plan_id), 'done')
        self.assertEqual(cell(page, 'plan-status-%d' % self.plan_id), 'Done')

    def test_a_kept_idea_cannot_be_discarded(self):
        self.act(self.plan_id, 1, 'keep')
        page = text_of(self.act(self.plan_id, 1, 'discard'))
        self.assertIn('This idea is a draft now. Delete the draft instead.',
                      page)
        self.assertEqual(self.ideas_of(self.plan_id)[0]['state'], 'kept')

    def test_an_idea_that_does_not_exist_is_a_404(self):
        for action in ('keep', 'discard'):
            self.assertEqual(
                self.act(self.plan_id, 99, action).status_code, 404)
        self.assertEqual(self.client.get(
            '/plan/%d/ideas/99/edit' % self.plan_id).status_code, 404)

    def test_the_edit_page_starts_from_the_idea(self):
        page = text_of(self.client.get(
            '/plan/%d/ideas/2/edit' % self.plan_id))
        self.assertIn('value="Idea 2"', page)
        self.assertIn('value="keyword 2"', page)
        self.assertIn('value="writing, tips"', page)
        self.assertRegex(page, r'>\s*Intro\nBody\nWrap up</textarea>')

    def test_an_edit_is_saved_with_the_checks_of_the_planner(self):
        response = self.client.post(
            '/plan/%d/ideas/2/edit' % self.plan_id, follow_redirects=True,
            data={'title': 'A better title', 'angle': 'A new angle.',
                  'target_keyword': 'new keyword',
                  'outline': 'One\r\nTwo\r\n\r\nThree\r\nFour',
                  'suggested_tags': '#Alpha, beta  gamma'})
        self.assertEqual(response.status_code, 200)
        page = text_of(response)
        self.assertIn('Idea saved.', page)
        self.assertEqual(cell(page, 'idea-title-%d-2' % self.plan_id),
                         'A better title')
        saved = self.ideas_of(self.plan_id)[1]
        self.assertEqual(saved['angle'], 'A new angle.')
        self.assertEqual(saved['target_keyword'], 'new keyword')
        self.assertEqual(saved['outline'], ['One', 'Two', 'Three', 'Four'])
        self.assertEqual(saved['suggested_tags'], ['alpha', 'beta', 'gamma'])
        self.assertEqual(saved['state'], 'open')
        self.assertEqual(saved['n'], 2)

    def test_a_refused_edit_shows_why_and_keeps_what_was_typed(self):
        data = {'title': '', 'angle': 'Typed angle', 'target_keyword': 'kw',
                'outline': 'Only one', 'suggested_tags': 'a'}
        response = self.client.post(
            '/plan/%d/ideas/2/edit' % self.plan_id, data=data)
        self.assertEqual(response.status_code, 400)
        page = text_of(response)
        self.assertEqual(cell(page, 'idea-error'), 'Give the idea a title.')
        self.assertIn('Typed angle', page)
        self.assertEqual(self.ideas_of(self.plan_id)[1]['title'], 'Idea 2')
        data['title'] = 'Fine'
        response = self.client.post(
            '/plan/%d/ideas/2/edit' % self.plan_id, data=data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(cell(text_of(response), 'idea-error'),
                         'The outline needs 3 to 7 headings.')
        self.assertEqual(self.ideas_of(self.plan_id)[1]['title'], 'Idea 2')

    def test_a_kept_idea_is_not_edited_any_more(self):
        self.act(self.plan_id, 1, 'keep')
        response = self.client.get('/plan/%d/ideas/1/edit' % self.plan_id,
                                   follow_redirects=True)
        self.assertIn('This idea is not open any more, so it cannot be '
                      'edited.', text_of(response))
        self.client.post(
            '/plan/%d/ideas/1/edit' % self.plan_id, follow_redirects=True,
            data={'title': 'Changed'})
        self.assertEqual(self.ideas_of(self.plan_id)[0]['title'], 'Idea 1')

    def test_a_line_break_in_the_angle_is_saved_and_a_control_character_is_not(
            self):
        url = '/plan/%d/ideas/2/edit' % self.plan_id
        data = {'title': 'Fine', 'angle': 'First line\r\nSecond line',
                'target_keyword': 'kw', 'outline': 'One\nTwo\nThree',
                'suggested_tags': 'a'}
        response = self.client.post(url, data=data, follow_redirects=True)
        self.assertIn('Idea saved.', text_of(response))
        self.assertEqual(self.ideas_of(self.plan_id)[1]['angle'],
                         'First line Second line')
        data['angle'] = 'A bell \x07'
        response = self.client.post(url, data=data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(cell(text_of(response), 'idea-error'),
                         CONTROLS_REFUSED)
        self.assertEqual(self.ideas_of(self.plan_id)[1]['angle'],
                         'First line Second line')

    def test_a_kept_idea_links_to_the_editor_of_the_draft(self):
        self.act(self.plan_id, 1, 'keep')
        article_id = self.articles(self.alice)[0]['id']
        page = text_of(self.client.get('/plan/%d' % self.plan_id))
        self.assertRegex(
            page, r'href="/articles/%d/edit"[^>]*data-testid="idea-draft-%d-1"'
            % (article_id, self.plan_id))

    def test_an_editor_that_cannot_be_built_does_not_break_the_page(self):
        build = plan_routes.url_for

        def without_editor(endpoint, **values):
            if endpoint == 'main.article_edit':
                raise BuildError(endpoint, values, 'GET')
            return build(endpoint, **values)

        self.act(self.plan_id, 1, 'keep')
        with mock.patch.object(plan_routes, 'url_for',
                               side_effect=without_editor):
            response = self.client.get('/plan/%d' % self.plan_id)
        self.assertEqual(response.status_code, 200)
        self.assertRegex(
            text_of(response),
            r'href="/articles"[^>]*data-testid="idea-draft-%d-1"'
            % self.plan_id)


class ModelTextTests(unittest.TestCase):
    """Gemini's answer has its whitespace squashed before it is checked for
    control characters; what an author types is checked as it comes."""

    def answer(self, **changes):
        return {'ideas': [idea(n, **changes) for n in range(1, 5)]}

    def test_whitespace_of_every_kind_becomes_one_space(self):
        cleaned = planner.clean_ideas(self.answer(
            title='A\r\nB', angle='One.\r\n\r\nTwo.\x0b\x0cThree.\x85Four.',
            target_keyword='key\r\nword',
            outline=['Intro\r\n', 'Body\r\n\r\nmore', '#\x0cWrap up'],
            suggested_tags=['one\r\n', 'Two']))
        for one in cleaned:
            self.assertEqual(one['title'], 'A B')
            self.assertEqual(one['angle'], 'One. Two. Three. Four.')
            self.assertEqual(one['target_keyword'], 'key word')
            self.assertEqual(one['outline'], ['Intro', 'Body more', 'Wrap up'])
            self.assertEqual(one['suggested_tags'], ['one', 'two'])

    def test_a_control_character_that_is_no_whitespace_is_still_refused(self):
        for bad in ('\x00', '\x07', '\x1b', '\x7f', '\x80', '\x9f'):
            for field, value in (
                    ('title', 'a%sb\r\n' % bad),
                    ('angle', 'a\r\n%sb' % bad),
                    ('target_keyword', 'a%sb' % bad),
                    ('outline', ['One\r\n', 'Two', 'T%swo' % bad]),
                    ('suggested_tags', ['a%sb' % bad])):
                with self.subTest(field=field, bad=repr(bad)):
                    with self.assertRaises(planner.IdeaError):
                        planner.clean_ideas(self.answer(**{field: value}))

    def test_an_edit_of_an_author_is_still_held_to_the_strict_rule(self):
        for field, value in (('title', 'a\r\nb'), ('angle', 'a\x0bb'),
                             ('target_keyword', 'a\x7fb'),
                             ('outline', ['a', 'b', 'c\x85'])):
            with self.subTest(field=field):
                with self.assertRaises(ArticleError) as caught:
                    planner.clean_edits({field: value})
                self.assertEqual(caught.exception.status, 400)
        self.assertEqual(planner.clean_edits({'angle': 'a\n\tb'}),
                         {'angle': 'a b'})


class CadenceTests(PlanWebCase):
    def test_the_cadence_is_saved_and_shown_with_its_next_slots(self):
        page = self.cadence(2, (1, 3))
        self.assertIn('Your posting cadence is saved.', page)
        with self.app.app_context():
            row = db.session.get(AuthorCadence, self.alice)
            self.assertEqual((row.per_week, json.loads(row.weekdays_json)),
                             (2, [1, 3]))
        listing = text_of(self.client.get('/plan'))
        self.assertIn('data-testid="cadence-day-1" checked', listing)
        self.assertIn('data-testid="cadence-day-3" checked', listing)
        self.assertNotIn('data-testid="cadence-day-2" checked', listing)
        slots = re.search(r'data-testid="cadence-slots".*?</ul>', listing,
                          re.S).group(0)
        self.assertEqual(slots.count('<li>'), 2)
        self.assertIn('09:00 UTC+00:00', slots)
        self.assertNotIn('data-testid="cadence-unset"', listing)

    def test_a_cadence_the_service_refuses_is_not_saved(self):
        page = self.cadence(2, (1,))
        self.assertIn('Pick 2 different weekdays for 2 articles a week.',
                      page)
        page = self.cadence(4, (1, 2, 3, 4))
        self.assertIn('Choose 1 to 3 articles a week.', page)
        self.assertEqual(self.count(AuthorCadence), 0)

    def test_the_form_goes_back_to_the_page_it_came_from_only(self):
        for target in ('/plan', '/plan/4'):
            response = self.client.post('/plan/cadence', data={
                'per_week': '1', 'weekdays': ['2'], 'next': target})
            self.assertTrue(response.headers['Location'].endswith(target))
        response = self.client.post('/plan/cadence', data={
            'per_week': '1', 'weekdays': ['2'],
            'next': 'https://evil.test/'})
        self.assertNotIn('evil.test', response.headers['Location'])

    def test_each_author_has_their_own_cadence(self):
        self.cadence(1, (5,))
        self.assertIn('Your posting cadence is saved.',
                      self.cadence(3, (1, 2, 3), client=self.other))
        page = text_of(self.client.get('/plan'))
        self.assertIn('data-testid="cadence-day-5" checked', page)
        self.assertNotIn('data-testid="cadence-day-1" checked', page)


class ScheduleTests(PlanWebCase):
    def setUp(self):
        super().setUp()
        self.plan_id = self.made_plan()

    def schedule(self, client=None):
        response = (client or self.client).post(
            '/plan/%d/schedule' % self.plan_id, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return text_of(response)

    def test_the_button_shows_only_while_a_kept_draft_waits(self):
        page = text_of(self.client.get('/plan/%d' % self.plan_id))
        self.assertNotIn('data-testid="plan-schedule"', page)
        page = text_of(self.act(self.plan_id, 1, 'keep'))
        self.assertIn('data-testid="plan-schedule-submit"', page)
        self.assertIn('Schedule my kept drafts', page)

    def test_kept_drafts_go_on_the_next_free_slots_of_the_cadence(self):
        self.act(self.plan_id, 1, 'keep')
        self.act(self.plan_id, 3, 'keep')
        self.cadence(2, (1, 3))
        page = self.schedule()
        self.assertIn('Scheduled 2 drafts.', page)
        drafts = self.articles(self.alice)
        self.assertEqual([row['title'] for row in drafts],
                         ['Idea 1', 'Idea 3'])
        self.assertEqual([row['status'] for row in drafts],
                         ['scheduled', 'scheduled'])
        first, second = (row['scheduled_for'] for row in drafts)
        self.assertLess(first, second)
        for when in (first, second):
            self.assertEqual((when.hour, when.minute), (9, 0))
            self.assertIn(when.isoweekday(), (1, 3))
        self.assertIn('data-testid="plan-schedule-none"', page)
        self.assertNotIn('data-testid="plan-schedule-submit"', page)

    def test_without_a_cadence_nothing_is_scheduled_and_it_says_why(self):
        self.act(self.plan_id, 1, 'keep')
        self.assertIn('Choose how often you publish first.', self.schedule())
        self.assertEqual(self.articles(self.alice)[0]['status'], 'draft')

    def test_with_nothing_kept_it_says_nothing_waits(self):
        self.cadence()
        self.assertIn('No kept draft is waiting to be scheduled.',
                      self.schedule())

    def test_a_draft_the_service_refuses_is_reported_and_the_rest_go(self):
        self.act(self.plan_id, 1, 'keep')
        self.cadence()
        with mock.patch.object(
                service, 'schedule_article',
                side_effect=ArticleError(400, 'No.')):
            page = self.schedule()
        self.assertIn('1 draft could not be scheduled.', page)
        self.assertEqual(
            item(page, 'plan-refused-%d-1' % self.plan_id),
            'Idea 1: ' + SCHEDULE_REFUSED)
        self.assertEqual(self.articles(self.alice)[0]['status'], 'draft')

    def test_a_draft_that_was_scheduled_is_left_alone_when_asked_again(self):
        self.act(self.plan_id, 1, 'keep')
        self.cadence()
        self.schedule()
        before = self.articles(self.alice)
        self.assertIn('No kept draft is waiting to be scheduled.',
                      self.schedule())
        self.assertEqual(self.articles(self.alice), before)

    def keep_all(self, *numbers):
        for n in numbers:
            self.act(self.plan_id, n, 'keep')

    def test_every_refused_draft_is_listed_by_its_idea_title_with_a_reason(
            self):
        self.keep_all(1, 2, 3)
        self.cadence(3, (1, 3, 5))
        first, second, third = (row['id'] for row in self.articles(self.alice))
        with self.app.app_context():
            db.session.execute(sa.update(Article).where(
                Article.id == first).values(cta_url='https://evil.test/x'))
            db.session.execute(sa.update(Article).where(
                Article.id == second).values(body_md=' '))
            db.session.commit()
        page = self.schedule()
        self.assertIn('Scheduled 1 draft.', page)
        self.assertIn('2 drafts could not be scheduled.', page)
        for n in (1, 2):
            self.assertEqual(
                item(page, 'plan-refused-%d-%d' % (self.plan_id, n)),
                'Idea %d: %s' % (n, SCHEDULE_REFUSED))
            self.assertIn(
                'data-testid="idea-refused-%d-%d"' % (self.plan_id, n), page)
        self.assertNotIn('plan-refused-%d-3' % self.plan_id, page)
        self.assertNotIn('idea-refused-%d-3' % self.plan_id, page)
        self.assertEqual([row['status'] for row in self.articles(self.alice)],
                         ['draft', 'draft', 'scheduled'])
        self.assertIn('data-testid="plan-schedule-submit"', page)
        again = text_of(self.client.get('/plan/%d' % self.plan_id))
        self.assertNotIn('data-testid="plan-refused"', again)
        self.assertNotIn('idea-refused-', again)

    def test_a_changed_draft_and_any_other_refusal_have_their_own_reasons(
            self):
        self.keep_all(1, 2)
        self.cadence()
        refusals = {'Idea 1': ArticleError(409, 'Changed.'),
                    'Idea 2': ArticleError(403, 'No.')}
        real = service.schedule_article

        def schedule(author, article, when):
            if article.title in refusals:
                raise refusals[article.title]
            return real(author, article, when)

        with mock.patch.object(service, 'schedule_article',
                               side_effect=schedule):
            page = self.schedule()
        self.assertEqual(
            item(page, 'plan-refused-%d-1' % self.plan_id),
            'Idea 1: It was changed while it was being scheduled.')
        self.assertEqual(
            item(page, 'plan-refused-%d-2' % self.plan_id),
            'Idea 2: It could not be scheduled.')

    def test_the_refusals_wait_for_the_page_of_their_own_plan(self):
        other = self.insert_plan(self.alice)
        self.keep_all(1)
        self.cadence()
        with mock.patch.object(service, 'schedule_article',
                               side_effect=ArticleError(400, 'No.')):
            response = self.client.post('/plan/%d/schedule' % self.plan_id)
        self.assertEqual(response.status_code, 302)
        page = text_of(self.client.get('/plan/%d' % other))
        self.assertNotIn('data-testid="plan-refused"', page)
        page = text_of(self.client.get('/plan/%d' % self.plan_id))
        self.assertEqual(
            item(page, 'plan-refused-%d-1' % self.plan_id),
            'Idea 1: ' + SCHEDULE_REFUSED)


class CsrfTests(PlanWebCase):
    config = CsrfConfig

    def sign_in(self, username):
        client = self.app.test_client()
        page = client.get(LOGIN).get_data(as_text=True)
        response = client.post(LOGIN, data={
            'username': username, 'password': 'cat',
            'csrf_token': self.token_of(page)})
        self.assertEqual(response.status_code, 302)
        return client

    def token_of(self, page):
        return re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                         page).group(1)

    def test_a_post_without_the_token_does_nothing_and_says_so(self):
        plan_id = self.insert_plan(self.alice)
        with serving() as post:
            response = self.ask()
        self.assertEqual(post.call_count, 0)
        self.assertEqual(response.status_code, 400)
        self.assertIn('The form has expired.', text_of(response))
        for action in ('keep', 'discard'):
            page = text_of(self.act(plan_id, 1, action))
            self.assertIn('The form has expired.', page)
        page = self.cadence()
        self.assertIn('The form has expired.', page)
        self.assertEqual(self.ideas_of(plan_id)[0]['state'], 'open')
        self.assertEqual(self.count(AuthorCadence), 0)
        self.assertEqual(self.count(ContentPlan), 1)

    def test_the_forms_carry_tokens_that_work(self):
        page = self.client.get('/plan').get_data(as_text=True)
        form = re.search(r'<form[^>]*id="plan-form".*?</form>', page,
                         re.S).group(0)
        with serving(plan_answer()):
            response = self.client.post('/plan', data={
                'brief': BRIEF, 'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        page = self.client.get(response.headers['Location']).get_data(
            as_text=True)
        form = re.search(r'<form[^>]*action="[^"]*/ideas/1/keep".*?</form>',
                         page, re.S).group(0)
        keep = re.search(r'action="([^"]+)"', form).group(1)
        response = self.client.post(keep, data={
            'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.articles(self.alice)), 1)


class ArticleStatsPageTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.sign_in('alice')
        self.other = self.sign_in('bob')
        self.admin = self.sign_in('root')

    def add_activity(self, article_id, views, reads, clicks):
        with self.app.app_context():
            article = db.session.get(Article, article_id)
            for number in range(1, views + 1):
                stats.record_view(article, visitor(number))
                if number <= reads:
                    stats.record_read(article, visitor(number))
            for _ in range(clicks):
                stats.record_cta_click(article, article.cta_token,
                                       visitor(1))
            db.session.commit()

    def test_the_pages_need_a_signed_in_user_and_the_top_an_admin(self):
        anonymous = self.app.test_client()
        for url in ('/analytics', '/admin/article-stats'):
            response = anonymous.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn(LOGIN, response.headers['Location'], url)
        self.assertEqual(self.client.get('/admin/article-stats').status_code,
                         403)
        self.assertEqual(self.admin.get('/admin/article-stats').status_code,
                         200)
        self.assertEqual(self.client.get('/analytics').status_code, 200)

    def test_an_author_with_no_activity_gets_an_empty_state(self):
        self.make_article(self.alice)
        page = text_of(self.client.get('/analytics'))
        self.assertIn('data-testid="stats-empty"', page)
        self.assertNotIn('data-testid="stats-table"', page)

    def test_the_weekly_table_shows_the_numbers_of_the_authors_articles(self):
        mine, _, _ = self.make_article(self.alice, 'Mine')
        quiet, _, _ = self.make_article(self.alice, 'Quiet')
        theirs, _, _ = self.make_article(self.bob, 'Theirs')
        self.add_activity(mine, views=3, reads=1, clicks=1)
        self.add_activity(theirs, views=5, reads=5, clicks=0)
        page = text_of(self.client.get('/analytics'))
        self.assertEqual(cell(page, 'stats-views-%d' % mine), '3')
        self.assertEqual(cell(page, 'stats-reads-%d' % mine), '1')
        self.assertEqual(cell(page, 'stats-read-rate-%d' % mine), '33.3%')
        self.assertEqual(cell(page, 'stats-clicks-%d' % mine), '1')
        self.assertEqual(cell(page, 'stats-click-rate-%d' % mine), '33.3%')
        self.assertEqual(cell(page, 'stats-total-views'), '3')
        self.assertEqual(cell(page, 'stats-total-reads'), '1')
        self.assertEqual(cell(page, 'stats-total-clicks'), '1')
        self.assertNotIn('data-testid="stats-row-%d"' % theirs, page)
        self.assertNotIn('data-testid="stats-row-%d"' % quiet, page)
        self.assertNotIn('data-testid="stats-top-link"', page)
        self.assertIn('data-testid="stats-top-link"',
                      text_of(self.admin.get('/analytics')))

    def test_a_click_rate_over_a_hundred_percent_is_shown_as_it_is(self):
        article_id, _, _ = self.make_article(self.alice)
        self.add_activity(article_id, views=1, reads=0, clicks=3)
        page = text_of(self.client.get('/analytics'))
        self.assertEqual(cell(page, 'stats-click-rate-%d' % article_id),
                         '300.0%')

    def test_the_admin_top_lists_articles_and_domains(self):
        first, _, _ = self.make_article(self.alice, 'Popular')
        second, _, _ = self.make_article(self.bob, 'Less popular')
        self.add_activity(first, views=4, reads=2, clicks=2)
        self.add_activity(second, views=1, reads=0, clicks=0)
        page = text_of(self.admin.get('/admin/article-stats'))
        self.assertLess(page.index('data-testid="top-article-%d"' % first),
                        page.index('data-testid="top-article-%d"' % second))
        self.assertEqual(cell(page, 'top-views-%d' % first), '4')
        self.assertEqual(cell(page, 'top-author-%d' % first), 'alice')
        self.assertEqual(cell(page, 'top-read-rate-%d' % first), '50.0%')
        self.assertEqual(cell(page, 'top-domain-clicks-example.com'), '2')
        self.assertNotIn('data-testid="top-articles-empty"', page)

    def test_the_admin_top_has_empty_states(self):
        page = text_of(self.admin.get('/admin/article-stats'))
        self.assertIn('data-testid="top-articles-empty"', page)
        self.assertIn('data-testid="top-domains-empty"', page)


class CtaClickTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        self.article, self.slug, self.token = self.make_article(self.alice)

    def click(self, article=None, token=None, **kwargs):
        article = self.article if article is None else article
        token = self.token if token is None else token
        return self.client.get('/c/%d/%s' % (article, token), **kwargs)

    def test_a_click_is_counted_and_sent_on_to_the_link(self):
        response = self.click()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], CTA_URL)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.count_clicks(self.article), 1)
        self.click()
        self.assertEqual(self.count_clicks(self.article), 2)

    def test_a_wrong_token_counts_nothing_and_goes_nowhere(self):
        other, _, other_token = self.make_article(self.alice, 'Other')
        for article, token in ((self.article, 'wrong'),
                               (self.article, other_token),
                               (self.article, self.token[:-1])):
            response = self.click(article, token)
            self.assertEqual(response.status_code, 404, token)
            self.assertNotIn('Location', response.headers)
        self.assertEqual(self.count_clicks(self.article), 0)
        self.assertEqual(self.count_clicks(other), 0)

    def test_an_article_that_is_not_published_counts_nothing(self):
        draft, _, token = self.make_article(self.alice, 'Draft',
                                            publish=False)
        self.assertEqual(self.click(draft, token).status_code, 404)
        self.assertEqual(self.count_clicks(draft), 0)

    def test_a_link_off_the_allow_list_is_never_followed(self):
        with self.app.app_context():
            db.session.execute(sa.update(Article).where(
                Article.id == self.article)
                .values(cta_url='https://evil.test/steal'))
            db.session.commit()
        response = self.click()
        self.assertEqual(response.status_code, 404)
        self.assertNotIn('Location', response.headers)
        self.assertEqual(self.count_clicks(self.article), 0)

    def test_a_domain_taken_off_the_list_stops_the_redirect(self):
        with self.app.app_context():
            db.session.execute(sa.delete(CtaDomain))
            db.session.commit()
        self.assertEqual(self.click().status_code, 404)
        self.assertEqual(self.count_clicks(self.article), 0)

    def test_an_article_without_a_call_to_action_has_no_link(self):
        plain, _, _ = self.make_article(self.alice, 'Plain', url=None)
        self.assertEqual(self.click(plain, 'x').status_code, 404)
        with self.app.test_request_context():
            article = db.session.get(Article, plain)
            self.assertIsNone(
                self.app.jinja_env.globals['cta_click_url'](article))

    def test_a_head_request_and_a_prefetch_get_the_answer_of_a_click(self):
        responses = (
            self.client.head('/c/%d/%s' % (self.article, self.token)),
            self.click(headers={'Purpose': 'prefetch'}),
            self.click(headers={
                'Sec-Purpose': 'prefetch;anonymous-client-ip'}))
        for response in responses:
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], CTA_URL)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.count_clicks(self.article), 0)
        self.assertEqual(self.click().status_code, 302)
        self.assertEqual(self.count_clicks(self.article), 1)

    def test_a_probe_gets_a_404_where_a_click_would(self):
        draft, _, draft_token = self.make_article(self.alice, 'Draft',
                                                  publish=False)
        for article, token in ((self.article, 'wrong'),
                               (draft, draft_token)):
            url = '/c/%d/%s' % (article, token)
            for response in (
                    self.client.head(url),
                    self.client.get(url, headers={'Purpose': 'prefetch'})):
                self.assertEqual(response.status_code, 404, url)
                self.assertNotIn('Location', response.headers)

    def test_a_probe_never_sees_a_link_that_is_off_the_allow_list(self):
        with self.app.app_context():
            db.session.execute(sa.update(Article).where(
                Article.id == self.article)
                .values(cta_url='https://evil.test/steal'))
            db.session.commit()
        url = '/c/%d/%s' % (self.article, self.token)
        for response in (self.client.head(url),
                         self.click(headers={'Purpose': 'prefetch'})):
            self.assertEqual(response.status_code, 404)
            self.assertNotIn('Location', response.headers)
        self.assertEqual(self.count(ArticleCtaClick), 0)

    def test_an_article_that_does_not_exist_is_a_404(self):
        for response in (self.click(999999),
                         self.client.head('/c/999999/%s' % self.token)):
            self.assertEqual(response.status_code, 404)
            self.assertNotIn('Location', response.headers)
        self.assertEqual(self.count(ArticleCtaClick), 0)

    def test_the_authors_own_click_is_counted_and_sent_on(self):
        author = self.sign_in('alice')
        response = author.get('/c/%d/%s' % (self.article, self.token))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], CTA_URL)
        self.assertEqual(self.count_clicks(self.article), 1)

    def test_a_failure_to_count_still_sends_the_reader_on(self):
        failure = OperationalError('insert', {}, Exception('locked secret'))
        with mock.patch.object(db.session, 'commit', side_effect=failure), \
                self.assertLogs(self.app.logger, 'WARNING') as logged:
            response = self.click()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], CTA_URL)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.count_clicks(self.article), 0)
        self.assertIn('OperationalError', logged.output[0])
        self.assertNotIn('locked secret', logged.output[0])
        self.assertNotIn(self.token, logged.output[0])

    def test_a_failed_insert_still_sends_the_reader_on(self):
        failure = OperationalError('insert', {}, Exception('locked secret'))
        table = ArticleCtaClick.__tablename__

        def refuse_the_click(conn, cursor, statement, *args):
            if statement.lstrip().upper().startswith('INSERT') \
                    and table in statement:
                raise failure

        with self.app.app_context():
            engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', refuse_the_click)
        try:
            with self.assertLogs(self.app.logger, 'WARNING') as logged:
                response = self.click()
        finally:
            sa.event.remove(engine, 'before_cursor_execute', refuse_the_click)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], CTA_URL)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.count_clicks(self.article), 0)
        self.assertIn('OperationalError', logged.output[0])
        self.assertNotIn('locked secret', logged.output[0])
        self.assertNotIn(self.token, logged.output[0])
        self.assertEqual(self.click().status_code, 302)
        self.assertEqual(self.count_clicks(self.article), 1)

    def test_an_id_out_of_range_is_a_404(self):
        for article in (0, 2 ** 63, 2 ** 70):
            self.assertEqual(self.click(article).status_code, 404, article)

    def test_the_link_helper_builds_the_route_of_the_article(self):
        with self.app.test_request_context():
            article = db.session.get(Article, self.article)
            link = self.app.jinja_env.globals['cta_click_url'](article)
        self.assertEqual(link, '/c/%d/%s' % (self.article, self.token))


class ArticlePageWiringTests(WebTestCase):
    """The real article page: it names the read endpoint, loads the beacon and
    sends the call to action through the click route, and stays cacheable."""

    def setUp(self):
        super().setUp()
        self.article, self.slug, self.token = self.make_article(self.alice)
        with self.app.test_request_context():
            self.page = url_for('main.article_page', slug=self.slug)

    def get(self, client=None, visitor_number=1, **kwargs):
        client = client or self.app.test_client()
        kwargs.setdefault('headers', {})['User-Agent'] = \
            'Mozilla/5.0 visitor %d' % visitor_number
        return client.get(self.page, environ_overrides={
            'REMOTE_ADDR': '203.0.113.%d' % visitor_number}, **kwargs)

    def test_the_page_names_the_read_endpoint_and_loads_the_beacon_deferred(
            self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        tag = re.search(r'<article\b[^>]*>', page).group(0)
        self.assertIn('data-testid="article-%d"' % self.article, tag)
        self.assertIn('data-read-endpoint="/a/%d/read"' % self.article, tag)
        script = re.search(
            r'<script\b[^>]*\bsrc="/static/article_read\.js[^"]*"[^>]*>',
            page)
        self.assertIsNotNone(script)
        self.assertRegex(script.group(0), r'\sdefer(\s|>|=)')
        self.assertEqual(page.count('article_read.js'), 1)

    def test_the_call_to_action_goes_through_the_click_route(self):
        page = self.get().get_data(as_text=True)
        link = re.search(
            r'<a\b[^>]*data-testid="article-cta-link-%d"[^>]*>' % self.article,
            page).group(0)
        self.assertIn('href="/c/%d/%s"' % (self.article, self.token), link)
        self.assertNotIn(CTA_URL, link)

    def test_an_article_without_a_call_to_action_has_no_link_to_count(self):
        plain, slug, _ = self.make_article(self.alice, 'Plain', url=None)
        with self.app.test_request_context():
            url = url_for('main.article_page', slug=slug)
        page = self.app.test_client().get(url).get_data(as_text=True)
        self.assertIn('data-read-endpoint="/a/%d/read"' % plain, page)
        self.assertNotIn('article-cta-link-%d' % plain, page)
        self.assertNotIn('/c/%d/' % plain, page)

    def test_an_anonymous_page_is_still_shared_and_revalidated(self):
        response = self.get()
        self.assertEqual(response.headers['Cache-Control'], SHARED_CACHE)
        self.assertIn('Accept-Language', response.vary)
        etag = response.headers['ETag']
        again = self.get(headers={'If-None-Match': etag})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.get_data(), b'')
        self.assertEqual(again.headers['ETag'], etag)

    def test_the_links_hold_nothing_of_the_visitor(self):
        first = self.get(visitor_number=1)
        second = self.get(visitor_number=2)
        self.assertEqual(second.get_data(), first.get_data())
        self.assertEqual(second.headers['ETag'], first.headers['ETag'])
        again = self.get(visitor_number=3, headers={
            'If-None-Match': first.headers['ETag']})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(self.count_views(self.article), 3)

    def test_a_signed_in_reader_still_revalidates_in_their_browser(self):
        for username in ('alice', 'bob'):
            client = self.sign_in(username)
            response = self.get(client)
            self.assertEqual(response.status_code, 200, username)
            self.assertEqual(response.headers['Cache-Control'], VIEWER_CACHE)
            page = response.get_data(as_text=True)
            self.assertIn('data-read-endpoint="/a/%d/read"' % self.article,
                          page)
            again = self.get(client, headers={
                'If-None-Match': response.headers['ETag']})
            self.assertEqual(again.status_code, 304, username)


class ReaderCountTests(WebTestCase):
    """The page view and the read beacon. The article page is T18's; the view
    is counted whatever answers at its endpoint, so a stand-in answers here."""

    def setUp(self):
        super().setUp()
        self.app.view_functions['main.article_page'] = lambda slug: 'page'
        self.article, self.slug, _ = self.make_article(self.alice)
        self.client = self.app.test_client()
        with self.app.test_request_context():
            self.page = url_for('main.article_page', slug=self.slug)
            self.read = url_for('main.article_read', article_id=self.article)

    def seen_by(self, number):
        return {'REMOTE_ADDR': '203.0.113.%d' % number}

    def test_a_view_is_counted_once_a_day_for_each_reader(self):
        self.client.get(self.page, environ_overrides=self.seen_by(1))
        self.assertEqual(self.count_views(self.article), 1)
        self.client.get(self.page, environ_overrides=self.seen_by(1))
        self.assertEqual(self.count_views(self.article), 1)
        self.client.get(self.page, environ_overrides=self.seen_by(2))
        self.assertEqual(self.count_views(self.article), 2)

    def test_the_author_and_unpublished_articles_are_not_counted(self):
        author = self.sign_in('alice')
        author.get(self.page)
        draft, slug, _ = self.make_article(self.alice, 'Draft', publish=False)
        with self.app.test_request_context():
            draft_page = url_for('main.article_page', slug=slug)
        self.client.get(draft_page)
        self.client.get(self.page.replace(self.slug, 'no-such-article'))
        self.assertEqual(self.count_views(self.article), 0)
        self.assertEqual(self.count_views(draft), 0)

    def test_a_head_request_and_a_prefetch_are_not_counted(self):
        self.client.head(self.page)
        self.client.get(self.page, headers={'Purpose': 'prefetch'})
        self.assertEqual(self.count_views(self.article), 0)

    def test_a_page_that_is_not_answered_is_not_counted(self):
        self.app.view_functions['main.article_page'] = \
            lambda slug: ('gone', 404)
        self.client.get(self.page)
        self.assertEqual(self.count_views(self.article), 0)

    def test_a_failure_to_count_never_reaches_the_reader(self):
        failure = OperationalError('insert', {}, Exception('locked'))
        with mock.patch.object(stats, 'record_view', side_effect=failure), \
                self.assertLogs(self.app.logger, 'WARNING') as logged:
            response = self.client.get(self.page)
        self.assertEqual(response.status_code, 200)
        self.assertIn('OperationalError', logged.output[0])

    def test_a_read_counts_only_after_a_view_and_only_once(self):
        response = self.client.post(self.read,
                                    environ_overrides=self.seen_by(1))
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.count_reads(self.article), 0)
        self.client.get(self.page, environ_overrides=self.seen_by(1))
        for _ in range(2):
            response = self.client.post(self.read,
                                        environ_overrides=self.seen_by(1))
            self.assertEqual(response.status_code, 204)
        self.assertEqual(self.count_reads(self.article), 1)
        self.client.post(self.read, environ_overrides=self.seen_by(2))
        self.assertEqual(self.count_reads(self.article), 1)

    def test_the_answer_says_nothing_about_articles_that_are_not_public(self):
        draft, _, _ = self.make_article(self.alice, 'Draft', publish=False)
        for article in (draft, 999999):
            response = self.client.post('/a/%d/read' % article)
            self.assertEqual(response.status_code, 204, article)
            self.assertEqual(response.get_data(), b'')
        self.assertEqual(self.count_reads(draft), 0)

    def test_a_failure_to_count_a_read_is_still_a_204(self):
        self.client.get(self.page, environ_overrides=self.seen_by(1))
        failure = OperationalError('insert', {}, Exception('locked secret'))
        for fails in (
                mock.patch.object(db.session, 'commit', side_effect=failure),
                mock.patch.object(stats, 'record_read', side_effect=failure)):
            with fails, self.assertLogs(self.app.logger, 'WARNING') as logged:
                response = self.client.post(
                    self.read, environ_overrides=self.seen_by(1))
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.get_data(), b'')
            self.assertIn('OperationalError', logged.output[0])
            self.assertNotIn('locked secret', logged.output[0])
            self.assertEqual(self.count_reads(self.article), 0)
        response = self.client.post(self.read,
                                    environ_overrides=self.seen_by(1))
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.count_reads(self.article), 1)

    def test_an_id_out_of_range_is_a_404_and_a_get_is_refused(self):
        for article in (0, 2 ** 63):
            self.assertEqual(
                self.client.post('/a/%d/read' % article).status_code, 404)
        self.assertEqual(self.client.get(self.read).status_code, 405)


class ArticlePageWiringTests(WebTestCase):
    """The real article page carries the read beacon and sends the call to
    action through the click route."""

    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        self.article, self.slug, self.token = self.make_article(self.alice)

    def page(self, slug=None):
        response = self.client.get('/a/' + (slug or self.slug))
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def tag_of(self, page, testid):
        match = re.search(r'<[^>]*data-testid="%s"[^>]*>' % re.escape(testid),
                          page)
        self.assertIsNotNone(match, testid)
        return match.group(0)

    def test_the_article_element_names_the_read_endpoint(self):
        tag = self.tag_of(self.page(), 'article-%d' % self.article)
        self.assertIn('data-read-endpoint="/a/%d/read"' % self.article, tag)

    def test_the_page_loads_the_beacon_deferred_in_the_head(self):
        page = self.page()
        head = page.split('</head>')[0]
        self.assertRegex(
            head, r'<script src="/static/article_read\.js[^"]*" defer>')
        self.assertEqual(page.count('article_read.js'), 1)

    def test_the_beacon_is_served_where_the_page_points(self):
        response = self.client.get('/static/article_read.js')
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_the_call_to_action_goes_through_the_click_route(self):
        page = self.page()
        link = self.tag_of(page, 'article-cta-link-%d' % self.article)
        self.assertIn('href="/c/%d/%s"' % (self.article, self.token), link)
        self.assertNotIn(CTA_URL, page)

    def test_following_the_link_counts_a_click_and_lands_on_the_cta(self):
        link = self.tag_of(self.page(), 'article-cta-link-%d' % self.article)
        href = re.search(r'href="([^"]*)"', link).group(1)
        response = self.client.get(href)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], CTA_URL)
        self.assertEqual(self.count_clicks(self.article), 1)

    def test_an_article_without_a_call_to_action_has_no_link(self):
        plain, slug, _ = self.make_article(self.alice, 'Plain', url=None)
        page = self.page(slug)
        self.assertNotIn('article-cta-link-%d' % plain, page)
        self.assertIn('data-read-endpoint="/a/%d/read"' % plain, page)

    def test_a_link_that_has_left_the_allow_list_is_not_shown(self):
        with self.app.app_context():
            db.session.execute(sa.delete(CtaDomain))
            db.session.commit()
        page = self.page()
        self.assertNotIn('article-cta-link-%d' % self.article, page)
        self.assertNotIn('/c/%d/' % self.article, page)

    def test_the_page_view_is_counted(self):
        self.page()
        self.assertEqual(self.count_views(self.article), 1)


class ArticlesPageLinksTests(WebTestCase):
    """The nav is pinned by another card's tests, so the author reaches the
    plan and the stats from their list of articles."""

    def links(self, username):
        response = self.sign_in(username).get('/articles')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        return {
            testid: re.search(
                r'<a [^>]*href="([^"]*)"[^>]*data-testid="%s"' % testid,
                page)
            for testid in ('articles-plan-link', 'articles-stats-link')}

    def test_the_list_links_to_the_plan_and_the_stats(self):
        links = self.links('alice')
        self.assertEqual(links['articles-plan-link'].group(1), '/plan')
        self.assertEqual(links['articles-stats-link'].group(1), '/analytics')

    def test_the_list_links_to_pages_that_open(self):
        client = self.sign_in('alice')
        for path in ('/plan', '/analytics'):
            self.assertEqual(client.get(path).status_code, 200, path)


class ApiCase(WebTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        self.alice_auth = self.auth(self.alice)
        self.bob_auth = self.auth(self.bob)

    def auth(self, user_id):
        with self.app.app_context():
            user = db.session.get(User, user_id)
            token = user.get_token()
            db.session.commit()
        return {'Authorization': 'Bearer ' + token}

    def create(self, brief=BRIEF, headers=None, count=5):
        with serving(plan_answer(count)):
            return self.client.post('/api/content-plans',
                                    json={'brief': brief},
                                    headers=headers or self.alice_auth)


class ContentPlanApiTests(ApiCase):
    def test_every_route_needs_a_token(self):
        for method, url in (('get', '/api/content-plans'),
                            ('post', '/api/content-plans'),
                            ('get', '/api/content-plans/1'),
                            ('post', '/api/content-plans/1/ideas/1/keep')):
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 401, url)

    def test_a_plan_is_made_and_read_back(self):
        response = self.create(count=6)
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(data['brief'], BRIEF)
        self.assertEqual(data['status'], 'ready')
        self.assertTrue(data['created_at'].endswith('Z'))
        self.assertEqual([item['n'] for item in data['ideas']],
                         [1, 2, 3, 4, 5, 6])
        first = data['ideas'][0]
        self.assertEqual(first['state'], 'open')
        self.assertIsNone(first['article_id'])
        self.assertEqual(first['outline'], ['Intro', 'Body', 'Wrap up'])
        listed = self.client.get('/api/content-plans',
                                 headers=self.alice_auth).get_json()
        self.assertEqual(listed, {'items': [data]})
        one = self.client.get('/api/content-plans/%d' % data['id'],
                              headers=self.alice_auth)
        self.assertEqual(one.get_json(), data)
        self.assertEqual(self.client.get(
            '/api/content-plans', headers=self.bob_auth).get_json(),
            {'items': []})

    def test_a_plan_of_someone_else_does_not_exist(self):
        plan_id = self.create().get_json()['id']
        for method, url in (
                ('get', '/api/content-plans/%d' % plan_id),
                ('post', '/api/content-plans/%d/ideas/1/keep' % plan_id)):
            response = getattr(self.client, method)(
                url, headers=self.bob_auth)
            self.assertEqual(response.status_code, 404, url)
            self.assertEqual(response.get_json(),
                             {'error': 'This plan does not exist.'})

    def test_an_id_out_of_range_is_a_404(self):
        for plan_id in (0, 2 ** 63):
            for method, url in (
                    ('get', '/api/content-plans/%d' % plan_id),
                    ('post',
                     '/api/content-plans/%d/ideas/1/keep' % plan_id)):
                response = getattr(self.client, method)(
                    url, headers=self.alice_auth)
                self.assertEqual(response.status_code, 404, url)

    def test_a_brief_that_is_not_text_is_a_400(self):
        message = {'error': 'Describe your audience and your goal.'}
        with serving() as post:
            for kwargs in ({'json': {'brief': '  '}},
                           {'json': {'brief': 5}}, {'json': {}},
                           {'json': [BRIEF]}, {'data': 'not json'}):
                response = self.client.post(
                    '/api/content-plans', headers=self.alice_auth, **kwargs)
                self.assertEqual(response.status_code, 400, kwargs)
                self.assertEqual(response.get_json(), message)
            self.assertEqual(post.call_count, 0)

    def test_a_failing_planner_is_a_503_that_saves_nothing(self):
        with serving(upstream(500)):
            response = self.client.post(
                '/api/content-plans', json={'brief': BRIEF},
                headers=self.alice_auth)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {'error': FAILED})
        self.assertEqual(self.count(ContentPlan), 0)

    def test_the_sixth_plan_of_a_day_is_a_429(self):
        for _ in range(5):
            self.assertEqual(self.create().status_code, 201)
        response = self.create()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            response.get_json(),
            {'error': 'You can ask for 5 plans a day. Try again tomorrow.'})
        self.assertEqual(self.create(headers=self.bob_auth).status_code, 201)

    def test_the_429_says_when_the_day_rolls_over(self):
        for _ in range(5):
            self.assertEqual(self.create().status_code, 201)
        with mock.patch(RESET_NOW,
                        return_value=datetime(2026, 12, 7, 22, 30, 15)):
            response = self.create()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['Retry-After'], '5385')
        self.assertEqual(
            response.get_json(),
            {'error': 'You can ask for 5 plans a day. Try again tomorrow.'})

    def test_other_refusals_have_no_retry_after(self):
        for brief in ('   ', None):
            response = self.create(brief)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('Retry-After', response.headers)

    def test_a_control_character_in_the_brief_spends_no_quota(self):
        with serving() as post:
            for brief in CONTROLS + ('a\x00b',):
                response = self.client.post(
                    '/api/content-plans', json={'brief': 'a%sb' % brief},
                    headers=self.alice_auth)
                self.assertEqual(response.status_code, 400, repr(brief))
            self.assertEqual(
                response.get_json(), {'error': 'Remove the NUL character.'})
            self.assertEqual(post.call_count, 0)
        self.assertEqual(self.client.post(
            '/api/content-plans', json={'brief': 'a\x07b'},
            headers=self.alice_auth).get_json(),
            {'error': CONTROLS_REFUSED})
        for _ in range(5):
            self.assertEqual(self.create().status_code, 201)
        self.assertEqual(self.count(ContentPlan), 5)

    def test_a_tab_and_a_line_break_are_part_of_a_brief(self):
        self.assertEqual(self.create('Line one\n\tline two').status_code, 201)

    def test_a_control_character_in_an_edit_is_a_400_and_the_idea_stays_open(
            self):
        plan = self.create().get_json()
        url = '/api/content-plans/%d/ideas/1/keep' % plan['id']
        for field, value in (
                ('title', 'a\x07b'), ('angle', 'a\x1fb'),
                ('target_keyword', 'a\x85b'),
                ('outline', ['a', 'b', 'c\x9f'])):
            response = self.client.post(
                url, json={'edits': {field: value}}, headers=self.alice_auth)
            self.assertEqual(response.status_code, 400, field)
            self.assertEqual(response.get_json(), {'error': CONTROLS_REFUSED},
                             field)
        self.assertEqual(self.count(Article), 0)
        self.assertEqual(self.ideas_of(plan['id'])[0]['state'], 'open')

    def test_keeping_an_idea_answers_the_draft_and_the_plan(self):
        plan = self.create().get_json()
        url = '/api/content-plans/%d/ideas/1/keep' % plan['id']
        response = self.client.post(url, headers=self.alice_auth)
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(data['article']['title'], 'Idea 1')
        self.assertEqual(data['article']['status'], 'draft')
        self.assertEqual(data['article']['username'], 'alice')
        self.assertNotIn('cta_token', data['article'])
        kept = data['plan']['ideas'][0]
        self.assertEqual(kept['state'], 'kept')
        self.assertEqual(kept['article_id'], data['article']['id'])
        self.assertEqual(data['plan']['ideas'][1]['state'], 'open')
        self.assertEqual(len(self.articles(self.alice)), 1)

    def test_keeping_an_idea_twice_is_a_409_with_one_draft(self):
        plan_id = self.create().get_json()['id']
        url = '/api/content-plans/%d/ideas/1/keep' % plan_id
        self.client.post(url, headers=self.alice_auth)
        response = self.client.post(url, headers=self.alice_auth)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(),
                         {'error': 'This idea is already a draft.'})
        self.assertEqual(len(self.articles(self.alice)), 1)

    def test_edits_sent_with_the_keep_are_applied_and_checked(self):
        plan_id = self.create().get_json()['id']
        url = '/api/content-plans/%d/ideas/2/keep' % plan_id
        response = self.client.post(
            url, json={'edits': {'title': 'Edited title'}},
            headers=self.alice_auth)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['article']['title'],
                         'Edited title')
        url = '/api/content-plans/%d/ideas/3/keep' % plan_id
        for edits, message in (
                ({'title': ''}, 'Give the idea a title.'),
                ({'outline': ['one']}, 'The outline needs 3 to 7 headings.'),
                ('title', 'The changes must be an object.'),
                ({'unknown': 1},
                 'Only the title, angle, target keyword, outline and tags '
                 'can be changed.')):
            response = self.client.post(url, json={'edits': edits},
                                        headers=self.alice_auth)
            self.assertEqual(response.status_code, 400, edits)
            self.assertEqual(response.get_json(), {'error': message})
        self.assertEqual(self.ideas_of(plan_id)[2]['state'], 'open')

    def test_an_idea_that_does_not_exist_is_a_404(self):
        plan_id = self.create().get_json()['id']
        response = self.client.post(
            '/api/content-plans/%d/ideas/99/keep' % plan_id,
            headers=self.alice_auth)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(),
                         {'error': 'This idea does not exist.'})


class ContentPlanApiWithoutKeyTests(ApiCase):
    config = NoKeyConfig

    def test_a_planner_that_is_off_is_a_503_and_never_reaches_gemini(self):
        with serving() as post:
            response = self.client.post(
                '/api/content-plans', json={'brief': BRIEF},
                headers=self.alice_auth)
        self.assertEqual(post.call_count, 0)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {'error': OFF})

    def test_kept_ideas_still_become_drafts(self):
        plan_id = self.insert_plan(self.alice)
        response = self.client.post(
            '/api/content-plans/%d/ideas/1/keep' % plan_id,
            headers=self.alice_auth)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['article']['status'], 'draft')


class ArticleStatsApiTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.article, _, self.token = self.make_article(self.alice)

    def get(self, article, headers=None):
        return self.client.get('/api/articles/%d/stats' % article,
                               headers=headers or self.alice_auth)

    def test_the_author_gets_the_counts_and_the_rates(self):
        with self.app.app_context():
            article = db.session.get(Article, self.article)
            stats.record_view(article, visitor(1))
            stats.record_view(article, visitor(2))
            stats.record_read(article, visitor(1))
            stats.record_cta_click(article, self.token, visitor(1))
            db.session.commit()
        response = self.get(self.article)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'views': 2, 'reads': 1, 'cta_clicks': 1,
            'read_rate': 0.5, 'cta_click_rate': 0.5})

    def test_an_article_nobody_saw_has_zero_rates(self):
        draft, _, _ = self.make_article(self.alice, 'Draft', publish=False)
        for article in (self.article, draft):
            self.assertEqual(self.get(article).get_json(), {
                'views': 0, 'reads': 0, 'cta_clicks': 0,
                'read_rate': 0.0, 'cta_click_rate': 0.0})

    def test_it_needs_a_token(self):
        response = self.client.get('/api/articles/%d/stats' % self.article)
        self.assertEqual(response.status_code, 401)

    def test_an_article_of_someone_else_does_not_exist(self):
        response = self.get(self.article, self.bob_auth)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(),
                         {'error': 'This article does not exist.'})

    def test_an_unknown_or_out_of_range_id_is_a_404(self):
        for article in (999999, 0, 2 ** 63):
            self.assertEqual(self.get(article).status_code, 404, article)


class ReadScriptSourceTests(unittest.TestCase):
    """static/article_read.js read as text, so that what matters most about
    it is checked where node is not installed."""

    def setUp(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'app', 'static', 'article_read.js')
        with open(path, encoding='utf-8') as handle:
            self.source = handle.read()

    def test_a_read_is_sent_at_sixty_percent_of_the_article(self):
        self.assertRegex(self.source,
                         r'ARTICLE_READ_THRESHOLD\s*=\s*0\.6\s*;')
        self.assertRegex(self.source,
                         r'progress\(\)\s*<\s*ARTICLE_READ_THRESHOLD')
        self.assertRegex(
            self.source,
            r'\(window\.innerHeight\s*-\s*box\.top\)\s*/\s*box\.height')

    def test_a_read_is_sent_once(self):
        source = self.source
        self.assertEqual(source.count('fetch('), 1)
        self.assertLess(source.index('if (sent ||'),
                        source.index('sent = true;'))
        self.assertLess(source.index('sent = true;'), source.index('fetch('))
        for name in ('scroll', 'resize'):
            self.assertIn("window.removeEventListener('%s', check)" % name,
                          source)

    def test_it_writes_nothing_into_the_page_and_sends_nothing_of_the_reader(
            self):
        for name in ('innerHTML', 'outerHTML', 'insertAdjacentHTML',
                     'document.write', 'eval(', 'localStorage',
                     'document.cookie'):
            self.assertNotIn(name, self.source)
        self.assertRegex(self.source, r"method:\s*'POST'")
        self.assertNotRegex(self.source, r'\bbody\s*:')


class ProxyTimeoutTests(unittest.TestCase):
    # Gemini's timeout is 60 seconds a call and a plan makes two at most.
    WORST_CASE_SECONDS = 2 * 60

    def test_nginx_waits_for_a_plan_as_long_as_the_page_does(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'deployment', 'nginx', 'microblog')
        with open(path, encoding='utf-8') as handle:
            config = handle.read()
        found = re.search(
            r'location ~ \^/\(plan\|api/content-plans(?:\|[^)]+)?\)\$ \{'
            r'[^}]*'
            r'proxy_read_timeout (\d+)s;', config)
        self.assertIsNotNone(found)
        self.assertGreaterEqual(int(found.group(1)) * 1000,
                                plan_routes.PLAN_TIMEOUT_MS)

    def test_gunicorn_waits_for_a_plan_wherever_nginx_sends_it(self):
        root = os.path.dirname(os.path.abspath(__file__))
        timeouts = {}
        for parts in (('boot.sh',),
                      ('deployment', 'supervisor', 'microblog.conf')):
            with open(os.path.join(root, *parts), encoding='utf-8') as handle:
                found = re.search(r'--timeout (\d+)\b', handle.read())
            self.assertIsNotNone(found, parts)
            timeouts[parts[-1]] = int(found.group(1))
            self.assertGreater(timeouts[parts[-1]] * 1000,
                               plan_routes.PLAN_TIMEOUT_MS, parts)
            self.assertGreater(timeouts[parts[-1]], self.WORST_CASE_SECONDS,
                               parts)
        self.assertEqual(len(set(timeouts.values())), 1, timeouts)


# Runs static/article_read.js against a stand-in page and window. `tops` are
# where the top of the article is in the window, one for each step: the first
# is the page as it loads and each later one is a scroll. It prints how many
# requests had been sent after each step.
READ_SCRIPT_HARNESS = r'''
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const listeners = {};
const fetched = [];
let top = input.tops[0];
const window = {
  innerHeight: input.viewport,
  addEventListener: (name, callback) => {
    (listeners[name] = listeners[name] || []).push(callback);
  },
  removeEventListener: (name, callback) => {
    listeners[name] = (listeners[name] || []).filter((item) => item !== callback);
  }
};
const article = {
  dataset: {readEndpoint: '/a/7/read'},
  getBoundingClientRect: () => ({top, height: input.height})
};
let ready;
const page = {
  querySelector: () => (input.present ? article : null),
  addEventListener: (name, callback) => { ready = callback; }
};
const fakeFetch = (url, options) => {
  fetched.push({url, method: options.method, keepalive: options.keepalive});
  return input.fails ? Promise.reject(new TypeError('down')) : Promise.resolve({});
};
(async () => {
  const run = new Function('document', 'window', 'fetch',
                           fs.readFileSync(input.path, 'utf8'));
  run(page, window, fakeFetch);
  ready();
  const counts = [fetched.length];
  for (const next of input.tops.slice(1)) {
    top = next;
    for (const callback of (listeners.scroll || []).slice()) {
      callback();
    }
    counts.push(fetched.length);
  }
  await new Promise((resolve) => setImmediate(resolve));
  console.log(JSON.stringify({
    counts, fetched, scrollListeners: (listeners.scroll || []).length
  }));
})();
'''

# Runs static/content_plan.js against a stand-in form and a stand-in fetch.
PLAN_SCRIPT_HARNESS = r'''
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const element = (fields) => Object.assign(
  {hidden: false, textContent: '', dataset: {}}, fields);
const handlers = {};
const form = element({
  dataset: {failed: input.failed, timeoutMs: input.timeoutMs},
  getAttribute: () => '/plan',
  addEventListener: (name, callback) => { handlers[name] = callback; }
});
const button = element({disabled: false});
const working = element({hidden: true});
const error = element({hidden: true});
const elements = {
  'plan-form': form, 'plan-submit': button, 'plan-working': working,
  'plan-error': error
};
let ready;
let assigned = null;
const windowHandlers = {};
const window = {
  location: {assign: (url) => { assigned = url; }},
  addEventListener: (name, callback) => { windowHandlers[name] = callback; }
};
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
let calls = 0;
class FakeFormData {}
class FakeParser {
  parseFromString(text) {
    const match = /data-testid="plan-error"[^>]*>([^<]*)</.exec(text);
    return {querySelector: () => (match ? {textContent: match[1]} : null)};
  }
}
const fakeFetch = (url, options) => {
  calls += 1;
  return new Promise((resolve, reject) => {
    if (input.fetch === 'never') {
      options.signal.addEventListener('abort', () => reject(new Error('aborted')));
    } else if (input.fetch === 'network') {
      reject(new TypeError('network down'));
    } else {
      resolve({ok: input.ok, redirected: input.redirected, url: '/plan/5',
               text: async () => input.text || ''});
    }
  });
};
const snapshot = () => ({
  disabled: button.disabled, working: !working.hidden,
  error: error.hidden ? null : error.textContent
});
const flush = () => new Promise((resolve) => setImmediate(resolve));
(async () => {
  const run = new Function(
    'document', 'window', 'fetch', 'setTimeout', 'clearTimeout',
    'AbortController', 'FormData', 'DOMParser',
    fs.readFileSync(input.path, 'utf8'));
  run(page, window, fakeFetch, fakeSetTimeout, fakeClearTimeout,
      AbortController, FakeFormData, FakeParser);
  ready();
  const event = {prevented: false, preventDefault() { this.prevented = true; }};
  handlers.submit(event);
  const during = snapshot();
  if (input.again) {
    handlers.submit({preventDefault() {}});
  }
  await flush();
  if (input.fetch === 'never') {
    timers[0].callback();
    await flush();
  }
  const after = snapshot();
  if (input.back) {
    windowHandlers.pageshow({persisted: true});
  }
  console.log(JSON.stringify({
    prevented: event.prevented, during, after, restored: snapshot(), assigned,
    calls, delay: timers[0].delay, cleared: timers[0].cleared
  }));
})();
'''


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ReadScriptTests(WebTestCase):
    def run_script(self, **case):
        case['path'] = os.path.join(self.app.static_folder, 'article_read.js')
        case.setdefault('present', True)
        case.setdefault('viewport', 800)
        case.setdefault('height', 2000)
        done = subprocess.run(
            ['node', '-e', READ_SCRIPT_HARNESS], input=json.dumps(case),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_read_is_sent_once_when_sixty_percent_has_been_scrolled(self):
        result = self.run_script(tops=[700, 300, -399, -400, -900])
        self.assertEqual(result['counts'], [0, 0, 0, 1, 1])
        self.assertEqual(result['fetched'], [
            {'url': '/a/7/read', 'method': 'POST', 'keepalive': True}])
        self.assertEqual(result['scrollListeners'], 0)

    def test_a_short_article_that_fits_the_window_is_read_on_load(self):
        result = self.run_script(tops=[100], height=400)
        self.assertEqual(result['counts'], [1])

    def test_a_page_with_no_article_does_nothing(self):
        result = self.run_script(tops=[0, -5000], present=False)
        self.assertEqual(result['counts'], [0, 0])
        self.assertEqual(result['scrollListeners'], 0)

    def test_a_failed_request_is_not_an_error_on_the_page(self):
        result = self.run_script(tops=[-1500], fails=True)
        self.assertEqual(result['counts'], [1])


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class PlanScriptTests(WebTestCase):
    def run_script(self, **case):
        case['path'] = os.path.join(self.app.static_folder, 'content_plan.js')
        case.setdefault('failed', FAILED)
        case.setdefault('timeoutMs', str(plan_routes.PLAN_TIMEOUT_MS))
        done = subprocess.run(
            ['node', '-e', PLAN_SCRIPT_HARNESS], input=json.dumps(case),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_form_shows_a_working_state_while_it_waits(self):
        result = self.run_script(fetch='answer', ok=True, redirected=True)
        self.assertTrue(result['prevented'])
        self.assertEqual(result['during'], {
            'disabled': True, 'working': True, 'error': None})

    def test_a_made_plan_opens_its_page_and_the_form_stays_off(self):
        result = self.run_script(fetch='answer', ok=True, redirected=True)
        self.assertEqual(result['assigned'], '/plan/5')
        self.assertTrue(result['after']['disabled'])
        self.assertTrue(result['cleared'])

    def test_the_message_of_a_refusal_is_shown_and_the_form_is_free(self):
        page = '<div data-testid="plan-error" role="alert">Describe it.</div>'
        result = self.run_script(fetch='answer', ok=False, redirected=False,
                                 text=page)
        self.assertIsNone(result['assigned'])
        self.assertEqual(result['after'], {
            'disabled': False, 'working': False, 'error': 'Describe it.'})

    def test_a_refusal_without_a_message_says_the_plan_failed(self):
        result = self.run_script(fetch='answer', ok=False, redirected=False,
                                 text='<p>Nope</p>')
        self.assertEqual(result['after']['error'], FAILED)

    def test_a_network_failure_says_the_plan_failed(self):
        result = self.run_script(fetch='network')
        self.assertEqual(result['after'], {
            'disabled': False, 'working': False, 'error': FAILED})

    def test_the_script_waits_longer_than_the_server_does(self):
        result = self.run_script(fetch='never')
        self.assertEqual(result['during']['working'], True)
        self.assertEqual(result['delay'], plan_routes.PLAN_TIMEOUT_MS)
        self.assertGreater(result['delay'], 60 * 1000)
        self.assertEqual(result['after'], {
            'disabled': False, 'working': False, 'error': FAILED})

    def test_a_second_submit_while_waiting_sends_nothing(self):
        result = self.run_script(fetch='never', again=True)
        self.assertEqual(result['calls'], 1)

    def test_coming_back_to_the_page_frees_the_form(self):
        result = self.run_script(fetch='answer', ok=True, redirected=True,
                                 back=True)
        self.assertTrue(result['after']['disabled'])
        self.assertEqual(result['restored']['disabled'], False)


if __name__ == '__main__':
    unittest.main(verbosity=2)
