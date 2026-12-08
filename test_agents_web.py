#!/usr/bin/env python
from datetime import timedelta
import json
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.agents.audit import history, record
from app.agents.service import create_agent, stop_agent
from app.models import Agent, AgentDraft, Appeal, AuditLog, Post, User
from app.moderation import utcnow
from app.moderation.reports import report_post
from config import Config

AVATAR = 'https://media.giphy.com/media/abc123/giphy.gif'
TEXT = 'Naps beat everything #cats'
TOO_BIG = 2 ** 63


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = 'fake'


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


class AgentsWebBase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.mod = self.make_user('mod', is_moderator=True)
        self.agent = self.make_agent(self.alice)
        self.bot = db.session.get(User, self.agent.user_id)
        self.agent_id = self.agent.id
        self.bot_id = self.bot.id
        self.client = self.web_client(self.alice)
        self.slots = 0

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

    def make_agent(self, owner, **fields):
        fields.setdefault('name', 'Newsy')
        fields.setdefault('hashtags', ['cats'])
        fields.setdefault('times', ['09:00'])
        return create_agent(owner, **fields)

    def web_client(self, user):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
        return client

    def api_headers(self, user):
        token = user.get_token()
        db.session.commit()
        return {'Authorization': f'Bearer {token}'}

    def add_draft(self, agent_id=None, status='pending', **fields):
        self.slots += 1
        fields.setdefault('slot_key', '2026-12-05T%02d:00' % self.slots)
        fields.setdefault('agent_id', agent_id or self.agent_id)
        fields.setdefault('text', TEXT)
        if status == 'pending':
            fields.setdefault('expires_at', utcnow() + timedelta(hours=1))
        draft = AgentDraft(status=status, **fields)
        db.session.add(draft)
        db.session.commit()
        return draft.id

    def add_auto_post(self, minutes_ago=5):
        """An automatic post the agent made `minutes_ago` minutes ago, as its
        draft id and its post id."""
        moment = utcnow() - timedelta(minutes=minutes_ago)
        post = Post(body=TEXT, author=db.session.get(User, self.bot_id),
                    timestamp=moment)
        db.session.add(post)
        db.session.flush()
        post_id = post.id
        draft_id = self.add_draft(status='auto_posted', post_id=post_id,
                                  decided_at=moment)
        return draft_id, post_id

    def set_agent(self, **values):
        db.session.execute(
            sa.update(Agent).where(Agent.id == self.agent_id).values(**values))
        db.session.commit()

    def agent_row(self):
        db.session.expire_all()
        return db.session.get(Agent, self.agent_id)

    def draft_row(self, draft_id):
        db.session.expire_all()
        return db.session.get(AgentDraft, draft_id)

    def bot_posts(self):
        db.session.expire_all()
        return db.session.scalars(
            sa.select(Post).where(Post.user_id == self.bot_id)
            .order_by(Post.id)).all()

    def actions(self):
        return [entry.action for entry in history(self.agent_row())]


