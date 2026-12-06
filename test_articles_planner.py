#!/usr/bin/env python
from datetime import datetime, timedelta, timezone
import itertools
import json
import unittest
from unittest import mock
from flask import current_app
import requests
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, OperationalError
from app import create_app, db, usage
from app.articles import ArticleError, cadence, planner, service
from app.models import (
    Article, ArticleSlug, ArticleTag, AuthorCadence, ContentPlan, CtaDomain,
    GeminiCall, UsageCounter, User)
from config import Config

FAKE_KEY = 'test-gemini-key'
POST_TARGET = 'app.gemini.requests.post'
FAILED = "Couldn't make a plan, try again"
OFF = 'The content planner is not available right now.'
BRIEF = 'Founders who want to write weekly and grow an audience'
# A Sunday: Monday 7 December is the next weekday.
NOW = datetime(2026, 12, 6, 10, 0)
# For the real article service, which refuses a time that has passed: a
# Sunday, so Monday 4, Wednesday 6 and Friday 8 January are the next slots,
# whenever the tests run. PAST is a Sunday that has gone.
FUTURE = datetime(2100, 1, 3, 10, 0)
PAST = datetime(2020, 1, 5, 10, 0)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'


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


def plan_text(count=5, **changes):
    return json.dumps(
        {'ideas': [idea(n, **changes) for n in range(1, count + 1)]})


def plan_answer(count=5, **changes):
    return upstream(200, answer(plan_text(count, **changes)))


def message_of(error):
    with current_app.test_request_context():
        return str(error.message)


class PlannerCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email='%s@example.com' % username)
        db.session.add(user)
        db.session.commit()
        return user

    def make(self, user=None, count=5, brief=BRIEF, **changes):
        with serving(plan_answer(count, **changes)):
            return planner.make_plan(user or self.alice, brief)

    def stored_json(self, plan):
        """The ideas text as the database holds it in this transaction, which
        the loaded plan can lag behind: the swaps do not update it."""
        return db.session.scalar(
            sa.select(ContentPlan.ideas_json)
            .where(ContentPlan.id == plan.id))

    def stored_ideas(self, plan):
        return planner.load_ideas(self.stored_json(plan))

    def rewrite(self, plan, ideas):
        """Write `ideas` to the plan and commit, as another request would."""
        db.session.execute(
            sa.update(ContentPlan).where(ContentPlan.id == plan.id)
            .values(ideas_json=json.dumps(ideas))
            .execution_options(synchronize_session=False))
        db.session.commit()

    def stale(self, plan):
        """The plan as a request that read it earlier still holds it."""
        return mock.Mock(id=plan.id, user_id=plan.user_id,
                         ideas_json=self.stored_json(plan))

    def stored_status(self, plan):
        return db.session.scalar(
            sa.select(ContentPlan.status).where(ContentPlan.id == plan.id))

    def plan_count(self):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(ContentPlan))

    def article_count(self):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(Article))

    def gemini_rows(self):
        return db.session.scalars(
            sa.select(GeminiCall).order_by(GeminiCall.id)).all()

    def reset_usage(self):
        db.session.execute(sa.delete(UsageCounter))
        db.session.commit()

    def refused(self, status, call, *args, **kwargs):
        with self.assertRaises(ArticleError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception


class FakedServicesCase(PlannerCase):
    """The article service stood in for by fakes that write the same rows, so
    these tests run against the planner alone and on any clock. They are
    autospecced, so a call that does not fit the real signature fails. The
    real services are used by RealServicesTests."""

    def setUp(self):
        super().setUp()
        self.slugs = itertools.count(1)
        self.mocks = {}
        fakes = (('create_article', self.fake_create),
                 ('schedule_article', self.fake_schedule),
                 ('delete_article', self.fake_delete))
        for name, fake in fakes:
            patcher = mock.patch.object(
                service, name, autospec=True, side_effect=fake)
            self.mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)

    def fake_create(self, author, *, title, body_md, tags=(),
                    cover_gif_url=None, cta=None):
        article = Article(
            author_id=author.id, title=title, body_md=body_md,
            slug='draft-%d' % next(self.slugs), status='draft')
        db.session.add(article)
        db.session.commit()
        return article

    def fake_schedule(self, author, article, publish_at):
        article.status = 'scheduled'
        article.scheduled_for = publish_at
        db.session.commit()
        return article

    def fake_delete(self, author, article):
        db.session.delete(article)
        db.session.commit()


