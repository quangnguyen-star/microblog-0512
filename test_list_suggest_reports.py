#!/usr/bin/env python
from contextlib import ExitStack
from datetime import datetime, timedelta
import json
import unittest
from unittest import mock
import requests
import sqlalchemy as sa
from sqlalchemy import event
from app import create_app, db, usage
from app.lists import ListError, reports, suggest
from app.lists import collections as collection_service
from app.lists.lists import MAX_ID, create_list, delete_list
from app.lists.members import add_member, leave_list
from app.models import (
    AuditLog, ContentReport, GeminiCall, ListMember, Notice, User, UserBlock,
    UserList, followers)
from config import Config

FAKE_KEY = 'test-gemini-key'
POST_TARGET = 'app.gemini.requests.post'
CLOCK = ('app.usage.utcnow', 'app.lists.suggest.utcnow',
         'app.lists.reports.utcnow')
NOON = datetime(2026, 12, 7, 12, 0, 0)
REFUSED_TEXT = ('a\x00b', 'a\ud800b', 'a\x07b', 'a\x1bb', 'a\x7fb',
                'a\x85b', 'a\rb', 'a‮b', 'a⁦b')


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    POSTS_PER_PAGE = 2
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'


class NoKeyConfig(TestConfig):
    GEMINI_API_KEY = None


def upstream(text):
    response = mock.Mock(status_code=200)
    response.json.return_value = {
        'candidates': [{'content': {'parts': [{'text': text}]}}]}
    return response


def answer(*names, **fields):
    return upstream(json.dumps({'usernames': list(names), **fields}))


def prompt_of(post):
    return post.call_args.kwargs['json']['contents'][0]['parts'][0]['text']


class Upstream:
    """Stands in for requests.post. It answers with `responses` in turn (the
    last one again when they run out; an exception is raised) and notes
    whether the session held a transaction as each call went out. An
    assertion raised in here would be taken for a failed call, so the test
    reads `in_transaction` afterwards instead."""

    def __init__(self, *responses):
        self.responses = list(responses) or [answer('bob')]
        self.in_transaction = []

    def __call__(self, *args, **kwargs):
        self.in_transaction.append(db.session.in_transaction())
        response = (self.responses.pop(0) if len(self.responses) > 1
                    else self.responses[0])
        if isinstance(response, Exception):
            raise response
        return response


def at(now):
    """Every clock of the quotas, held at `now`."""
    stack = ExitStack()
    for target in CLOCK:
        stack.enter_context(mock.patch(target, return_value=now))
    return stack


class QueryCounter:
    """The SQL statements the engine runs inside a `with` block."""
    def __enter__(self):
        self.statements = []
        event.listen(db.engine, 'before_cursor_execute', self.record)
        return self

    def __exit__(self, *exc_info):
        event.remove(db.engine, 'before_cursor_execute', self.record)

    def record(self, conn, cursor, statement, parameters, context,
               executemany):
        self.statements.append(statement)


class ListCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        self.dana = self.add_user('dana')
        self.erin = self.add_user('erin')
        self.mona = self.add_user('mona', is_moderator=True)
        self.ada = self.add_user('ada', is_admin=True)
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, **fields):
        user = User(username=username, email=username + '@example.com',
                    **fields)
        user.set_password('cat')
        db.session.add(user)
        return user

    def make(self, owner=None, name='Writers', description='People who write',
             is_public=True):
        return create_list(owner or self.alice, name, description, is_public)

    def make_collection(self, owner=None, name='Saved', is_public=True):
        return collection_service.create_collection(
            owner or self.alice, name, is_public=is_public)

    def join(self, user_list, *users):
        for user in users:
            add_member(user_list, self.alice, user)

    def follow(self, follower, followed):
        db.session.execute(followers.insert().values(
            follower_id=follower.id, followed_id=followed.id))
        db.session.commit()

    def block(self, blocker, blocked):
        db.session.add(UserBlock(blocker_id=blocker.id,
                                 blocked_id=blocked.id))
        db.session.commit()

    def count(self, model, *conditions):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model).where(*conditions))

    def auth(self, user):
        token = user.get_token()
        db.session.commit()
        return {'Authorization': 'Bearer ' + token}

    def call(self, method, url, user=None, **kwargs):
        headers = self.auth(user) if user is not None else {}
        return getattr(self.client, method)(url, headers=headers, **kwargs)

    def sign_in(self, user):
        client = self.app.test_client()
        response = client.post('/auth/login', data={
            'username': user.username, 'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def refused(self, status, function, *args, **kwargs):
        with self.assertRaises(ListError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception


class SuggestCase(ListCase):
    def ask(self, user_list, user=None, *fakes, **kwargs):
        """POST the suggestions of the list with `fake` standing in for
        Gemini; answers (response, fake)."""
        fake = fakes[0] if fakes else Upstream()
        with mock.patch(POST_TARGET, side_effect=fake):
            response = self.call(
                'post', '/api/lists/%d/suggestions' % user_list.id,
                user or self.alice, **kwargs)
        return response, fake

    def usernames(self, response):
        return [item['username'] for item in response.get_json()['items']]

    def gemini_rows(self):
        return db.session.scalars(
            sa.select(GeminiCall).order_by(GeminiCall.id)).all()


class SuggestPromptTests(SuggestCase):
    def test_the_prompt_carries_the_name_the_description_and_50_bios(self):
        user_list = self.make()
        members = [self.add_user('writer%02d' % number,
                                 about_me='bio-%03d' % number)
                   for number in range(60)]
        db.session.commit()
        self.join(user_list, *members)
        with mock.patch(POST_TARGET, side_effect=Upstream()) as post:
            self.call('post', '/api/lists/%d/suggestions' % user_list.id,
                      self.alice)
        prompt = prompt_of(post)
        self.assertIn('Writers', prompt)
        self.assertIn('People who write', prompt)
        self.assertEqual(prompt.count('- bio-'), suggest.BIO_LIMIT)
        self.assertIn('bio-059', prompt)
        self.assertIn('bio-010', prompt)
        self.assertNotIn('bio-009', prompt)

    def test_the_prompt_leaves_out_private_data(self):
        user_list = self.make()
        secret = self.make(name='Secret circle', description='hidden words',
                           is_public=False)
        friend = self.add_user('zed_friend', about_me='friend-bio')
        blocked = self.add_user('zed_blocked', about_me='blocked-bio')
        blocker = self.add_user('zed_blocker', about_me='blocker-bio')
        loud = self.add_user(
            'zed_loud', about_me='Find me at https://example.com or '
            'me@example.org and @someone')
        hidden = self.add_user('zed_hidden', about_me='hidden-bio')
        db.session.commit()
        self.join(user_list, friend, blocked, blocker, loud)
        self.join(secret, hidden)
        self.block(self.alice, blocked)
        self.block(blocker, self.alice)
        with mock.patch(POST_TARGET, side_effect=Upstream()) as post:
            self.call('post', '/api/lists/%d/suggestions' % user_list.id,
                      self.alice)
        prompt = prompt_of(post)
        self.assertIn('friend-bio', prompt)
        self.assertIn('Find me at', prompt)
        for text in ('blocked-bio', 'blocker-bio', 'hidden-bio',
                     'Secret circle', 'hidden words', 'example.com',
                     'example.org', 'someone', 'zed_', 'alice@'):
            self.assertNotIn(text, prompt)

    def test_a_bio_is_sent_on_one_line_without_control_characters(self):
        user_list = self.make()
        member = self.add_user('zed_member',
                               about_me='one\x07 two\nthree\tfour')
        db.session.commit()
        self.join(user_list, member)
        self.assertEqual(
            suggest.read_prompt_input(user_list.id, self.alice.id)[2],
            ['one two three four'])

    def test_an_empty_list_still_asks(self):
        user_list = self.make(description=None)
        with mock.patch(POST_TARGET, side_effect=Upstream()) as post:
            response = self.call(
                'post', '/api/lists/%d/suggestions' % user_list.id,
                self.alice)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Description: (none)', prompt_of(post))

    def test_no_transaction_is_open_while_gemini_answers(self):
        user_list = self.make()
        response, fake = self.ask(user_list)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(fake.in_transaction, [False])

    def test_a_repair_call_goes_out_with_no_transaction_too(self):
        user_list = self.make()
        fake = Upstream(upstream('not json'), answer('bob'))
        response, _ = self.ask(user_list, None, fake)
        self.assertEqual(fake.in_transaction, [False, False])
        self.assertEqual(self.usernames(response), ['bob'])


class SuggestAnswerTests(SuggestCase):
    def setUp(self):
        super().setUp()
        self.user_list = self.make()

    def ask_for(self, *names, **kwargs):
        response, _ = self.ask(self.user_list, None, Upstream(answer(*names)))
        self.assertEqual(response.status_code, 200)
        return response

    def test_only_accounts_that_can_be_added_are_kept(self):
        self.join(self.user_list, self.carol)
        left = self.add_user('lefty')
        db.session.commit()
        self.join(self.user_list, left)
        leave_list(self.user_list, left)
        self.block(self.alice, self.dana)
        self.block(self.erin, self.alice)
        response = self.ask_for(
            'bob', 'carol', 'dana', 'erin', 'lefty', 'ghost', 'alice',
            'mona')
        self.assertEqual(self.usernames(response), ['bob', 'mona'])
        body = response.get_json()
        self.assertEqual(body['source'], 'ai')
        self.assertIsNone(body['label'])
        self.assertFalse(body['unavailable'])
        self.assertEqual(body['items'][0]['id'], self.bob.id)

    def test_the_answer_is_read_in_order_and_cut_to_ten(self):
        users = [self.add_user('user%02d' % number) for number in range(14)]
        db.session.commit()
        names = [user.username for user in users]
        response = self.ask_for(*names, *names[:3])
        self.assertEqual(self.usernames(response), names[:suggest.LIMIT])

    def test_a_name_is_looked_up_with_an_at_sign_or_spaces(self):
        response = self.ask_for('  @bob  ', 'bob', '@@carol')
        self.assertEqual(self.usernames(response), ['bob', 'carol'])

    def test_a_link_or_an_email_address_is_never_passed_on(self):
        tricky = [self.add_user(name) for name in (
            'http://evil.example/x', 'www.evil.example', 'bob@example.com',
            'mailto:me', 'ｈｔｔｐ://evil.example')]
        db.session.commit()
        response = self.ask_for(*[user.username for user in tricky], 'bob')
        self.assertEqual(self.usernames(response), ['bob'])

    def test_nul_is_stripped_and_other_control_characters_drop_the_name(self):
        response = self.ask_for('ca\x00rol', 'bo\x07b', '\ud800dana',
                                'e\x1brin', 'mo\x00na')
        self.assertEqual(self.usernames(response), ['carol', 'mona'])

    def test_a_username_longer_than_a_username_is_dropped(self):
        response = self.ask_for('x' * 5000, 'bob')
        self.assertEqual(self.usernames(response), ['bob'])

    def test_the_answer_text_never_reaches_the_response(self):
        response = self.ask_for('bob', comment='visit http://evil.example',
                                reasons=['because'])
        self.assertEqual(
            response.get_json()['items'], [{'id': self.bob.id,
                                            'username': 'bob'}])
        self.assertNotIn('evil', response.get_data(as_text=True))

    def test_nothing_is_ever_added_to_the_list(self):
        self.ask_for('bob', 'carol')
        self.assertEqual(self.count(ListMember), 0)
        self.assertEqual(self.count(Notice), 0)

    def test_a_fenced_answer_is_read(self):
        text = '```json\n{"usernames": ["bob"]}\n```'
        response, _ = self.ask(self.user_list, None, Upstream(upstream(text)))
        self.assertEqual(self.usernames(response), ['bob'])

    def test_a_wrong_shape_gets_one_repair_call_and_then_the_fallback(self):
        self.join(self.user_list, self.bob)
        self.follow(self.bob, self.carol)
        for bad in ('{"names": ["carol"]}', '["carol"]', '"carol"', '5',
                    '{"usernames": "carol"}', '{"usernames": [5]}',
                    '{"usernames": [{"u": "carol"}]}', 'not json'):
            with self.subTest(bad=bad):
                fake = Upstream(upstream(bad))
                response, _ = self.ask(self.user_list, None, fake)
                self.assertEqual(len(fake.in_transaction), 2)
                body = response.get_json()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(body['source'], 'popular')
                self.assertTrue(body['unavailable'])

    def test_a_second_try_that_works_is_used(self):
        fake = Upstream(upstream('nope'), answer('bob'))
        response, _ = self.ask(self.user_list, None, fake)
        self.assertEqual(len(fake.in_transaction), 2)
        self.assertEqual(self.usernames(response), ['bob'])
        self.assertEqual([row.outcome for row in self.gemini_rows()],
                         ['bad_schema', 'ok'])

    def test_an_answer_with_no_usable_name_gives_the_fallback(self):
        self.join(self.user_list, self.bob)
        self.follow(self.bob, self.carol)
        response = self.ask_for('ghost', 'alice')
        body = response.get_json()
        self.assertEqual(body['source'], 'popular')
        self.assertEqual(body['label'], 'Popular with members')
        self.assertFalse(body['unavailable'])
        self.assertEqual(self.usernames(response), ['carol'])

    def test_the_call_is_recorded_under_the_feature(self):
        self.ask_for('bob')
        [row] = self.gemini_rows()
        self.assertEqual((row.feature, row.prompt_version, row.user_id,
                          row.outcome),
                         ('list_suggest', 'p1', self.alice.id, 'ok'))


class SuggestFallbackTests(SuggestCase):
    def setUp(self):
        super().setUp()
        self.user_list = self.make()
        self.top = self.add_user('top')
        self.mid = self.add_user('mid')
        self.low = self.add_user('low')
        self.fans = [self.add_user('fan%d' % number) for number in range(3)]
        db.session.commit()
        self.join(self.user_list, self.bob, self.carol)

    def popular_setup(self):
        for member in (self.bob, self.carol):
            self.follow(member, self.top)
        self.follow(self.bob, self.mid)
        self.follow(self.carol, self.low)
        for fan in self.fans:
            self.follow(fan, self.top)
        self.follow(self.fans[0], self.mid)

    def test_it_lists_the_most_followed_accounts_that_members_follow(self):
        self.popular_setup()
        self.follow(self.fans[1], self.erin)
        result = suggest.overview(self.user_list, self.alice)
        self.assertEqual([name for _, name in result.items],
                         ['top', 'mid', 'low'])
        self.assertEqual(result.source, 'popular')

    def test_it_applies_the_same_filters(self):
        self.popular_setup()
        gone = self.add_user('gone')
        db.session.commit()
        self.join(self.user_list, gone)
        leave_list(self.user_list, gone)
        for account in (self.bob, self.alice, gone, self.dana, self.erin):
            self.follow(self.carol, account)
        self.block(self.alice, self.dana)
        self.block(self.erin, self.alice)
        result = suggest.overview(self.user_list, self.alice)
        self.assertEqual([name for _, name in result.items],
                         ['top', 'mid', 'low'])

    def test_it_is_cut_to_ten(self):
        extras = [self.add_user('extra%02d' % number) for number in range(12)]
        db.session.commit()
        for extra in extras:
            self.follow(self.bob, extra)
        result = suggest.overview(self.user_list, self.alice)
        self.assertEqual(len(result.items), suggest.LIMIT)

    def test_a_list_nobody_follows_for_has_no_suggestions(self):
        result = suggest.overview(self.make(name='Empty'), self.alice)
        self.assertEqual(result.items, [])

    def test_the_get_answers_the_fallback_without_a_call_or_quota(self):
        self.popular_setup()
        with mock.patch(POST_TARGET) as post:
            response = self.call(
                'get', '/api/lists/%d/suggestions' % self.user_list.id,
                self.alice)
        post.assert_not_called()
        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body['source'], 'popular')
        self.assertEqual(body['label'], 'Popular with members')
        self.assertFalse(body['unavailable'])
        self.assertEqual(body['requests_left'], suggest.DAY_CAP)
        self.assertEqual([item['username'] for item in body['items']],
                         ['top', 'mid', 'low'])
        self.assertEqual(usage.used('list_suggest', self.alice.id, 'day'), 0)

    def test_a_failed_call_gives_the_fallback_and_counts(self):
        self.popular_setup()
        for failure, outcome in (
                (requests.Timeout(), 'timeout'),
                (mock.Mock(status_code=503), 'http_error'),
                (requests.ConnectionError(), 'http_error')):
            with self.subTest(outcome=outcome):
                db.session.execute(sa.delete(GeminiCall))
                db.session.commit()
                response, _ = self.ask(self.user_list, None,
                                       Upstream(failure))
                body = response.get_json()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(body['source'], 'popular')
                self.assertEqual(body['label'], 'Popular with members')
                self.assertTrue(body['unavailable'])
                self.assertTrue(body['message'])
                self.assertEqual([item['username'] for item in body['items']],
                                 ['top', 'mid', 'low'])
                self.assertEqual([row.outcome for row in self.gemini_rows()],
                                 [outcome])
        self.assertEqual(usage.used('list_suggest', self.alice.id, 'day'), 3)

    def test_no_transaction_is_open_while_a_failing_call_is_made(self):
        fake = Upstream(requests.Timeout())
        self.ask(self.user_list, None, fake)
        self.assertEqual(fake.in_transaction, [False])


class SuggestNoKeyTests(SuggestCase):
    config = NoKeyConfig

    def test_without_a_key_it_is_honest_and_costs_nothing(self):
        user_list = self.make()
        self.join(user_list, self.bob)
        self.follow(self.bob, self.carol)
        with mock.patch(POST_TARGET) as post:
            response = self.call(
                'post', '/api/lists/%d/suggestions' % user_list.id,
                self.alice)
        post.assert_not_called()
        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body['source'], 'popular')
        self.assertEqual(body['label'], 'Popular with members')
        self.assertTrue(body['unavailable'])
        self.assertIn('unavailable', body['message'])
        self.assertEqual([item['username'] for item in body['items']],
                         ['carol'])
        self.assertEqual(body['requests_left'], suggest.DAY_CAP)
        self.assertEqual(usage.used('list_suggest', self.alice.id, 'day'), 0)
        self.assertEqual(self.gemini_rows(), [])

    def test_a_missing_key_never_runs_into_the_cap(self):
        user_list = self.make()
        for _ in range(suggest.DAY_CAP + 2):
            response = self.call(
                'post', '/api/lists/%d/suggestions' % user_list.id,
                self.alice)
            self.assertEqual(response.status_code, 200)

    def test_manual_adding_still_works(self):
        user_list = self.make()
        response = self.call(
            'post', '/api/lists/%d/members' % user_list.id, self.alice,
            json={'username': 'bob'})
        self.assertEqual(response.status_code, 201)


class SuggestQuotaTests(SuggestCase):
    def test_the_eleventh_request_in_a_utc_day_is_a_429(self):
        user_list = self.make()
        fake = Upstream(answer('bob'))
        with at(NOON):
            for number in range(suggest.DAY_CAP):
                response, _ = self.ask(user_list, None, fake)
                self.assertEqual(response.status_code, 200, number)
            self.assertEqual(response.get_json()['requests_left'], 0)
            response, _ = self.ask(user_list, None, fake)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['Retry-After'], '43200')
        self.assertEqual(response.get_json()['error'], 'Too Many Requests')
        self.assertEqual(len(fake.in_transaction), suggest.DAY_CAP)

    def test_the_next_day_and_another_owner_start_again(self):
        user_list = self.make()
        other = self.make(self.bob, name='Other')
        fake = Upstream(answer('carol'))
        with at(NOON):
            for _ in range(suggest.DAY_CAP):
                self.ask(user_list, None, fake)
            self.assertEqual(
                self.ask(user_list, None, fake)[0].status_code, 429)
            self.assertEqual(
                self.ask(other, self.bob, fake)[0].status_code, 200)
        with at(NOON + timedelta(days=1)):
            self.assertEqual(
                self.ask(user_list, None, fake)[0].status_code, 200)

    def test_a_refused_request_makes_no_call(self):
        user_list = self.make()
        fake = Upstream(answer('bob'))
        with at(NOON):
            for _ in range(suggest.DAY_CAP + 3):
                self.ask(user_list, None, fake)
        self.assertEqual(len(fake.in_transaction), suggest.DAY_CAP)
        self.assertEqual(len(self.gemini_rows()), suggest.DAY_CAP)

    def test_the_alias_route_counts_against_the_same_quota(self):
        user_list = self.make()
        fake = Upstream(answer('bob'))
        with at(NOON), mock.patch(POST_TARGET, side_effect=fake):
            for _ in range(suggest.DAY_CAP):
                response = self.call(
                    'post', '/api/lists/%d/suggest' % user_list.id,
                    self.alice)
                self.assertEqual(response.status_code, 200)
            response = self.call(
                'post', '/api/lists/%d/suggestions' % user_list.id,
                self.alice)
        self.assertEqual(response.status_code, 429)

    def test_the_service_raises_with_a_wait_outside_a_request(self):
        user_list = self.make()
        with at(NOON), mock.patch(POST_TARGET, side_effect=Upstream()):
            for _ in range(suggest.DAY_CAP):
                suggest.suggest(user_list, self.alice)
            error = self.refused(429, suggest.suggest, user_list, self.alice)
        self.assertEqual(error.retry_after, 43200)