class WebPagesCase(AgentsWebBase):
    def html(self, response):
        return response.get_data(as_text=True)

    def seen(self, response, text):
        self.assertIn(text, self.html(response))

    def test_a_signed_out_visitor_is_sent_to_log_in(self):
        client = self.app.test_client()
        for url in ('/agents', '/agents/new', f'/agents/{self.agent_id}',
                    '/agents/moderation'):
            response = client.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn('/auth/login', response.headers['Location'], url)

    def test_the_list_shows_my_agents_and_not_anyone_elses(self):
        other = self.make_agent(self.bob, name='Rival')
        response = self.client.get('/agents')
        html = self.html(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'data-testid="agent-{self.agent_id}"', html)
        self.assertNotIn(f'data-testid="agent-{other.id}"', html)
        self.assertIn(f'/agents/{self.agent_id}"', html)
        self.assertIn('Create an agent', html)

    def test_the_list_has_an_empty_state_and_a_limit_message(self):
        response = self.web_client(self.bob).get('/agents')
        self.assertIn('data-testid="agents-empty"', self.html(response))
        self.make_agent(self.alice, name='Second')
        html = self.html(self.client.get('/agents'))
        self.assertIn('data-testid="agents-limit"', html)
        self.assertNotIn('data-testid="agent-new"', html)

    def test_only_a_moderator_is_offered_the_moderation_page(self):
        self.assertNotIn('agents-moderation-link',
                         self.html(self.client.get('/agents')))
        self.assertIn('agents-moderation-link',
                      self.html(self.web_client(self.mod).get('/agents')))

    def test_creating_an_agent_from_the_form(self):
        response = self.client.post('/agents/new', data={
            'name': 'Daily Cats', 'persona': 'Cheerful',
            'avoid_words': 'crypto, nft', 'hashtags': '#Cats, dogs',
            'time': ['14:30', '09:00', '', ''],
            'avatar_gif_url': AVATAR})
        self.assertEqual(response.status_code, 302)
        created = db.session.scalar(
            sa.select(Agent).where(Agent.name == 'Daily Cats'))
        self.assertEqual(
            response.headers['Location'], f'/agents/{created.id}')
        self.assertEqual(json.loads(created.avoid_json), ['crypto', 'nft'])
        self.assertEqual(json.loads(created.hashtags_json), ['cats', 'dogs'])
        self.assertEqual(json.loads(created.schedule_json),
                         {'times': ['09:00', '14:30']})
        bot = db.session.get(User, created.user_id)
        self.assertTrue(bot.is_bot)
        self.assertEqual(bot.owner_id, self.alice.id)
        self.assertEqual(bot.avatar_gif_url, AVATAR)
        self.assertEqual(bot.username, 'daily_cats')

    def test_a_refused_form_is_shown_again_with_what_was_typed(self):
        response = self.client.post('/agents/new', data={
            'name': '', 'persona': 'Keeps this', 'hashtags': 'cats',
            'time': ['09:00']})
        html = self.html(response)
        self.assertEqual(response.status_code, 400)
        self.assertIn('data-testid="agent-form-error"', html)
        self.assertIn('Give the agent a name.', html)
        self.assertIn('Keeps this', html)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Agent)), 1)

    def test_an_avatar_that_is_not_from_the_gif_search_is_refused(self):
        response = self.client.post('/agents/new', data={
            'name': 'Pic', 'hashtags': 'cats', 'time': ['09:00'],
            'avatar_gif_url': 'https://example.com/x.gif'})
        self.assertEqual(response.status_code, 400)
        self.seen(response, 'Pick the avatar from the GIF search.')

    def test_a_third_agent_is_refused_and_the_form_is_not_offered(self):
        self.make_agent(self.alice, name='Second')
        response = self.client.get('/agents/new', follow_redirects=True)
        self.seen(response, 'You can have at most 2 agents.')
        self.assertNotIn('data-testid="agent-form"', self.html(response))
        response = self.client.post('/agents/new', data={
            'name': 'Third', 'hashtags': 'cats', 'time': ['09:00']})
        self.assertEqual(response.status_code, 409)
        self.seen(response, 'You can have at most 2 agents.')

    def test_the_create_form_has_the_gif_picker_and_labelled_fields(self):
        html = self.html(self.client.get('/agents/new'))
        for label in ('Name', 'Persona', 'Words to avoid', 'Source hashtags',
                      'Posting time 1', 'Posting time 4'):
            self.assertIn('>%s</label>' % label, html)
        self.assertIn('data-testid="gif-picker"', html)
        self.assertIn('id="gif_url" name="avatar_gif_url"', html)

    def test_editing_an_agent(self):
        html = self.html(self.client.get(f'/agents/{self.agent_id}/edit'))
        self.assertIn('value="Newsy"', html)
        self.assertIn('value="cats"', html)
        self.assertIn('value="09:00"', html)
        response = self.client.post(f'/agents/{self.agent_id}/edit', data={
            'name': 'Newsier', 'persona': 'New persona', 'hashtags': 'dogs',
            'avoid_words': 'spam', 'time': ['10:30', '']})
        self.assertEqual(response.status_code, 302)
        agent = self.agent_row()
        self.assertEqual(agent.name, 'Newsier')
        self.assertEqual(agent.persona, 'New persona')
        self.assertEqual(json.loads(agent.hashtags_json), ['dogs'])
        self.assertEqual(json.loads(agent.avoid_json), ['spam'])
        self.assertEqual(json.loads(agent.schedule_json),
                         {'times': ['10:30']})
        self.assertEqual(agent.status, 'active')

    def test_a_refused_edit_changes_nothing_and_keeps_the_typed_values(self):
        response = self.client.post(f'/agents/{self.agent_id}/edit', data={
            'name': 'Newsier', 'hashtags': 'a b c d e f', 'time': ['09:00']})
        html = self.html(response)
        self.assertEqual(response.status_code, 400)
        self.assertIn('Give at most 5 source hashtags.', html)
        self.assertIn('value="a b c d e f"', html)
        agent = self.agent_row()
        self.assertEqual(agent.name, 'Newsy')
        self.assertEqual(json.loads(agent.hashtags_json), ['cats'])

    def test_control_characters_in_the_form_are_refused_and_change_nothing(
            self):
        for field, value in (
                ('name', 'Bad\x00name'), ('name', 'Bad\x07name'),
                ('persona', 'Bad\x00persona'), ('persona', 'Bad\x1bpersona'),
                ('avoid_words', 'fine, ba\x00d'), ('avoid_words', 'ba\x7fd')):
            data = {'name': 'Fresh', 'hashtags': 'cats', 'time': ['09:00'],
                    field: value}
            for url in ('/agents/new', f'/agents/{self.agent_id}/edit'):
                response = self.client.post(url, data=data)
                self.assertEqual(response.status_code, 400, (url, value))
                self.seen(response, 'cannot contain control characters.')
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Agent)), 1)
        agent = self.agent_row()
        self.assertEqual((agent.name, agent.persona), ('Newsy', ''))
        self.assertEqual(json.loads(agent.avoid_json), [])

    def test_a_persona_may_have_line_breaks_and_tabs(self):
        response = self.client.post('/agents/new', data={
            'name': 'Poet', 'persona': 'Line one\r\nline two\tend',
            'hashtags': 'cats', 'time': ['09:00']})
        self.assertEqual(response.status_code, 302)
        agent = db.session.scalar(sa.select(Agent).where(Agent.name == 'Poet'))
        self.assertEqual(agent.persona, 'Line one\nline two\tend')

    def test_an_edited_text_with_a_control_character_is_refused(self):
        draft_id = self.add_draft()
        for text in ('Naps\x00 #cats', 'Naps\x07 #cats'):
            response = self.client.post(
                f'/agents/{self.agent_id}/drafts/{draft_id}/approve',
                data={'text': text}, follow_redirects=True)
            self.seen(response, 'A post cannot contain control characters.')
        self.assertEqual(self.draft_row(draft_id).status, 'pending')
        self.assertEqual(self.bot_posts(), [])

    def test_the_list_says_when_auto_posts_and_how_often_agents_post(self):
        html = self.html(self.client.get('/agents'))
        self.assertIn('only after you have approved 10 drafts', html)
        self.assertNotIn('nothing is posted without your approval', html)
        html = self.html(self.web_client(self.bob).get('/agents'))
        self.assertIn('An agent can post 1 to 4 times a day', html)
        self.assertNotIn('daily draft', html)

    def test_the_inbox_says_how_long_a_draft_waits(self):
        self.add_draft()
        html = self.html(self.client.get(f'/agents/{self.agent_id}/inbox'))
        self.assertIn('expires after 6 hours', html)

    def test_a_stopped_agent_is_labelled_once_to_its_owner(self):
        self.client.post(f'/agents/{self.agent_id}/stop')
        html = self.html(self.client.get(f'/agents/{self.agent_id}'))
        self.assertIn('Stopped by you', html)
        self.assertNotIn('Stopped by the owner', html)
        self.assertNotIn('data-testid="agent-pause-reason"', html)
        self.set_agent(status='paused_auto', paused_reason='reports')
        html = self.html(self.client.get(f'/agents/{self.agent_id}'))
        self.assertIn('data-testid="agent-pause-reason"', html)
        self.assertIn('Reported by 3 different people within 24 hours', html)

    def test_someone_elses_agent_is_a_404_everywhere_and_never_changes(self):
        other = self.web_client(self.bob)
        for url in ('', '/edit', '/inbox', '/activity'):
            response = other.get(f'/agents/{self.agent_id}{url}')
            self.assertEqual(response.status_code, 404, url)
        for url in ('/stop', '/resume', '/mode', '/delete', '/post',
                    '/edit'):
            response = other.post(f'/agents/{self.agent_id}{url}', data={
                'mode': 'auto', 'text': 'hi', 'name': 'Mine'})
            self.assertEqual(response.status_code, 404, url)
        agent = self.agent_row()
        self.assertEqual((agent.status, agent.mode, agent.name),
                         ('active', 'human', 'Newsy'))

    def test_an_agent_that_does_not_exist_is_a_404(self):
        for agent_id in (self.agent_id + 100, 0, TOO_BIG):
            for url in ('', '/edit', '/inbox', '/activity'):
                response = self.client.get(f'/agents/{agent_id}{url}')
                self.assertEqual(response.status_code, 404, (agent_id, url))
            response = self.client.post(f'/agents/{agent_id}/stop')
            self.assertEqual(response.status_code, 404, agent_id)

    def test_the_agent_page_shows_the_agent_and_its_label(self):
        response = self.client.get(f'/agents/{self.agent_id}')
        html = self.html(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Newsy', html)
        self.assertIn(f'@{self.bot.username}', html)
        self.assertIn('data-testid="agent-bot-label"', html)
        self.assertIn('run by @alice', html)
        self.assertIn('data-testid="agent-status">Running<', html)
        self.assertIn('09:00', html)
        self.assertIn('#cats', html)

    def test_the_page_says_drafting_is_unavailable_without_a_key(self):
        for url in ('', '/inbox'):
            self.assertNotIn('drafting-unavailable', self.html(
                self.client.get(f'/agents/{self.agent_id}{url}')))
        self.app.config['GEMINI_API_KEY'] = None
        for url in ('', '/inbox'):
            self.seen(self.client.get(f'/agents/{self.agent_id}{url}'),
                      'Drafting unavailable')
        self.seen(self.client.get('/agents'), 'Drafting unavailable')

    def test_stopping_and_resuming(self):
        response = self.client.post(f'/agents/{self.agent_id}/stop',
                                    follow_redirects=True)
        self.seen(response, 'The agent was stopped.')
        html = self.html(response)
        self.assertIn('data-testid="agent-resume"', html)
        self.assertNotIn('data-testid="agent-stop"', html)
        self.assertIn('data-testid="agent-post-paused"', html)
        self.assertEqual(self.agent_row().status, 'paused_owner')
        response = self.client.post(f'/agents/{self.agent_id}/resume',
                                    follow_redirects=True)
        self.seen(response, 'The agent is running again.')
        self.assertIn('data-testid="agent-stop"', self.html(response))
        self.assertEqual(self.agent_row().status, 'active')
        self.assertEqual(self.actions(),
                         ['agent_resumed', 'agent_paused', 'agent_created'])

    def test_an_automatic_pause_cannot_be_resumed_until_cleared(self):
        self.set_agent(status='paused_auto', paused_reason='reports')
        html = self.html(self.client.get(f'/agents/{self.agent_id}'))
        self.assertIn('data-testid="agent-needs-clearance"', html)
        self.assertIn('data-testid="agent-resume" disabled', html)
        self.assertIn('Reported by 3 different people within 24 hours', html)
        response = self.client.post(f'/agents/{self.agent_id}/resume',
                                    follow_redirects=True)
        self.seen(response, 'A moderator has to clear this agent')
        self.assertEqual(self.agent_row().status, 'paused_auto')

    def test_the_mode_switch(self):
        self.seen(self.client.get(f'/agents/{self.agent_id}'),
                  'takes effect at the next posting time')
        response = self.client.post(f'/agents/{self.agent_id}/mode',
                                    data={'mode': 'auto'},
                                    follow_redirects=True)
        self.seen(response, 'The mode was saved.')
        self.assertIn('<option value="auto" selected>', self.html(response))
        self.assertEqual(self.agent_row().mode, 'auto')
        response = self.client.post(f'/agents/{self.agent_id}/mode',
                                    data={'mode': 'bogus'},
                                    follow_redirects=True)
        self.seen(response, 'Pick human approval or auto.')
        self.assertEqual(self.agent_row().mode, 'auto')

    def test_the_owner_posts_as_the_agent_by_hand(self):
        html = self.html(self.client.get(f'/agents/{self.agent_id}'))
        self.assertIn('for="agent-post-text">Post as @', html)
        response = self.client.post(
            f'/agents/{self.agent_id}/post', data={'text': 'Hello there'},
            follow_redirects=True)
        self.seen(response, 'Posted as the agent.')
        posts = self.bot_posts()
        self.assertEqual([post.body for post in posts], ['Hello there'])
        self.assertIn('agent_post_published', self.actions())

    def test_a_manual_post_that_is_refused_says_why(self):
        for text, message in (
                ('', 'A post is 1 to 140 characters.'),
                ('x' * 141, 'A post is 1 to 140 characters.')):
            response = self.client.post(
                f'/agents/{self.agent_id}/post', data={'text': text},
                follow_redirects=True)
            self.seen(response, message)
        self.client.post(f'/agents/{self.agent_id}/stop')
        response = self.client.post(
            f'/agents/{self.agent_id}/post', data={'text': 'Hello'},
            follow_redirects=True)
        self.seen(response, 'This agent is paused.')
        self.assertEqual(self.bot_posts(), [])

    def test_an_agent_posts_at_most_four_times_a_day(self):
        for number in range(5):
            response = self.client.post(
                f'/agents/{self.agent_id}/post',
                data={'text': f'Post {number}'}, follow_redirects=True)
        self.seen(response, 'An agent posts at most 4 times a day.')
        self.assertEqual(len(self.bot_posts()), 4)

    def test_the_inbox_lists_the_pending_drafts_of_this_agent_only(self):
        mine = self.add_draft()
        expired = self.add_draft(expires_at=utcnow() - timedelta(minutes=1))
        rejected = self.add_draft(status='rejected')
        other = self.make_agent(self.bob, name='Rival')
        theirs = self.add_draft(agent_id=other.id)
        response = self.client.get(f'/agents/{self.agent_id}/inbox')
        html = self.html(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'data-testid="draft-{mine}"', html)
        self.assertIn(f'data-testid="approve-draft-{mine}"', html)
        self.assertIn(f'data-testid="reject-draft-{mine}"', html)
        self.assertIn(f'data-testid="draft-edit-{mine}"', html)
        self.assertIn(f'data-testid="approve-edited-{mine}"', html)
        for hidden in (expired, rejected, theirs):
            self.assertNotIn(f'data-testid="draft-{hidden}"', html)

    def test_an_empty_inbox_says_so(self):
        self.seen(self.client.get(f'/agents/{self.agent_id}/inbox'),
                  'No drafts are waiting.')

    def test_approving_a_draft_as_it_is_posts_it(self):
        draft_id = self.add_draft()
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/approve',
            follow_redirects=True)
        self.seen(response, 'The draft was posted.')
        draft = self.draft_row(draft_id)
        self.assertEqual(draft.status, 'approved')
        self.assertFalse(draft.edited)
        self.assertEqual([post.body for post in self.bot_posts()], [TEXT])
        self.assertEqual(draft.post_id, self.bot_posts()[0].id)
        self.assertEqual(self.agent_row().approved_count, 1)

    def test_approving_an_edited_draft_posts_the_edit(self):
        draft_id = self.add_draft()
        edited = 'Edited by the owner #cats'
        self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/approve',
            data={'text': edited})
        draft = self.draft_row(draft_id)
        self.assertEqual((draft.status, draft.edited), ('approved', True))
        self.assertEqual([post.body for post in self.bot_posts()], [edited])
        self.assertIn('agent_draft_edited', self.actions())

    def test_an_edit_that_breaks_a_check_posts_nothing(self):
        draft_id = self.add_draft()
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/approve',
            data={'text': 'Off the list #dogs'}, follow_redirects=True)
        self.seen(response, 'Use only the hashtags of this agent.')
        self.assertEqual(self.draft_row(draft_id).status, 'pending')
        self.assertEqual(self.bot_posts(), [])

    def test_a_paused_agent_cannot_have_a_draft_approved(self):
        draft_id = self.add_draft()
        self.client.post(f'/agents/{self.agent_id}/stop')
        html = self.html(self.client.get(f'/agents/{self.agent_id}/inbox'))
        self.assertIn('data-testid="inbox-paused"', html)
        self.assertIn(f'data-testid="approve-draft-{draft_id}" disabled',
                      html)
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/approve',
            follow_redirects=True)
        self.seen(response, 'This agent is paused.')
        self.assertEqual(self.bot_posts(), [])

    def test_an_expired_draft_cannot_be_approved(self):
        draft_id = self.add_draft(
            expires_at=utcnow() - timedelta(minutes=1))
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/approve',
            follow_redirects=True)
        self.seen(response, 'This draft has expired.')
        self.assertEqual(self.draft_row(draft_id).status, 'expired')
        self.assertEqual(self.bot_posts(), [])

    def test_rejecting_a_draft(self):
        draft_id = self.add_draft()
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/reject',
            follow_redirects=True)
        self.seen(response, 'The draft was rejected.')
        self.assertEqual(self.draft_row(draft_id).status, 'rejected')
        self.assertEqual(self.bot_posts(), [])
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/reject',
            follow_redirects=True)
        self.seen(response, 'This draft is not waiting for approval.')

    def test_a_draft_of_another_agent_is_a_404_under_this_agent(self):
        other = self.make_agent(self.bob, name='Rival')
        theirs = self.add_draft(agent_id=other.id)
        for action in ('approve', 'reject', 'delete-post'):
            response = self.client.post(
                f'/agents/{self.agent_id}/drafts/{theirs}/{action}')
            self.assertEqual(response.status_code, 404, action)
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{TOO_BIG}/approve')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.draft_row(theirs).status, 'pending')

    def test_someone_elses_draft_is_a_404(self):
        draft_id = self.add_draft()
        other = self.web_client(self.bob)
        for action in ('approve', 'reject', 'delete-post'):
            response = other.post(
                f'/agents/{self.agent_id}/drafts/{draft_id}/{action}')
            self.assertEqual(response.status_code, 404, action)
        self.assertEqual(self.draft_row(draft_id).status, 'pending')

    def test_an_automatic_post_can_be_taken_back_within_30_minutes(self):
        draft_id, post_id = self.add_auto_post(minutes_ago=5)
        html = self.html(self.client.get(f'/agents/{self.agent_id}'))
        self.assertIn(f'data-testid="delete-auto-post-{draft_id}"', html)
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/delete-post',
            follow_redirects=True)
        self.seen(response, 'The post was deleted.')
        self.assertNotIn(f'delete-auto-post-{draft_id}', self.html(response))
        self.assertIsNone(db.session.get(Post, post_id))
        self.assertIsNotNone(self.draft_row(draft_id).deleted_at)

    def test_an_older_automatic_post_is_not_offered_and_stays(self):
        draft_id, post_id = self.add_auto_post(minutes_ago=45)
        html = self.html(self.client.get(f'/agents/{self.agent_id}'))
        self.assertNotIn('data-testid="agent-takeback"', html)
        response = self.client.post(
            f'/agents/{self.agent_id}/drafts/{draft_id}/delete-post',
            follow_redirects=True)
        self.seen(response,
                  'An automatic post can only be deleted within 30 minutes.')
        self.assertIsNotNone(db.session.get(Post, post_id))

    def test_the_activity_page_counts_what_happened(self):
        self.add_draft()
        self.add_draft(status='rejected')
        self.add_auto_post()
        html = self.html(self.client.get(f'/agents/{self.agent_id}/activity'))
        self.assertIn('data-testid="activity-drafts_made">3<', html)
        self.assertIn('data-testid="activity-rejected">1<', html)
        self.assertIn('data-testid="activity-auto_posted">1<', html)
        self.assertIn('data-testid="activity-approved">0<', html)
        self.assertIn('0 of 50', html)

    def test_deleting_an_agent_keeps_its_account_and_posts(self):
        self.client.post(f'/agents/{self.agent_id}/post',
                         data={'text': 'Stays'})
        draft_id = self.add_draft()
        response = self.client.post(f'/agents/{self.agent_id}/delete',
                                    follow_redirects=True)
        self.seen(response, 'The agent was deleted.')
        self.assertIsNone(self.draft_row(draft_id))
        self.assertIsNone(db.session.get(Agent, self.agent_id))
        self.assertTrue(db.session.get(User, self.bot_id).is_bot)
        self.assertEqual([post.body for post in self.bot_posts()], ['Stays'])
        deleted = db.session.scalar(sa.select(AuditLog).where(
            AuditLog.action == 'agent_deleted'))
        self.assertEqual(deleted.target_id, self.agent_id)