class MakePlanTests(PlannerCase):
    def test_saves_a_plan_of_numbered_open_ideas(self):
        with serving(plan_answer(5)) as post:
            plan = planner.make_plan(self.alice, '  %s  ' % BRIEF)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(plan.user_id, self.alice.id)
        self.assertEqual(plan.brief, BRIEF)
        self.assertEqual(plan.status, 'ready')
        self.assertEqual(plan.prompt_version, 'p1')
        ideas = planner.load_ideas(plan)
        self.assertEqual([i['n'] for i in ideas], [1, 2, 3, 4, 5])
        self.assertEqual({i['state'] for i in ideas}, {'open'})
        self.assertEqual({i['article_id'] for i in ideas}, {None})
        self.assertEqual(ideas[0]['title'], 'Idea 1')
        self.assertEqual(ideas[0]['angle'], 'Why idea 1 is worth reading.')
        self.assertEqual(ideas[0]['target_keyword'], 'keyword 1')
        self.assertEqual(ideas[0]['outline'], ['Intro', 'Body', 'Wrap up'])
        self.assertEqual(ideas[0]['suggested_tags'], ['writing', 'tips'])
        self.assertEqual(self.plan_count(), 1)

    def test_the_call_is_recorded_and_counted(self):
        self.make()
        rows = self.gemini_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].feature, 'content_plan')
        self.assertEqual(rows[0].prompt_version, 'p1')
        self.assertEqual(rows[0].user_id, self.alice.id)
        self.assertEqual(rows[0].outcome, 'ok')
        self.assertEqual(usage.used('plan', self.alice.id, 'day'), 1)

    def test_the_prompt_carries_the_brief_and_asks_for_json(self):
        with serving(plan_answer()) as post:
            planner.make_plan(self.alice, BRIEF)
        body = post.call_args.kwargs['json']
        text = body['contents'][0]['parts'][0]['text']
        self.assertIn(BRIEF, text)
        self.assertEqual(
            body['generationConfig']['responseMimeType'], 'application/json')

    def test_four_and_eight_ideas_are_enough(self):
        for count in (4, 8):
            with self.subTest(count=count):
                self.reset_usage()
                plan = self.make(count=count)
                self.assertEqual(len(planner.load_ideas(plan)), count)

    def test_a_bare_list_of_ideas_is_accepted(self):
        text = json.dumps([idea(n) for n in range(1, 5)])
        with serving(upstream(200, answer(text))):
            plan = planner.make_plan(self.alice, BRIEF)
        self.assertEqual(len(planner.load_ideas(plan)), 4)

    def test_the_text_of_an_idea_is_tidied(self):
        plan = self.make(
            title='  Spaced   out  ',
            outline=['## Intro', '  1.  Body  ', 'Wrap\nup'],
            suggested_tags=['#Writing Tips', 'Writing', 'WRITING', ' '])
        first = planner.load_ideas(plan)[0]
        self.assertEqual(first['title'], 'Spaced out')
        self.assertEqual(first['outline'], ['Intro', '1. Body', 'Wrap up'])
        self.assertEqual(first['suggested_tags'], ['writingtips', 'writing'])

    def test_an_answer_of_the_wrong_shape_is_never_saved(self):
        bad = {
            'not json': 'sorry, I cannot',
            'no ideas': json.dumps({'plans': []}),
            'a string': json.dumps('ideas'),
            'three ideas': plan_text(3),
            'nine ideas': plan_text(9),
            'ideas that are not objects': json.dumps(
                {'ideas': ['a', 'b', 'c', 'd']}),
            'blank title': plan_text(5, title='   '),
            'long title': plan_text(5, title='x' * 121),
            'no angle': plan_text(5, angle=None),
            'long angle': plan_text(5, angle='x' * 501),
            'no keyword': plan_text(5, target_keyword=''),
            'two headings': plan_text(5, outline=['a', 'b']),
            'eight headings': plan_text(5, outline=list('abcdefgh')),
            'long heading': plan_text(5, outline=['a', 'b', 'c' * 121]),
            'outline not a list': plan_text(5, outline='a, b, c'),
            'heading not text': plan_text(5, outline=['a', 'b', 3]),
            'tags not a list': plan_text(5, suggested_tags='a,b'),
            'tag not a word': plan_text(5, suggested_tags=['fine', 'no!']),
            'too many tags': plan_text(
                5, suggested_tags=['t%d' % n for n in range(11)]),
            'NUL in a title': plan_text(5, title='a\u0000b'),
            'NUL in an angle': plan_text(5, angle='a\u0000b'),
            'NUL in a keyword': plan_text(5, target_keyword='a\u0000b'),
            'NUL in a heading': plan_text(
                5, outline=['a', 'b', 'c\u0000']),
            'NUL in a tag': plan_text(5, suggested_tags=['a\u0000b']),
            'surrogate in a title': plan_text(5, title='a\ud800b'),
            'surrogate in an angle': plan_text(5, angle='a\udfffb'),
            'surrogate in a keyword': plan_text(5, target_keyword='\ud800'),
            'surrogate in a heading': plan_text(
                5, outline=['a', 'b', 'c\ud800']),
            'surrogate in a tag': plan_text(5, suggested_tags=['a\ud800b']),
        }
        for name, text in bad.items():
            with self.subTest(name):
                self.reset_usage()
                with serving(upstream(200, answer(text)),
                             upstream(200, answer(text))) as post:
                    error = self.refused(
                        503, planner.make_plan, self.alice, BRIEF)
                self.assertEqual(message_of(error), FAILED)
                self.assertEqual(post.call_count, 2)
                self.assertEqual(self.plan_count(), 0)

    def test_one_repair_call_can_save_the_plan(self):
        with serving(upstream(200, answer('nope')), plan_answer()) as post:
            plan = planner.make_plan(self.alice, BRIEF)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(len(planner.load_ideas(plan)), 5)
        self.assertEqual([r.outcome for r in self.gemini_rows()],
                         ['bad_schema', 'ok'])
        self.assertEqual(usage.used('plan', self.alice.id, 'day'), 1)

    def test_a_lone_surrogate_in_an_answer_gets_the_repair_call(self):
        with serving(plan_answer(5, title='a\ud800b'),
                     plan_answer()) as post:
            plan = planner.make_plan(self.alice, BRIEF)
        self.assertEqual(post.call_count, 2)
        self.assertEqual([r.outcome for r in self.gemini_rows()],
                         ['bad_schema', 'ok'])
        self.assertEqual(len(planner.load_ideas(plan)), 5)
        self.assertEqual(self.plan_count(), 1)

    def test_no_transaction_is_open_while_gemini_answers(self):
        seen = []

        def answering(*args, **kwargs):
            seen.append(db.session.in_transaction())
            return plan_answer()

        with mock.patch(POST_TARGET, side_effect=answering):
            planner.make_plan(self.alice, BRIEF)
        self.assertEqual(seen, [False])

    def test_a_failed_call_is_a_503_and_saves_nothing(self):
        with serving(upstream(500, {})) as post:
            error = self.refused(503, planner.make_plan, self.alice, BRIEF)
        self.assertEqual(message_of(error), FAILED)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.plan_count(), 0)
        self.assertEqual([r.outcome for r in self.gemini_rows()],
                         ['http_error'])

    def test_a_timeout_is_a_503_and_saves_nothing(self):
        with mock.patch(POST_TARGET, side_effect=requests.Timeout()):
            error = self.refused(503, planner.make_plan, self.alice, BRIEF)
        self.assertEqual(message_of(error), FAILED)
        self.assertEqual(self.plan_count(), 0)
        self.assertEqual([r.outcome for r in self.gemini_rows()],
                         ['timeout'])

    def test_the_sixth_plan_in_a_day_is_a_429(self):
        for _ in range(5):
            self.make()
        with serving() as post:
            self.refused(429, planner.make_plan, self.alice, BRIEF)
        post.assert_not_called()
        self.assertEqual(self.plan_count(), 5)
        self.assertEqual(usage.used('plan', self.alice.id, 'day'), 5)

    def test_the_limit_is_per_author_and_per_day(self):
        for _ in range(5):
            self.make()
        self.make(user=self.bob)
        tomorrow = datetime.now(timezone.utc).replace(
            tzinfo=None) + timedelta(days=1)
        with mock.patch('app.usage.utcnow', return_value=tomorrow):
            self.make()
        self.assertEqual(self.plan_count(), 7)

    def test_a_plan_that_failed_still_counts(self):
        for _ in range(5):
            with serving(upstream(500, {})):
                self.refused(503, planner.make_plan, self.alice, BRIEF)
        with serving() as post:
            self.refused(429, planner.make_plan, self.alice, BRIEF)
        post.assert_not_called()

    def test_without_a_key_nothing_is_counted_or_sent(self):
        self.app.config['GEMINI_API_KEY'] = None
        with serving() as post:
            error = self.refused(503, planner.make_plan, self.alice, BRIEF)
        self.assertEqual(message_of(error), OFF)
        post.assert_not_called()
        self.assertEqual(usage.used('plan', self.alice.id, 'day'), 0)
        self.assertEqual(
            db.session.scalar(
                sa.select(sa.func.count()).select_from(UsageCounter)), 0)
        self.assertEqual(self.gemini_rows(), [])
        self.assertEqual(self.plan_count(), 0)

    def test_the_brief_is_checked_before_anything_is_spent(self):
        for brief in (None, 5, '', '   \n', 'x' * 501, 'a\x00b', '\ud800',
                      'a\udfffb', 'a\ud83d b'):
            with self.subTest(brief=brief):
                with serving() as post:
                    self.refused(400, planner.make_plan, self.alice, brief)
                post.assert_not_called()
                self.assertEqual(usage.used('plan', self.alice.id, 'day'), 0)
        self.assertEqual(self.plan_count(), 0)

    def test_a_brief_of_500_characters_is_fine(self):
        plan = self.make(brief='x' * 500)
        self.assertEqual(plan.brief, 'x' * 500)

    def test_a_character_outside_the_basic_plane_is_fine(self):
        brief = 'Writers of \U00010400 and \u00e9'
        plan = self.make(brief=brief)
        self.assertEqual(plan.brief, brief)
        self.assertEqual(db.session.get(ContentPlan, plan.id).brief, brief)