class SuggestAccessTests(SuggestCase):
    def test_somebody_else_gets_a_404_whatever_the_list(self):
        public = self.make()
        private = self.make(name='Private', is_public=False)
        mine = self.make(self.bob, name='Bobs')
        self.block(self.alice, self.carol)
        for user_list, user in ((public, self.bob), (private, self.bob),
                                (public, self.carol), (mine, self.alice)):
            for method in ('get', 'post'):
                with self.subTest(list=user_list.name, user=user.username,
                                  method=method):
                    with mock.patch(POST_TARGET) as post:
                        response = self.call(
                            method,
                            '/api/lists/%d/suggestions' % user_list.id, user)
                    self.assertEqual(response.status_code, 404)
                    post.assert_not_called()
        self.assertEqual(usage.used('list_suggest', self.bob.id, 'day'), 0)

    def test_a_removed_list_is_a_404_for_its_owner(self):
        user_list = self.make()
        user_list.moderation_status = 'removed'
        db.session.commit()
        response, _ = self.ask(user_list)
        self.assertEqual(response.status_code, 404)

    def test_no_token_is_a_401(self):
        user_list = self.make()
        for method in ('get', 'post'):
            response = self.call(
                method, '/api/lists/%d/suggestions' % user_list.id)
            self.assertEqual(response.status_code, 401)

    def test_an_id_no_list_can_have_is_a_404(self):
        for bad in (MAX_ID + 1, 2 ** 80, 0, 999999):
            for tail in ('suggestions', 'suggest'):
                response = self.call(
                    'post', '/api/lists/%d/%s' % (bad, tail), self.alice)
                self.assertEqual(response.status_code, 404, (bad, tail))
        response = self.call(
            'get', '/api/lists/%d/suggestions' % (MAX_ID + 1), self.alice)
        self.assertEqual(response.status_code, 404)

    def test_a_body_that_is_not_an_object_is_a_400(self):
        user_list = self.make()
        url = '/api/lists/%d/suggestions' % user_list.id
        for body in ([], True, 'x', 5):
            with mock.patch(POST_TARGET) as post:
                response = self.call('post', url, self.alice, json=body)
            self.assertEqual(response.status_code, 400, repr(body))
            post.assert_not_called()
        with mock.patch(POST_TARGET) as post:
            response = self.call(
                'post', url, self.alice, data='{oops',
                content_type='application/json')
        self.assertEqual(response.status_code, 400)
        post.assert_not_called()
        self.assertEqual(usage.used('list_suggest', self.alice.id, 'day'), 0)

    def test_an_empty_body_and_an_empty_object_are_fine(self):
        user_list = self.make()
        url = '/api/lists/%d/suggestions' % user_list.id
        for kwargs in ({}, {'json': {}}):
            response, _ = self.ask(user_list, None, Upstream(), **kwargs)
            self.assertEqual(response.status_code, 200, kwargs)

    def test_a_list_that_is_gone_once_the_quota_is_taken_is_a_404(self):
        user_list = self.make()
        with mock.patch.object(suggest, 'read_prompt_input',
                               return_value=None), \
                mock.patch(POST_TARGET) as post:
            self.refused(404, suggest.suggest, user_list, self.alice)
        post.assert_not_called()

    def test_the_service_makes_no_text_outside_a_request(self):
        user_list = self.make()
        result = suggest.overview(user_list, self.alice)
        self.assertEqual(result.items, [])
        self.assertIsNot(type(result.label), str)
        self.refused(404, suggest.suggest, user_list, self.bob)


