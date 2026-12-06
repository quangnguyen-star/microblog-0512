#!/usr/bin/env python
from datetime import datetime, timedelta
import json
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db, usage
from app.agents import AgentError, audit, checks, drafting
from app.agents.activity import activity
from app.agents.inbox import (
    approve_draft, expire_drafts, list_inbox, reject_draft)
from app.agents.publishing import delete_agent_post, manual_post
from app.models import (
    Agent, AgentDraft, AuditLog, Bookmark, GeminiCall, Post, PostLike,
    PostTag, Report, Tag, UsageCounter, User, UserBlock)
from config import Config

FAKE_KEY = 'test-gemini-key'
NOW = datetime(2026, 12, 6, 9, 5)
SLOT = '2026-12-06T09:00'
TEXT = 'Naps beat everything #cats'

class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'


def upstream(status_code=200, text=None):
    response = mock.Mock(status_code=status_code)
    response.json.return_value = {
        'candidates': [{'content': {'parts': [{'text': text}]}}],
        'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 3}}
    return response


def answer(text=TEXT, tags=('cats',), based_on=()):
    return {'text': text, 'tags': list(tags), 'based_on': list(based_on)}


class FakeGemini:
    """Stands in for requests.post. It answers with its replies one after the
    other (a dict or a string is the answer, an int is a failing status; one
    more call than it has replies fails with 500) and keeps the prompts it
    was sent. `before` runs while a call is in flight. Whether the session
    held a transaction at the moment of each call is kept in
    `in_transaction`: none may be open while Gemini answers, so AgentCase.tick
    asserts it was never True."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []
        self.in_transaction = []
        self.before = None

    def __call__(self, url, **kwargs):
        self.in_transaction.append(db.session.in_transaction())
        self.prompts.append(kwargs['json']['contents'][0]['parts'][0]['text'])
        if self.before is not None:
            self.before()
        reply = self.replies.pop(0) if self.replies else 500
        if isinstance(reply, int):
            return upstream(reply)
        if not isinstance(reply, str):
            reply = json.dumps(reply)
        return upstream(text=reply)

    def patched(self):
        return mock.patch('app.gemini.requests.post', self)


class Clock:
    """A monotonic clock that only moves when a test moves it."""

    def __init__(self):
        self.seconds = 0.0

    def __call__(self):
        return self.seconds

    def advance(self, seconds):
        self.seconds += seconds


class AgentCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        db.session.commit()
        self.agent = self.add_agent(self.alice)
        self.bot = db.session.get(User, self.agent.user_id)
        self.slots = 0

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

    def add_agent(self, owner, name='pip', times=('09:00',),
                  hashtags=('cats',), avoid=(), **fields):
        bot = User(username=name, email=name + '@bots.invalid', is_bot=True,
                   owner_id=owner.id)
        db.session.add(bot)
        db.session.flush()
        agent = Agent(
            owner_id=owner.id, user_id=bot.id, name=name,
            persona='A cheerful cat fan', avoid_json=json.dumps(list(avoid)),
            hashtags_json=json.dumps(list(hashtags)),
            schedule_json=json.dumps({'times': list(times)}), **fields)
        db.session.add(agent)
        db.session.commit()
        return agent

    def add_post(self, author, body, tags=(), **fields):
        fields.setdefault('timestamp', NOW - timedelta(hours=1))
        post = Post(body=body, author=author, **fields)
        db.session.add(post)
        db.session.flush()
        for name in tags:
            tag = db.session.scalar(sa.select(Tag).where(Tag.name == name))
            if tag is None:
                tag = Tag(name=name)
                db.session.add(tag)
                db.session.flush()
            if db.session.get(PostTag, (post.id, tag.id)) is None:
                db.session.add(PostTag(post_id=post.id, tag_id=tag.id))
        db.session.commit()
        return post

    def add_draft(self, status='pending', **fields):
        self.slots += 1
        fields.setdefault('slot_key', '2026-12-05T%02d:00' % self.slots)
        fields.setdefault('agent_id', self.agent.id)
        fields.setdefault('text', TEXT)
        if status == 'pending':
            fields.setdefault('expires_at', NOW + timedelta(hours=1))
        draft = AgentDraft(status=status, **fields)
        db.session.add(draft)
        db.session.commit()
        return draft

    def set_agent(self, **values):
        db.session.execute(
            sa.update(Agent).where(Agent.id == self.agent.id).values(**values))
        db.session.commit()

    def drafts(self):
        return db.session.scalars(
            sa.select(AgentDraft).order_by(AgentDraft.id)).all()

    def only_draft(self):
        drafts = self.drafts()
        self.assertEqual(len(drafts), 1)
        return drafts[0]

    def bot_posts(self):
        return db.session.scalars(
            sa.select(Post).where(Post.user_id == self.bot.id)
            .order_by(Post.id)).all()

    def actions(self):
        return db.session.scalars(
            sa.select(AuditLog.action).order_by(AuditLog.id)).all()

    def tick(self, *replies, now=NOW, before=None, clock=None):
        fake = FakeGemini(*replies)
        fake.before = before
        with fake.patched():
            self.counts = drafting.agents_tick(now, clock=clock or Clock())
        self.assertEqual(fake.in_transaction, [False] * len(fake.prompts))
        return fake

    def status_of(self, error_call):
        with self.assertRaises(AgentError) as caught:
            error_call()
        return caught.exception.status


class SlotTests(AgentCase):
    def test_a_due_slot_makes_one_pending_draft(self):
        post = self.add_post(self.bob, 'Cats are great', ['cats'])
        fake = self.tick(answer(based_on=[post.id]))
        self.assertEqual(self.counts['drafted'], 1)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'pending')
        self.assertEqual(draft.slot_key, SLOT)
        self.assertEqual(draft.mode_at_draft, 'human')
        self.assertEqual(draft.text, TEXT)
        self.assertEqual(json.loads(draft.tags_json), ['cats'])
        self.assertEqual(json.loads(draft.based_on_json), [post.id])
        self.assertEqual(draft.expires_at, NOW + timedelta(hours=6))
        self.assertEqual(self.bot_posts(), [])
        self.assertEqual(self.actions(), ['agent_draft_created'])
        self.assertEqual(len(fake.prompts), 1)
        call = db.session.scalar(sa.select(GeminiCall))
        self.assertEqual((call.feature, call.user_id, call.outcome),
                         ('agent_draft', self.alice.id, 'ok'))
        self.assertEqual(usage.used('agent_gemini', self.alice.id, 'day'), 1)

    def test_running_the_job_again_makes_no_second_draft(self):
        first = self.tick(answer())
        second = self.tick(answer(), now=NOW + timedelta(minutes=1))
        self.assertEqual(len(first.prompts), 1)
        self.assertEqual(second.prompts, [])
        self.assertEqual(self.counts['drafted'], 0)
        self.assertEqual(len(self.drafts()), 1)

    def test_a_slot_that_is_already_claimed_is_left_alone(self):
        self.add_draft('drafting', slot_key=SLOT, created_at=NOW)
        fake = self.tick(answer())
        self.assertEqual(fake.prompts, [])
        self.assertEqual(self.only_draft().status, 'drafting')

    def test_a_slot_is_open_for_thirty_minutes_after_its_time(self):
        self.assertEqual(
            self.tick(answer(), now=datetime(2026, 12, 6, 8, 59, 59)).prompts,
            [])
        self.assertEqual(
            self.tick(answer(), now=datetime(2026, 12, 6, 9, 30)).prompts, [])
        self.assertEqual(self.drafts(), [])
        fake = self.tick(answer(), now=datetime(2026, 12, 6, 9, 29, 59))
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(self.only_draft().slot_key, SLOT)

    def test_the_time_is_in_the_owners_time_zone(self):
        self.alice.timezone = 'Asia/Ho_Chi_Minh'
        db.session.commit()
        self.assertEqual(self.tick(answer()).prompts, [])
        fake = self.tick(answer(), now=datetime(2026, 12, 6, 2, 5))
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(self.only_draft().slot_key, SLOT)

    def test_a_slot_of_the_day_before_stays_open_past_midnight(self):
        self.set_agent(schedule_json=json.dumps({'times': ['23:50']}))
        self.alice.timezone = 'Asia/Ho_Chi_Minh'
        db.session.commit()
        fake = self.tick(answer(), now=datetime(2026, 12, 5, 17, 10))
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(self.only_draft().slot_key, '2026-12-05T23:50')

    def test_a_slot_that_fails_is_skipped_for_good(self):
        with mock.patch('app.agents.drafting.build_prompt',
                        side_effect=RuntimeError):
            self.tick(answer())
        self.assertEqual(self.counts['failed'], 1)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), [['error']])

    def test_a_paused_agent_makes_no_draft(self):
        self.set_agent(status='paused_owner')
        fake = self.tick(answer())
        self.assertEqual(fake.prompts, [])
        self.assertEqual(self.drafts(), [])

    def test_the_prompt_has_the_persona_and_the_twenty_latest_visible_posts(
            self):
        for number in range(25):
            self.add_post(self.bob, 'cats note %02d' % number, ['cats'],
                          timestamp=NOW - timedelta(minutes=100 - number))
        self.add_post(self.bob, 'hidden note', ['cats'], hidden=True,
                      timestamp=NOW - timedelta(minutes=1))
        self.add_post(self.bob, 'dogs note', ['dogs'],
                      timestamp=NOW - timedelta(minutes=2))
        self.add_post(self.carol, 'blocker note', ['cats'],
                      timestamp=NOW - timedelta(minutes=3))
        db.session.add(UserBlock(blocker_id=self.carol.id,
                                 blocked_id=self.bot.id))
        db.session.add(UserBlock(blocker_id=self.carol.id,
                                 blocked_id=self.alice.id))
        db.session.commit()
        prompt = self.tick(answer()).prompts[0]
        self.assertIn('A cheerful cat fan', prompt)
        self.assertIn('cats note 24', prompt)
        self.assertIn('cats note 05', prompt)
        self.assertNotIn('cats note 04', prompt)
        for left_out in ('hidden note', 'dogs note', 'blocker note'):
            self.assertNotIn(left_out, prompt)


    def test_the_prompt_leaves_out_the_posts_of_bots(self):
        peer = self.add_agent(self.bob, name='rex', times=())
        self.add_post(self.bob, 'human note', ['cats'])
        self.add_post(self.bot, 'own note', ['cats'])
        self.add_post(db.session.get(User, peer.user_id), 'peer note',
                      ['cats'])
        prompt = self.tick(answer()).prompts[0]
        self.assertIn('human note', prompt)
        self.assertNotIn('own note', prompt)
        self.assertNotIn('peer note', prompt)


class ModeTests(AgentCase):
    def test_human_mode_never_posts_without_approval(self):
        self.set_agent(mode='human', approved_count=50)
        self.tick(answer())
        self.assertEqual(self.only_draft().status, 'pending')
        self.assertEqual(self.bot_posts(), [])

    def test_auto_mode_asks_for_the_first_ten_approvals(self):
        self.set_agent(mode='auto', approved_count=9)
        self.tick(answer())
        self.assertEqual(self.only_draft().status, 'pending')
        self.assertEqual(self.counts['auto_posted'], 0)
        self.assertEqual(self.bot_posts(), [])

    def test_auto_mode_posts_at_once_after_ten_approvals(self):
        self.set_agent(mode='auto', approved_count=10)
        self.tick(answer())
        self.assertEqual(self.counts['auto_posted'], 1)
        draft = self.only_draft()
        post, = self.bot_posts()
        self.assertEqual(draft.status, 'auto_posted')
        self.assertEqual(draft.post_id, post.id)
        self.assertEqual(draft.mode_at_draft, 'auto')
        self.assertFalse(draft.edited)
        self.assertEqual(post.body, TEXT)
        self.assertEqual(post.timestamp, NOW)
        self.assertTrue(post.author.is_bot)
        self.assertEqual(self.actions(),
                         ['agent_draft_created', 'agent_post_published'])
        self.assertEqual(self.agent.approved_count, 10)

    def test_the_mode_is_read_when_the_slot_starts(self):
        self.set_agent(mode='auto', approved_count=10)
        self.tick(answer(), before=lambda: self.set_agent(mode='human'))
        draft = self.only_draft()
        self.assertEqual((draft.mode_at_draft, draft.status),
                         ('auto', 'auto_posted'))

    def test_an_auto_draft_waits_when_the_day_is_full(self):
        self.set_agent(mode='auto', approved_count=10)
        fake = self.tick(
            answer(), before=lambda: [
                self.add_post(self.bot, 'filler %d' % number,
                              timestamp=NOW - timedelta(minutes=number + 1))
                for number in range(4)])
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(self.only_draft().status, 'pending')
        self.assertEqual(self.counts['drafted'], 1)


class CheckTests(AgentCase):
    def assert_repaired(self, bad, reasons):
        fake = self.tick(bad, answer())
        self.assertEqual(len(fake.prompts), 2)
        self.assertIn('rejected', fake.prompts[1])
        draft = self.only_draft()
        self.assertEqual(draft.status, 'pending')
        self.assertEqual(json.loads(draft.failures_json), [reasons])
        self.assertEqual(draft.text, TEXT)
        self.assertEqual(usage.used('agent_gemini', self.alice.id, 'day'), 2)

    def assert_skipped(self, first, second, reasons):
        fake = self.tick(first, second)
        self.assertEqual(len(fake.prompts), 2)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), reasons)
        self.assertEqual(draft.text, '')
        self.assertEqual(self.counts['skipped'], 1)
        self.assertEqual(self.bot_posts(), [])
        self.assertEqual(self.actions(), ['agent_draft_skipped'])

    def test_a_tag_that_is_not_on_the_list_is_repaired(self):
        self.assert_repaired(answer(tags=['dogs']), ['off_list_tag'])

    def test_a_hashtag_in_the_text_that_is_not_on_the_list_is_repaired(self):
        self.assert_repaired(answer(text='Walks and #dogs'), ['off_list_tag'])

    def test_a_post_that_does_not_exist_is_repaired(self):
        self.assert_repaired(answer(based_on=[9999]), ['missing_post'])

    def test_a_hidden_post_is_not_a_source(self):
        hidden = self.add_post(self.bob, 'secret', ['cats'], hidden=True)
        self.assert_repaired(answer(based_on=[hidden.id]), ['missing_post'])

    def test_a_post_of_someone_who_blocked_the_owner_is_not_a_source(self):
        post = self.add_post(self.carol, 'cats?', ['cats'])
        db.session.add(UserBlock(blocker_id=self.carol.id,
                                 blocked_id=self.alice.id))
        db.session.commit()
        self.assert_repaired(answer(based_on=[post.id]), ['missing_post'])

    def test_a_mention_of_someone_who_blocked_the_owner_is_repaired(self):
        db.session.add(UserBlock(blocker_id=self.carol.id,
                                 blocked_id=self.alice.id))
        db.session.commit()
        self.assert_repaired(answer(text='Hi @Carol #cats'),
                             ['blocked_mention'])

    def test_a_mention_of_anyone_else_is_fine(self):
        self.tick(answer(text='Hi @bob #cats'))
        self.assertEqual(self.only_draft().status, 'pending')

    def test_an_avoid_word_is_repaired_whatever_its_case(self):
        self.set_agent(avoid_json=json.dumps(['boring']))
        self.assert_repaired(answer(text='So BORING today #cats'),
                             ['avoid_word'])

    def test_an_avoid_word_only_counts_as_a_whole_word(self):
        self.set_agent(avoid_json=json.dumps(['bore']))
        self.tick(answer(text='Never a boredom #cats'))
        self.assertEqual(self.only_draft().status, 'pending')

    def test_a_text_over_140_characters_is_repaired(self):
        self.assert_repaired(answer(text='x' * 141), ['too_long'])

    def test_a_text_of_exactly_140_characters_passes(self):
        self.tick(answer(text='x' * 140))
        self.assertEqual(self.only_draft().status, 'pending')

    def test_an_answer_that_is_not_json_is_repaired(self):
        self.assert_repaired('this is not json', ['bad_schema'])

    def test_a_text_with_a_nul_is_repaired(self):
        self.assert_repaired(answer(text='Naps\x00 #cats'), ['control_chars'])

    def test_a_text_with_another_control_character_is_repaired(self):
        self.assert_repaired(answer(text='Naps\x1b[0m #cats'),
                             ['control_chars'])

    def test_a_draft_with_a_control_character_twice_is_skipped(self):
        self.assert_skipped(answer(text='a\x00b #cats'),
                            answer(text='c\x07d #cats'),
                            [['control_chars'], ['control_chars']])

    def test_a_line_break_and_a_tab_are_allowed(self):
        self.tick(answer(text='Naps\n\tbeat all #cats'))
        self.assertEqual(self.only_draft().status, 'pending')

    def test_a_second_bad_draft_is_skipped_and_audited(self):
        self.set_agent(avoid_json=json.dumps(['boring']))
        self.assert_skipped(answer(tags=['dogs']),
                            answer(text='Boring #cats'),
                            [['off_list_tag'], ['avoid_word']])

    def test_one_repair_only_even_when_the_reply_is_not_json(self):
        self.assert_skipped('nope', 'still nope',
                            [['bad_schema'], ['bad_schema']])

    def test_a_failed_call_is_skipped_without_a_repair(self):
        fake = self.tick(500, answer())
        self.assertEqual(len(fake.prompts), 1)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), [['http_error']])
        self.assertEqual(self.actions(), ['agent_draft_skipped'])
        self.assertEqual(
            db.session.scalar(sa.select(GeminiCall.outcome)), 'http_error')


class LimitTests(AgentCase):
    def set_calls_today(self, count):
        db.session.add(UsageCounter(
            scope='agent_gemini', subject_id=self.alice.id,
            bucket=usage.current_bucket('day'), count=count))
        db.session.commit()

    def test_the_fifty_first_call_of_a_day_is_not_made(self):
        self.set_calls_today(50)
        fake = self.tick(answer())
        self.assertEqual(fake.prompts, [])
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), [['quota']])
        self.assertEqual(self.actions(), ['agent_draft_skipped'])

    def test_the_repair_call_also_counts_against_the_limit(self):
        self.set_calls_today(49)
        fake = self.tick(answer(tags=['dogs']), answer())
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(self.only_draft().status, 'skipped')
        self.assertEqual(usage.used('agent_gemini', self.alice.id, 'day'), 50)

    def test_an_agent_posts_at_most_four_times_a_day(self):
        for number in range(4):
            self.add_post(self.bot, 'earlier %d' % number,
                          timestamp=NOW - timedelta(hours=number + 1))
        fake = self.tick(answer())
        self.assertEqual(fake.prompts, [])
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), [['daily_limit']])

    def test_a_post_of_yesterday_does_not_count(self):
        for number in range(4):
            self.add_post(self.bot, 'earlier %d' % number,
                          timestamp=datetime(2026, 12, 5, 12, number))
        self.tick(answer())
        self.assertEqual(self.only_draft().status, 'pending')


class StopTests(AgentCase):
    def stop_drafts(self):
        db.session.execute(
            sa.update(AgentDraft).values(status='discarded')
            .execution_options(synchronize_session=False))
        db.session.commit()

    def test_stopping_the_agent_discards_the_draft_in_flight(self):
        self.tick(answer(), before=lambda: self.set_agent(
            status='paused_owner'))
        draft = self.only_draft()
        self.assertEqual(draft.status, 'discarded')
        self.assertEqual(draft.text, '')
        self.assertEqual(self.counts['discarded'], 1)
        self.assertEqual(self.actions(), [])
        self.assertEqual(self.bot_posts(), [])

    def test_a_draft_stopped_by_a_pause_is_not_kept_when_it_fails(self):
        self.tick(answer(tags=['dogs']), answer(tags=['dogs']),
                  before=self.stop_drafts)
        self.assertEqual(self.only_draft().status, 'discarded')
        self.assertEqual(self.actions(), [])


class KeyTests(AgentCase):
    def test_without_a_key_no_draft_is_made(self):
        self.app.config['GEMINI_API_KEY'] = None
        self.assertFalse(drafting.drafting_available())
        fake = self.tick(answer())
        self.assertEqual(fake.prompts, [])
        self.assertEqual(self.drafts(), [])

    def test_a_key_removed_before_the_first_call_leaves_the_slot_free(self):
        with mock.patch('app.gemini.gemini_enabled',
                        side_effect=[True, False]):
            fake = self.tick(answer())
        self.assertEqual(fake.prompts, [])
        self.assertEqual(self.drafts(), [])
        self.assertEqual(self.counts['drafted'], 0)
        self.assertEqual(usage.used('agent_gemini', self.alice.id, 'day'), 0)
        later = self.tick(answer(), now=NOW + timedelta(minutes=1))
        self.assertEqual(len(later.prompts), 1)
        self.assertEqual(self.only_draft().status, 'pending')

    def test_a_key_removed_midway(self):
        def drop_key():
            self.app.config['GEMINI_API_KEY'] = None
        fake = self.tick(answer(tags=['dogs']), answer(), before=drop_key)
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(usage.used('agent_gemini', self.alice.id, 'day'), 1)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json),
                         [['off_list_tag'], ['unavailable']])
        self.assertEqual(self.counts['skipped'], 1)
        self.assertEqual(self.counts['drafted'], 0)
        self.assertEqual(self.actions(), ['agent_draft_skipped'])
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.count(GeminiCall.id))), 1)

    def test_with_a_key_drafting_is_available(self):
        self.assertTrue(drafting.drafting_available())

    def test_without_a_key_a_draft_still_expires_and_a_manual_post_works(self):
        self.app.config['GEMINI_API_KEY'] = None
        old = self.add_draft(expires_at=NOW - timedelta(minutes=1))
        self.tick()
        self.assertEqual(self.counts['expired'], 1)
        self.assertEqual(db.session.get(AgentDraft, old.id).status, 'expired')
        post = manual_post(self.alice, self.agent, 'Hello by hand', now=NOW)
        self.assertEqual(post.author.id, self.bot.id)


class ExpiryTests(AgentCase):
    def test_a_pending_draft_expires_after_its_six_hours(self):
        old = self.add_draft(expires_at=NOW)
        waiting = self.add_draft(expires_at=NOW + timedelta(seconds=1))
        self.assertEqual(expire_drafts(NOW), 1)
        self.assertEqual(db.session.get(AgentDraft, old.id).status, 'expired')
        self.assertEqual(db.session.get(AgentDraft, old.id).decided_at, NOW)
        self.assertEqual(
            db.session.get(AgentDraft, waiting.id).status, 'pending')
        self.assertEqual(self.actions(), ['agent_draft_expired'])

    def test_the_job_expires_drafts_and_counts_them(self):
        self.add_draft(expires_at=NOW - timedelta(hours=1))
        self.tick(answer(), now=NOW + timedelta(hours=3))
        self.assertEqual(self.counts['expired'], 1)

    def test_a_draft_that_was_decided_does_not_expire(self):
        self.add_draft('rejected', expires_at=NOW - timedelta(hours=1))
        self.assertEqual(expire_drafts(NOW), 0)


class InboxTests(AgentCase):
    def test_the_inbox_lists_the_pending_drafts_of_the_owner_newest_first(
            self):
        other = self.add_agent(self.bob, name='rex')
        older = self.add_draft(created_at=NOW - timedelta(hours=2))
        newer = self.add_draft(created_at=NOW - timedelta(hours=1))
        self.add_draft('approved')
        self.add_draft('rejected')
        self.add_draft(expires_at=NOW - timedelta(minutes=1))
        self.add_draft(agent_id=other.id)
        self.assertEqual([d.id for d in list_inbox(self.alice, now=NOW)],
                         [newer.id, older.id])
        self.assertEqual(
            [d.id for d in list_inbox(self.alice, self.agent, now=NOW)],
            [newer.id, older.id])
        self.assertEqual(len(list_inbox(self.bob, now=NOW)), 1)
        self.assertEqual(list_inbox(self.carol, now=NOW), [])

    def test_approving_posts_the_draft(self):
        draft = self.add_draft()
        post = approve_draft(self.alice, draft, now=NOW)
        draft = db.session.get(AgentDraft, draft.id)
        self.assertEqual(
            (draft.status, draft.post_id, draft.decided_at, draft.edited),
            ('approved', post.id, NOW, False))
        self.assertEqual((post.body, post.user_id, post.timestamp),
                         (TEXT, self.bot.id, NOW))
        self.assertEqual(self.agent.approved_count, 1)
        self.assertEqual(self.actions(), ['agent_draft_approved',
                                          'agent_post_published'])

    def test_approving_with_an_edit_posts_the_edited_text(self):
        draft = self.add_draft()
        post = approve_draft(self.alice, draft, 'Naps win #cats', now=NOW)
        draft = db.session.get(AgentDraft, draft.id)
        self.assertEqual(post.body, 'Naps win #cats')
        self.assertEqual((draft.text, draft.edited, draft.status),
                         ('Naps win #cats', True, 'approved'))
        self.assertEqual(json.loads(draft.tags_json), ['cats'])
        self.assertEqual(self.actions(),
                         ['agent_draft_approved', 'agent_draft_edited',
                          'agent_post_published'])

    def test_an_edit_that_breaks_a_check_is_400_and_posts_nothing(self):
        self.set_agent(avoid_json=json.dumps(['boring']))
        draft = self.add_draft()
        for text in ('', '   ', 'x' * 141, 'Walks #dogs', 'Boring #cats'):
            self.assertEqual(self.status_of(
                lambda: approve_draft(self.alice, draft, text, now=NOW)), 400)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'pending')
        self.assertEqual(self.bot_posts(), [])

    def test_a_draft_is_checked_again_when_it_is_approved(self):
        draft = self.add_draft(text='Hi @carol #cats')
        db.session.add(UserBlock(blocker_id=self.carol.id,
                                 blocked_id=self.alice.id))
        db.session.commit()
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.alice, draft, now=NOW)), 400)
        self.assertEqual(self.bot_posts(), [])

    def test_only_the_owner_decides(self):
        draft = self.add_draft()
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.bob, draft, now=NOW)), 403)
        self.assertEqual(self.status_of(
            lambda: reject_draft(self.bob, draft, now=NOW)), 403)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'pending')

    def test_a_draft_is_decided_once(self):
        draft = self.add_draft()
        approve_draft(self.alice, draft, now=NOW)
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.alice, draft, now=NOW)), 409)
        self.assertEqual(self.status_of(
            lambda: reject_draft(self.alice, draft, now=NOW)), 409)
        self.assertEqual(len(self.bot_posts()), 1)
        self.assertEqual(self.agent.approved_count, 1)

    def test_approving_while_the_agent_is_paused_is_409(self):
        draft = self.add_draft()
        self.set_agent(status='paused_owner')
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.alice, draft, now=NOW)), 409)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'pending')
        self.assertEqual(self.bot_posts(), [])

    def test_approving_an_expired_draft_is_409_and_expires_it(self):
        draft = self.add_draft(expires_at=NOW - timedelta(minutes=1))
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.alice, draft, now=NOW)), 409)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'expired')
        self.assertEqual(self.bot_posts(), [])

    def test_approving_on_a_full_day_is_409(self):
        for number in range(4):
            self.add_post(self.bot, 'earlier %d' % number,
                          timestamp=NOW - timedelta(minutes=number + 1))
        draft = self.add_draft()
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.alice, draft, now=NOW)), 409)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'pending')
        self.assertEqual(len(self.bot_posts()), 4)

    def test_rejecting_throws_the_draft_away(self):
        draft = self.add_draft()
        reject_draft(self.alice, draft, now=NOW)
        draft = db.session.get(AgentDraft, draft.id)
        self.assertEqual((draft.status, draft.decided_at), ('rejected', NOW))
        self.assertEqual(self.actions(), ['agent_draft_rejected'])
        self.assertEqual(self.bot_posts(), [])
        self.assertEqual(self.agent.approved_count, 0)


class ManualPostTests(AgentCase):
    def test_the_owner_posts_as_the_agent(self):
        post = manual_post(self.alice, self.agent, '  Hello by hand  ',
                           now=NOW)
        self.assertEqual((post.body, post.user_id), ('Hello by hand',
                                                     self.bot.id))
        self.assertTrue(post.author.is_bot)
        entry = db.session.scalar(sa.select(AuditLog))
        self.assertEqual(entry.action, 'agent_post_published')
        self.assertEqual(json.loads(entry.detail_json)['source'], 'manual')

    def test_a_manual_post_counts_toward_the_four_a_day(self):
        for number in range(4):
            manual_post(self.alice, self.agent, 'Post %d' % number, now=NOW)
        self.assertEqual(self.status_of(
            lambda: manual_post(self.alice, self.agent, 'One more',
                                now=NOW)), 409)
        self.assertEqual(len(self.bot_posts()), 4)
        manual_post(self.alice, self.agent, 'Tomorrow',
                    now=NOW + timedelta(days=1))

    def test_a_manual_post_is_checked(self):
        for text in ('', '   ', 'x' * 141, None):
            self.assertEqual(self.status_of(
                lambda: manual_post(self.alice, self.agent, text,
                                    now=NOW)), 400)
        self.assertEqual(self.status_of(
            lambda: manual_post(self.bob, self.agent, 'Mine now',
                                now=NOW)), 403)
        self.set_agent(status='paused_auto')
        self.assertEqual(self.status_of(
            lambda: manual_post(self.alice, self.agent, 'Paused',
                                now=NOW)), 409)
        self.assertEqual(self.bot_posts(), [])


class DeleteTests(AgentCase):
    def auto_posted(self, **fields):
        post = self.add_post(self.bot, TEXT, timestamp=NOW)
        return post, self.add_draft(
            'auto_posted', post_id=post.id, decided_at=NOW,
            mode_at_draft='auto', **fields)

    def test_the_owner_deletes_an_automatic_post_within_30_minutes(self):
        post, draft = self.auto_posted()
        post_id = post.id
        db.session.add(Bookmark(user_id=self.bob.id, post_id=post_id))
        db.session.add(PostLike(user_id=self.bob.id, post_id=post_id))
        db.session.commit()
        later = NOW + timedelta(minutes=30)
        delete_agent_post(self.alice, draft, now=later)
        self.assertIsNone(db.session.get(Post, post_id))
        draft = db.session.get(AgentDraft, draft.id)
        self.assertEqual((draft.status, draft.deleted_at, draft.post_id),
                         ('auto_posted', later, None))
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Bookmark)), 0)
        self.assertEqual(self.actions(), ['agent_post_deleted'])

    def test_after_30_minutes_it_stays(self):
        post, draft = self.auto_posted()
        self.assertEqual(self.status_of(lambda: delete_agent_post(
            self.alice, draft, now=NOW + timedelta(minutes=31))), 409)
        self.assertIsNotNone(db.session.get(Post, post.id))
        self.assertIsNone(db.session.get(AgentDraft, draft.id).deleted_at)

    def test_a_post_with_reports_is_409(self):
        post, draft = self.auto_posted()
        db.session.execute(sa.insert(Report).values(
            post_id=post.id, reporter_id=self.bob.id, reason='spam',
            created_at=NOW))
        db.session.commit()
        self.assertEqual(self.status_of(lambda: delete_agent_post(
            self.alice, draft, now=NOW + timedelta(minutes=5))), 409)
        self.assertIsNotNone(db.session.get(Post, post.id))
        self.assertEqual(self.actions(), [])

    def test_a_post_a_moderator_acted_on_is_409(self):
        post, draft = self.auto_posted()
        AuditLog.record(self.bob, 'content_warning_added', post=post)
        db.session.commit()
        self.assertEqual(self.status_of(lambda: delete_agent_post(
            self.alice, draft, now=NOW + timedelta(minutes=5))), 409)
        self.assertIsNotNone(db.session.get(Post, post.id))

    def test_only_the_owner_deletes_and_only_an_automatic_post(self):
        post, draft = self.auto_posted()
        later = NOW + timedelta(minutes=5)
        self.assertEqual(self.status_of(
            lambda: delete_agent_post(self.bob, draft, now=later)), 403)
        approved = self.add_draft('approved', post_id=post.id)
        self.assertEqual(self.status_of(
            lambda: delete_agent_post(self.alice, approved, now=later)), 409)
        pending = self.add_draft()
        self.assertEqual(self.status_of(
            lambda: delete_agent_post(self.alice, pending, now=later)), 409)
        self.assertIsNotNone(db.session.get(Post, post.id))

    def test_a_post_is_deleted_once(self):
        post, draft = self.auto_posted()
        later = NOW + timedelta(minutes=5)
        delete_agent_post(self.alice, draft, now=later)
        self.assertEqual(self.status_of(
            lambda: delete_agent_post(self.alice, draft, now=later)), 409)


class ActivityTests(AgentCase):
    def test_activity_counts_what_the_agent_did(self):
        mine = self.add_post(self.bot, 'one #cats')
        second = self.add_post(self.bot, 'two #cats')
        elsewhere = self.add_post(self.bob, 'not mine')
        for user, post in ((self.bob, mine), (self.carol, mine),
                           (self.bob, second), (self.carol, elsewhere)):
            db.session.add(PostLike(user_id=user.id, post_id=post.id))
        db.session.commit()
        self.add_draft('pending')
        self.add_draft('approved')
        self.add_draft('approved', edited=True)
        self.add_draft('rejected')
        self.add_draft('expired')
        self.add_draft('auto_posted')
        self.add_draft('auto_posted', deleted_at=NOW)
        for _ in range(3):
            self.add_draft('skipped')
        self.add_draft('discarded')
        self.add_draft('drafting')
        for _ in range(2):
            usage.reserve('agent_gemini', self.alice.id, 50, 'day')
        self.assertEqual(activity(self.agent), {
            'drafts_made': 7, 'approved': 2, 'edited': 1, 'rejected': 1,
            'expired': 1, 'auto_posted': 2, 'deleted': 1, 'skipped': 3,
            'likes_received': 3, 'replies_received': 0, 'calls_today': 2})

    def test_a_new_agent_has_nothing_to_show(self):
        self.assertEqual(activity(self.agent), {
            'drafts_made': 0, 'approved': 0, 'edited': 0, 'rejected': 0,
            'expired': 0, 'auto_posted': 0, 'deleted': 0, 'skipped': 0,
            'likes_received': 0, 'replies_received': 0, 'calls_today': 0})


class TransactionTests(AgentCase):
    """No transaction is held across a Gemini call (AgentCase.tick asserts
    it for every tick; these say it out loud)."""

    def test_no_transaction_is_open_while_gemini_answers(self):
        fake = self.tick(answer())
        self.assertEqual(fake.in_transaction, [False])

    def test_none_is_open_during_the_repair_call_either(self):
        fake = self.tick(answer(tags=['dogs']), answer())
        self.assertEqual(fake.in_transaction, [False, False])
        self.assertEqual(self.only_draft().status, 'pending')

    def test_a_read_the_job_left_open_is_rolled_back_before_the_call(self):
        reserve = usage.reserve

        def reserve_and_read(*args):
            taken = reserve(*args)
            db.session.execute(sa.select(User.id)).all()
            return taken

        with mock.patch('app.usage.reserve', reserve_and_read):
            fake = self.tick(answer(tags=['dogs']), answer())
        self.assertEqual(fake.in_transaction, [False, False])


class BudgetTests(AgentCase):
    def add_agents(self, count):
        return [self.add_agent(self.alice, name='bot%d' % number)
                for number in range(count)]

    def test_a_run_starts_at_most_so_many_slots(self):
        self.add_agents(3)
        with mock.patch.object(drafting, 'MAX_SLOTS_PER_TICK', 2):
            fake = self.tick(answer(), answer())
        self.assertEqual(len(fake.prompts), 2)
        self.assertEqual(self.counts['drafted'], 2)
        self.assertEqual(self.counts['deferred'], 2)
        self.assertEqual(len(self.drafts()), 2)

    def test_the_slots_left_over_are_taken_by_the_next_run(self):
        self.add_agents(3)
        with mock.patch.object(drafting, 'MAX_SLOTS_PER_TICK', 2):
            self.tick(answer(), answer())
        fake = self.tick(answer(), answer(),
                         now=NOW + timedelta(minutes=1))
        self.assertEqual(len(fake.prompts), 2)
        self.assertEqual(self.counts['drafted'], 2)
        self.assertEqual(self.counts['deferred'], 0)
        self.assertEqual(len(self.drafts()), 4)

    def test_slots_that_are_already_drafted_do_not_use_up_the_budget(self):
        self.add_agents(3)
        with mock.patch.object(drafting, 'MAX_SLOTS_PER_TICK', 2):
            self.tick(answer(), answer())
            fake = self.tick(answer(), answer(),
                             now=NOW + timedelta(minutes=1))
        self.assertEqual(len(fake.prompts), 2)
        self.assertEqual(len(self.drafts()), 4)

    def test_the_slot_that_closes_first_is_drafted_first(self):
        self.set_agent(schedule_json=json.dumps({'times': ['09:15']}))
        early = self.add_agent(self.alice, name='early', times=('09:00',))
        self.assertLess(self.agent.id, early.id)
        now = datetime(2026, 12, 6, 9, 20)
        with mock.patch.object(drafting, 'MAX_SLOTS_PER_TICK', 1):
            fake = self.tick(answer(), now=now)
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(self.counts['drafted'], 1)
        self.assertEqual(self.counts['deferred'], 1)
        draft = self.only_draft()
        self.assertEqual((draft.agent_id, draft.slot_key),
                         (early.id, '2026-12-06T09:00'))
        self.tick(answer(), now=datetime(2026, 12, 6, 9, 25))
        self.assertEqual(self.counts['drafted'], 1)
        self.assertEqual(
            [(d.agent_id, d.slot_key) for d in self.drafts()],
            [(early.id, '2026-12-06T09:00'),
             (self.agent.id, '2026-12-06T09:15')])

    def test_slots_that_close_together_stay_in_agent_order(self):
        agents = self.add_agents(2)
        self.assertEqual(
            [agent_id for agent_id, _, _ in drafting.due_slots(NOW)],
            [self.agent.id] + [agent.id for agent in agents])

    def test_deferred_counts_only_slots_nobody_has_claimed(self):
        agents = self.add_agents(2)
        self.add_draft('skipped', agent_id=agents[1].id, slot_key=SLOT)
        with mock.patch.object(drafting, 'MAX_SLOTS_PER_TICK', 1):
            fake = self.tick(answer())
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(self.counts['drafted'], 1)
        self.assertEqual(self.counts['deferred'], 1)

    def test_a_run_starts_no_slot_after_the_deadline(self):
        self.add_agents(4)
        clock = Clock()
        fake = self.tick(*[answer()] * 5, clock=clock,
                         before=lambda: clock.advance(100))
        self.assertEqual(len(fake.prompts), 3)
        self.assertEqual(self.counts['drafted'], 3)
        self.assertEqual(self.counts['deferred'], 2)
        self.assertEqual([draft.created_at for draft in self.drafts()],
                         [NOW, NOW + timedelta(seconds=100),
                          NOW + timedelta(seconds=200)])

    def test_the_slots_left_after_the_deadline_stay_open(self):
        self.add_agents(4)
        clock = Clock()
        self.tick(*[answer()] * 5, clock=clock,
                  before=lambda: clock.advance(240))
        self.assertEqual(self.counts['drafted'], 1)
        fake = self.tick(*[answer()] * 4, now=NOW + timedelta(minutes=10))
        self.assertEqual(len(fake.prompts), 4)
        self.assertEqual(len(self.drafts()), 5)

    def test_a_slot_that_closed_while_the_others_were_drafted_is_let_go(self):
        self.add_agents(1)
        clock = Clock()
        fake = self.tick(answer(), answer(), clock=clock,
                         now=datetime(2026, 12, 6, 9, 29),
                         before=lambda: clock.advance(90))
        self.assertEqual(len(fake.prompts), 1)
        self.assertEqual(self.counts['drafted'], 1)
        self.assertEqual(self.counts['lapsed'], 1)
        self.assertEqual(self.counts['deferred'], 0)
        self.assertEqual(len(self.drafts()), 1)


class ControlCharacterTests(AgentCase):
    def test_every_control_character_but_a_line_break_and_a_tab_is_named(
            self):
        for char in ('\x00', '\x07', '\x0b', '\x0c', '\x1b', '\x7f',
                     '\x9f'):
            self.assertEqual(
                checks.problems(self.alice, 'Naps%s#cats' % char,
                                allowed=['cats']),
                ['control_chars'], repr(char))

    def test_a_line_break_and_a_tab_are_not(self):
        self.assertEqual(
            checks.problems(self.alice, 'Naps\n\tbeat #cats',
                            allowed=['cats']), [])

    def test_a_carriage_return_is_not_a_control_character(self):
        self.assertEqual(
            checks.problems(self.alice, 'Naps\r\nbeat #cats\r',
                            allowed=['cats']), [])

    def test_newlines_are_normalised_to_a_line_feed(self):
        self.assertEqual(checks.normalize_newlines('a\r\nb\rc\nd\r\r\ne'),
                         'a\nb\nc\nd\n\ne')
        draft = checks.parse_draft(
            {'text': ' Naps\r\nbeat\rit #cats\r\n', 'tags': ['cats']})
        self.assertEqual(draft['text'], 'Naps\nbeat\nit #cats')

    def test_a_gemini_text_with_crlf_is_kept_with_line_feeds(self):
        self.tick(answer(text='Naps\r\nbeat everything #cats'))
        draft = self.only_draft()
        self.assertEqual(draft.status, 'pending')
        self.assertEqual(draft.text, 'Naps\nbeat everything #cats')

    def test_approving_an_edit_with_a_control_character_is_400(self):
        draft = self.add_draft()
        for text in ('Naps\x00 #cats', 'Naps\x07 #cats', 'Naps\x1b #cats'):
            self.assertEqual(self.status_of(
                lambda: approve_draft(self.alice, draft, text, now=NOW)), 400)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'pending')
        self.assertEqual(self.bot_posts(), [])

    def test_approving_an_edit_from_a_browser_normalises_its_newlines(self):
        draft = self.add_draft()
        post = approve_draft(self.alice, draft, 'Naps\r\nbeat\rit #cats',
                             now=NOW)
        self.assertEqual(post.body, 'Naps\nbeat\nit #cats')
        draft = db.session.get(AgentDraft, draft.id)
        self.assertEqual((draft.status, draft.edited, draft.text),
                         ('approved', True, 'Naps\nbeat\nit #cats'))

    def test_a_crlf_copy_of_the_draft_is_not_an_edit(self):
        draft = self.add_draft(text='Naps\nbeat #cats')
        approve_draft(self.alice, draft, 'Naps\r\nbeat #cats', now=NOW)
        draft = db.session.get(AgentDraft, draft.id)
        self.assertEqual((draft.status, draft.edited), ('approved', False))
        self.assertNotIn('agent_draft_edited', self.actions())

    def test_the_length_is_counted_after_the_newlines_are_normalised(self):
        text = 'a' * 69 + '\r\n' + 'b' * 70
        self.assertEqual(len(text), 141)
        post = manual_post(self.alice, self.agent, text, now=NOW)
        self.assertEqual(post.body, 'a' * 69 + '\n' + 'b' * 70)
        self.assertEqual(len(post.body), 140)
        draft = self.add_draft(text='short #cats')
        self.assertEqual(self.status_of(lambda: approve_draft(
            self.alice, draft, 'a' * 70 + '\r\n' + 'b' * 70, now=NOW)), 400)

    def test_a_stored_draft_with_a_control_character_is_not_posted(self):
        draft = self.add_draft(text='Naps\x07 #cats')
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.alice, draft, now=NOW)), 400)
        self.assertEqual(self.bot_posts(), [])

    def test_a_manual_post_with_a_control_character_is_400(self):
        for text in ('Hi\x00 there', 'Hi\x07 there', 'Hi\x1b[0m'):
            self.assertEqual(self.status_of(
                lambda: manual_post(self.alice, self.agent, text,
                                    now=NOW)), 400)
        self.assertEqual(self.bot_posts(), [])
        post = manual_post(self.alice, self.agent, 'Two\nlines\tand a tab',
                           now=NOW)
        self.assertEqual(post.body, 'Two\nlines\tand a tab')

    def test_a_manual_post_from_a_browser_normalises_its_newlines(self):
        post = manual_post(self.alice, self.agent, 'Two\r\nlines\rand more',
                           now=NOW)
        self.assertEqual(post.body, 'Two\nlines\nand more')


class StrandedTests(AgentCase):
    def test_a_failure_in_keeping_a_draft_ends_the_row_as_skipped(self):
        with mock.patch('app.agents.drafting.keep_draft',
                        side_effect=RuntimeError):
            self.tick(answer())
        self.assertEqual(self.counts['failed'], 1)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), [['error']])
        self.assertEqual(self.actions(), ['agent_draft_skipped'])
        again = self.tick(answer(), now=NOW + timedelta(minutes=1))
        self.assertEqual(again.prompts, [])
        self.assertEqual(self.counts['failed'], 0)

    def test_a_failure_in_skipping_a_draft_ends_the_row_as_skipped(self):
        with mock.patch('app.agents.drafting.skip_draft',
                        side_effect=RuntimeError):
            self.tick(500)
        self.assertEqual(self.counts['failed'], 1)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), [['error']])
        self.assertEqual(self.actions(), ['agent_draft_skipped'])

    def test_a_failure_after_the_draft_was_kept_leaves_it_pending(self):
        self.set_agent(mode='auto', approved_count=10)
        with mock.patch('app.agents.drafting.post_draft',
                        side_effect=RuntimeError):
            self.tick(answer())
        self.assertEqual(self.counts['failed'], 1)
        self.assertEqual(self.only_draft().status, 'pending')

    def test_a_row_that_cannot_be_ended_is_logged_and_swept_later(self):
        with mock.patch('app.agents.drafting.keep_draft',
                        side_effect=RuntimeError), \
                mock.patch('app.agents.drafting.finish_without_draft',
                           side_effect=RuntimeError):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                self.tick(answer())
        self.assertEqual(self.only_draft().status, 'drafting')
        self.assertTrue(any('Ending the draft' in line
                            for line in logs.output))
        later = self.tick(answer(), now=NOW + timedelta(minutes=11))
        self.assertEqual(later.prompts, [])
        self.assertEqual(self.counts['swept'], 1)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), [['stranded']])
        self.assertEqual(self.actions(), ['agent_draft_skipped'])

    def test_a_drafting_row_older_than_ten_minutes_is_swept(self):
        old = self.add_draft('drafting', slot_key=SLOT,
                             created_at=NOW - timedelta(minutes=10, seconds=1))
        young = self.add_draft('drafting', slot_key='2026-12-06T08:00',
                               created_at=NOW - timedelta(minutes=10))
        waiting = self.add_draft(created_at=NOW - timedelta(hours=3))
        fake = self.tick(answer())
        self.assertEqual(fake.prompts, [])
        self.assertEqual(self.counts['swept'], 1)
        old = db.session.get(AgentDraft, old.id)
        self.assertEqual((old.status, old.decided_at), ('skipped', NOW))
        self.assertEqual(json.loads(old.failures_json), [['stranded']])
        self.assertEqual(db.session.get(AgentDraft, young.id).status,
                         'drafting')
        self.assertEqual(db.session.get(AgentDraft, waiting.id).status,
                         'pending')
        entry = db.session.scalar(sa.select(AuditLog))
        self.assertEqual(entry.action, 'agent_draft_skipped')
        self.assertEqual(json.loads(entry.detail_json)['reasons'],
                         ['stranded'])

    def test_a_row_that_fails_does_not_hold_up_the_rows_behind_it(self):
        stuck = self.add_draft('drafting', slot_key=SLOT,
                               created_at=NOW - timedelta(hours=2))
        later = self.add_draft('drafting', slot_key='2026-12-06T08:00',
                               created_at=NOW - timedelta(hours=1))
        record, stuck_id = audit.record, stuck.id

        def failing_for_the_first(actor, action, agent, **detail):
            if detail.get('draft_id') == stuck_id:
                raise RuntimeError('audit down')
            return record(actor, action, agent, **detail)

        with mock.patch.object(audit, 'record', failing_for_the_first):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                self.assertEqual(drafting.sweep_stranded(NOW), 1)
        self.assertIn('RuntimeError', logs.output[0])
        self.assertEqual(db.session.get(AgentDraft, stuck.id).status,
                         'drafting')
        self.assertEqual(db.session.get(AgentDraft, later.id).status,
                         'skipped')
        self.assertEqual(self.actions(), ['agent_draft_skipped'])
        self.assertEqual(drafting.sweep_stranded(NOW), 1)
        self.assertEqual(db.session.get(AgentDraft, stuck.id).status,
                         'skipped')
        self.assertEqual(self.actions(), ['agent_draft_skipped'] * 2)

    def test_a_sweep_while_the_call_is_in_flight_wins(self):
        fake = self.tick(
            answer(), before=lambda: drafting.sweep_stranded(
                NOW + timedelta(minutes=11)))
        self.assertEqual(len(fake.prompts), 1)
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json), [['stranded']])
        self.assertIsNone(draft.post_id)
        self.assertEqual(self.bot_posts(), [])
        self.assertEqual(self.actions(), ['agent_draft_skipped'])

    def test_a_sweep_in_flight_stops_an_auto_post_too(self):
        self.set_agent(mode='auto', approved_count=10)
        self.tick(answer(), before=lambda: drafting.sweep_stranded(
            NOW + timedelta(minutes=11)))
        self.assertEqual(self.only_draft().status, 'skipped')
        self.assertEqual(self.bot_posts(), [])
        self.assertEqual(self.actions(), ['agent_draft_skipped'])

    def test_a_swept_row_is_swept_once(self):
        self.add_draft('drafting', created_at=NOW - timedelta(hours=1))
        self.assertEqual(drafting.sweep_stranded(NOW), 1)
        self.assertEqual(drafting.sweep_stranded(NOW), 0)
        self.assertEqual(self.actions(), ['agent_draft_skipped'])

    def test_the_sweeper_runs_without_a_key(self):
        self.app.config['GEMINI_API_KEY'] = None
        self.add_draft('drafting', created_at=NOW - timedelta(hours=1))
        self.tick()
        self.assertEqual(self.counts['swept'], 1)

    def test_a_failing_expiry_does_not_stop_the_tick(self):
        self.add_draft(expires_at=NOW - timedelta(hours=1))
        with mock.patch('app.agents.drafting.expire_drafts',
                        side_effect=RuntimeError):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                self.tick(answer())
        self.assertIn('RuntimeError', logs.output[0])
        self.assertEqual(self.counts['expired'], 0)
        self.assertEqual(self.counts['drafted'], 1)

    def test_a_failing_sweep_does_not_stop_the_tick(self):
        with mock.patch('app.agents.drafting.sweep_stranded',
                        side_effect=RuntimeError):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                self.tick(answer())
        self.assertIn('RuntimeError', logs.output[0])
        self.assertEqual(self.counts['swept'], 0)
        self.assertEqual(self.counts['drafted'], 1)


class IndexTests(AgentCase):
    def test_an_approved_post_goes_to_the_search_index(self):
        draft = self.add_draft()
        with mock.patch('app.search.add_to_index') as add_to_index:
            post = approve_draft(self.alice, draft, now=NOW)
        add_to_index.assert_called_once()
        index, indexed = add_to_index.call_args.args
        self.assertEqual((index, indexed.id), ('post', post.id))

    def test_a_manual_post_goes_to_the_search_index(self):
        with mock.patch('app.search.add_to_index') as add_to_index:
            post = manual_post(self.alice, self.agent, 'By hand', now=NOW)
        add_to_index.assert_called_once()
        index, indexed = add_to_index.call_args.args
        self.assertEqual((index, indexed.id), ('post', post.id))

    def test_an_automatic_post_goes_to_the_search_index(self):
        self.set_agent(mode='auto', approved_count=10)
        with mock.patch('app.search.add_to_index') as add_to_index:
            self.tick(answer())
        self.assertEqual(self.counts['auto_posted'], 1)
        add_to_index.assert_called_once()
        self.assertEqual(add_to_index.call_args.args[1].id,
                         self.bot_posts()[0].id)

    def test_the_index_gets_the_text_of_the_post(self):
        self.app.elasticsearch = mock.Mock()
        post = manual_post(self.alice, self.agent, 'Indexed by hand', now=NOW)
        calls = [call for call in self.app.elasticsearch.index.call_args_list
                 if call.kwargs['id'] == post.id]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].kwargs['index'], 'post')
        self.assertEqual(calls[0].kwargs['document']['body'],
                         'Indexed by hand')

    def test_a_search_outage_does_not_undo_the_post(self):
        draft = self.add_draft()
        with mock.patch('app.search.add_to_index',
                        side_effect=RuntimeError('down')):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                post = approve_draft(self.alice, draft, now=NOW)
                other = manual_post(self.alice, self.agent, 'By hand',
                                    now=NOW)
        self.assertEqual(len(logs.output), 2)
        for line in logs.output:
            self.assertIn('RuntimeError', line)
            self.assertNotIn('down', line)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'approved')
        self.assertIsNotNone(db.session.get(Post, post.id))
        self.assertIsNotNone(db.session.get(Post, other.id))


class PostingBlockTests(AgentCase):
    def block(self, user, until=datetime(2100, 1, 1)):
        user.posting_blocked_until = until
        db.session.commit()

    def blocked(self):
        return (('owner', self.alice), ('agent', self.bot))

    def test_a_manual_post_is_409_while_the_owner_or_the_agent_is_blocked(
            self):
        for who, user in self.blocked():
            with self.subTest(who):
                self.block(user)
                self.assertEqual(self.status_of(
                    lambda: manual_post(self.alice, self.agent, 'Hello',
                                        now=NOW)), 409)
                self.block(user, None)
        self.assertEqual(self.bot_posts(), [])
        self.assertEqual(self.actions(), [])

    def test_a_block_that_has_ended_does_not_stop_a_post(self):
        self.block(self.alice, datetime(2000, 1, 1))
        self.block(self.bot, datetime(2000, 1, 1))
        manual_post(self.alice, self.agent, 'Hello', now=NOW)
        self.assertEqual(len(self.bot_posts()), 1)

    def test_approving_is_409_while_the_owner_or_the_agent_is_blocked(self):
        draft = self.add_draft()
        for who, user in self.blocked():
            with self.subTest(who):
                self.block(user)
                self.assertEqual(self.status_of(
                    lambda: approve_draft(self.alice, draft, now=NOW)), 409)
                self.block(user, None)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'pending')
        self.assertEqual(self.agent.approved_count, 0)
        self.assertEqual(self.bot_posts(), [])

    def assert_the_slot_is_skipped(self, user):
        self.block(user)
        fake = self.tick(answer())
        self.assertEqual(fake.prompts, [])
        draft = self.only_draft()
        self.assertEqual(draft.status, 'skipped')
        self.assertEqual(json.loads(draft.failures_json),
                         [['posting_blocked']])
        self.assertEqual(self.counts['skipped'], 1)
        self.assertEqual(self.actions(), ['agent_draft_skipped'])
        self.assertEqual(usage.used('agent_gemini', self.alice.id, 'day'), 0)

    def test_the_job_skips_the_slot_of_a_blocked_owner(self):
        self.assert_the_slot_is_skipped(self.alice)

    def test_the_job_skips_the_slot_of_a_blocked_agent(self):
        self.assert_the_slot_is_skipped(self.bot)

    def test_an_automatic_draft_waits_when_a_block_starts_during_the_call(
            self):
        self.set_agent(mode='auto', approved_count=10)
        self.tick(answer(), before=lambda: self.block(self.bot))
        self.assertEqual(self.only_draft().status, 'pending')
        self.assertEqual(self.counts['drafted'], 1)
        self.assertEqual(self.counts['auto_posted'], 0)
        self.assertEqual(self.bot_posts(), [])


class StatusRecheckTests(AgentCase):
    def pause_behind_the_sessions_back(self):
        """The agent is paused in the database while the session's copy of
        it still says active, as it is for a request that read it before
        another one paused it."""
        agent = db.session.get(Agent, self.agent.id)
        self.assertEqual(agent.status, 'active')
        db.session.execute(
            sa.update(Agent).where(Agent.id == agent.id)
            .values(status='paused_owner')
            .execution_options(synchronize_session=False))
        self.assertEqual(agent.status, 'active')
        return agent

    def test_a_manual_post_is_409_when_the_agent_was_paused_meanwhile(self):
        agent = self.pause_behind_the_sessions_back()
        self.assertEqual(self.status_of(
            lambda: manual_post(self.alice, agent, 'Late', now=NOW)), 409)
        self.assertEqual(self.bot_posts(), [])

    def test_an_approval_is_409_when_the_agent_was_paused_meanwhile(self):
        draft = self.add_draft()
        self.pause_behind_the_sessions_back()
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.alice, draft, now=NOW)), 409)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'pending')
        self.assertEqual(self.bot_posts(), [])


class MissingAgentTests(AgentCase):
    def orphan(self, **fields):
        return self.add_draft(agent_id=9999, **fields)

    def test_deciding_a_draft_whose_agent_is_gone_is_404(self):
        draft = self.orphan()
        self.assertEqual(self.status_of(
            lambda: approve_draft(self.alice, draft, now=NOW)), 404)
        self.assertEqual(self.status_of(
            lambda: reject_draft(self.alice, draft, now=NOW)), 404)
        self.assertEqual(self.status_of(
            lambda: delete_agent_post(self.alice, draft, now=NOW)), 404)

    def test_expiring_a_draft_whose_agent_is_gone_does_not_fail(self):
        draft = self.orphan(expires_at=NOW - timedelta(minutes=1))
        self.assertEqual(expire_drafts(NOW), 1)
        self.assertEqual(db.session.get(AgentDraft, draft.id).status,
                         'expired')
        self.assertEqual(self.actions(), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
