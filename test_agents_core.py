#!/usr/bin/env python
import base64
from datetime import timedelta, timezone
import json
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.agents import AgentError
from app.agents.audit import history
from app.agents.guards import bot_request_guard, request_is_from_bot
from app.agents.rules import RESERVED_HANDLES
from app.agents.service import (
    MAX_AGENTS, PAUSE_LABELS, agents_of, auto_pause_check, clear_agent,
    create_agent, delete_agent, resume_agent, schedule_times, stop_agent,
    update_agent)
from app.models import (
    Agent, AgentDraft, Appeal, AuditLog, Conversation, Decision, Notice, Post,
    Report, User)
from app.moderation import utcnow
from app.moderation.decisions import decide_reports
from app.moderation.reports import report_post
from config import Config

AVATAR = 'https://media.giphy.com/media/abc123/giphy.gif'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class StatementCounter:
    """Collects the SQL statements the engine runs inside a `with`."""

    def __init__(self):
        self.statements = []

    def record(self, conn, cursor, statement, parameters, context,
               executemany):
        self.statements.append(statement)

    def __enter__(self):
        db.event.listen(db.engine, 'before_cursor_execute', self.record)
        return self

    def __exit__(self, *exc_info):
        db.event.remove(db.engine, 'before_cursor_execute', self.record)


class AgentsBase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.mod = self.make_user('mod', is_moderator=True)
        self.reporters = [self.make_user(f'reporter{n}') for n in range(4)]

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def make_user(self, username, **fields):
        user = User(username=username, email=f'{username}@example.com',
                    **fields)
        db.session.add(user)
        db.session.commit()
        return user

    def make_agent(self, owner=None, **fields):
        fields.setdefault('name', 'Newsy')
        fields.setdefault('hashtags', ['python'])
        fields.setdefault('times', ['09:00'])
        return create_agent(owner or self.alice, **fields)

    def bot_of(self, agent):
        return db.session.get(User, agent.user_id)

    def bot_post(self, agent, body='hello from a bot'):
        post = Post(body=body, author=self.bot_of(agent))
        db.session.add(post)
        db.session.commit()
        return post

    def reload(self, agent):
        db.session.refresh(agent)
        return agent

    def audit_actions(self, agent):
        return [entry.action for entry in history(agent)]

    def notices(self, user, kind='agent_paused'):
        return db.session.scalars(sa.select(Notice).where(
            Notice.user_id == user.id, Notice.kind == kind)).all()


class CreateAgentCase(AgentsBase):
    def test_creating_an_agent_makes_a_bot_account_that_cannot_sign_in(self):
        agent = self.make_agent(
            persona='Daily Python news', avoid_words=['crypto'],
            hashtags=['Python', '#Flask'], times=['14:30', '09:00'],
            avatar_gif_url=AVATAR)
        bot = self.bot_of(agent)
        self.assertTrue(bot.is_bot)
        self.assertEqual(bot.owner_id, self.alice.id)
        self.assertEqual(bot.avatar_gif_url, AVATAR)
        self.assertIsNone(bot.password_hash)
        self.assertFalse(bot.check_password(''))
        self.assertFalse(bot.check_password('anything'))
        self.assertEqual(agent.owner_id, self.alice.id)
        self.assertEqual(agent.status, 'active')
        self.assertEqual(agent.mode, 'human')
        self.assertEqual(agent.persona, 'Daily Python news')
        self.assertEqual(json.loads(agent.avoid_json), ['crypto'])
        self.assertEqual(json.loads(agent.hashtags_json), ['python', 'flask'])
        self.assertEqual(schedule_times(agent), ['09:00', '14:30'])
        self.assertEqual(self.audit_actions(agent), ['agent_created'])

    def test_a_third_agent_is_a_409_and_leaves_no_account_behind(self):
        for n in range(MAX_AGENTS):
            self.make_agent(name=f'Agent {n}')
        with self.assertRaises(AgentError) as caught:
            self.make_agent(name='One too many')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(agents_of(self.alice)), MAX_AGENTS)
        bots = db.session.scalars(
            sa.select(User).where(User.is_bot == True)).all()
        self.assertEqual(len(bots), MAX_AGENTS)

    def test_the_limit_is_per_owner_and_deleting_frees_a_place(self):
        first = self.make_agent(name='One')
        self.make_agent(name='Two')
        self.make_agent(owner=self.bob, name='Three')
        delete_agent(self.alice, first)
        self.make_agent(name='Four')
        self.assertEqual(len(agents_of(self.alice)), 2)

    def test_agents_with_the_same_name_get_different_usernames(self):
        first = self.make_agent(name='Newsy')
        second = self.make_agent(owner=self.bob, name='Newsy')
        self.assertEqual(self.bot_of(first).username, 'newsy')
        self.assertEqual(self.bot_of(second).username, 'newsy_2')

    def test_a_name_with_no_ascii_still_gets_a_username(self):
        agent = self.make_agent(name='东京')
        self.assertEqual(self.bot_of(agent).username, 'agent')

    def test_a_reserved_handle_gets_a_suffix_instead_of_a_refusal(self):
        self.assertEqual(set(RESERVED_HANDLES), {
            'admin', 'administrator', 'support', 'moderator', 'root',
            'system', 'staff', 'help', 'official'})
        for handle in RESERVED_HANDLES:
            with self.subTest(handle=handle):
                owner = self.make_user(f'owner_of_{handle}')
                agent = self.make_agent(owner=owner, name=handle.title())
                self.assertEqual(self.bot_of(agent).username, f'{handle}_2')
                self.assertEqual(agent.name, handle.title())
        second = self.make_agent(owner=self.bob, name='Admin')
        self.assertEqual(self.bot_of(second).username, 'admin_3')

    def test_a_lost_race_for_the_username_takes_the_next_suffix(self):
        first = self.make_agent(name='Newsy')
        self.assertEqual(self.bot_of(first).username, 'newsy')
        # The other request's insert is not visible yet when this one checks
        # the handle, so the check says free and the unique index refuses.
        with mock.patch('app.agents.service.handle_taken',
                        return_value=False) as taken:
            second = self.make_agent(owner=self.bob, name='Newsy')
        self.assertEqual(taken.call_args_list,
                         [mock.call('newsy'), mock.call('newsy_2')])
        self.assertEqual(self.bot_of(second).username, 'newsy_2')
        self.assertEqual(self.bot_of(second).email, 'newsy_2@bots.invalid')
        self.assertEqual(second.owner_id, self.bob.id)
        self.assertEqual(db.session.scalar(sa.select(sa.func.count()).where(
            User.is_bot == True)), 2)
        self.assertEqual(self.audit_actions(second), ['agent_created'])

    def test_running_out_of_usernames_is_a_409(self):
        self.make_agent(name='Newsy')
        with mock.patch('app.agents.service.HANDLE_TRIES', 1):
            with self.assertRaises(AgentError) as caught:
                self.make_agent(owner=self.bob, name='Newsy')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(agents_of(self.bob), [])

    def test_a_refused_creation_keeps_what_the_caller_had_staged(self):
        for n in range(MAX_AGENTS):
            self.make_agent(name=f'Agent {n}')
        self.alice.about_me = 'staged but not committed'
        staged = Post(body='staged post', author=self.alice)
        db.session.add(staged)
        with self.assertRaises(AgentError) as caught:
            self.make_agent(name='One too many')
        self.assertEqual(caught.exception.status, 409)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.alice.about_me, 'staged but not committed')
        self.assertIsNotNone(db.session.scalar(
            sa.select(Post.id).where(Post.body == 'staged post')))

    def test_bad_settings_are_a_400_and_create_nothing(self):
        bad = [
            {'name': '   '},
            {'name': 'x' * 65},
            {'persona': 'x' * 501},
            {'avoid_words': [f'word{n}' for n in range(11)]},
            {'avoid_words': ['x' * 51]},
            {'avoid_words': 'crypto'},
            {'hashtags': [f'tag{n}' for n in range(6)]},
            {'hashtags': ['two words']},
            {'hashtags': ['x' * 31]},
            {'hashtags': 'python'},
            {'times': []},
            {'times': ['09:00', '10:00', '11:00', '12:00', '13:00']},
            {'times': ['9am']},
            {'times': ['24:00']},
            {'times': ['09:00', '09:00']},
            {'times': '09:00'},
            {'avatar_gif_url': 'https://example.com/a.gif'},
        ]
        bad_types = [
            {'name': ['Newsy']},
            {'name': 5},
            {'name': {'first': 'Newsy'}},
            {'persona': ['a persona']},
            {'persona': 12},
            {'avoid_words': [5]},
            {'avoid_words': [['crypto']]},
            {'hashtags': [5]},
            {'hashtags': [['python']]},
            {'times': [900]},
            {'times': [['09:00']]},
            {'avatar_gif_url': 5},
            {'avatar_gif_url': [AVATAR]},
        ]
        for fields in bad + bad_types:
            with self.subTest(fields=fields):
                with self.assertRaises(AgentError) as caught:
                    self.make_agent(**fields)
                self.assertEqual(caught.exception.status, 400)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Agent)), 0)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(User).where(
                User.is_bot == True)), 0)

    def test_the_limits_themselves_are_accepted(self):
        agent = self.make_agent(
            name='x' * 64, persona='x' * 500,
            avoid_words=[f'word{n}' for n in range(10)],
            hashtags=[f'tag{n}' for n in range(5)],
            times=['00:00', '06:00', '12:00', '23:59'])
        self.assertEqual(len(json.loads(agent.avoid_json)), 10)
        self.assertEqual(len(json.loads(agent.hashtags_json)), 5)
        self.assertEqual(len(schedule_times(agent)), 4)

    def test_a_bot_cannot_create_an_agent(self):
        bot = self.bot_of(self.make_agent())
        with self.assertRaises(AgentError) as caught:
            self.make_agent(owner=bot, name='Offspring')
        self.assertEqual(caught.exception.status, 403)