class ReportCase(ListCase):
    def report(self, kind, target, user=None, **body):
        body.setdefault('reason', 'spam')
        return self.call('post', '/api/%ss/%d/report' % (kind, target.id),
                         self.bob if user is None else user, json=body)

    def add_report(self, kind, target, reporter, minutes_ago=0,
                   reason='spam'):
        report = ContentReport(
            reporter_id=reporter.id, target_type=kind, target_id=target.id,
            reason=reason,
            created_at=datetime(2026, 12, 7, 12, 0) - timedelta(
                minutes=minutes_ago))
        db.session.add(report)
        db.session.commit()
        return report

    def reports(self, *conditions):
        return db.session.scalars(
            sa.select(ContentReport).where(*conditions)
            .order_by(ContentReport.id)).all()

    def audit(self, action):
        return db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)
            .order_by(AuditLog.id)).all()

    def notices(self, user, kind=None):
        query = sa.select(Notice).where(Notice.user_id == user.id)
        if kind is not None:
            query = query.where(Notice.kind == kind)
        return db.session.scalars(query.order_by(Notice.id)).all()


class FilingTests(ReportCase):
    def test_a_report_of_a_list_is_filed_and_tells_nobody(self):
        user_list = self.make()
        self.join(user_list, self.carol)
        notices = self.count(Notice)
        response = self.report('list', user_list, note='  an advert  ')
        body = response.get_json()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            (body['target_type'], body['target_id'], body['reason'],
             body['note'], body['status']),
            ('list', user_list.id, 'spam', 'an advert', 'open'))
        [row] = self.reports()
        self.assertEqual((row.id, row.reporter_id, row.status),
                         (body['id'], self.bob.id, 'open'))
        self.assertEqual(self.count(Notice), notices)
        [entry] = self.audit('list_report_filed')
        self.assertEqual(entry.actor_id, self.bob.id)
        self.assertNotIn('advert', entry.detail_json)

    def test_a_report_of_a_collection_is_filed(self):
        collection = self.make_collection()
        response = self.report('collection', collection, reason='other')
        self.assertEqual(response.status_code, 201)
        [row] = self.reports()
        self.assertEqual((row.target_type, row.target_id, row.reason),
                         ('collection', collection.id, 'other'))
        self.assertIsNone(row.note)

    def test_a_list_and_a_collection_of_one_id_are_two_targets(self):
        user_list = self.make()
        collection = self.make_collection()
        self.assertEqual(user_list.id, collection.id)
        self.assertEqual(self.report('list', user_list).status_code, 201)
        self.assertEqual(
            self.report('collection', collection).status_code, 201)
        self.assertEqual(self.count(ContentReport), 2)

    def test_every_reason_of_the_fixed_list_is_taken(self):
        for number, reason in enumerate(
                ('spam', 'harassment', 'false_information', 'other')):
            user_list = self.make(self.carol, name='List %d' % number)
            response = self.report('list', user_list, reason=reason)
            self.assertEqual(response.status_code, 201, reason)

    def test_a_double_submit_files_one_report_and_counts_once(self):
        user_list = self.make()
        first = self.report('list', user_list)
        second = self.report('list', user_list, reason='harassment',
                             note='changed my mind')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json()['id'], first.get_json()['id'])
        self.assertEqual(second.get_json()['reason'], 'spam')
        self.assertEqual(self.count(ContentReport), 1)
        self.assertEqual(len(self.audit('list_report_filed')), 1)
        self.assertEqual(usage.used('list_report', self.bob.id, 'day'), 1)

    def test_two_requests_that_race_file_one_report(self):
        user_list = self.make()
        first = self.report('list', user_list)
        real = reports.report_of
        seen = []

        def racing(*args):
            seen.append(args)
            return None if len(seen) == 1 else real(*args)

        with mock.patch.object(reports, 'report_of', racing):
            second = self.report('list', user_list)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json()['id'], first.get_json()['id'])
        self.assertEqual(self.count(ContentReport), 1)

    def test_two_reporters_make_two_reports(self):
        user_list = self.make()
        self.report('list', user_list)
        self.report('list', user_list, self.carol, reason='other')
        self.assertEqual(self.count(ContentReport), 2)

    def test_a_decided_report_is_not_filed_again(self):
        user_list = self.make()
        self.report('list', user_list)
        reports.decide(self.mona, 'list', user_list.id, 'dismiss')
        response = self.report('list', user_list)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.count(ContentReport), 1)
        self.assertEqual(self.reports()[0].status, 'dismissed')

    def test_what_a_reporter_cannot_see_is_a_404(self):
        private = self.make(name='Private', is_public=False)
        blocked = self.make(self.dana, name='Blocked')
        blocker = self.make(self.carol, name='Blocker')
        removed = self.make(name='Removed')
        removed.moderation_status = 'removed'
        db.session.commit()
        self.block(self.dana, self.bob)
        self.block(self.bob, self.carol)
        private_collection = self.make_collection(is_public=False)
        removed_collection = self.make_collection(name='Gone')
        removed_collection.moderation_status = 'removed'
        db.session.commit()
        for kind, target in (
                ('list', private), ('list', blocked), ('list', blocker),
                ('list', removed), ('collection', private_collection),
                ('collection', removed_collection)):
            with self.subTest(kind=kind, name=target.name):
                response = self.report(kind, target)
                self.assertEqual(response.status_code, 404)
        self.assertEqual(self.count(ContentReport), 0)
        self.assertEqual(usage.used('list_report', self.bob.id, 'day'), 0)

    def test_an_id_no_row_can_have_is_a_404(self):
        for bad in (MAX_ID + 1, 2 ** 80, 0, 999999):
            for kind in ('list', 'collection'):
                response = self.call(
                    'post', '/api/%ss/%d/report' % (kind, bad), self.bob,
                    json={'reason': 'spam'})
                self.assertEqual(response.status_code, 404, (kind, bad))

    def test_your_own_list_or_collection_is_a_403(self):
        user_list = self.make()
        collection = self.make_collection()
        for kind, target in (('list', user_list),
                             ('collection', collection)):
            response = self.report(kind, target, self.alice)
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.count(ContentReport), 0)

    def test_a_private_list_of_your_own_is_still_yours(self):
        private = self.make(is_public=False)
        self.assertEqual(
            self.report('list', private, self.alice).status_code, 403)

    def test_no_token_is_a_401(self):
        user_list = self.make()
        response = self.call('post', '/api/lists/%d/report' % user_list.id,
                             json={'reason': 'spam'})
        self.assertEqual(response.status_code, 401)

    def test_a_bad_reason_is_a_400(self):
        user_list = self.make()
        for reason in (None, '', 'nope', 'SPAM', 5, True, ['spam'], {}):
            with self.subTest(reason=reason):
                response = self.call(
                    'post', '/api/lists/%d/report' % user_list.id, self.bob,
                    json={'reason': reason})
                self.assertEqual(response.status_code, 400)
        response = self.call('post', '/api/lists/%d/report' % user_list.id,
                             self.bob, json={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.count(ContentReport), 0)
        self.assertEqual(usage.used('list_report', self.bob.id, 'day'), 0)

    def test_a_bad_note_is_a_400(self):
        user_list = self.make()
        bad = list(REFUSED_TEXT) + [5, True, ['x'], {}, 'x' * 301]
        for note in bad:
            with self.subTest(note=note):
                response = self.report('list', user_list, note=note)
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.count(ContentReport), 0)

    def test_a_note_of_300_characters_with_line_breaks_is_taken(self):
        user_list = self.make()
        response = self.report('list', user_list,
                               note='a\n\tb' + 'x' * 296)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(response.get_json()['note']), 300)

    def test_a_blank_note_is_stored_as_none(self):
        user_list = self.make()
        response = self.report('list', user_list, note='   ')
        self.assertIsNone(response.get_json()['note'])

    def test_a_body_that_is_not_an_object_is_a_400(self):
        user_list = self.make()
        for body in ([], True, 'spam', 5):
            response = self.call(
                'post', '/api/lists/%d/report' % user_list.id, self.bob,
                json=body)
            self.assertEqual(response.status_code, 400, repr(body))
        response = self.call(
            'post', '/api/lists/%d/report' % user_list.id, self.bob,
            data='{oops', content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def public_lists(self, count):
        owners = [self.add_user('owner%02d' % number)
                  for number in range(count)]
        db.session.commit()
        return [self.make(owner, name='List') for owner in owners]

    def test_a_second_request_while_the_quota_is_spent_is_still_answered(self):
        targets = self.public_lists(reports.DAY_CAP + 1)
        with at(NOON):
            for target in targets[:reports.DAY_CAP]:
                self.assertEqual(
                    self.report('list', target).status_code, 201)
            response = self.report('list', targets[-1])
            again = self.report('list', targets[0])
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['Retry-After'], '43200')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(self.count(ContentReport), reports.DAY_CAP)

    def test_the_quota_is_per_user_and_per_day(self):
        targets = self.public_lists(reports.DAY_CAP + 1)
        with at(NOON):
            for target in targets[:reports.DAY_CAP]:
                self.report('list', target)
            self.assertEqual(
                self.report('list', targets[-1]).status_code, 429)
            self.assertEqual(
                self.report('list', targets[-1], self.carol).status_code,
                201)
        with at(NOON + timedelta(days=1)):
            self.assertEqual(
                self.report('list', targets[-1]).status_code, 201)

    def test_the_service_raises_without_a_request_context(self):
        user_list = self.make()
        self.refused(403, reports.file_report, self.alice, 'list',
                     user_list.id, 'spam')
        self.refused(404, reports.file_report, self.bob, 'list', MAX_ID + 1,
                     'spam')
        self.refused(404, reports.file_report, self.bob, 'post', 1, 'spam')
        self.refused(400, reports.file_report, self.bob, 'list',
                     user_list.id, 'nope')
        self.refused(400, reports.file_report, self.bob, 'list',
                     user_list.id, 'spam', 'a\x00b')

    def test_a_report_never_changes_the_list(self):
        user_list = self.make()
        self.report('list', user_list)
        self.report('list', user_list, self.carol)
        self.report('list', user_list, self.dana)
        db.session.refresh(user_list)
        self.assertEqual(user_list.moderation_status, 'visible')
        response = self.call('get', '/api/lists/%d' % user_list.id,
                             self.alice)
        self.assertEqual(response.status_code, 200)