class ValidatorTests(PlannerCase):
    def test_clean_ideas_returns_the_five_fields_of_each_idea(self):
        ideas = planner.clean_ideas(json.loads(plan_text(4)))
        self.assertEqual(len(ideas), 4)
        for one in ideas:
            self.assertEqual(set(one), set(planner.FIELDS))

    def test_a_bad_shape_is_a_value_error_not_a_service_error(self):
        for value in (None, 5, 'x', [], {}, {'ideas': 'x'}, [1, 2, 3, 4],
                      json.loads(plan_text(3)), json.loads(plan_text(9)),
                      json.loads(plan_text(5, title='a\x00b')),
                      json.loads(plan_text(5, title='a\ud800b')),
                      json.loads(plan_text(5, angle='a\ud800b')),
                      json.loads(plan_text(5, target_keyword='\udfff')),
                      json.loads(plan_text(5, outline=['a', 'b', '\ud800'])),
                      json.loads(plan_text(
                          5, suggested_tags=['a\ud800b']))):
            with self.subTest(value=repr(value)[:40]):
                with self.assertRaises(ValueError) as caught:
                    planner.clean_ideas(value)
                self.assertNotIsInstance(caught.exception, ArticleError)
                self.assertIsInstance(caught.exception, planner.IdeaError)


class PlanReadTests(PlannerCase):
    def test_get_plan_is_for_its_author_only(self):
        plan = self.make()
        self.assertEqual(planner.get_plan(self.alice, plan.id).id, plan.id)
        for who, plan_id in ((self.bob, plan.id), (self.alice, plan.id + 99),
                             (self.alice, str(plan.id)),
                             (self.alice, None)):
            with self.subTest(plan_id=plan_id):
                self.refused(404, planner.get_plan, who, plan_id)

    def test_list_plans_is_newest_first_and_own(self):
        first = self.make()
        second = self.make()
        self.make(user=self.bob)
        listed = planner.list_plans(self.alice)
        self.assertEqual([p.id for p in listed], [second.id, first.id])

    def test_plan_dict(self):
        plan = self.make()
        data = planner.plan_dict(plan)
        self.assertEqual(set(data), {
            'id', 'brief', 'status', 'created_at', 'ideas'})
        self.assertEqual(data['id'], plan.id)
        self.assertEqual(data['brief'], BRIEF)
        self.assertEqual(data['status'], 'ready')
        self.assertTrue(data['created_at'].endswith('Z'))
        self.assertEqual(len(data['ideas']), 5)


class KeepIdeaTests(FakedServicesCase):
    def test_a_kept_idea_is_a_draft_with_its_outline_as_headings(self):
        plan = self.make()
        article = planner.keep_idea(self.alice, plan, 2)
        create = self.mocks['create_article']
        create.assert_called_once()
        self.assertEqual(create.call_args.args, (self.alice,))
        self.assertEqual(create.call_args.kwargs, {
            'title': 'Idea 2',
            'body_md': '## Intro\n\n## Body\n\n## Wrap up\n',
            'tags': ['writing', 'tips']})
        self.assertEqual(article.status, 'draft')
        self.assertEqual(article.author_id, self.alice.id)
        ideas = self.stored_ideas(plan)
        self.assertEqual([i['state'] for i in ideas],
                         ['open', 'kept', 'open', 'open', 'open'])
        self.assertEqual(ideas[1]['article_id'], article.id)
        self.assertEqual({i['article_id'] for i in ideas if i['n'] != 2},
                         {None})

    def test_keeping_an_idea_twice_is_a_409(self):
        plan = self.make()
        planner.keep_idea(self.alice, plan, 1)
        self.refused(409, planner.keep_idea, self.alice, plan, 1)
        self.assertEqual(self.mocks['create_article'].call_count, 1)
        self.assertEqual(self.article_count(), 1)

    def test_two_ideas_make_two_drafts(self):
        plan = self.make()
        first = planner.keep_idea(self.alice, plan, 1)
        second = planner.keep_idea(self.alice, plan, 3)
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.article_count(), 2)

    def test_edits_are_applied_and_stay_on_the_idea(self):
        plan = self.make()
        planner.keep_idea(self.alice, plan, 1, edits={
            'title': 'A better title',
            'outline': ['One', 'Two', 'Three'],
            'suggested_tags': ['#Fresh']})
        kwargs = self.mocks['create_article'].call_args.kwargs
        self.assertEqual(kwargs['title'], 'A better title')
        self.assertEqual(kwargs['body_md'], '## One\n\n## Two\n\n## Three\n')
        self.assertEqual(kwargs['tags'], ['fresh'])
        first = self.stored_ideas(plan)[0]
        self.assertEqual(first['title'], 'A better title')
        self.assertEqual(first['outline'], ['One', 'Two', 'Three'])
        self.assertEqual(first['state'], 'kept')

    def test_bad_edits_make_no_draft(self):
        plan = self.make()
        for edits in ({'title': 'x' * 121}, {'outline': ['a', 'b']},
                      {'bogus': 'x'}, ['title'], {'title': 'a\ud800b'},
                      {'outline': ['a', 'b', 'c\udfff']}):
            with self.subTest(edits=edits):
                self.refused(400, planner.keep_idea, self.alice, plan, 1,
                             edits=edits)
        self.mocks['create_article'].assert_not_called()
        self.assertEqual(self.article_count(), 0)
        self.assertEqual(self.stored_ideas(plan)[0]['state'], 'open')

    def test_a_discarded_idea_cannot_be_kept(self):
        plan = self.make()
        planner.discard_idea(self.alice, plan, 4)
        self.refused(409, planner.keep_idea, self.alice, plan, 4)
        self.mocks['create_article'].assert_not_called()

    def test_an_unknown_idea_is_a_404(self):
        plan = self.make()
        for n in (0, 6, 99, -1, '1', 1.0, None, True):
            with self.subTest(n=n):
                self.refused(404, planner.keep_idea, self.alice, plan, n)
        self.mocks['create_article'].assert_not_called()

    def test_another_authors_plan_is_a_404(self):
        plan = self.make()
        self.refused(404, planner.keep_idea, self.bob, plan, 1)
        self.refused(404, planner.discard_idea, self.bob, plan, 1)
        self.refused(404, planner.edit_idea, self.bob, plan, 1,
                     {'title': 'Mine now'})
        self.refused(404, planner.keep_idea, self.alice, None, 1)
        self.mocks['create_article'].assert_not_called()
        self.assertEqual({i['state'] for i in self.stored_ideas(plan)},
                         {'open'})

    def test_the_idea_is_claimed_before_the_draft_is_made(self):
        plan = self.make()
        seen = []

        def create_and_look(author, **fields):
            seen.append(self.stored_ideas(plan)[0])
            return self.fake_create(author, **fields)

        self.mocks['create_article'].side_effect = create_and_look
        article = planner.keep_idea(self.alice, plan, 1)
        self.assertEqual(seen[0]['state'], 'kept')
        self.assertIsNone(seen[0]['article_id'])
        self.assertEqual(self.stored_ideas(plan)[0]['article_id'], article.id)

    def test_losing_a_race_for_an_idea_makes_no_draft(self):
        plan = self.make()
        stale = self.stale(plan)
        rival = planner.load_ideas(stale)
        rival[0].update(state='kept', article_id=999)
        self.rewrite(plan, rival)
        self.refused(409, planner.keep_idea, self.alice, stale, 1)
        self.mocks['create_article'].assert_not_called()
        self.assertEqual(self.article_count(), 0)
        self.assertEqual(self.stored_ideas(plan)[0]['article_id'], 999)

    def test_losing_the_idea_after_the_draft_was_made_deletes_the_draft(self):
        plan = self.make()
        rival = planner.load_ideas(plan)
        rival[0].update(state='kept', article_id=999)

        def create_and_lose(author, **fields):
            article = self.fake_create(author, **fields)
            self.rewrite(plan, rival)
            return article

        self.mocks['create_article'].side_effect = create_and_lose
        self.refused(409, planner.keep_idea, self.alice, plan, 1)
        self.mocks['delete_article'].assert_called_once()
        self.assertEqual(self.article_count(), 0)
        self.assertEqual(self.stored_ideas(plan)[0]['article_id'], 999)

    def test_a_draft_that_fails_leaves_the_idea_open_and_a_retry_makes_one(
            self):
        plan = self.make()
        failures = (
            ArticleError(400, 'no'),
            OperationalError('INSERT', {}, Exception('connection lost')),
            RuntimeError('boom'))
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                self.mocks['create_article'].side_effect = failure
                with self.assertRaises(type(failure)):
                    planner.keep_idea(self.alice, plan, 1)
                self.assertEqual(self.stored_ideas(plan)[0]['state'], 'open')
                self.assertIsNone(self.stored_ideas(plan)[0]['article_id'])
                self.assertEqual(self.article_count(), 0)
        self.mocks['create_article'].side_effect = self.fake_create
        article = planner.keep_idea(self.alice, plan, 1)
        self.assertEqual(self.article_count(), 1)
        self.assertEqual(self.stored_ideas(plan)[0]['state'], 'kept')
        self.assertEqual(self.stored_ideas(plan)[0]['article_id'], article.id)

    def test_a_failure_after_the_draft_deletes_it_and_opens_the_idea(self):
        plan = self.make()
        real_swap = planner.swap_idea
        calls = []

        def swap(*args):
            calls.append(args)
            if len(calls) == 2:
                raise OperationalError(
                    'UPDATE', {}, Exception('connection lost'))
            return real_swap(*args)

        with mock.patch.object(
                planner, 'swap_idea', autospec=True, side_effect=swap):
            with self.assertRaises(OperationalError):
                planner.keep_idea(self.alice, plan, 1)
        self.mocks['delete_article'].assert_called_once()
        self.assertEqual(self.article_count(), 0)
        self.assertEqual(self.stored_ideas(plan)[0]['state'], 'open')
        self.assertIsNone(self.stored_ideas(plan)[0]['article_id'])
        article = planner.keep_idea(self.alice, plan, 1)
        self.assertEqual(self.article_count(), 1)
        self.assertEqual(self.stored_ideas(plan)[0]['article_id'], article.id)