class BotLabelCase(AgentsWebBase):
    def setUp(self):
        super().setUp()
        bot_post = Post(body='from the bot', author=self.bot)
        person_post = Post(body='from a person', author=self.bob)
        db.session.add_all([bot_post, person_post])
        db.session.commit()
        self.bot_post_id = bot_post.id
        self.person_post_id = person_post.id
        self.viewer = self.web_client(self.bob)

    def html(self, url):
        return self.viewer.get(url).get_data(as_text=True)

    def test_a_bot_post_carries_the_label_wherever_it_is_listed(self):
        for url in ('/explore', f'/post/{self.bot_post_id}'):
            html = self.html(url)
            self.assertIn(f'data-testid="bot-label-{self.bot_post_id}"', html,
                          url)
            self.assertIn('Bot · run by', html, url)
            self.assertIn('href="/user/alice"', html, url)

    def assert_labelled(self, url, post_id=None, viewer=None):
        post_id = post_id or self.bot_post_id
        viewer = viewer or self.viewer
        response = viewer.get(url)
        self.assertEqual(response.status_code, 200, url)
        html = response.get_data(as_text=True)
        self.assertIn(f'data-testid="bot-label-{post_id}"', html, url)
        self.assertIn('Bot · run by', html, url)
        self.assertNotIn(f'bot-label-{self.person_post_id}"', html, url)

    def test_the_home_timeline_carries_the_label(self):
        self.bob.follow(self.bot)
        db.session.commit()
        self.assert_labelled('/')

    def test_a_tag_page_carries_the_label(self):
        tagged = Post(body='from the bot #cats', author=self.bot)
        db.session.add(tagged)
        db.session.commit()
        self.assert_labelled('/tag/cats', tagged.id)

    def test_search_results_carry_the_label(self):
        post_id = self.bot_post_id
        with mock.patch.object(
                Post, 'search', side_effect=lambda *args, **kwargs: (
                    [db.session.get(Post, post_id)], 1)):
            self.assert_labelled('/search?q=bot')

    def test_bookmarks_carry_the_label(self):
        self.bob.add_bookmark(db.session.get(Post, self.bot_post_id))
        db.session.commit()
        self.assert_labelled('/bookmarks')

    def test_the_post_list_of_a_profile_carries_the_label(self):
        self.assert_labelled(f'/user/{self.bot.username}')
        self.assert_labelled(f'/user/{self.bot.username}',
                             viewer=self.client)

    def test_a_bot_whose_owner_is_gone_says_so(self):
        db.session.execute(sa.update(User).where(User.id == self.bot_id)
                           .values(owner_id=None))
        db.session.commit()
        for url in ('/explore', f'/user/{self.bot.username}'):
            self.assertIn('Bot · run by a deleted account', self.html(url),
                          url)

    def test_a_persons_post_carries_no_label(self):
        html = self.html('/explore')
        self.assertIn('from a person', html)
        self.assertNotIn(f'bot-label-{self.person_post_id}"', html)

    def test_the_label_is_shown_to_the_owner_and_to_a_signed_in_stranger(self):
        for client in (self.client, self.web_client(self.mod)):
            html = client.get('/explore').get_data(as_text=True)
            self.assertIn(f'data-testid="bot-label-{self.bot_post_id}"', html)

    def test_an_agent_profile_carries_the_label(self):
        html = self.html(f'/user/{self.bot.username}')
        self.assertIn('data-testid="bot-label"', html)
        self.assertIn('Bot · run by', html)
        self.assertIn('href="/user/alice"', html)

    def test_a_persons_profile_carries_no_label(self):
        self.assertNotIn('data-testid="bot-label"', self.html('/user/bob'))
        self.assertNotIn('data-testid="bot-label"', self.html('/user/alice'))