class UpdateAndDeleteCase(AgentsBase):
    def test_update_changes_only_the_named_settings(self):
        agent = self.make_agent(persona='before', avatar_gif_url=AVATAR)
        update_agent(self.alice, agent, persona='after', mode='auto',
                     times=['08:00', '20:00'], avoid_words=['Spam', 'spam'])
        agent = self.reload(agent)
        self.assertEqual(agent.persona, 'after')
        self.assertEqual(agent.mode, 'auto')
        self.assertEqual(schedule_times(agent), ['08:00', '20:00'])
        self.assertEqual(json.loads(agent.avoid_json), ['Spam'])
        self.assertEqual(agent.name, 'Newsy')
        self.assertEqual(json.loads(agent.hashtags_json), ['python'])
        self.assertEqual(self.bot_of(agent).avatar_gif_url, AVATAR)

    def test_update_can_swap_and_remove_the_avatar(self):
        agent = self.make_agent(avatar_gif_url=AVATAR)
        other = 'https://giphy.com/gifs/other'
        update_agent(self.alice, agent, avatar_gif_url=other)
        self.assertEqual(self.bot_of(agent).avatar_gif_url, other)
        update_agent(self.alice, agent, avatar_gif_url='')
        self.assertIsNone(self.bot_of(agent).avatar_gif_url)

    def test_a_bad_value_leaves_every_setting_untouched(self):
        agent = self.make_agent(persona='before')
        with self.assertRaises(AgentError) as caught:
            update_agent(self.alice, agent, persona='after', times=[])
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.reload(agent).persona, 'before')

    def test_a_list_or_number_is_never_turned_into_text(self):
        agent = self.make_agent(persona='before')
        for changes in ({'name': ['Newsy']}, {'name': 5},
                        {'persona': ['x']}, {'persona': 7},
                        {'avoid_words': [3]}, {'hashtags': [3]},
                        {'times': [900]}, {'avatar_gif_url': 4}):
            with self.subTest(changes=changes):
                with self.assertRaises(AgentError) as caught:
                    update_agent(self.alice, agent, **changes)
                self.assertEqual(caught.exception.status, 400)
        agent = self.reload(agent)
        self.assertEqual(agent.name, 'Newsy')
        self.assertEqual(agent.persona, 'before')

    def test_mode_must_be_human_or_auto(self):
        agent = self.make_agent()
        with self.assertRaises(AgentError) as caught:
            update_agent(self.alice, agent, mode='wild')
        self.assertEqual(caught.exception.status, 400)

    def test_an_unknown_setting_is_refused(self):
        agent = self.make_agent()
        with self.assertRaises(TypeError):
            update_agent(self.alice, agent, status='active')

    def test_editing_does_not_change_the_status(self):
        agent = self.make_agent()
        stop_agent(self.alice, agent)
        update_agent(self.alice, agent, persona='new')
        self.assertEqual(self.reload(agent).status, 'paused_owner')

    def test_only_the_owner_changes_or_deletes_an_agent(self):
        agent = self.make_agent()
        for call in (
                lambda: update_agent(self.bob, agent, persona='mine now'),
                lambda: delete_agent(self.bob, agent),
                lambda: delete_agent(self.mod, agent)):
            with self.assertRaises(AgentError) as caught:
                call()
            self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.reload(agent).persona, '')

    def test_delete_removes_the_agent_and_its_drafts_but_keeps_the_posts(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        agent_id, bot_id = agent.id, agent.user_id
        db.session.add(AgentDraft(agent_id=agent_id, slot_key='a',
                                  status='pending', post_id=post.id))
        db.session.commit()
        delete_agent(self.alice, agent)
        self.assertIsNone(db.session.get(Agent, agent_id))
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AgentDraft)), 0)
        self.assertIsNotNone(db.session.get(Post, post.id))
        bot = db.session.get(User, bot_id)
        self.assertTrue(bot.is_bot)
        self.assertIsNone(bot.password_hash)
        entry = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'agent_deleted'))
        self.assertEqual(entry.target_id, agent_id)
        self.assertEqual(json.loads(entry.detail_json)['name'], 'Newsy')