class DiscardAndEditTests(FakedServicesCase):
    def test_discarding_keeps_the_numbers(self):
        plan = self.make()
        result = planner.discard_idea(self.alice, plan, 2)
        self.assertEqual(result['n'], 2)
        self.assertEqual(result['state'], 'discarded')
        ideas = self.stored_ideas(plan)
        self.assertEqual([i['n'] for i in ideas], [1, 2, 3, 4, 5])
        self.assertEqual([i['state'] for i in ideas],
                         ['open', 'discarded', 'open', 'open', 'open'])

    def test_discarding_twice_does_nothing_more(self):
        plan = self.make()
        planner.discard_idea(self.alice, plan, 2)
        again = planner.discard_idea(self.alice, plan, 2)
        self.assertEqual(again['state'], 'discarded')

    def test_a_kept_idea_cannot_be_discarded(self):
        plan = self.make()
        planner.keep_idea(self.alice, plan, 1)
        self.refused(409, planner.discard_idea, self.alice, plan, 1)
        self.assertEqual(self.stored_ideas(plan)[0]['state'], 'kept')

    def test_discarding_an_unknown_idea_is_a_404(self):
        plan = self.make()
        self.refused(404, planner.discard_idea, self.alice, plan, 9)

    def test_edit_changes_only_the_fields_given(self):
        plan = self.make()
        result = planner.edit_idea(
            self.alice, plan, 3, {'title': 'New title'})
        self.assertEqual(result['title'], 'New title')
        stored = self.stored_ideas(plan)[2]
        self.assertEqual(stored['title'], 'New title')
        self.assertEqual(stored['angle'], 'Why idea 3 is worth reading.')
        self.assertEqual(stored['outline'], ['Intro', 'Body', 'Wrap up'])
        self.assertEqual(stored['state'], 'open')
        self.assertEqual(self.stored_ideas(plan)[1]['title'], 'Idea 2')

    def test_edit_can_change_every_field(self):
        plan = self.make()
        planner.edit_idea(self.alice, plan, 1, {
            'title': 'T', 'angle': 'A', 'target_keyword': 'K',
            'outline': ['x', 'y', 'z', 'w'],
            'suggested_tags': ['#Two Words', 'dup', 'DUP']})
        stored = self.stored_ideas(plan)[0]
        self.assertEqual(stored['title'], 'T')
        self.assertEqual(stored['angle'], 'A')
        self.assertEqual(stored['target_keyword'], 'K')
        self.assertEqual(stored['outline'], ['x', 'y', 'z', 'w'])
        self.assertEqual(stored['suggested_tags'], ['twowords', 'dup'])

    def test_a_bad_edit_changes_nothing(self):
        plan = self.make()
        bad = (
            {'title': ''}, {'title': 'x' * 121}, {'title': 5},
            {'angle': 'a' * 501}, {'target_keyword': 'k' * 81},
            {'outline': ['a', 'b']}, {'outline': 'abc'},
            {'outline': ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h']},
            {'suggested_tags': 'a'}, {'suggested_tags': ['bad tag!']},
            {'n': 9}, {'state': 'kept'}, {'article_id': 5}, {'bogus': 1},
            {'title': 'Fine', 'outline': ['a']}, 'title', None,
            {'title': 'a\x00b'}, {'angle': 'a\x00b'},
            {'target_keyword': 'a\x00b'}, {'outline': ['a', 'b', 'c\x00']},
            {'suggested_tags': ['a\x00b']},
            {'title': 'a\ud800b'}, {'angle': 'a\udfffb'},
            {'target_keyword': '\ud800'}, {'outline': ['a', 'b', 'c\ud800']},
            {'suggested_tags': ['a\ud800b']})
        for edits in bad:
            with self.subTest(edits=edits):
                self.refused(400, planner.edit_idea, self.alice, plan, 1,
                             edits)
        first = self.stored_ideas(plan)[0]
        self.assertEqual(first['title'], 'Idea 1')
        self.assertEqual(first['state'], 'open')
        self.assertEqual(first['n'], 1)

    def test_an_empty_edit_is_a_no_op(self):
        plan = self.make()
        result = planner.edit_idea(self.alice, plan, 1, {})
        self.assertEqual(result['title'], 'Idea 1')

    def test_a_kept_or_discarded_idea_cannot_be_edited(self):
        plan = self.make()
        planner.keep_idea(self.alice, plan, 1)
        planner.discard_idea(self.alice, plan, 2)
        self.refused(409, planner.edit_idea, self.alice, plan, 1,
                     {'title': 'Late'})
        self.refused(409, planner.edit_idea, self.alice, plan, 2,
                     {'title': 'Late'})
        self.assertEqual(self.stored_ideas(plan)[0]['title'], 'Idea 1')

    def test_editing_another_idea_from_a_stale_plan_is_no_conflict(self):
        plan = self.make()
        stale = self.stale(plan)
        planner.edit_idea(self.alice, plan, 1, {'title': 'From one tab'})
        result = planner.edit_idea(
            self.alice, stale, 2, {'title': 'From the other tab'})
        self.assertEqual(result['title'], 'From the other tab')
        ideas = self.stored_ideas(plan)
        self.assertEqual(ideas[0]['title'], 'From one tab')
        self.assertEqual(ideas[1]['title'], 'From the other tab')
        planner.discard_idea(self.alice, stale, 3)
        self.assertEqual(
            [i['state'] for i in self.stored_ideas(plan)][:3],
            ['open', 'open', 'discarded'])
        self.assertEqual(self.stored_ideas(plan)[0]['title'], 'From one tab')

    def test_a_stale_change_to_the_same_idea_is_a_409(self):
        plan = self.make()
        stale = self.stale(plan)
        planner.edit_idea(self.alice, plan, 1, {'title': 'Changed elsewhere'})
        self.refused(409, planner.edit_idea, self.alice, stale, 1,
                     {'title': 'Mine'})
        self.refused(409, planner.discard_idea, self.alice, stale, 1)
        self.refused(409, planner.keep_idea, self.alice, stale, 1)
        ideas = self.stored_ideas(plan)
        self.assertEqual(ideas[0]['title'], 'Changed elsewhere')
        self.assertEqual(ideas[0]['state'], 'open')
        self.mocks['create_article'].assert_not_called()

    def test_a_write_to_another_idea_during_the_swap_is_retried(self):
        plan = self.make()
        other = planner.load_ideas(plan)
        other[2]['title'] = 'Changed in a second tab'
        real_status = planner.plan_status
        calls = []

        def status_after_a_rival(ideas):
            if not calls:
                self.rewrite(plan, other)
            calls.append(ideas)
            return real_status(ideas)

        with mock.patch.object(
                planner, 'plan_status', side_effect=status_after_a_rival):
            planner.edit_idea(self.alice, plan, 1, {'title': 'Mine'})
        ideas = self.stored_ideas(plan)
        self.assertEqual(len(calls), 2)
        self.assertEqual(ideas[0]['title'], 'Mine')
        self.assertEqual(ideas[2]['title'], 'Changed in a second tab')

    def test_a_plan_that_keeps_changing_is_a_409_after_a_few_tries(self):
        plan = self.make()
        other = planner.load_ideas(plan)
        calls = []

        def another_rival(ideas):
            calls.append(ideas)
            other[2]['title'] = 'Rival %d' % len(calls)
            self.rewrite(plan, other)
            return planner.STATUS

        with mock.patch.object(
                planner, 'plan_status', side_effect=another_rival):
            self.refused(409, planner.edit_idea, self.alice, plan, 1,
                         {'title': 'Mine'})
        self.assertEqual(len(calls), planner.SWAP_ATTEMPTS)
        self.assertEqual(self.stored_ideas(plan)[0]['title'], 'Idea 1')


class PlanStatusTests(FakedServicesCase):
    def test_a_plan_is_done_when_every_idea_is_kept_or_discarded(self):
        plan = self.make(count=4)
        self.assertEqual(self.stored_status(plan), 'ready')
        planner.keep_idea(self.alice, plan, 1)
        planner.discard_idea(self.alice, plan, 2)
        planner.edit_idea(self.alice, plan, 3, {'title': 'Changed'})
        self.assertEqual(self.stored_status(plan), 'ready')
        planner.discard_idea(self.alice, plan, 3)
        self.assertEqual(self.stored_status(plan), 'ready')
        planner.keep_idea(self.alice, plan, 4)
        self.assertEqual(self.stored_status(plan), 'done')
        self.assertEqual(planner.plan_dict(plan)['status'], 'done')

    def test_discarding_the_last_open_idea_finishes_the_plan(self):
        plan = self.make(count=4)
        for n in (1, 2, 3, 4):
            planner.discard_idea(self.alice, plan, n)
        self.assertEqual(self.stored_status(plan), 'done')

    def test_a_keep_that_fails_does_not_finish_the_plan(self):
        plan = self.make(count=4)
        for n in (1, 2, 3):
            planner.discard_idea(self.alice, plan, n)
        self.mocks['create_article'].side_effect = ArticleError(400, 'no')
        self.refused(400, planner.keep_idea, self.alice, plan, 4)
        self.assertEqual(self.stored_ideas(plan)[3]['state'], 'open')
        self.assertEqual(self.stored_status(plan), 'ready')

    def test_an_edit_does_not_change_the_status(self):
        plan = self.make(count=4)
        for n in (1, 2, 3):
            planner.discard_idea(self.alice, plan, n)
        planner.edit_idea(self.alice, plan, 4, {'title': 'Changed'})
        self.assertEqual(self.stored_status(plan), 'ready')


class SetCadenceTests(PlannerCase):
    def test_saves_the_cadence_sorted(self):
        row = cadence.set_cadence(self.alice, 2, [5, 1])
        self.assertEqual(row.user_id, self.alice.id)
        self.assertEqual(row.per_week, 2)
        self.assertEqual(row.weekdays_json, '[1, 5]')
        self.assertEqual(cadence.get_cadence(self.alice).per_week, 2)
        self.assertEqual(cadence.cadence_weekdays(row), [1, 5])

    def test_setting_it_again_replaces_it(self):
        cadence.set_cadence(self.alice, 2, [5, 1])
        cadence.set_cadence(self.alice, 1, [3])
        rows = db.session.scalars(sa.select(AuthorCadence)).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].per_week, 1)
        self.assertEqual(rows[0].weekdays_json, '[3]')

    def test_it_is_the_authors_own(self):
        cadence.set_cadence(self.alice, 3, [1, 3, 5])
        self.assertIsNone(cadence.get_cadence(self.bob))
        cadence.set_cadence(self.bob, 1, [7])
        self.assertEqual(cadence.get_cadence(self.alice).per_week, 3)

    def test_a_cadence_that_does_not_fit_is_a_400(self):
        bad = (
            (0, []), (4, [1, 2, 3, 4]), (True, [1]), ('2', [1, 2]),
            (None, [1]), (2.0, [1, 2]), (2, [1]), (1, [1, 2]), (2, [1, 1]),
            (1, [0]), (1, [8]), (1, ['1']), (1, '1'), (1, None),
            (1, [True]), (1, [1.0]))
        for per_week, weekdays in bad:
            with self.subTest(per_week=per_week, weekdays=weekdays):
                self.refused(400, cadence.set_cadence, self.alice, per_week,
                             weekdays)
        self.assertIsNone(cadence.get_cadence(self.alice))

    def test_losing_the_race_to_create_the_row_updates_it(self):
        def lose_the_race(*args, **kwargs):
            db.session.execute(sa.insert(AuthorCadence).values(
                user_id=self.alice.id, per_week=1, weekdays_json='[7]'))
            raise IntegrityError('insert', {}, Exception('duplicate'))

        with mock.patch.object(db.session, 'begin_nested',
                               side_effect=lose_the_race):
            row = cadence.set_cadence(self.alice, 2, [4, 2])
        self.assertEqual(row.per_week, 2)
        self.assertEqual(row.weekdays_json, '[2, 4]')
        self.assertEqual(
            db.session.scalar(
                sa.select(sa.func.count()).select_from(AuthorCadence)), 1)

    def test_a_bad_change_keeps_the_old_cadence(self):
        cadence.set_cadence(self.alice, 2, [1, 5])
        self.refused(400, cadence.set_cadence, self.alice, 2, [1])
        self.assertEqual(cadence.get_cadence(self.alice).weekdays_json,
                         '[1, 5]')