class QueueTests(ReportCase):
    def test_a_report_reaches_the_moderator_page(self):
        user_list = self.make()
        collection = self.make_collection(name='Gems')
        self.report('list', user_list)
        self.report('list', user_list, self.carol, reason='harassment')
        self.report('collection', collection, self.carol)
        html = self.sign_in(self.mona).get('/moderation/lists').get_data(
            as_text=True)
        for text in ('Writers', 'Gems', 'alice', 'Spam (1)',
                     'Harassment (1)',
                     'data-testid="list-report-row-list-%d"' % user_list.id,
                     'data-testid="list-report-row-collection-%d"'
                     % collection.id):
            self.assertIn(text, html)
        self.assertIn('data-testid="list-report-count-list-%d">2<'
                      % user_list.id, html)
        self.assertIn('data-testid="list-report-count-collection-%d">1<'
                      % collection.id, html)
        self.assertNotIn('>bob</a>', html)

    def test_each_row_names_the_owner_of_its_target(self):
        self.add_report('list', self.make(self.alice, name='First'), self.bob)
        self.add_report('list', self.make(self.carol, name='Second'),
                        self.bob)
        page = reports.queue_page(self.mona, 1, 10)
        self.assertEqual(
            {row.target.name: row.owner_name for row in page.rows},
            {'First': 'alice', 'Second': 'carol'})

    def test_an_admin_sees_it_too(self):
        self.report('list', self.make())
        response = self.sign_in(self.ada).get('/moderation/lists')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Writers', response.get_data(as_text=True))

    def test_an_empty_queue_says_so(self):
        html = self.sign_in(self.mona).get('/moderation/lists').get_data(
            as_text=True)
        self.assertIn('list-report-queue-empty', html)

    def test_everybody_else_gets_a_403_or_the_login_page(self):
        self.report('list', self.make())
        for user in (self.alice, self.bob):
            response = self.sign_in(user).get('/moderation/lists')
            self.assertEqual(response.status_code, 403)
        response = self.app.test_client().get('/moderation/lists')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_the_nav_links_the_queue_for_moderators_only(self):
        mod_html = self.sign_in(self.mona).get('/index').get_data(
            as_text=True)
        self.assertIn('data-testid="nav-list-reports"', mod_html)
        self.assertIn('href="/moderation/lists"', mod_html)
        user_html = self.sign_in(self.bob).get('/index').get_data(
            as_text=True)
        self.assertNotIn('nav-list-reports', user_html)

    def test_the_oldest_report_comes_first_and_a_moderators_own_is_left_out(
            self):
        newest = self.make(name='Newest')
        oldest = self.make(name='Oldest')
        middle = self.make(name='Middle')
        mine = self.make(self.mona, name='Mine')
        self.add_report('list', newest, self.bob, minutes_ago=5)
        self.add_report('list', oldest, self.bob, minutes_ago=50)
        self.add_report('list', middle, self.bob, minutes_ago=20)
        self.add_report('list', mine, self.bob, minutes_ago=90)
        page = reports.queue_page(self.mona, 1, 10)
        self.assertEqual([row.target.name for row in page.rows],
                         ['Oldest', 'Middle', 'Newest'])
        self.assertEqual(page.total, 3)

    def test_the_queue_is_paged_and_a_page_past_the_end_is_clamped(self):
        for number in range(5):
            self.add_report('list', self.make(self.alice, name='L%d' % number),
                            self.bob, minutes_ago=100 - number)
        client = self.sign_in(self.mona)
        first = client.get('/moderation/lists').get_data(as_text=True)
        second = client.get('/moderation/lists?page=2').get_data(
            as_text=True)
        self.assertEqual(first.count('data-testid="list-report-row-'), 2)
        self.assertEqual(second.count('data-testid="list-report-row-'), 2)
        self.assertIn('href="/moderation/lists?page=2"', first)
        self.assertNotIn('list-report-row-list-%d"' % 1, second)
        for query in ('?page=0', '?page=-4', '?page=abc', '?page='):
            self.assertEqual(
                client.get('/moderation/lists' + query).status_code, 200,
                query)
        for query in ('?page=99', '?page=99999999999999999999999'):
            response = client.get('/moderation/lists' + query)
            self.assertEqual(response.status_code, 302, query)
            self.assertTrue(
                response.headers['Location'].endswith('page=3'), query)

    def test_the_queue_runs_the_same_queries_for_any_number_of_targets(self):
        self.add_report('list', self.make(name='First'), self.bob)
        self.add_report('collection', self.make_collection(name='One'),
                        self.bob)
        client = self.sign_in(self.mona)
        client.get('/moderation/lists')
        with QueryCounter() as few:
            client.get('/moderation/lists')
        for number in range(5):
            owner = self.add_user('owner%d' % number)
            db.session.commit()
            self.add_report(
                'list', self.make(owner, name='List %d' % number), self.bob)
            self.add_report(
                'collection',
                self.make_collection(owner, name='Set %d' % number),
                self.carol)
        self.app.config['POSTS_PER_PAGE'] = 50
        with QueryCounter() as many:
            html = client.get('/moderation/lists').get_data(as_text=True)
        self.assertEqual(html.count('data-testid="list-report-row-'), 12)
        self.assertEqual(len(many.statements), len(few.statements))

    def test_a_removed_or_decided_target_leaves_the_queue(self):
        kept = self.make(name='Kept')
        dismissed = self.make(name='Dismissed')
        removed = self.make(name='Removed')
        for target in (kept, dismissed, removed):
            self.add_report('list', target, self.bob)
        reports.decide(self.mona, 'list', dismissed.id, 'dismiss')
        reports.decide(self.mona, 'list', removed.id, 'remove', 'spam')
        page = reports.queue_page(self.mona, 1, 10)
        self.assertEqual([row.target.name for row in page.rows], ['Kept'])

    def test_the_service_refuses_somebody_who_is_not_a_moderator(self):
        self.refused(403, reports.queue_page, self.bob, 1, 10)
        self.refused(403, reports.review_target, self.bob, 'list', 1)
        self.refused(403, reports.decide, self.bob, 'list', 1, 'dismiss')