class ModerationLabelCase(AgentsWebBase):
    def setUp(self):
        super().setUp()
        self.moderator = self.web_client(self.mod)
        post = Post(body='reported words', author=self.bot)
        appealed = Post(body='appealed words', author=self.bot)
        db.session.add_all([post, appealed])
        db.session.flush()
        report_post(self.bob, post, 'spam')
        appeal = Appeal(post=appealed, author=self.bot, note='fine')
        db.session.add(appeal)
        db.session.commit()
        self.post_id = post.id
        self.appeal_id = appeal.id

    def html(self, url):
        response = self.moderator.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def test_the_moderation_card_of_an_agent_post_carries_the_label(self):
        html = self.html(f'/moderation/post/{self.post_id}')
        self.assertIn(f'data-testid="moderation-post-{self.post_id}"', html)
        self.assertIn(f'data-testid="bot-label-{self.post_id}"', html)
        self.assertIn('Bot · run by', html)

    def test_the_queue_labels_agent_posts_and_their_appeals(self):
        html = self.html('/moderation')
        row = re.search(r'<tr data-testid="queue-row-%d">.*?</tr>'
                        % self.post_id, html, re.S).group(0)
        self.assertIn(f'data-testid="bot-label-{self.post_id}"', row)
        appeal = re.search(r'<tr data-testid="appeal-row-%d">.*?</tr>'
                           % self.appeal_id, html, re.S).group(0)
        self.assertIn('data-testid="bot-label-', appeal)
        self.assertIn('Bot · run by', appeal)

    def test_a_persons_post_in_the_queue_carries_no_label(self):
        person_post = Post(body='person words', author=self.bob)
        db.session.add(person_post)
        db.session.flush()
        report_post(self.alice, person_post, 'spam')
        db.session.commit()
        html = self.html('/moderation')
        row = re.search(r'<tr data-testid="queue-row-%d">.*?</tr>'
                        % person_post.id, html, re.S).group(0)
        self.assertNotIn('bot-label-', row)