class NextSlotsTests(PlannerCase):
    def setup_cadence(self, weekdays, user=None):
        cadence.set_cadence(user or self.alice, len(weekdays), weekdays)

    def test_slots_come_out_in_order_at_nine(self):
        self.setup_cadence([1, 3, 5])
        slots = cadence.next_slots(self.alice, 4, NOW)
        self.assertEqual(slots, [
            datetime(2026, 12, 7, 9, 0), datetime(2026, 12, 9, 9, 0),
            datetime(2026, 12, 11, 9, 0), datetime(2026, 12, 14, 9, 0)])
        self.assertEqual(slots, sorted(slots))

    def test_a_slot_is_later_than_after(self):
        self.setup_cadence([1, 3, 5])
        monday = datetime(2026, 12, 7, 9, 0)
        self.assertEqual(
            cadence.next_slots(self.alice, 2, monday),
            [datetime(2026, 12, 9, 9, 0), datetime(2026, 12, 11, 9, 0)])
        self.assertEqual(
            cadence.next_slots(
                self.alice, 1, monday - timedelta(minutes=1)), [monday])

    def test_now_is_the_default_for_after(self):
        self.setup_cadence([1])
        with mock.patch('app.articles.cadence.utcnow', return_value=NOW):
            slots = cadence.next_slots(self.alice, 2)
        self.assertEqual(
            slots, [datetime(2026, 12, 7, 9, 0), datetime(2026, 12, 14, 9, 0)])

    def test_an_aware_after_is_converted(self):
        self.setup_cadence([1])
        after = datetime(2026, 12, 6, 23, 0,
                         tzinfo=timezone(timedelta(hours=-5)))
        self.assertEqual(cadence.next_slots(self.alice, 1, after),
                         [datetime(2026, 12, 7, 9, 0)])

    def test_the_time_is_nine_in_the_authors_zone(self):
        self.alice.timezone = 'Asia/Ho_Chi_Minh'
        db.session.commit()
        self.setup_cadence([1])
        self.assertEqual(
            cadence.next_slots(self.alice, 2, NOW),
            [datetime(2026, 12, 7, 2, 0), datetime(2026, 12, 14, 2, 0)])

    def test_the_weekday_is_the_authors_own(self):
        self.alice.timezone = 'Pacific/Auckland'
        db.session.commit()
        self.setup_cadence([2])
        after = datetime(2026, 12, 7, 0, 0)
        self.assertEqual(cadence.next_slots(self.alice, 1, after),
                         [datetime(2026, 12, 7, 20, 0)])
        self.setup_cadence([1])
        after = datetime(2026, 12, 6, 12, 0)
        self.assertEqual(cadence.next_slots(self.alice, 1, after),
                         [datetime(2026, 12, 6, 20, 0)])

    def test_daylight_saving_time_moves_the_hour(self):
        self.alice.timezone = 'America/New_York'
        db.session.commit()
        self.setup_cadence([1, 5])
        after = datetime(2026, 3, 5, 12, 0)
        self.assertEqual(cadence.next_slots(self.alice, 3, after), [
            datetime(2026, 3, 6, 14, 0), datetime(2026, 3, 9, 13, 0),
            datetime(2026, 3, 13, 13, 0)])

    def test_an_unknown_zone_reads_as_utc(self):
        self.alice.timezone = 'Nowhere/Land'
        db.session.commit()
        self.setup_cadence([1])
        self.assertEqual(cadence.next_slots(self.alice, 1, NOW),
                         [datetime(2026, 12, 7, 9, 0)])

    def test_no_cadence_is_a_409(self):
        self.refused(409, cadence.next_slots, self.alice, 3, NOW)

    def test_a_cadence_with_no_usable_weekdays_is_no_cadence(self):
        for text in ('not json', '[]', '{}', '[9, "x"]', 'null'):
            with self.subTest(text=text):
                row = cadence.get_cadence(self.alice) or AuthorCadence(
                    user_id=self.alice.id, per_week=1)
                row.weekdays_json = text
                db.session.add(row)
                db.session.commit()
                self.refused(409, cadence.next_slots, self.alice, 1, NOW)

    def test_the_count_is_checked(self):
        self.setup_cadence([1])
        self.assertEqual(cadence.next_slots(self.alice, 0, NOW), [])
        self.assertEqual(len(cadence.next_slots(self.alice, 52, NOW)), 52)
        for count in (-1, 53, True, '3', None, 2.0):
            with self.subTest(count=count):
                self.refused(400, cadence.next_slots, self.alice, count, NOW)

    def test_after_must_be_a_datetime(self):
        self.setup_cadence([1])
        self.refused(400, cadence.next_slots, self.alice, 1, '2026-12-06')