class ReviewTests(ReportCase):
    def setUp(self):
        super().setUp()
        self.user_list = self.make(description='Every day posts')
        self.report('list', self.user_list, note='looks like an advert')
        self.url = '/moderation/lists/list/%d' % self.user_list.id

    def test_a_moderator_reads_the_reported_list_and_its_reports(self):
        self.join(self.user_list, self.carol)
        html = self.sign_in(self.mona).get(self.url).get_data(as_text=True)
        for text in ('Writers', 'Every day posts', 'alice', 'carol',
                     'looks like an advert', 'Spam', 'decision-form',
                     '1 accounts'):
            self.assertIn(text, html)
        self.assertNotIn('>bob</a>', html)

    def test_a_collection_shows_its_posts_and_hides_the_unavailable_ones(self):
        collection = self.make_collection(name='Gems')
        self.report('collection', collection)
        html = self.sign_in(self.mona).get(
            '/moderation/lists/collection/%d' % collection.id).get_data(
            as_text=True)
        self.assertIn('Gems', html)
        self.assertIn('0 posts', html)

    def test_a_target_nobody_reported_is_a_404(self):
        other = self.make(name='Other')
        client = self.sign_in(self.mona)
        self.assertEqual(
            client.get('/moderation/lists/list/%d' % other.id).status_code,
            404)
        self.assertEqual(
            client.get('/moderation/lists/collection/%d'
                       % self.user_list.id).status_code, 404)

    def test_an_unknown_kind_or_an_oversize_id_is_a_404(self):
        client = self.sign_in(self.mona)
        for url in ('/moderation/lists/post/1',
                    '/moderation/lists/list/%d' % (MAX_ID + 1),
                    '/moderation/lists/list/%d' % 2 ** 80,
                    '/moderation/lists/list/0',
                    '/moderation/lists/collection/%d' % (MAX_ID + 1)):
            self.assertEqual(client.get(url).status_code, 404, url)
            response = client.post(url, data={'action': 'dismiss'})
            self.assertEqual(response.status_code, 404, url)

    def test_everybody_else_gets_a_403_and_changes_nothing(self):
        for user in (self.alice, self.bob, self.carol):
            client = self.sign_in(user)
            self.assertEqual(client.get(self.url).status_code, 403)
            response = client.post(self.url, data={
                'action': 'remove', 'reason': 'spam'})
            self.assertEqual(response.status_code, 403)
        response = self.app.test_client().get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.reports()[0].status, 'open')
        db.session.refresh(self.user_list)
        self.assertEqual(self.user_list.moderation_status, 'visible')

    def test_a_moderator_cannot_review_their_own_list(self):
        mine = self.make(self.mona, name='Mine')
        self.report('list', mine)
        response = self.sign_in(self.mona).get(
            '/moderation/lists/list/%d' % mine.id)
        self.assertEqual(response.status_code, 403)
        response = self.sign_in(self.mona).post(
            '/moderation/lists/list/%d' % mine.id,
            data={'action': 'remove', 'reason': 'spam'})
        self.assertEqual(response.status_code, 403)
        db.session.refresh(mine)
        self.assertEqual(mine.moderation_status, 'visible')

    def test_dismissing_from_the_page_closes_the_reports(self):
        response = self.sign_in(self.mona).post(
            self.url, data={'action': 'dismiss'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/moderation/lists'))
        [row] = self.reports()
        self.assertEqual((row.status, row.decided_by_id),
                         ('dismissed', self.mona.id))
        self.assertIsNotNone(row.decided_at)
        db.session.refresh(self.user_list)
        self.assertEqual(self.user_list.moderation_status, 'visible')

    def test_removing_from_the_page_makes_the_list_a_404(self):
        response = self.sign_in(self.mona).post(self.url, data={
            'action': 'remove', 'reason': 'spam', 'note': 'an advert'})
        self.assertEqual(response.status_code, 302)
        [row] = self.reports()
        self.assertEqual(row.status, 'actioned')
        for user in (self.alice, self.bob, self.mona):
            response = self.call('get', '/api/lists/%d' % self.user_list.id,
                                 user)
            self.assertEqual(response.status_code, 404)

    def test_a_refused_decision_is_said_on_the_page(self):
        client = self.sign_in(self.mona)
        response = client.post(self.url, data={'action': 'remove'},
                               follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Pick a reason for the removal.',
                      response.get_data(as_text=True))
        self.assertEqual(self.reports()[0].status, 'open')

    def test_a_decision_after_another_moderator_decided_goes_to_the_queue(
            self):
        reports.decide(self.mona, 'list', self.user_list.id, 'dismiss')
        response = self.sign_in(self.ada).post(
            self.url, data={'action': 'dismiss'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/moderation/lists'))


class DecisionTests(ReportCase):
    def setUp(self):
        super().setUp()
        self.user_list = self.make()
        self.collection = self.make_collection(name='Gems')

    def test_a_dismissal_closes_every_open_report_and_changes_nothing(self):
        self.report('list', self.user_list)
        self.report('list', self.user_list, self.carol, reason='other')
        notices = self.count(Notice)
        closed = reports.decide(self.mona, 'list', self.user_list.id,
                                'dismiss', 'spam', 'ignored for a dismissal')
        self.assertEqual(closed, 2)
        rows = self.reports()
        self.assertEqual([row.status for row in rows],
                         ['dismissed', 'dismissed'])
        self.assertEqual({row.decided_by_id for row in rows},
                         {self.mona.id})
        db.session.refresh(self.user_list)
        self.assertEqual(self.user_list.moderation_status, 'visible')
        self.assertEqual(self.count(Notice), notices)
        [entry] = self.audit('list_decision_dismiss')
        self.assertEqual(entry.actor_id, self.mona.id)
        self.assertNotIn('ignored', entry.detail_json)

    def test_a_removal_notifies_the_owner_and_makes_the_list_a_404(self):
        self.report('list', self.user_list)
        self.report('list', self.user_list, self.carol)
        reports.decide(self.mona, 'list', self.user_list.id, 'remove',
                       'spam', ' Please read the rules. ')
        [row, other] = self.reports()
        self.assertEqual((row.status, other.status),
                         ('actioned', 'actioned'))
        [notice] = self.notices(self.alice, 'list_removed')
        data = json.loads(notice.data_json)
        self.assertEqual(
            data['text'],
            'Your list "Writers" was removed by a moderator. Reason: spam. '
            'Note: Please read the rules.')
        self.assertEqual((data['reason'], data['note']),
                         ('spam', 'Please read the rules.'))
        for user in (self.bob, self.carol, self.mona):
            self.assertEqual(self.notices(user, 'list_removed'), [])
        for user in (self.alice, self.bob, self.mona, self.ada):
            for tail in ('', '/members', '/timeline', '/suggestions'):
                method = 'post' if tail == '/suggestions' else 'get'
                response = self.call(
                    method, '/api/lists/%d%s' % (self.user_list.id, tail),
                    user)
                self.assertEqual(response.status_code, 404, (user, tail))
        [entry] = self.audit('list_decision_remove')
        self.assertEqual(entry.actor_id, self.mona.id)

    def test_a_removed_list_no_longer_counts_toward_the_limit(self):
        self.report('list', self.user_list)
        reports.decide(self.mona, 'list', self.user_list.id, 'remove',
                       'harassment')
        response = self.call('get', '/api/lists', self.alice)
        self.assertEqual(response.get_json()['items'], [])

    def test_a_removed_collection_notifies_with_its_own_kind(self):
        self.report('collection', self.collection)
        reports.decide(self.mona, 'collection', self.collection.id,
                       'remove', 'false_information')
        [notice] = self.notices(self.alice, 'list_collection_removed')
        self.assertEqual(
            json.loads(notice.data_json)['text'],
            'Your collection "Gems" was removed by a moderator. Reason: '
            'false information.')
        self.assertEqual(self.notices(self.alice, 'list_removed'), [])
        for user in (self.alice, self.bob):
            response = self.call(
                'get', '/api/collections/%d' % self.collection.id, user)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(
            self.call('get', '/api/collections', self.alice).get_json()[
                'items'], [])

    def test_the_inbox_shows_the_removal(self):
        self.report('list', self.user_list)
        reports.decide(self.mona, 'list', self.user_list.id, 'remove',
                       'spam')
        html = self.sign_in(self.alice).get('/inbox').get_data(as_text=True)
        self.assertIn('was removed by a moderator', html)

    def test_a_long_note_is_cut_to_fit_the_notice(self):
        self.report('list', self.user_list)
        reports.decide(self.mona, 'list', self.user_list.id, 'remove',
                       'other', 'long words ' * 27)
        [notice] = self.notices(self.alice, 'list_removed')
        text = json.loads(notice.data_json)['text']
        self.assertLessEqual(len(text), reports.NOTICE_TEXT_MAX)
        self.assertTrue(text.endswith('…'))

    def test_only_a_removal_needs_a_reason_and_a_decision_must_be_known(self):
        self.report('list', self.user_list)
        for action, reason in (('remove', None), ('remove', ''),
                               ('remove', 'nope'), ('remove', 5),
                               ('warn', 'spam'), (None, None), ('', None),
                               (['remove'], 'spam')):
            self.refused(400, reports.decide, self.mona, 'list',
                         self.user_list.id, action, reason)
        self.assertEqual(self.reports()[0].status, 'open')

    def test_a_bad_note_is_a_400_and_changes_nothing(self):
        self.report('list', self.user_list)
        for note in list(REFUSED_TEXT) + [5, 'x' * 301]:
            self.refused(400, reports.decide, self.mona, 'list',
                         self.user_list.id, 'remove', 'spam', note)
        self.assertEqual(self.reports()[0].status, 'open')
        db.session.refresh(self.user_list)
        self.assertEqual(self.user_list.moderation_status, 'visible')

    def test_a_moderator_never_decides_on_their_own_list(self):
        mine = self.make(self.mona, name='Mine')
        self.report('list', mine)
        self.refused(403, reports.decide, self.mona, 'list', mine.id,
                     'dismiss')
        self.assertEqual(self.reports()[0].status, 'open')

    def test_a_decision_with_nothing_open_is_a_409(self):
        self.report('list', self.user_list)
        db.session.execute(sa.update(ContentReport).values(
            status='dismissed'))
        db.session.commit()
        self.refused(409, reports.decide, self.mona, 'list',
                     self.user_list.id, 'remove', 'spam')
        db.session.refresh(self.user_list)
        self.assertEqual(self.user_list.moderation_status, 'visible')
        self.assertEqual(self.notices(self.alice, 'list_removed'), [])

    def test_a_removed_or_unknown_target_is_a_404(self):
        self.report('list', self.user_list)
        reports.decide(self.mona, 'list', self.user_list.id, 'remove',
                       'spam')
        self.refused(404, reports.decide, self.mona, 'list',
                     self.user_list.id, 'dismiss')
        for kind, target_id in (('list', 99999), ('list', MAX_ID + 1),
                                ('collection', 99999), ('post', 1)):
            self.refused(404, reports.decide, self.mona, kind, target_id,
                         'dismiss')

    def test_an_admin_decides_too(self):
        self.report('list', self.user_list)
        reports.decide(self.ada, 'list', self.user_list.id, 'dismiss')
        self.assertEqual(self.reports()[0].decided_by_id, self.ada.id)

    def test_the_reporters_are_not_told(self):
        self.report('list', self.user_list)
        reports.decide(self.mona, 'list', self.user_list.id, 'remove',
                       'spam')
        self.assertEqual(self.notices(self.bob), [])


class DeletedTargetTests(ReportCase):
    def test_a_report_of_a_deleted_list_is_closed_as_moot(self):
        user_list = self.make()
        kept = self.make(name='Kept')
        self.report('list', user_list)
        self.report('list', kept)
        delete_list(user_list, self.alice)
        self.assertEqual(self.count(ContentReport,
                                    ContentReport.status == 'open'), 2)
        page = reports.queue_page(self.mona, 1, 10)
        self.assertEqual([row.target.name for row in page.rows], ['Kept'])
        self.assertEqual(page.total, 1)
        gone, live = self.reports()
        self.assertEqual((gone.status, gone.decided_by_id),
                         ('dismissed', None))
        self.assertIsNotNone(gone.decided_at)
        self.assertEqual(live.status, 'open')
        [entry] = self.audit('list_decision_dismiss')
        self.assertIsNone(entry.actor_id)
        detail = json.loads(entry.detail_json)
        self.assertEqual((detail['reports_closed'], detail['cause']),
                         (1, 'target_gone'))

    def test_a_report_of_a_deleted_collection_is_closed_as_moot(self):
        collection = self.make_collection()
        self.report('collection', collection)
        collection_service.delete_collection(collection, self.alice)
        self.assertEqual(reports.queue_page(self.mona, 1, 10).rows, [])
        self.assertEqual(self.reports()[0].status, 'dismissed')

    def test_a_report_of_a_target_removed_some_other_way_is_closed(self):
        user_list = self.make()
        self.report('list', user_list)
        user_list.moderation_status = 'removed'
        db.session.commit()
        self.assertEqual(reports.close_orphans(), 1)
        self.assertEqual(self.reports()[0].status, 'dismissed')

    def test_closing_is_idempotent_and_writes_one_audit_row_per_sweep(self):
        user_list = self.make()
        self.report('list', user_list)
        delete_list(user_list, self.alice)
        self.assertEqual(reports.close_orphans(), 1)
        self.assertEqual(reports.close_orphans(), 0)
        self.assertEqual(len(self.audit('list_decision_dismiss')), 1)

    def test_a_deleted_target_is_a_404_for_a_moderator(self):
        user_list = self.make()
        self.report('list', user_list)
        delete_list(user_list, self.alice)
        client = self.sign_in(self.mona)
        url = '/moderation/lists/list/%d' % user_list.id
        self.assertEqual(client.get(url).status_code, 404)
        self.assertEqual(
            client.post(url, data={'action': 'dismiss'}).status_code, 404)
        self.refused(404, reports.decide, self.mona, 'list', user_list.id,
                     'dismiss')

    def test_a_report_filed_after_the_delete_is_a_404(self):
        user_list = self.make()
        list_id = user_list.id
        delete_list(user_list, self.alice)
        response = self.call('post', '/api/lists/%d/report' % list_id,
                             self.bob, json={'reason': 'spam'})
        self.assertEqual(response.status_code, 404)

    def test_a_list_deleted_behind_the_services_back_is_closed_too(self):
        user_list = self.make(name='Leaving')
        self.add_report('list', user_list, self.bob)
        db.session.execute(sa.delete(UserList).where(
            UserList.id == user_list.id))
        db.session.commit()
        reports.close_orphans()
        self.assertEqual(self.reports()[0].status, 'dismissed')


class WebReportTests(ReportCase):
    def test_the_form_is_shown_for_what_the_user_can_see(self):
        user_list = self.make()
        collection = self.make_collection(name='Gems')
        client = self.sign_in(self.bob)
        html = client.get('/lists/%d/report' % user_list.id).get_data(
            as_text=True)
        self.assertIn('Report a list', html)
        self.assertIn('Writers', html)
        self.assertIn('data-testid="report-form"', html)
        html = client.get('/collections/%d/report' % collection.id).get_data(
            as_text=True)
        self.assertIn('Report a collection', html)
        self.assertIn('Gems', html)

    def test_sending_the_form_files_the_report(self):
        user_list = self.make()
        client = self.sign_in(self.bob)
        response = client.post('/lists/%d/report' % user_list.id, data={
            'reason': 'harassment', 'note': 'rude\r\nname'})
        self.assertEqual(response.status_code, 302)
        [row] = self.reports()
        self.assertEqual((row.target_type, row.reason, row.note),
                         ('list', 'harassment', 'rude\nname'))
        response = client.post('/lists/%d/report' % user_list.id, data={
            'reason': 'spam'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(ContentReport), 1)

    def test_a_collection_is_reported_from_its_form(self):
        collection = self.make_collection()
        response = self.sign_in(self.bob).post(
            '/collections/%d/report' % collection.id,
            data={'reason': 'other'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.reports()[0].target_type, 'collection')

    def test_a_refused_report_is_said_on_the_page(self):
        user_list = self.make()
        response = self.sign_in(self.bob).post(
            '/lists/%d/report' % user_list.id,
            data={'reason': 'nope'}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Pick a reason for the report.',
                      response.get_data(as_text=True))
        self.assertEqual(self.count(ContentReport), 0)

    def test_the_owner_and_strangers_get_the_error_pages(self):
        user_list = self.make()
        private = self.make(name='Private', is_public=False)
        owner = self.sign_in(self.alice)
        stranger = self.sign_in(self.bob)
        for method in ('get', 'post'):
            self.assertEqual(getattr(owner, method)(
                '/lists/%d/report' % user_list.id).status_code, 403)
            self.assertEqual(getattr(stranger, method)(
                '/lists/%d/report' % private.id).status_code, 404)
            self.assertEqual(getattr(stranger, method)(
                '/lists/%d/report' % (MAX_ID + 1)).status_code, 404)
            self.assertEqual(getattr(stranger, method)(
                '/collections/%d/report' % 99999).status_code, 404)

    def test_a_signed_out_visitor_is_sent_to_sign_in(self):
        user_list = self.make()
        response = self.app.test_client().get(
            '/lists/%d/report' % user_list.id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