class ModeratorCase(AgentsWebBase):
    def setUp(self):
        super().setUp()
        self.moderator = self.web_client(self.mod)

    def test_a_moderator_sees_every_agent_with_its_full_history(self):
        other = self.make_agent(self.bob, name='Rival')
        self.client.post(f'/agents/{self.agent_id}/stop')
        entries = history(self.agent_row())
        self.assertEqual(len(entries), 2)
        response = self.moderator.get('/agents/moderation')
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'data-testid="mod-agent-{self.agent_id}"', html)
        self.assertIn(f'data-testid="mod-agent-{other.id}"', html)
        for entry in entries:
            self.assertIn(f'data-testid="mod-agent-entry-{entry.id}"', html)
        self.assertIn('agent_created', html)
        self.assertIn('agent_paused', html)
        self.assertIn('by: owner', html)

    def test_a_stopped_agent_is_labelled_by_its_owner_to_a_moderator(self):
        self.client.post(f'/agents/{self.agent_id}/stop')
        html = self.moderator.get('/agents/moderation').get_data(
            as_text=True)
        self.assertIn(
            f'data-testid="mod-agent-status-{self.agent_id}">'
            'Stopped by its owner<', html)
        self.assertNotIn('Stopped by you', html)
        self.assertNotIn('Stopped by the owner', html)
        self.assertNotIn(f'mod-agent-reason-{self.agent_id}', html)

    def test_an_automatic_pause_shows_its_reason_to_a_moderator(self):
        self.set_agent(status='paused_auto', paused_reason='removal')
        html = self.moderator.get('/agents/moderation').get_data(
            as_text=True)
        self.assertIn('Paused automatically', html)
        self.assertIn(f'data-testid="mod-agent-reason-{self.agent_id}"', html)
        self.assertIn('A moderator removed one of its posts', html)

    def statements_of(self, url):
        """The SQL statements one request to `url` runs."""
        statements = []

        def collect(conn, cursor, statement, parameters, context, many):
            statements.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', collect)
        try:
            response = self.moderator.get(url)
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', collect)
        self.assertEqual(response.status_code, 200)
        return statements

    def test_the_history_of_all_agents_on_a_page_is_one_audit_query(self):
        self.statements_of('/agents/moderation')
        few = self.statements_of('/agents/moderation')
        for number in range(4):
            owner = self.make_user(f'owner{number}')
            agent = self.make_agent(owner, name=f'Helper {number}')
            stop_agent(owner, agent)
        many = self.statements_of('/agents/moderation')
        self.assertEqual(
            len([sql for sql in few if 'audit_log' in sql]), 1)
        self.assertEqual(
            len([sql for sql in many if 'audit_log' in sql]), 1)
        self.assertEqual(len(many), len(few))
        html = self.moderator.get('/agents/moderation').get_data(
            as_text=True)
        self.assertEqual(html.count('data-testid="mod-agent-entry-'), 9)

    def test_a_long_history_is_cut_with_a_link_to_all_of_it(self):
        agent = self.agent_row()
        for number in range(55):
            record(None, 'agent_draft_expired', agent, draft_id=number)
        db.session.commit()
        newest = history(agent, limit=1)[0]
        html = self.moderator.get('/agents/moderation').get_data(
            as_text=True)
        self.assertEqual(html.count('data-testid="mod-agent-entry-'), 50)
        self.assertIn(f'data-testid="mod-agent-entry-{newest.id}"', html)
        self.assertIn('Showing the latest 50 entries.', html)
        self.assertIn(f'data-testid="mod-agent-more-{self.agent_id}"', html)
        self.assertIn(f'history={self.agent_id}', html)
        full = self.moderator.get(
            f'/agents/moderation?history={self.agent_id}').get_data(
            as_text=True)
        self.assertEqual(full.count('data-testid="mod-agent-entry-'), 56)
        self.assertNotIn('mod-agent-more-', full)

    def test_a_history_link_for_no_agent_on_the_page_changes_nothing(self):
        record(None, 'agent_draft_expired', self.agent_row(), draft_id=1)
        db.session.commit()
        for value in ('abc', '0', str(TOO_BIG), str(10 ** 30)):
            response = self.moderator.get(
                f'/agents/moderation?history={value}')
            self.assertEqual(response.status_code, 200, value)

    def test_only_moderators_may_open_the_page_or_clear(self):
        self.set_agent(status='paused_auto', paused_reason='reports')
        for user in (self.alice, self.bob):
            client = self.web_client(user)
            self.assertEqual(client.get('/agents/moderation').status_code,
                             403)
            response = client.post(f'/agents/{self.agent_id}/clear')
            self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.agent_row().cleared_at)

    def test_clearing_an_automatic_pause_lets_the_owner_resume(self):
        self.set_agent(status='paused_auto', paused_reason='removal')
        html = self.moderator.get('/agents/moderation').get_data(
            as_text=True)
        self.assertIn(f'data-testid="clear-agent-{self.agent_id}"', html)
        response = self.moderator.post(f'/agents/{self.agent_id}/clear',
                                       follow_redirects=True)
        self.assertIn('The agent was cleared.',
                      response.get_data(as_text=True))
        agent = self.agent_row()
        self.assertEqual(agent.status, 'paused_auto')
        self.assertIsNotNone(agent.cleared_at)
        self.assertIn('agent_cleared', self.actions())
        html = self.moderator.get('/agents/moderation').get_data(
            as_text=True)
        self.assertNotIn(f'clear-agent-{self.agent_id}', html)
        html = self.client.get(f'/agents/{self.agent_id}').get_data(
            as_text=True)
        self.assertIn('data-testid="agent-cleared"', html)
        self.client.post(f'/agents/{self.agent_id}/resume')
        self.assertEqual(self.agent_row().status, 'active')

    def test_clearing_twice_says_it_was_already_cleared(self):
        self.set_agent(status='paused_auto', paused_reason='removal')
        response = self.moderator.post(f'/agents/{self.agent_id}/clear',
                                       follow_redirects=True)
        self.assertIn('The agent was cleared.', response.get_data(
            as_text=True))
        response = self.moderator.post(f'/agents/{self.agent_id}/clear',
                                       follow_redirects=True)
        html = response.get_data(as_text=True)
        self.assertIn('This agent was already cleared.', html)
        self.assertNotIn('The agent was cleared.', html)
        self.assertEqual(self.actions().count('agent_cleared'), 1)

    def test_an_agent_that_was_not_paused_automatically_is_not_cleared(self):
        response = self.moderator.post(f'/agents/{self.agent_id}/clear',
                                       follow_redirects=True)
        self.assertIn('This agent was not paused automatically.',
                      response.get_data(as_text=True))
        self.assertIsNone(self.agent_row().cleared_at)

    def test_a_moderator_cannot_clear_their_own_agent(self):
        own = self.make_agent(self.mod, name='Mine')
        db.session.execute(sa.update(Agent).where(Agent.id == own.id).values(
            status='paused_auto', paused_reason='reports'))
        db.session.commit()
        html = self.moderator.get('/agents/moderation').get_data(
            as_text=True)
        self.assertNotIn(f'clear-agent-{own.id}', html)
        self.assertIn(f'data-testid="mod-agent-own-{own.id}"', html)
        response = self.moderator.post(f'/agents/{own.id}/clear')
        self.assertEqual(response.status_code, 403)

    def test_clearing_an_agent_that_does_not_exist_is_a_404(self):
        for agent_id in (self.agent_id + 100, TOO_BIG):
            response = self.moderator.post(f'/agents/{agent_id}/clear')
            self.assertEqual(response.status_code, 404)