class SchedulePlanDraftsTests(FakedServicesCase):
    def kept_plan(self, *numbers, user=None):
        user = user or self.alice
        plan = self.make(user=user)
        for n in numbers:
            planner.keep_idea(user, plan, n)
        return plan

    def run(self, plan, user=None):
        return cadence.schedule_plan_drafts(
            user or self.alice, plan, now=NOW)

    def schedule(self, plan, user=None):
        """The articles scheduled, when none was refused."""
        scheduled, refused = self.run(plan, user)
        self.assertEqual(refused, [])
        return scheduled

    def statuses(self):
        return {a.title: a.status
                for a in db.session.scalars(sa.select(Article)).all()}

    def test_drafts_take_the_next_slots_in_the_order_of_the_ideas(self):
        plan = self.kept_plan(3, 1)
        cadence.set_cadence(self.alice, 2, [1, 3])
        scheduled = self.schedule(plan)
        self.assertEqual([a.title for a in scheduled], ['Idea 1', 'Idea 3'])
        self.assertEqual([a.scheduled_for for a in scheduled], [
            datetime(2026, 12, 7, 9, 0), datetime(2026, 12, 9, 9, 0)])
        self.assertEqual({a.status for a in scheduled}, {'scheduled'})
        calls = self.mocks['schedule_article'].call_args_list
        self.assertEqual([c.args[0] for c in calls], [self.alice] * 2)
        self.assertEqual([c.args[1].title for c in calls],
                         ['Idea 1', 'Idea 3'])

    def test_a_day_that_has_an_article_is_skipped(self):
        plan = self.kept_plan(1, 2)
        cadence.set_cadence(self.alice, 2, [1, 3])
        other = self.fake_create(
            self.alice, title='Other', body_md='Text')
        self.fake_schedule(self.alice, other, datetime(2026, 12, 7, 9, 0))
        scheduled = self.schedule(plan)
        self.assertEqual([a.scheduled_for for a in scheduled], [
            datetime(2026, 12, 9, 9, 0), datetime(2026, 12, 14, 9, 0)])

    def test_another_authors_article_does_not_take_a_day(self):
        plan = self.kept_plan(1)
        cadence.set_cadence(self.alice, 1, [1])
        theirs = self.fake_create(self.bob, title='Theirs', body_md='Text')
        self.fake_schedule(self.bob, theirs, datetime(2026, 12, 7, 9, 0))
        scheduled = self.schedule(plan)
        self.assertEqual([a.scheduled_for for a in scheduled],
                         [datetime(2026, 12, 7, 9, 0)])

    def test_the_day_of_an_article_is_the_authors_own_day(self):
        self.alice.timezone = 'Pacific/Auckland'
        db.session.commit()
        plan = self.kept_plan(1)
        cadence.set_cadence(self.alice, 1, [2])
        other = self.fake_create(
            self.alice, title='Other', body_md='Text')
        self.fake_schedule(self.alice, other, datetime(2026, 12, 7, 20, 0))
        scheduled = self.schedule(plan)
        self.assertEqual([a.scheduled_for for a in scheduled],
                         [datetime(2026, 12, 14, 20, 0)])

    def test_scheduling_again_does_nothing(self):
        plan = self.kept_plan(1, 2)
        cadence.set_cadence(self.alice, 1, [1])
        self.assertEqual(len(self.schedule(plan)), 2)
        self.assertEqual(self.schedule(plan), [])
        self.assertEqual(self.mocks['schedule_article'].call_count, 2)

    def test_only_the_drafts_kept_from_the_plan_are_scheduled(self):
        plan = self.kept_plan(1, 2)
        loose = self.fake_create(self.alice, title='Loose', body_md='Text')
        gone = db.session.scalars(
            sa.select(Article).where(Article.title == 'Idea 2')).one()
        gone.status = 'published'
        db.session.commit()
        cadence.set_cadence(self.alice, 1, [1])
        scheduled = self.schedule(plan)
        self.assertEqual([a.title for a in scheduled], ['Idea 1'])
        self.assertEqual(db.session.get(Article, loose.id).status, 'draft')

    def test_a_plan_with_nothing_kept_schedules_nothing(self):
        plan = self.make()
        cadence.set_cadence(self.alice, 1, [1])
        self.assertEqual(self.schedule(plan), [])
        self.mocks['schedule_article'].assert_not_called()

    def test_no_cadence_is_a_409(self):
        plan = self.kept_plan(1)
        self.refused(409, cadence.schedule_plan_drafts, self.alice, plan,
                     now=NOW)
        self.mocks['schedule_article'].assert_not_called()

    def test_another_authors_plan_is_a_404(self):
        plan = self.kept_plan(1)
        cadence.set_cadence(self.bob, 1, [1])
        self.refused(404, cadence.schedule_plan_drafts, self.bob, plan)
        self.mocks['schedule_article'].assert_not_called()

    def refuse_idea_two(self):
        def refuse(author, article, publish_at):
            if article.title == 'Idea 2':
                raise ArticleError(400, 'Write the article first.')
            return self.fake_schedule(author, article, publish_at)

        self.mocks['schedule_article'].side_effect = refuse

    def test_a_refused_draft_does_not_stop_the_others(self):
        plan = self.kept_plan(1, 2, 3)
        cadence.set_cadence(self.alice, 3, [1, 3, 5])
        second = db.session.scalars(
            sa.select(Article).where(Article.title == 'Idea 2')).one().id
        self.refuse_idea_two()
        scheduled, refused = self.run(plan)
        self.assertEqual([a.title for a in scheduled], ['Idea 1', 'Idea 3'])
        self.assertEqual(refused, [(second, 400)])
        self.assertEqual(self.mocks['schedule_article'].call_count, 3)
        self.assertEqual(self.statuses(), {
            'Idea 1': 'scheduled', 'Idea 2': 'draft', 'Idea 3': 'scheduled'})
        self.assertEqual([a.scheduled_for for a in scheduled], [
            datetime(2026, 12, 7, 9, 0), datetime(2026, 12, 11, 9, 0)])

    def test_a_retry_schedules_only_what_is_left_on_the_open_day(self):
        plan = self.kept_plan(1, 2, 3)
        cadence.set_cadence(self.alice, 3, [1, 3, 5])
        self.refuse_idea_two()
        self.run(plan)
        self.mocks['schedule_article'].side_effect = self.fake_schedule
        scheduled, refused = self.run(plan)
        self.assertEqual(refused, [])
        self.assertEqual([(a.title, a.scheduled_for) for a in scheduled],
                         [('Idea 2', datetime(2026, 12, 9, 9, 0))])
        self.assertEqual(self.mocks['schedule_article'].call_count, 4)
        self.assertEqual(set(self.statuses().values()), {'scheduled'})
        self.assertEqual(self.run(plan), ([], []))
        self.assertEqual(self.mocks['schedule_article'].call_count, 4)

    def test_every_refusal_is_reported_with_its_own_code(self):
        plan = self.kept_plan(1, 2)
        cadence.set_cadence(self.alice, 2, [1, 3])
        refusals = {'Idea 1': ArticleError(409, 'Changed meanwhile.'),
                    'Idea 2': ArticleError(400, 'Pick a time.')}

        def refuse(author, article, publish_at):
            raise refusals[article.title]

        self.mocks['schedule_article'].side_effect = refuse
        ids = {a.title: a.id for a in db.session.scalars(sa.select(Article))}
        scheduled, refused = self.run(plan)
        self.assertEqual(scheduled, [])
        self.assertEqual(refused, [(ids['Idea 1'], 409), (ids['Idea 2'], 400)])
        self.assertEqual(set(self.statuses().values()), {'draft'})

    def test_an_error_that_is_not_the_services_is_not_swallowed(self):
        plan = self.kept_plan(1, 2)
        cadence.set_cadence(self.alice, 1, [1])
        self.mocks['schedule_article'].side_effect = RuntimeError('boom')
        with self.assertRaises(RuntimeError):
            self.run(plan)