class StopAndResumeCase(AgentsBase):
    def test_stop_pauses_the_agent_and_is_audited(self):
        agent = self.make_agent()
        stop_agent(self.alice, agent)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_owner')
        self.assertEqual(agent.paused_reason, 'owner')
        self.assertIn(agent.paused_reason, PAUSE_LABELS)
        self.assertEqual(self.audit_actions(agent),
                         ['agent_paused', 'agent_created'])
        self.assertEqual(self.notices(self.alice), [])

    def test_stop_discards_the_draft_being_made_and_only_that(self):
        agent = self.make_agent()
        db.session.add_all([
            AgentDraft(agent_id=agent.id, slot_key='drafting-slot',
                       status='drafting'),
            AgentDraft(agent_id=agent.id, slot_key='pending-slot',
                       status='pending')])
        db.session.commit()
        stop_agent(self.alice, agent)
        statuses = dict(db.session.execute(sa.select(
            AgentDraft.slot_key, AgentDraft.status)).all())
        self.assertEqual(statuses, {'drafting-slot': 'discarded',
                                    'pending-slot': 'pending'})
        discarded = db.session.scalar(sa.select(AgentDraft).where(
            AgentDraft.slot_key == 'drafting-slot'))
        self.assertIsNotNone(discarded.decided_at)

    def test_stopping_twice_is_quiet(self):
        agent = self.make_agent()
        stop_agent(self.alice, agent)
        stop_agent(self.alice, agent)
        self.assertEqual(self.audit_actions(agent).count('agent_paused'), 1)

    def test_resume_after_a_stop_makes_the_agent_active_again(self):
        agent = self.make_agent()
        stop_agent(self.alice, agent)
        resume_agent(self.alice, agent)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'active')
        self.assertIsNone(agent.paused_reason)
        self.assertEqual(self.audit_actions(agent)[0], 'agent_resumed')

    def test_resuming_a_running_agent_is_a_409(self):
        agent = self.make_agent()
        with self.assertRaises(AgentError) as caught:
            resume_agent(self.alice, agent)
        self.assertEqual(caught.exception.status, 409)

    def test_only_the_owner_stops_or_resumes(self):
        agent = self.make_agent()
        for who in (self.bob, self.mod):
            with self.assertRaises(AgentError) as caught:
                stop_agent(who, agent)
            self.assertEqual(caught.exception.status, 403)
        stop_agent(self.alice, agent)
        for who in (self.bob, self.mod):
            with self.assertRaises(AgentError) as caught:
                resume_agent(who, agent)
            self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.reload(agent).status, 'paused_owner')


class AutoPauseBase(AgentsBase):
    """Reports and decisions are inserted with Core statements, so the
    commit hook that pauses agents (see ListenerCase) stays out of the way and
    auto_pause_check is what these tests exercise."""

    def add_report(self, reporter, post, created_at=None, status='open'):
        db.session.execute(sa.insert(Report).values(
            post_id=post.id, reporter_id=reporter.id, reason='spam',
            status=status, created_at=created_at or utcnow()))
        db.session.commit()

    def add_removal(self, post, created_at=None):
        db.session.execute(sa.insert(Decision).values(
            post_id=post.id, moderator_id=self.mod.id, action='remove',
            reason='spam', created_at=created_at or utcnow()))
        db.session.commit()