class BotGuardCase(AgentsWebBase):
    def test_an_agent_account_cannot_use_the_agent_pages_to_write(self):
        bot_client = self.web_client(self.bot)
        for url, data in (
                ('/agents/new', {'name': 'Spawn', 'time': ['09:00']}),
                (f'/agents/{self.agent_id}/post', {'text': 'hello'}),
                (f'/agents/{self.agent_id}/mode', {'mode': 'auto'}),
                (f'/agents/{self.agent_id}/stop', {})):
            response = bot_client.post(url, data=data)
            self.assertEqual(response.status_code, 403, url)
        self.assertEqual(self.bot_posts(), [])
        self.assertEqual(self.agent_row().mode, 'human')

    def test_an_agent_token_cannot_use_the_agent_api_to_write(self):
        headers = self.api_headers(self.bot)
        client = self.app.test_client()
        for method, url, body in (
                ('post', '/api/agents', {'name': 'Spawn'}),
                ('put', f'/api/agents/{self.agent_id}/mode',
                 {'mode': 'auto'}),
                ('post', f'/api/agents/{self.agent_id}/stop', None),
                ('delete', f'/api/agents/{self.agent_id}', None)):
            response = getattr(client, method)(url, json=body,
                                               headers=headers)
            self.assertEqual(response.status_code, 403, url)
        self.assertEqual(self.agent_row().status, 'active')