class RealServicesTests(PlannerCase):
    """The planner and the cadence against the real article service, which
    nothing here stands in for: the drafts are real rows and the refusals
    are the service's own. The times are far in the future, because the
    service refuses one that has passed."""

    def setUp(self):
        super().setUp()
        db.session.add(CtaDomain(domain='example.com'))
        db.session.commit()

    def kept(self, plan, *numbers):
        return [planner.keep_idea(self.alice, plan, n) for n in numbers]

    def statuses(self):
        return {a.title: a.status
                for a in db.session.scalars(sa.select(Article)).all()}

    def count(self, model):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model))

    def test_kept_ideas_become_drafts_that_are_scheduled_in_order(self):
        plan = self.make()
        second, first = self.kept(plan, 2, 1)
        self.assertEqual(second.status, 'draft')
        self.assertEqual(second.author_id, self.alice.id)
        self.assertEqual(second.title, 'Idea 2')
        self.assertEqual(second.body_md, '## Intro\n\n## Body\n\n## Wrap up\n')
        self.assertEqual(service.tag_names_of(second), ['tips', 'writing'])
        self.assertEqual(self.stored_ideas(plan)[1]['article_id'], second.id)
        cadence.set_cadence(self.alice, 2, [1, 3])
        scheduled, refused = cadence.schedule_plan_drafts(
            self.alice, plan, now=FUTURE)
        self.assertEqual(refused, [])
        self.assertEqual([a.title for a in scheduled], ['Idea 1', 'Idea 2'])
        self.assertEqual([a.scheduled_for for a in scheduled], [
            datetime(2100, 1, 4, 9, 0), datetime(2100, 1, 6, 9, 0)])
        self.assertEqual(self.statuses(), {
            'Idea 1': 'scheduled', 'Idea 2': 'scheduled'})
        self.assertEqual(
            cadence.schedule_plan_drafts(self.alice, plan, now=FUTURE),
            ([], []))
        self.assertEqual(first.status, 'scheduled')

    def test_a_blank_body_and_a_link_off_the_list_are_refused_and_reported(
            self):
        plan = self.make()
        first, blank, linked = self.kept(plan, 1, 2, 3)
        blank_id, linked_id = blank.id, linked.id
        service.update_article(self.alice, blank, body_md='')
        service.update_article(self.alice, linked, cta={
            'label': 'Read more', 'url': 'https://example.com/read'})
        db.session.execute(sa.delete(CtaDomain))
        db.session.commit()
        cadence.set_cadence(self.alice, 3, [1, 3, 5])
        scheduled, refused = cadence.schedule_plan_drafts(
            self.alice, plan, now=FUTURE)
        self.assertEqual([a.title for a in scheduled], ['Idea 1'])
        self.assertEqual(refused, [(blank_id, 400), (linked_id, 400)])
        self.assertEqual(self.statuses(), {
            'Idea 1': 'scheduled', 'Idea 2': 'draft', 'Idea 3': 'draft'})

        service.update_article(self.alice, blank, body_md='## Intro\n')
        service.update_article(self.alice, linked, cta=None)
        scheduled, refused = cadence.schedule_plan_drafts(
            self.alice, plan, now=FUTURE)
        self.assertEqual(refused, [])
        self.assertEqual([(a.title, a.scheduled_for) for a in scheduled], [
            ('Idea 2', datetime(2100, 1, 6, 9, 0)),
            ('Idea 3', datetime(2100, 1, 8, 9, 0))])
        self.assertEqual(set(self.statuses().values()), {'scheduled'})
        self.assertEqual(
            cadence.schedule_plan_drafts(self.alice, plan, now=FUTURE),
            ([], []))

    def test_a_time_that_has_passed_is_refused_for_every_draft(self):
        plan = self.make()
        one, two = self.kept(plan, 1, 2)
        ids = [one.id, two.id]
        cadence.set_cadence(self.alice, 2, [1, 3])
        scheduled, refused = cadence.schedule_plan_drafts(
            self.alice, plan, now=PAST)
        self.assertEqual(scheduled, [])
        self.assertEqual(refused, [(ids[0], 400), (ids[1], 400)])
        self.assertEqual(self.statuses(), {
            'Idea 1': 'draft', 'Idea 2': 'draft'})
        scheduled, refused = cadence.schedule_plan_drafts(
            self.alice, plan, now=FUTURE)
        self.assertEqual(refused, [])
        self.assertEqual(len(scheduled), 2)
        self.assertEqual(set(self.statuses().values()), {'scheduled'})

    def test_losing_the_idea_after_the_draft_was_made_deletes_the_draft(self):
        plan = self.make()
        rival = planner.load_ideas(plan)
        rival[0].update(state='kept', article_id=999)
        real_create = service.create_article

        def create_and_lose(author, **fields):
            article = real_create(author, **fields)
            self.rewrite(plan, rival)
            return article

        with mock.patch.object(service, 'create_article', autospec=True,
                               side_effect=create_and_lose):
            self.refused(409, planner.keep_idea, self.alice, plan, 1)
        self.assertEqual(self.count(Article), 0)
        self.assertEqual(self.count(ArticleSlug), 0)
        self.assertEqual(self.count(ArticleTag), 0)
        self.assertEqual(self.stored_ideas(plan)[0]['article_id'], 999)
        self.assertEqual(self.stored_status(plan), 'ready')

    def test_a_crash_while_the_draft_is_made_leaves_nothing_behind(self):
        plan = self.make()
        crash = OperationalError('INSERT', {}, Exception('connection lost'))
        with mock.patch.object(service, 'set_article_tags', autospec=True,
                               side_effect=crash):
            with self.assertRaises(OperationalError):
                planner.keep_idea(self.alice, plan, 1)
        self.assertEqual(self.count(Article), 0)
        self.assertEqual(self.stored_ideas(plan)[0]['state'], 'open')
        self.assertEqual(self.stored_status(plan), 'ready')
        article = planner.keep_idea(self.alice, plan, 1)
        self.assertEqual(self.count(Article), 1)
        self.assertEqual(self.stored_ideas(plan)[0]['article_id'], article.id)

    def test_keeping_an_idea_twice_makes_one_real_draft(self):
        plan = self.make()
        planner.keep_idea(self.alice, plan, 1)
        self.refused(409, planner.keep_idea, self.alice, plan, 1)
        self.assertEqual(self.count(Article), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