class AutoPauseCase(AutoPauseBase):
    def test_three_distinct_reporters_within_a_day_pause_the_agent(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        for reporter in self.reporters[:2]:
            self.add_report(reporter, post)
        self.assertEqual(auto_pause_check(), [])
        self.assertEqual(self.reload(agent).status, 'active')
        self.add_report(self.reporters[2], post)
        paused = auto_pause_check()
        self.assertEqual([a.id for a in paused], [agent.id])
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertEqual(agent.paused_reason, 'reports')
        self.assertIn(agent.paused_reason, PAUSE_LABELS)
        self.assertIsNone(agent.cleared_at)

    def test_the_owner_is_notified_and_the_pause_is_audited(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        for reporter in self.reporters[:3]:
            self.add_report(reporter, post)
        auto_pause_check()
        notice, = self.notices(self.alice)
        self.assertEqual(json.loads(notice.data_json), {
            'agent_id': agent.id, 'name': 'Newsy', 'reason': 'reports',
            'automatic': True, 'previous': 'active'})
        self.assertEqual(self.notices(self.bob), [])
        entry = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'agent_paused'))
        self.assertIsNone(entry.actor_id)
        self.assertEqual(entry.target_id, agent.id)
        detail = json.loads(entry.detail_json)
        self.assertEqual(detail['reason'], 'reports')
        self.assertEqual(detail['previous'], 'active')

    def test_the_same_reporter_twice_does_not_count_twice(self):
        agent = self.make_agent()
        first = self.bot_post(agent, 'first')
        second = self.bot_post(agent, 'second')
        self.add_report(self.reporters[0], first)
        self.add_report(self.reporters[0], second)
        self.add_report(self.reporters[1], first)
        self.assertEqual(auto_pause_check(), [])
        self.assertEqual(self.reload(agent).status, 'active')
        self.add_report(self.reporters[2], second)
        self.assertEqual(len(auto_pause_check()), 1)

    def test_reports_spread_over_several_posts_add_up(self):
        agent = self.make_agent()
        for reporter in self.reporters[:3]:
            self.add_report(reporter, self.bot_post(agent, reporter.username))
        self.assertEqual(len(auto_pause_check()), 1)

    def test_reports_older_than_a_day_do_not_count(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        now = utcnow()
        self.add_report(self.reporters[0], post, now - timedelta(hours=25))
        self.add_report(self.reporters[1], post, now - timedelta(hours=2))
        self.add_report(self.reporters[2], post, now - timedelta(hours=1))
        self.assertEqual(auto_pause_check(now), [])
        self.add_report(self.reporters[3], post, now - timedelta(hours=3))
        self.assertEqual(len(auto_pause_check(now)), 1)

    def test_a_timezone_aware_now_is_converted_to_utc(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        now = utcnow()
        for reporter in self.reporters[:3]:
            self.add_report(reporter, post, now - timedelta(hours=21))
        # The same instant as now + 2 hours, written in UTC+5: read as the
        # wall clock it would put the window's start 5 hours too late.
        aware = (now + timedelta(hours=2)).replace(
            tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=5)))
        self.assertEqual(len(auto_pause_check(aware)), 1)

    def test_reports_on_other_posts_do_not_count(self):
        agent = self.make_agent()
        other = self.make_agent(owner=self.bob, name='Other')
        human_post = Post(body='mine', author=self.alice)
        db.session.add(human_post)
        db.session.commit()
        bot_post = self.bot_post(other)
        for reporter in self.reporters[:3]:
            self.add_report(reporter, human_post)
        self.assertEqual(auto_pause_check(), [])
        self.add_report(self.reporters[0], bot_post)
        self.assertEqual(auto_pause_check(), [])
        self.assertEqual(self.reload(agent).status, 'active')
        self.assertEqual(self.reload(other).status, 'active')

    def test_a_report_exactly_a_day_old_still_counts(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        now = utcnow()
        self.add_report(self.reporters[0], post, now - timedelta(hours=1))
        self.add_report(self.reporters[1], post, now - timedelta(hours=2))
        self.add_report(self.reporters[2], post, now - timedelta(hours=24))
        self.assertEqual(len(auto_pause_check(now)), 1)
        self.assertEqual(self.reload(agent).status, 'paused_auto')

    def test_a_report_just_over_a_day_old_does_not(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        now = utcnow()
        self.add_report(self.reporters[0], post, now - timedelta(hours=1))
        self.add_report(self.reporters[1], post, now - timedelta(hours=2))
        self.add_report(self.reporters[2], post,
                        now - timedelta(hours=24, microseconds=1))
        self.assertEqual(auto_pause_check(now), [])
        self.assertEqual(self.reload(agent).status, 'active')

    def test_a_report_after_now_does_not_count(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        now = utcnow()
        self.add_report(self.reporters[0], post, now - timedelta(hours=1))
        self.add_report(self.reporters[1], post, now)
        self.add_report(self.reporters[2], post,
                        now + timedelta(microseconds=1))
        self.assertEqual(auto_pause_check(now), [])
        self.assertEqual(len(auto_pause_check(now + timedelta(minutes=1))), 1)

    def test_the_owners_own_report_is_not_one_of_the_three(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        self.add_report(self.alice, post)
        self.add_report(self.reporters[0], post)
        self.add_report(self.reporters[1], post)
        self.assertEqual(auto_pause_check(), [])
        self.assertEqual(self.reload(agent).status, 'active')
        self.add_report(self.reporters[2], post)
        self.assertEqual(len(auto_pause_check()), 1)

    def test_another_owners_report_counts(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        for reporter in (self.bob, self.reporters[0], self.reporters[1]):
            self.add_report(reporter, post)
        self.assertEqual(len(auto_pause_check()), 1)

    def test_a_dismissed_report_is_still_a_report(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        for reporter, status in zip(self.reporters[:3],
                                    ('dismissed', 'actioned', 'open')):
            self.add_report(reporter, post, status=status)
        self.assertEqual(len(auto_pause_check()), 1)

    def test_the_statements_do_not_depend_on_the_number_of_agents(self):
        def run_check():
            with StatementCounter() as counter:
                self.assertEqual(auto_pause_check(), [])
            return len(counter.statements)

        first = self.make_agent()
        self.add_report(self.reporters[0], self.bot_post(first))
        self.add_report(self.reporters[1], self.bot_post(first, 'second'))
        one_agent = run_check()
        for n in range(6):
            agent = self.make_agent(
                owner=self.make_user(f'owner{n}'), name=f'Agent {n}')
            post = self.bot_post(agent)
            self.add_report(self.reporters[0], post)
            self.add_report(self.reporters[1], post)
        self.assertEqual(run_check(), one_agent)
        self.assertEqual(self.reload(first).status, 'active')

    def test_one_moderator_removal_pauses_the_agent(self):
        agent = self.make_agent()
        self.add_removal(self.bot_post(agent))
        self.assertEqual(len(auto_pause_check()), 1)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertEqual(agent.paused_reason, 'removal')
        self.assertIn(agent.paused_reason, PAUSE_LABELS)

    def test_a_dismissal_or_a_warning_does_not_pause(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        for action in ('dismiss', 'warn'):
            db.session.execute(sa.insert(Decision).values(
                post_id=post.id, moderator_id=self.mod.id, action=action,
                created_at=utcnow()))
        db.session.commit()
        self.assertEqual(auto_pause_check(), [])

    def test_a_paused_agent_is_not_paused_or_notified_again(self):
        agent = self.make_agent()
        self.add_removal(self.bot_post(agent))
        auto_pause_check()
        self.assertEqual(auto_pause_check(), [])
        self.assertEqual(len(self.notices(self.alice)), 1)
        self.assertEqual(self.audit_actions(agent).count('agent_paused'), 1)

    def test_an_owner_stop_is_upgraded_so_the_owner_cannot_resume(self):
        agent = self.make_agent()
        stop_agent(self.alice, agent)
        self.add_removal(self.bot_post(agent))
        self.assertEqual(len(auto_pause_check()), 1)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertEqual(agent.paused_reason, 'removal')
        with self.assertRaises(AgentError) as caught:
            resume_agent(self.alice, agent)
        self.assertEqual(caught.exception.status, 409)

    def test_the_upgrade_of_an_owner_stop_is_in_the_notice_and_audit(self):
        agent = self.make_agent()
        stop_agent(self.alice, agent)
        self.add_removal(self.bot_post(agent))
        auto_pause_check()
        notice, = self.notices(self.alice)
        self.assertEqual(json.loads(notice.data_json), {
            'agent_id': agent.id, 'name': 'Newsy', 'reason': 'removal',
            'automatic': True, 'previous': 'paused_owner'})
        upgrade = history(agent)[0]
        self.assertEqual(upgrade.action, 'agent_paused')
        self.assertIsNone(upgrade.actor_id)
        detail = json.loads(upgrade.detail_json)
        self.assertEqual(detail['by'], 'system')
        self.assertEqual(detail['previous'], 'paused_owner')
        self.assertEqual(self.audit_actions(agent),
                         ['agent_paused', 'agent_paused', 'agent_created'])

    def test_the_draft_being_made_is_discarded(self):
        agent = self.make_agent()
        db.session.add(AgentDraft(agent_id=agent.id, slot_key='a',
                                  status='drafting'))
        db.session.commit()
        self.add_removal(self.bot_post(agent))
        auto_pause_check()
        self.assertEqual(db.session.scalar(sa.select(AgentDraft.status)),
                         'discarded')


class ClearAndResumeCase(AutoPauseBase):
    def paused_agent(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        for reporter in self.reporters[:3]:
            self.add_report(reporter, post)
        auto_pause_check()
        return agent

    def test_an_owner_cannot_resume_until_a_moderator_clears(self):
        agent = self.paused_agent()
        with self.assertRaises(AgentError) as caught:
            resume_agent(self.alice, agent)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.reload(agent).status, 'paused_auto')
        clear_agent(self.mod, agent)
        resume_agent(self.alice, agent)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'active')
        self.assertIsNone(agent.paused_reason)
        self.assertEqual(self.audit_actions(agent)[:3],
                         ['agent_resumed', 'agent_cleared', 'agent_paused'])

    def test_clearing_does_not_restart_the_agent(self):
        agent = self.paused_agent()
        clear_agent(self.mod, agent)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertIsNotNone(agent.cleared_at)

    def test_an_admin_can_clear_and_clearing_twice_is_quiet(self):
        agent = self.paused_agent()
        admin = self.make_user('boss', is_admin=True)
        clear_agent(admin, agent)
        clear_agent(self.mod, agent)
        self.assertEqual(self.audit_actions(agent).count('agent_cleared'), 1)

    def test_only_a_moderator_who_is_not_the_owner_clears(self):
        agent = self.paused_agent()
        for who in (self.alice, self.bob):
            with self.assertRaises(AgentError) as caught:
                clear_agent(who, agent)
            self.assertEqual(caught.exception.status, 403)
        owner_mod = self.make_user('ownermod', is_moderator=True)
        own = self.make_agent(owner=owner_mod, name='Mine')
        self.add_removal(self.bot_post(own))
        auto_pause_check()
        with self.assertRaises(AgentError) as caught:
            clear_agent(owner_mod, own)
        self.assertEqual(caught.exception.status, 403)
        self.assertIsNone(self.reload(agent).cleared_at)

    def test_an_agent_that_is_not_auto_paused_cannot_be_cleared(self):
        agent = self.make_agent()
        with self.assertRaises(AgentError) as caught:
            clear_agent(self.mod, agent)
        self.assertEqual(caught.exception.status, 409)
        stop_agent(self.alice, agent)
        with self.assertRaises(AgentError) as caught:
            clear_agent(self.mod, agent)
        self.assertEqual(caught.exception.status, 409)

    def test_a_cleared_agent_is_not_paused_again_for_the_same_evidence(self):
        agent = self.paused_agent()
        removal_post = self.bot_post(agent, 'removed')
        self.add_removal(removal_post, utcnow() - timedelta(minutes=5))
        clear_agent(self.mod, agent)
        resume_agent(self.alice, agent)
        self.assertEqual(auto_pause_check(), [])
        self.assertEqual(self.reload(agent).status, 'active')

    def test_new_evidence_after_a_clearance_pauses_it_again(self):
        agent = self.paused_agent()
        clear_agent(self.mod, agent)
        resume_agent(self.alice, agent)
        cleared_at = self.reload(agent).cleared_at
        post = self.bot_post(agent, 'again')
        later = cleared_at + timedelta(minutes=1)
        now = later + timedelta(minutes=1)
        for reporter in self.reporters[:2]:
            self.add_report(reporter, post, later)
        self.assertEqual(auto_pause_check(now), [])
        self.add_report(self.reporters[2], post, later)
        self.assertEqual(len(auto_pause_check(now)), 1)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertIsNone(agent.cleared_at)
        with self.assertRaises(AgentError) as caught:
            resume_agent(self.alice, agent)
        self.assertEqual(caught.exception.status, 409)

    def test_evidence_after_a_clearance_takes_the_clearance_back(self):
        agent = self.paused_agent()
        clear_agent(self.mod, agent)
        self.assertIsNotNone(self.reload(agent).cleared_at)
        self.add_removal(self.bot_post(agent, 'another'))
        self.assertEqual(len(auto_pause_check()), 1)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertEqual(agent.paused_reason, 'removal')
        self.assertIsNone(agent.cleared_at)
        with self.assertRaises(AgentError) as caught:
            resume_agent(self.alice, agent)
        self.assertEqual(caught.exception.status, 409)
        clear_agent(self.mod, agent)
        resume_agent(self.alice, agent)
        self.assertEqual(self.reload(agent).status, 'active')
        self.assertEqual(
            sorted(json.loads(notice.data_json)['previous']
                   for notice in self.notices(self.alice)),
            ['active', 'paused_auto'])
        actions = self.audit_actions(agent)
        self.assertEqual(actions.count('agent_paused'), 2)
        self.assertEqual(actions.count('agent_cleared'), 2)

    def test_resume_refuses_evidence_the_check_has_not_seen_yet(self):
        agent = self.paused_agent()
        clear_agent(self.mod, agent)
        self.add_removal(self.bot_post(agent, 'another'))
        with self.assertRaises(AgentError) as caught:
            resume_agent(self.alice, agent)
        self.assertEqual(caught.exception.status, 409)
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertIsNone(agent.cleared_at)
        self.assertNotIn('agent_resumed', self.audit_actions(agent))
        self.assertEqual(len(self.notices(self.alice)), 2)

    def test_resume_after_a_stop_refuses_a_removal_nobody_has_seen_yet(self):
        agent = self.make_agent()
        stop_agent(self.alice, agent)
        self.add_removal(self.bot_post(agent))
        with self.assertRaises(AgentError) as caught:
            resume_agent(self.alice, agent)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.reload(agent).status, 'paused_auto')

    def test_a_cleared_agent_with_no_new_evidence_resumes(self):
        agent = self.paused_agent()
        clear_agent(self.mod, agent)
        resume_agent(self.alice, agent)
        self.assertEqual(self.reload(agent).status, 'active')
        self.assertEqual(len(self.notices(self.alice)), 1)


class ListenerCase(AgentsBase):
    """Filing a report or removing a post pauses the agent on its own: the
    moderation code is not changed, the commit is what triggers the check."""

    def test_the_third_real_report_pauses_the_agent(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        for reporter in self.reporters[:2]:
            report_post(reporter, post, 'spam')
        self.assertEqual(self.reload(agent).status, 'active')
        report_post(self.reporters[2], post, 'spam')
        self.assertEqual(self.reload(agent).status, 'paused_auto')
        self.assertEqual(len(self.notices(self.alice)), 1)

    def test_a_commit_without_an_earlier_flush_is_still_checked(self):
        agent = self.make_agent()
        post_id = self.bot_post(agent).id
        reporter_ids = [reporter.id for reporter in self.reporters[:3]]
        for reporter_id in reporter_ids:
            db.session.add(Report(
                post_id=post_id, reporter_id=reporter_id, reason='spam'))
        self.assertEqual(len(db.session.new), 3)
        db.session.commit()
        self.assertEqual(self.reload(agent).status, 'paused_auto')
        self.assertEqual(len(self.notices(self.alice)), 1)

    def test_a_removal_committed_without_an_earlier_flush_is_checked(self):
        agent = self.make_agent()
        post_id = self.bot_post(agent).id
        moderator_id = self.mod.id
        db.session.add(Decision(post_id=post_id, moderator_id=moderator_id,
                                action='remove', reason='spam'))
        self.assertEqual(len(db.session.new), 1)
        db.session.commit()
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertEqual(agent.paused_reason, 'removal')

    def test_a_moderator_removal_pauses_the_agent(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        report_post(self.reporters[0], post, 'spam')
        self.assertEqual(self.reload(agent).status, 'active')
        decide_reports(self.mod, post, 'remove', reason='spam')
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertEqual(agent.paused_reason, 'removal')
        self.assertEqual(len(self.notices(self.alice)), 1)

    def test_a_removal_after_a_clearance_takes_the_clearance_back(self):
        agent = self.make_agent()
        first = self.bot_post(agent, 'first')
        for reporter in self.reporters[:3]:
            report_post(reporter, first, 'spam')
        self.assertEqual(self.reload(agent).status, 'paused_auto')
        clear_agent(self.mod, agent)
        self.assertIsNotNone(self.reload(agent).cleared_at)
        second = self.bot_post(agent, 'second')
        report_post(self.reporters[0], second, 'spam')
        self.assertIsNotNone(self.reload(agent).cleared_at)
        decide_reports(self.mod, second, 'remove', reason='spam')
        agent = self.reload(agent)
        self.assertEqual(agent.status, 'paused_auto')
        self.assertEqual(agent.paused_reason, 'removal')
        self.assertIsNone(agent.cleared_at)
        with self.assertRaises(AgentError) as caught:
            resume_agent(self.alice, agent)
        self.assertEqual(caught.exception.status, 409)

    def test_the_owners_own_report_is_not_one_of_the_three(self):
        agent = self.make_agent()
        first = self.bot_post(agent, 'first')
        second = self.bot_post(agent, 'second')
        report_post(self.alice, first, 'spam')
        report_post(self.reporters[0], first, 'spam')
        report_post(self.reporters[1], second, 'spam')
        self.assertEqual(self.reload(agent).status, 'active')
        report_post(self.reporters[2], second, 'spam')
        self.assertEqual(self.reload(agent).status, 'paused_auto')

    def test_a_dismissal_leaves_the_agent_running(self):
        agent = self.make_agent()
        post = self.bot_post(agent)
        report_post(self.reporters[0], post, 'spam')
        decide_reports(self.mod, post, 'dismiss')
        self.assertEqual(self.reload(agent).status, 'active')

    def test_reports_on_a_human_post_touch_no_agent(self):
        agent = self.make_agent()
        post = Post(body='human', author=self.bob)
        db.session.add(post)
        db.session.commit()
        for reporter in self.reporters[:3]:
            report_post(reporter, post, 'spam')
        self.assertEqual(self.reload(agent).status, 'active')
        self.assertEqual(self.notices(self.alice), [])


class GuardCase(AgentsBase):
    APPEAL = {'note': 'The removal was wrong.'}

    def setUp(self):
        super().setUp()
        self.agent = self.make_agent()
        self.bot = self.bot_of(self.agent)
        self.post = Post(body='by alice', author=self.alice)
        db.session.add(self.post)
        db.session.commit()
        self.bot_post_id = self.bot_post(self.agent).id
        # The bot's own removed posts, one for the web and one for the API:
        # it is the author, so only the guard stands between it and an appeal.
        self.web_removed_id = self.removed_bot_post('removed on the web')
        self.api_removed_id = self.removed_bot_post('removed on the API')
        # The bot and bob follow each other, so only the guard stands between
        # the bot and a conversation with bob.
        self.befriend(self.bot, self.bob)
        self.bot_token = self.bot.get_token()
        self.alice_token = self.alice.get_token()
        db.session.commit()
        self.post_id = self.post.id
        self.reports_before = self.count(Report)

    def removed_bot_post(self, body):
        post = self.bot_post(self.agent, body)
        report_post(self.reporters[0], post, 'spam')
        decide_reports(self.mod, post, 'remove', reason='spam')
        self.assertEqual(post.moderation_status, 'removed')
        return post.id

    def befriend(self, one, other):
        one.follow(other)
        other.follow(one)
        db.session.commit()

    def web_client(self, user):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
        return client

    def api(self, token):
        return {'Authorization': f'Bearer {token}'}

    def basic(self, username, password):
        raw = f'{username}:{password}'.encode()
        return {'Authorization': 'Basic ' + base64.b64encode(raw).decode()}

    def count(self, model):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model))

    def test_a_bot_cannot_follow_message_report_or_appeal_on_the_web(self):
        client = self.web_client(self.bot)
        for path, data in (
                ('/follow/alice', None), ('/unfollow/alice', None),
                ('/messages/with/bob', None),
                (f'/post/{self.post_id}/report', {'reason': 'spam'}),
                (f'/post/{self.web_removed_id}/appeal', self.APPEAL),
                ('/ai/improve', None), ('/translate', None)):
            with self.subTest(path=path):
                self.assertEqual(
                    client.post(path, data=data).status_code, 403)
        for method in (client.put, client.patch, client.delete):
            self.assertEqual(method('/follow/alice').status_code, 403)
        self.assertEqual(self.count(Report), self.reports_before)
        self.assertEqual(self.count(Appeal), 0)
        self.assertEqual(self.count(Conversation), 0)
        self.assertFalse(self.bot.is_following(self.alice))

    def test_without_the_guard_those_web_requests_would_go_through(self):
        client = self.web_client(self.bot)
        with mock.patch('app.agents.guards.request_is_from_bot',
                        return_value=False):
            client.post(f'/post/{self.web_removed_id}/appeal',
                        data=self.APPEAL)
            client.post('/messages/with/bob')
            client.post('/follow/alice')
        self.assertEqual(self.count(Appeal), 1)
        self.assertEqual(self.count(Conversation), 1)
        self.assertTrue(self.bot.is_following(self.alice))

    def test_a_person_reaches_the_same_web_handlers(self):
        self.befriend(self.alice, self.bob)
        client = self.web_client(self.alice)
        response = client.post('/messages/with/bob')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/messages/', response.headers['Location'])
        self.assertEqual(self.count(Conversation), 1)

    def test_the_author_of_a_removal_reaches_the_appeal_handler(self):
        client = self.web_client(self.alice)
        removed = Post(body='alice removed', author=self.alice)
        db.session.add(removed)
        db.session.commit()
        report_post(self.reporters[0], removed, 'spam')
        decide_reports(self.mod, removed, 'remove', reason='spam')
        response = client.post(f'/post/{removed.id}/appeal',
                               data=self.APPEAL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(Appeal), 1)

    def test_a_bot_can_still_read_the_web(self):
        client = self.web_client(self.bot)
        self.assertEqual(client.get('/').status_code, 200)
        self.assertEqual(client.head('/').status_code, 200)

    def test_a_person_is_not_stopped_by_the_guard(self):
        client = self.web_client(self.alice)
        response = client.post('/follow/bob')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.alice.is_following(self.bob))

    def test_a_bot_cannot_write_through_the_api(self):
        headers = self.api(self.bot_token)
        requests = [
            ('post', f'/api/posts/{self.post_id}/report',
             {'reason': 'spam'}),
            ('post', f'/api/posts/{self.api_removed_id}/appeal',
             self.APPEAL),
            ('post', '/api/conversations', {'username': 'bob'}),
            ('post', '/api/users/alice/block', {}),
            ('delete', '/api/users/alice/block', None),
            ('put', f'/api/users/{self.bot.id}', {'about_me': 'hi'}),
            ('post', '/api/tokens', None),
        ]
        for method, path, body in requests:
            with self.subTest(method=method, path=path):
                response = getattr(self.app.test_client(), method)(
                    path, json=body, headers=headers)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.get_json(), {'error': 'Forbidden'})
        self.assertEqual(self.count(Report), self.reports_before)
        self.assertEqual(self.count(Appeal), 0)
        self.assertEqual(self.count(Conversation), 0)

    def test_without_the_guard_those_api_requests_would_go_through(self):
        headers = self.api(self.bot_token)
        client = self.app.test_client()
        with mock.patch('app.agents.guards.request_is_from_bot',
                        return_value=False):
            report = client.post(f'/api/posts/{self.post_id}/report',
                                 json={'reason': 'spam'}, headers=headers)
            appeal = client.post(
                f'/api/posts/{self.api_removed_id}/appeal',
                json=self.APPEAL, headers=headers)
            conversation = client.post(
                '/api/conversations', json={'username': 'bob'},
                headers=headers)
        self.assertEqual(report.status_code, 201)
        self.assertEqual(appeal.status_code, 201)
        self.assertEqual(conversation.status_code, 201)

    def test_a_person_reaches_the_same_api_handlers(self):
        self.befriend(self.alice, self.bob)
        client = self.app.test_client()
        headers = self.api(self.alice_token)
        conversation = client.post(
            '/api/conversations', json={'username': 'bob'}, headers=headers)
        self.assertEqual(conversation.status_code, 201)
        report = client.post(f'/api/posts/{self.bot_post_id}/report',
                             json={'reason': 'spam'}, headers=headers)
        self.assertEqual(report.status_code, 201)

    def test_a_persons_session_with_a_bots_token_is_still_a_bot(self):
        client = self.web_client(self.alice)
        response = client.post(
            f'/api/posts/{self.post_id}/report', json={'reason': 'spam'},
            headers=self.api(self.bot_token))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.count(Report), self.reports_before)

    def test_a_persons_session_with_the_persons_own_token_is_not(self):
        client = self.web_client(self.bob)
        response = client.post(
            f'/api/posts/{self.bot_post_id}/report', json={'reason': 'spam'},
            headers=self.api(self.alice_token))
        self.assertEqual(response.status_code, 201)

    def test_the_bearer_scheme_is_read_in_any_case(self):
        for scheme in ('bearer', 'BEARER', 'BeArEr'):
            with self.subTest(scheme=scheme):
                response = self.app.test_client().post(
                    f'/api/posts/{self.post_id}/report',
                    json={'reason': 'spam'},
                    headers={'Authorization': f'{scheme} {self.bot_token}'})
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.count(Report), self.reports_before)

    def test_an_expired_bot_token_is_nobodys_and_the_api_refuses_it(self):
        self.bot.revoke_token()
        db.session.commit()
        response = self.app.test_client().post(
            f'/api/posts/{self.post_id}/report', json={'reason': 'spam'},
            headers=self.api(self.bot_token))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.count(Report), self.reports_before)

    def test_an_unknown_token_is_left_to_the_api_to_refuse(self):
        response = self.app.test_client().post(
            f'/api/posts/{self.post_id}/report', json={'reason': 'spam'},
            headers=self.api('nope'))
        self.assertEqual(response.status_code, 401)

    def test_a_bot_can_still_read_through_the_api(self):
        response = self.app.test_client().get(
            f'/api/users/{self.alice.id}', headers=self.api(self.bot_token))
        self.assertEqual(response.status_code, 200)

    def test_a_read_with_a_bot_token_costs_the_guard_no_query(self):
        for method in ('GET', 'HEAD', 'OPTIONS'):
            with self.subTest(method=method):
                with self.app.test_request_context(
                        '/api/users/1', method=method,
                        headers=self.api(self.bot_token)):
                    with StatementCounter() as counter:
                        self.assertIsNone(bot_request_guard())
                self.assertEqual(counter.statements, [])

    def test_a_write_looks_the_token_up_once(self):
        with self.app.test_request_context(
                '/api/posts/1/report', method='POST',
                headers=self.api(self.alice_token)):
            with StatementCounter() as counter:
                self.assertFalse(request_is_from_bot())
        self.assertEqual(len(counter.statements), 1)

    def test_a_write_through_the_api_looks_the_token_up_once(self):
        bob_token = self.bob.get_token()
        db.session.commit()
        with mock.patch.object(User, 'check_token',
                               side_effect=User.check_token) as lookup:
            response = self.app.test_client().post(
                f'/api/posts/{self.bot_post_id}/report',
                json={'reason': 'spam'}, headers=self.api(bob_token))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(lookup.call_count, 1)

    def test_every_request_looks_its_own_token_up(self):
        client = self.app.test_client()
        url = f'/api/users/{self.alice.id}'
        with mock.patch.object(User, 'check_token',
                               side_effect=User.check_token) as lookup:
            for _ in range(2):
                response = client.get(url, headers=self.api(self.alice_token))
                self.assertEqual(response.status_code, 200)
        self.assertEqual(lookup.call_count, 2)

    def test_a_token_revoked_between_two_requests_is_refused_by_the_second(
            self):
        client = self.app.test_client()
        url = f'/api/users/{self.alice.id}'
        response = client.get(url, headers=self.api(self.alice_token))
        self.assertEqual(response.status_code, 200)
        self.alice.revoke_token()
        db.session.commit()
        response = client.get(url, headers=self.api(self.alice_token))
        self.assertEqual(response.status_code, 401)

    def test_nobody_can_sign_in_as_a_bot(self):
        client = self.app.test_client()
        response = client.post('/auth/login', data={
            'username': self.bot.username, 'password': 'password'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/auth/login'))
        with client.session_transaction() as session:
            self.assertNotIn('_user_id', session)
        for password in ('password', ''):
            response = client.post(
                '/api/tokens', headers=self.basic(self.bot.username, password))
            self.assertEqual(response.status_code, 401)


class PasswordResetCase(AgentsBase):
    """A bot has no password and must never get one."""

    def setUp(self):
        super().setUp()
        self.bot = self.bot_of(self.make_agent())
        # The bot's own address is one the form refuses, so give it one the
        # form accepts: the route, not the form, has to turn it away.
        self.bot.email = 'newsy-bot@example.com'
        db.session.commit()

    def test_a_reset_email_is_never_sent_for_a_bot(self):
        client = self.app.test_client()
        with mock.patch('app.auth.routes.send_password_reset_email') as send:
            response = client.post('/auth/reset_password_request',
                                   data={'email': 'newsy-bot@example.com'})
        self.assertEqual(response.status_code, 302)
        send.assert_not_called()

    def test_a_reset_email_is_sent_for_a_person(self):
        client = self.app.test_client()
        with mock.patch('app.auth.routes.send_password_reset_email') as send:
            response = client.post('/auth/reset_password_request',
                                   data={'email': 'alice@example.com'})
        self.assertEqual(response.status_code, 302)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0].id, self.alice.id)

    def test_a_reset_link_for_a_bot_sets_no_password(self):
        token = self.bot.get_reset_password_token()
        client = self.app.test_client()
        response = client.get(f'/auth/reset_password/{token}')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/auth/reset_password_request'))
        response = client.post(f'/auth/reset_password/{token}', data={
            'password': 'new password', 'password2': 'new password'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/auth/reset_password_request'))
        db.session.refresh(self.bot)
        self.assertIsNone(self.bot.password_hash)
        self.assertFalse(self.bot.check_password('new password'))

    def test_a_reset_link_for_a_person_still_works(self):
        token = self.alice.get_reset_password_token()
        response = self.app.test_client().post(
            f'/auth/reset_password/{token}', data={
                'password': 'new password', 'password2': 'new password'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/auth/login'))
        db.session.refresh(self.alice)
        self.assertTrue(self.alice.check_password('new password'))


class AuditHistoryCase(AgentsBase):
    def test_history_lists_the_agents_entries_newest_first(self):
        agent = self.make_agent()
        other = self.make_agent(owner=self.bob, name='Other')
        stop_agent(self.alice, agent)
        resume_agent(self.alice, agent)
        self.assertEqual(self.audit_actions(agent),
                         ['agent_resumed', 'agent_paused', 'agent_created'])
        self.assertEqual(self.audit_actions(other), ['agent_created'])
        self.assertEqual(len(history(agent, limit=2)), 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