class CsrfCase(AgentsWebBase):
    config = CsrfConfig
    EXPIRED = 'The form has expired. Reload the page and try again.'

    def setUp(self):
        super().setUp()
        self.moderator = self.web_client(self.mod)

    def html_of(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def token_of(self, html):
        return re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                         html).group(1)

    def form_of(self, html, action):
        return re.search(r'<form[^>]*action="%s".*?</form>' % action,
                         html, re.S).group(0)

    def refused(self, client, url, data=None):
        response = client.post(url, data=data or {})
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 400, url)
        self.assertIn('data-testid="csrf-error"', html, url)
        self.assertIn(self.EXPIRED, html, url)

    def test_a_post_without_the_token_changes_nothing_and_says_so(self):
        agent_url = f'/agents/{self.agent_id}'
        self.set_agent(status='paused_owner', paused_reason='owner')
        self.refused(self.client, f'{agent_url}/resume')
        self.assertEqual(self.agent_row().status, 'paused_owner')
        self.set_agent(status='active', paused_reason=None)
        draft_id = self.add_draft()
        auto_draft_id, auto_post_id = self.add_auto_post()
        for url, data in (
                (f'{agent_url}/stop', None),
                (f'{agent_url}/mode', {'mode': 'auto'}),
                (f'{agent_url}/post', {'text': 'Hello #cats'}),
                (f'{agent_url}/drafts/{draft_id}/approve', None),
                (f'{agent_url}/drafts/{draft_id}/approve',
                 {'text': 'Edited #cats'}),
                (f'{agent_url}/drafts/{draft_id}/reject', None),
                (f'{agent_url}/drafts/{auto_draft_id}/delete-post', None),
                (f'{agent_url}/delete', None)):
            self.refused(self.client, url, data)
        agent = self.agent_row()
        self.assertEqual((agent.status, agent.mode), ('active', 'human'))
        self.assertEqual(self.draft_row(draft_id).status, 'pending')
        self.assertIsNone(self.draft_row(auto_draft_id).deleted_at)
        self.assertIsNotNone(db.session.get(Post, auto_post_id))
        self.assertEqual([post.id for post in self.bot_posts()],
                         [auto_post_id])

    def test_the_create_and_edit_forms_refuse_a_missing_token(self):
        data = {'name': 'Renamed', 'hashtags': 'cats', 'time': ['09:00']}
        for url in ('/agents/new', f'/agents/{self.agent_id}/edit'):
            response = self.client.post(url, data=data)
            self.assertEqual(response.status_code, 400, url)
            self.assertIn('data-testid="csrf-error"',
                          response.get_data(as_text=True), url)
            self.assertIn(self.EXPIRED, response.get_data(as_text=True), url)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Agent)), 1)
        self.assertEqual(self.agent_row().name, 'Newsy')
        edit_form = self.html_of(self.client, f'/agents/{self.agent_id}/edit')
        self.assertIn('value="Newsy"', edit_form)
        self.assertNotIn('value="Renamed"', edit_form)

    def test_clearing_without_the_token_clears_nothing(self):
        self.set_agent(status='paused_auto', paused_reason='removal')
        self.refused(self.moderator, f'/agents/{self.agent_id}/clear')
        self.assertIsNone(self.agent_row().cleared_at)

    def test_every_post_form_of_the_pages_carries_a_token(self):
        self.add_draft()
        self.add_auto_post()
        self.set_agent(status='paused_auto', paused_reason='removal')
        pages = (
            (self.client, f'/agents/{self.agent_id}', 4),
            (self.client, f'/agents/{self.agent_id}/inbox', 3),
            (self.client, '/agents/new', 1),
            (self.client, f'/agents/{self.agent_id}/edit', 1),
            (self.moderator, '/agents/moderation', 1))
        for client, url, at_least in pages:
            html = self.html_of(client, url)
            forms = re.findall(r'<form[^>]*method="post".*?</form>', html,
                               re.S)
            self.assertGreaterEqual(len(forms), at_least, url)
            for form in forms:
                self.assertIn('name="csrf_token"', form, url)

    def test_the_buttons_carry_tokens_that_work(self):
        agent_url = f'/agents/{self.agent_id}'
        html = self.html_of(self.client, agent_url)
        form = self.form_of(html, f'{agent_url}/stop')
        response = self.client.post(f'{agent_url}/stop', data={
            'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.agent_row().status, 'paused_owner')

        draft_id = self.add_draft()
        html = self.html_of(self.client, f'{agent_url}/inbox')
        form = self.form_of(html, f'{agent_url}/drafts/{draft_id}/reject')
        response = self.client.post(
            f'{agent_url}/drafts/{draft_id}/reject',
            data={'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.draft_row(draft_id).status, 'rejected')

        html = self.html_of(self.client, f'{agent_url}/edit')
        response = self.client.post(f'{agent_url}/edit', data={
            'name': 'Renamed', 'hashtags': 'cats', 'time': ['09:00'],
            'csrf_token': self.token_of(html)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.agent_row().name, 'Renamed')

        self.set_agent(status='paused_auto', paused_reason='removal')
        html = self.html_of(self.moderator, '/agents/moderation')
        form = self.form_of(html, f'/agents/{self.agent_id}/clear')
        response = self.moderator.post(f'/agents/{self.agent_id}/clear',
                                       data={
                                           'csrf_token': self.token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(self.agent_row().cleared_at)


class ApiCase(AgentsWebBase):
    def setUp(self):
        super().setUp()
        self.api = self.app.test_client()
        self.headers = self.api_headers(self.alice)
        self.other_headers = self.api_headers(self.bob)

    def call(self, method, url, body=None, headers=None):
        return getattr(self.api, method)(
            url, json=body, headers=headers or self.headers)

    def error_of(self, response, status):
        self.assertEqual(response.status_code, status)
        message = response.get_json()['error']
        self.assertIsInstance(message, str)
        return message

    def test_every_endpoint_needs_a_token(self):
        for method, url in (
                ('get', '/api/agents'), ('post', '/api/agents'),
                ('get', f'/api/agents/{self.agent_id}'),
                ('put', f'/api/agents/{self.agent_id}'),
                ('delete', f'/api/agents/{self.agent_id}'),
                ('get', f'/api/agents/{self.agent_id}/inbox'),
                ('put', f'/api/agents/{self.agent_id}/mode'),
                ('post', f'/api/agents/{self.agent_id}/stop'),
                ('post', f'/api/agents/{self.agent_id}/resume'),
                ('get', f'/api/agents/{self.agent_id}/activity'),
                ('post', f'/api/agents/{self.agent_id}/drafts/1/approve'),
                ('post', f'/api/agents/{self.agent_id}/drafts/1/reject'),
                ('delete', f'/api/agents/{self.agent_id}/drafts/1/post')):
            response = getattr(self.api, method)(url)
            self.assertEqual(response.status_code, 401, (method, url))

    def test_listing_and_reading_my_agents(self):
        self.make_agent(self.bob, name='Rival')
        response = self.call('get', '/api/agents')
        self.assertEqual(response.status_code, 200)
        items = response.get_json()['items']
        self.assertEqual([item['id'] for item in items], [self.agent_id])
        body = self.call('get', f'/api/agents/{self.agent_id}').get_json()
        self.assertEqual(body, items[0])
        self.assertEqual(body['name'], 'Newsy')
        self.assertEqual(body['username'], self.bot.username)
        self.assertEqual(body['hashtags'], ['cats'])
        self.assertEqual(body['times'], ['09:00'])
        self.assertEqual((body['mode'], body['status']), ('human', 'active'))
        self.assertIs(body['drafting_available'], True)
        self.assertEqual(body['user_id'], self.bot_id)

    def test_creating_an_agent(self):
        response = self.call('post', '/api/agents', {
            'name': 'Daily Dogs', 'persona': 'Loud', 'hashtags': ['Dogs'],
            'times': ['18:00', '08:00'], 'avoid_words': ['cats'],
            'avatar_gif_url': AVATAR})
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(response.headers['Location'],
                         f'/api/agents/{body["id"]}')
        self.assertEqual(body['times'], ['08:00', '18:00'])
        self.assertEqual(body['hashtags'], ['dogs'])
        self.assertEqual(body['avoid_words'], ['cats'])
        self.assertEqual(body['avatar_gif_url'], AVATAR)
        self.assertEqual(body['mode'], 'human')

    def test_a_refused_create_answers_with_the_error(self):
        message = self.error_of(self.call('post', '/api/agents', {
            'hashtags': ['cats'], 'times': ['09:00']}), 400)
        self.assertEqual(message, 'Give the agent a name.')
        message = self.error_of(self.call('post', '/api/agents', {
            'name': 'No times', 'hashtags': ['cats']}), 400)
        self.assertEqual(message, 'Pick 1 to 4 posting times a day.')
        message = self.error_of(self.call('post', '/api/agents', {
            'name': 'Words', 'avoid_words': 'not a list',
            'times': ['09:00']}), 400)
        self.assertEqual(message, 'The avoid words must be a list.')
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Agent)), 1)

    def test_control_characters_and_surrogates_are_a_400(self):
        refused = ('a\x00b', 'a\x07b', 'a\ud800b', 'a\tb', 'a\nb')
        for value in refused:
            for body, what in (
                    ({'name': value}, 'The name'),
                    ({'name': 'Fresh', 'avoid_words': ['ok', value]},
                     'Each avoid word')):
                body['times'] = ['09:00']
                message = self.error_of(
                    self.call('post', '/api/agents', body), 400)
                self.assertEqual(
                    message, f'{what} cannot contain control characters.',
                    (body, value))
                message = self.error_of(self.call(
                    'put', f'/api/agents/{self.agent_id}',
                    {key: body[key] for key in body if key != 'times'}), 400)
                self.assertEqual(
                    message, f'{what} cannot contain control characters.')
        for value in ('a\x00b', 'a\x07b', 'a\ud800b'):
            message = self.error_of(self.call(
                'post', '/api/agents',
                {'name': 'Fresh', 'persona': value, 'times': ['09:00']}), 400)
            self.assertEqual(
                message, 'The persona cannot contain control characters.')
            message = self.error_of(self.call(
                'put', f'/api/agents/{self.agent_id}',
                {'persona': value}), 400)
            self.assertEqual(
                message, 'The persona cannot contain control characters.')
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Agent)), 1)
        agent = self.agent_row()
        self.assertEqual((agent.name, agent.persona), ('Newsy', ''))
        self.assertEqual(json.loads(agent.avoid_json), [])

    def test_a_persona_may_have_line_breaks_and_tabs(self):
        response = self.call('put', f'/api/agents/{self.agent_id}',
                             {'persona': 'One\r\nTwo\tThree'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['persona'], 'One\r\nTwo\tThree')

    def test_an_edited_text_with_a_control_character_or_surrogate_is_a_400(
            self):
        draft_id = self.add_draft()
        for text in ('Naps\x00 #cats', 'Naps\x07 #cats', 'Naps\ud800 #cats'):
            response = self.call(
                'post',
                f'/api/agents/{self.agent_id}/drafts/{draft_id}/approve',
                {'text': text})
            self.assertEqual(self.error_of(response, 400),
                             'A post cannot contain control characters.', text)
        self.assertEqual(self.draft_row(draft_id).status, 'pending')
        self.assertEqual(self.bot_posts(), [])

    def test_a_body_that_is_not_a_json_object_is_a_400(self):
        for body in ('not json', '[1, 2]', '"text"'):
            response = self.api.post(
                '/api/agents', data=body, headers=self.headers,
                content_type='application/json')
            self.assertEqual(self.error_of(response, 400),
                             'Send a JSON object.')

    def test_a_third_agent_is_a_409(self):
        self.make_agent(self.alice, name='Second')
        message = self.error_of(self.call('post', '/api/agents', {
            'name': 'Third', 'hashtags': ['cats'], 'times': ['09:00']}), 409)
        self.assertEqual(message, 'You can have at most 2 agents.')

    def test_changing_the_settings(self):
        response = self.call('put', f'/api/agents/{self.agent_id}', {
            'name': 'Renamed', 'hashtags': ['dogs'], 'times': ['12:00']})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual((body['name'], body['hashtags'], body['times']),
                         ('Renamed', ['dogs'], ['12:00']))
        self.assertEqual(self.agent_row().name, 'Renamed')
        response = self.call('patch', f'/api/agents/{self.agent_id}',
                             {'persona': 'Calm'})
        self.assertEqual(response.get_json()['persona'], 'Calm')
        self.assertEqual(response.get_json()['name'], 'Renamed')

    def test_a_refused_change_leaves_the_agent_as_it_was(self):
        message = self.error_of(self.call(
            'put', f'/api/agents/{self.agent_id}',
            {'name': 'Renamed', 'times': ['25:99']}), 400)
        self.assertEqual(message, 'Write each posting time as HH:MM.')
        self.assertEqual(self.agent_row().name, 'Newsy')
        message = self.error_of(self.call(
            'put', f'/api/agents/{self.agent_id}', {'unknown': 1}), 400)
        self.assertEqual(message, 'Send at least one setting to change.')

    def test_the_mode_switch(self):
        response = self.call('put', f'/api/agents/{self.agent_id}/mode',
                             {'mode': 'auto'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['mode'], 'auto')
        self.assertEqual(self.agent_row().mode, 'auto')
        for body in ({'mode': 'bogus'}, {}, {'mode': None}):
            message = self.error_of(self.call(
                'put', f'/api/agents/{self.agent_id}/mode', body), 400)
            self.assertEqual(message, 'Pick human approval or auto.')
        self.assertEqual(self.agent_row().mode, 'auto')

    def test_stopping_and_resuming(self):
        response = self.call('post', f'/api/agents/{self.agent_id}/stop')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['status'], 'paused_owner')
        self.assertEqual(self.agent_row().status, 'paused_owner')
        response = self.call('post', f'/api/agents/{self.agent_id}/resume')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['status'], 'active')
        message = self.error_of(self.call(
            'post', f'/api/agents/{self.agent_id}/resume'), 409)
        self.assertEqual(message, 'This agent is already running.')

    def test_an_automatic_pause_needs_a_moderator_before_the_owner_resumes(
            self):
        self.set_agent(status='paused_auto', paused_reason='reports')
        message = self.error_of(self.call(
            'post', f'/api/agents/{self.agent_id}/resume'), 409)
        self.assertIn('A moderator has to clear this agent', message)
        body = self.call('get', f'/api/agents/{self.agent_id}').get_json()
        self.assertEqual((body['status'], body['paused_reason'],
                          body['cleared']), ('paused_auto', 'reports', False))

    def test_deleting_an_agent(self):
        response = self.call('delete', f'/api/agents/{self.agent_id}')
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.get_data(), b'')
        self.error_of(self.call('get', f'/api/agents/{self.agent_id}'), 404)
        self.assertEqual(self.call('get', '/api/agents').get_json(),
                         {'items': []})

    def test_someone_elses_agent_is_a_404_and_never_changes(self):
        draft_id = self.add_draft()
        for method, url, body in (
                ('get', '', None), ('put', '', {'name': 'Mine'}),
                ('delete', '', None), ('get', '/inbox', None),
                ('put', '/mode', {'mode': 'auto'}),
                ('post', '/stop', None), ('post', '/resume', None),
                ('get', '/activity', None),
                ('post', f'/drafts/{draft_id}/approve', None),
                ('post', f'/drafts/{draft_id}/reject', None),
                ('delete', f'/drafts/{draft_id}/post', None)):
            response = self.call(method, f'/api/agents/{self.agent_id}{url}',
                                 body, headers=self.other_headers)
            self.assertEqual(self.error_of(response, 404),
                             'This agent does not exist.', (method, url))
        agent = self.agent_row()
        self.assertEqual((agent.name, agent.status, agent.mode),
                         ('Newsy', 'active', 'human'))
        self.assertEqual(self.draft_row(draft_id).status, 'pending')

    def test_an_id_that_cannot_exist_is_a_404(self):
        for agent_id in (self.agent_id + 100, 0, TOO_BIG):
            for method, url in (
                    ('get', ''), ('put', ''), ('delete', ''),
                    ('get', '/inbox'), ('put', '/mode'), ('post', '/stop'),
                    ('post', '/resume'), ('get', '/activity'),
                    ('post', '/drafts/1/approve'),
                    ('post', '/drafts/1/reject'),
                    ('delete', '/drafts/1/post')):
                response = self.call(method, f'/api/agents/{agent_id}{url}',
                                     {'name': 'x'})
                self.assertEqual(response.status_code, 404,
                                 (agent_id, method, url))
                self.assertEqual(response.get_json()['error'],
                                 'This agent does not exist.')

    def test_an_oversize_or_foreign_draft_id_is_a_404(self):
        other = self.make_agent(self.bob, name='Rival')
        theirs = self.add_draft(agent_id=other.id)
        for draft_id in (theirs, TOO_BIG, 0):
            for method, action in (('post', 'approve'), ('post', 'reject'),
                                   ('delete', 'post')):
                response = self.call(
                    method,
                    f'/api/agents/{self.agent_id}/drafts/{draft_id}/{action}')
                self.assertEqual(self.error_of(response, 404),
                                 'This draft does not exist.')
        self.assertEqual(self.draft_row(theirs).status, 'pending')

    def test_the_inbox_lists_pending_drafts_only(self):
        mine = self.add_draft()
        self.add_draft(status='rejected')
        self.add_draft(expires_at=utcnow() - timedelta(minutes=1))
        response = self.call('get', f'/api/agents/{self.agent_id}/inbox')
        self.assertEqual(response.status_code, 200)
        items = response.get_json()['items']
        self.assertEqual([item['id'] for item in items], [mine])
        self.assertEqual(items[0]['text'], TEXT)
        self.assertEqual(items[0]['status'], 'pending')
        self.assertEqual(items[0]['agent_id'], self.agent_id)
        self.assertIsNone(items[0]['post_id'])

    def test_approving_a_draft_as_it_is(self):
        draft_id = self.add_draft()
        response = self.call(
            'post', f'/api/agents/{self.agent_id}/drafts/{draft_id}/approve')
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual((body['status'], body['edited']),
                         ('approved', False))
        self.assertEqual([post.id for post in self.bot_posts()],
                         [body['post_id']])
        self.assertEqual(self.bot_posts()[0].body, TEXT)

    def test_approving_with_an_edit_posts_the_edit(self):
        draft_id = self.add_draft()
        response = self.call(
            'post', f'/api/agents/{self.agent_id}/drafts/{draft_id}/approve',
            {'text': 'Edited #cats'})
        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual((body['status'], body['edited'], body['text']),
                         ('approved', True, 'Edited #cats'))
        self.assertEqual(self.bot_posts()[0].body, 'Edited #cats')

    def test_an_edit_that_breaks_a_check_is_a_400(self):
        draft_id = self.add_draft()
        url = f'/api/agents/{self.agent_id}/drafts/{draft_id}/approve'
        for text, message in (
                ('Off the list #dogs',
                 'Use only the hashtags of this agent.'),
                ('', 'A post is not empty.'),
                ('x' * 141, 'A post is at most 140 characters.'),
                (5, 'A post is not empty.')):
            self.assertEqual(
                self.error_of(self.call('post', url, {'text': text}), 400),
                message)
        self.assertEqual(self.draft_row(draft_id).status, 'pending')
        self.assertEqual(self.bot_posts(), [])

    def test_a_draft_is_decided_once(self):
        draft_id = self.add_draft()
        base = f'/api/agents/{self.agent_id}/drafts/{draft_id}'
        self.assertEqual(self.call('post', base + '/reject').status_code,
                         200)
        for action in ('approve', 'reject'):
            message = self.error_of(self.call('post', f'{base}/{action}'),
                                    409)
            self.assertEqual(message,
                             'This draft is not waiting for approval.')

    def test_a_paused_agent_has_nothing_approved(self):
        draft_id = self.add_draft()
        self.call('post', f'/api/agents/{self.agent_id}/stop')
        message = self.error_of(self.call(
            'post',
            f'/api/agents/{self.agent_id}/drafts/{draft_id}/approve'), 409)
        self.assertEqual(message, 'This agent is paused.')
        self.assertEqual(self.bot_posts(), [])

    def test_rejecting_a_draft(self):
        draft_id = self.add_draft()
        response = self.call(
            'post', f'/api/agents/{self.agent_id}/drafts/{draft_id}/reject')
        self.assertEqual(response.get_json()['status'], 'rejected')
        self.assertEqual(self.call(
            'get', f'/api/agents/{self.agent_id}/inbox').get_json(),
            {'items': []})

    def test_the_activity_counts_and_the_posts_that_can_be_taken_back(self):
        self.add_draft(status='rejected')
        recent, _ = self.add_auto_post(minutes_ago=5)
        self.add_auto_post(minutes_ago=45)
        response = self.call('get', f'/api/agents/{self.agent_id}/activity')
        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body['rejected'], 1)
        self.assertEqual(body['auto_posted'], 2)
        self.assertEqual(body['drafts_made'], 3)
        self.assertEqual(body['replies_received'], 0)
        self.assertEqual(body['calls_today'], 0)
        self.assertEqual([draft['id'] for draft in body['takeback']],
                         [recent])

    def test_taking_back_an_automatic_post(self):
        draft_id, post_id = self.add_auto_post(minutes_ago=5)
        response = self.call(
            'delete', f'/api/agents/{self.agent_id}/drafts/{draft_id}/post')
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertIsNone(body['post_id'])
        self.assertIsNotNone(body['deleted_at'])
        self.assertIsNone(db.session.get(Post, post_id))
        message = self.error_of(self.call(
            'delete', f'/api/agents/{self.agent_id}/drafts/{draft_id}/post'),
            409)
        self.assertEqual(message, 'There is no automatic post to delete.')

    def test_an_older_automatic_post_stays(self):
        draft_id, post_id = self.add_auto_post(minutes_ago=45)
        message = self.error_of(self.call(
            'delete', f'/api/agents/{self.agent_id}/drafts/{draft_id}/post'),
            409)
        self.assertEqual(
            message,
            'An automatic post can only be deleted within 30 minutes.')
        self.assertIsNotNone(db.session.get(Post, post_id))


if __name__ == '__main__':
    unittest.main(verbosity=2)
