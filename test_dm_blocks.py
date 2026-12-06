#!/usr/bin/env python
import re
import unittest
from unittest import mock
from flask import url_for
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import create_app, db
from app.messaging import MessagingError, blocks, service
from app.models import (
    AuditLog, Conversation, DirectMessage, MessageDecision, Notice,
    Notification, User, UserBlock, followers)
from config import Config

GENERIC = "You can't message this user."
SELF_BLOCK = 'You cannot block yourself.'
BLOCKED = 'User blocked.'
UNBLOCKED = 'User unblocked.'
SAVED = 'Your changes have been saved.'
NOT_A_CHOICE = 'Not a valid choice.'
COUNTRIES = [('DE', 'Germany'), ('FR', 'France')]


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def option_tag(html, value):
    match = re.search(r'<option[^>]*value="%s"[^>]*>' % re.escape(value), html)
    return match.group(0) if match else None


def option_label(html, value):
    match = re.search(r'<option[^>]*value="%s"[^>]*>([^<]*)</option>'
                      % re.escape(value), html)
    return match.group(1) if match else None


def count_rows(model):
    return db.session.scalar(sa.select(sa.func.count()).select_from(model))


def table_counts():
    """The row count of every table a block must leave alone."""
    models = (AuditLog, Notice, Notification, MessageDecision, Conversation,
              DirectMessage)
    return {model.__name__: count_rows(model) for model in models}


def follow_rows():
    return sorted(tuple(row) for row in db.session.execute(
        sa.select(followers.c.follower_id, followers.c.followed_id)))


def block_rows():
    return sorted(tuple(row) for row in db.session.execute(
        sa.select(UserBlock.blocker_id, UserBlock.blocked_id)))


class DmBlocksCase(unittest.TestCase):
    def refused(self, status, func, *args, **kwargs):
        with self.assertRaises(MessagingError) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def text(self, error):
        with self.app.test_request_context():
            return str(error.message)


class ServiceCase(DmBlocksCase):
    """Services against in-memory SQLite.

    alice follows and is followed by bob and carol; dave follows nobody.
    """

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        for name in ('alice', 'bob', 'carol', 'dave'):
            user = User(username=name, email=f'{name}@example.com')
            db.session.add(user)
            setattr(self, name, user)
        db.session.commit()
        self.befriend(self.alice, self.bob)
        self.befriend(self.alice, self.carol)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def befriend(self, a, b):
        a.follow(b)
        b.follow(a)
        db.session.commit()

    def talk(self, sender, recipient, body='hello'):
        conversation, created = service.start_conversation(sender, recipient)
        service.send_message(sender, conversation, body)
        return conversation

    def count_commits(self, func, *args):
        commits = []

        def count_commit(session):
            commits.append(session)

        db.event.listen(db.session, 'after_commit', count_commit)
        try:
            func(*args)
        finally:
            db.event.remove(db.session, 'after_commit', count_commit)
        return len(commits)


class BlockServiceCase(ServiceCase):
    def test_block_creates_the_row_and_returns_true(self):
        self.assertIs(blocks.block_user(self.alice, self.bob), True)
        self.assertEqual(block_rows(), [(self.alice.id, self.bob.id)])

    def test_blocking_again_returns_false_and_adds_no_row(self):
        blocks.block_user(self.alice, self.bob)
        self.assertIs(blocks.block_user(self.alice, self.bob), False)
        self.assertEqual(block_rows(), [(self.alice.id, self.bob.id)])

    def test_a_block_is_one_way(self):
        blocks.block_user(self.alice, self.bob)
        self.assertIs(blocks.is_blocking(self.alice, self.bob), True)
        self.assertIs(blocks.is_blocking(self.bob, self.alice), False)
        self.assertIs(blocks.is_blocking(self.alice, self.carol), False)
        self.assertIs(blocks.block_user(self.bob, self.alice), True)
        self.assertIs(blocks.is_blocking(self.bob, self.alice), True)

    def test_unblock_removes_the_row_and_returns_true(self):
        blocks.block_user(self.alice, self.bob)
        self.assertIs(blocks.unblock_user(self.alice, self.bob), True)
        self.assertEqual(block_rows(), [])
        self.assertIs(blocks.is_blocking(self.alice, self.bob), False)

    def test_unblocking_twice_returns_false_the_second_time(self):
        blocks.block_user(self.alice, self.bob)
        blocks.unblock_user(self.alice, self.bob)
        self.assertIs(blocks.unblock_user(self.alice, self.bob), False)

    def test_unblocking_without_a_block_returns_false(self):
        self.assertIs(blocks.unblock_user(self.alice, self.bob), False)
        self.assertEqual(block_rows(), [])

    def test_unblock_removes_only_that_block(self):
        blocks.block_user(self.alice, self.bob)
        blocks.block_user(self.alice, self.carol)
        blocks.block_user(self.bob, self.alice)
        blocks.unblock_user(self.alice, self.bob)
        self.assertEqual(block_rows(), sorted([
            (self.alice.id, self.carol.id), (self.bob.id, self.alice.id)]))

    def test_blocking_yourself_is_a_400(self):
        error = self.refused(400, blocks.block_user, self.alice, self.alice)
        self.assertEqual(self.text(error), SELF_BLOCK)
        self.assertEqual(block_rows(), [])

    def test_blocking_changes_no_follow(self):
        before = follow_rows()
        blocks.block_user(self.alice, self.bob)
        self.assertEqual(follow_rows(), before)
        self.assertTrue(self.alice.is_following(self.bob))
        self.assertTrue(self.bob.is_following(self.alice))
        blocks.unblock_user(self.alice, self.bob)
        self.assertEqual(follow_rows(), before)

    def test_block_and_unblock_write_no_audit_notice_or_notification(self):
        before = table_counts()
        blocks.block_user(self.alice, self.bob)
        blocks.block_user(self.alice, self.bob)
        blocks.unblock_user(self.alice, self.bob)
        blocks.block_user(self.alice, self.bob)
        self.assertEqual(table_counts(), before)

    def test_block_commits_exactly_once(self):
        self.assertEqual(
            self.count_commits(blocks.block_user, self.alice, self.bob), 1)

    def test_unblock_commits_exactly_once(self):
        blocks.block_user(self.alice, self.bob)
        self.assertEqual(
            self.count_commits(blocks.unblock_user, self.alice, self.bob), 1)

    def test_a_duplicate_block_from_a_race_is_the_idempotent_false(self):
        db.session.execute(sa.insert(UserBlock).values(
            blocker_id=self.alice.id, blocked_id=self.bob.id))
        db.session.commit()
        # The first look finds nothing, as if the other request had not
        # committed yet; the insert then collides with its row.
        with mock.patch.object(blocks, 'is_blocking',
                               side_effect=[False, True]):
            self.assertIs(blocks.block_user(self.alice, self.bob), False)
        self.assertEqual(block_rows(), [(self.alice.id, self.bob.id)])
        self.assertIs(blocks.block_user(self.alice, self.carol), True)
        self.assertEqual(count_rows(UserBlock), 2)

    def test_an_integrity_error_with_no_block_behind_it_is_raised(self):
        fake_db = mock.Mock()
        fake_db.session.get.return_value = None
        fake_db.session.commit.side_effect = IntegrityError(
            'insert', {}, Exception('constraint'))
        with mock.patch.object(blocks, 'db', fake_db):
            with self.assertRaises(IntegrityError):
                blocks.block_user(self.alice, self.bob)
        fake_db.session.rollback.assert_called_once_with()


class BlockEffectsCase(ServiceCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.talk(self.bob, self.alice, 'hello from bob')
        service.send_message(self.alice, self.conversation, 'hello from alice')

    def listing(self, user):
        page = service.list_conversations(user, 1)
        return [(row.conversation.id, row.other.id, row.last_message.id,
                 row.unread_count) for row in page.items]

    def test_the_blockers_thread_leaves_the_list_until_unblocked(self):
        self.assertEqual(len(self.listing(self.alice)), 1)
        blocks.block_user(self.alice, self.bob)
        page = service.list_conversations(self.alice, 1)
        self.assertEqual((page.items, page.total), ([], 0))
        blocks.unblock_user(self.alice, self.bob)
        page = service.list_conversations(self.alice, 1)
        self.assertEqual([row.conversation.id for row in page.items],
                         [self.conversation.id])

    def test_the_blockers_thread_answers_404_until_unblocked(self):
        blocks.block_user(self.alice, self.bob)
        error = self.refused(404, service.get_conversation_for, self.alice,
                             self.conversation.id)
        self.assertEqual(self.text(error), 'This conversation does not exist.')
        blocks.unblock_user(self.alice, self.bob)
        found = service.get_conversation_for(self.alice,
                                             self.conversation.id)
        self.assertEqual(found.id, self.conversation.id)

    def test_the_blocked_user_still_sees_the_thread(self):
        before = self.listing(self.bob)
        blocks.block_user(self.alice, self.bob)
        self.assertEqual(self.listing(self.bob), before)
        found = service.get_conversation_for(self.bob, self.conversation.id)
        self.assertEqual(found.id, self.conversation.id)
        thread = service.thread_messages(self.bob, found, 1)
        self.assertEqual(thread.total, 2)

    def test_both_sides_of_a_blocked_thread_get_the_generic_403_on_send(self):
        blocks.block_user(self.alice, self.bob)
        before = count_rows(DirectMessage)
        from_blocked = self.refused(
            403, service.send_message, self.bob, self.conversation, 'hi')
        from_blocker = self.refused(
            403, service.send_message, self.alice, self.conversation, 'hi')
        self.assertEqual(self.text(from_blocked), GENERIC)
        self.assertEqual(self.text(from_blocker), GENERIC)
        self.assertEqual(count_rows(DirectMessage), before)

    def test_a_new_conversation_is_refused_alike_in_both_directions(self):
        blocks.block_user(self.alice, self.carol)
        before = count_rows(Conversation)
        sent = self.refused(
            403, service.start_conversation, self.alice, self.carol)
        received = self.refused(
            403, service.start_conversation, self.carol, self.alice)
        no_follow = self.refused(
            403, service.start_conversation, self.dave, self.alice)
        for error in (sent, received, no_follow):
            self.assertEqual(self.text(error), GENERIC)
        self.assertEqual(count_rows(Conversation), before)

    def test_blocking_deletes_no_message(self):
        before = count_rows(DirectMessage)
        blocks.block_user(self.alice, self.bob)
        self.assertEqual(count_rows(DirectMessage), before)

    def test_nothing_is_sent_to_the_blocked_user(self):
        before = table_counts()
        unread = self.bob.unread_message_count()
        blocks.block_user(self.alice, self.bob)
        self.assertEqual(table_counts(), before)
        self.assertEqual(self.bob.unread_message_count(), unread)

    def test_unblocking_brings_sending_back_in_both_directions(self):
        blocks.block_user(self.alice, self.bob)
        blocks.unblock_user(self.alice, self.bob)
        service.send_message(self.bob, self.conversation, 'back')
        service.send_message(self.alice, self.conversation, 'back too')
        self.assertEqual(count_rows(DirectMessage), 4)


class WebCase(DmBlocksCase):
    def setUp(self):
        patch_countries = mock.patch('app.main.routes.get_countries',
                                     return_value=COUNTRIES)
        self.get_countries = patch_countries.start()
        self.addCleanup(patch_countries.stop)
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.carol = self.make_user('carol')
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        with self.app.test_request_context():
            self.index_url = url_for('main.index')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_user(self, username):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com')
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

    def befriend(self, a_id, b_id):
        with self.app.app_context():
            a = db.session.get(User, a_id)
            b = db.session.get(User, b_id)
            a.follow(b)
            b.follow(a)
            db.session.commit()

    def plant_block(self, blocker_id, blocked_id):
        with self.app.app_context():
            db.session.add(UserBlock(blocker_id=blocker_id,
                                     blocked_id=blocked_id))
            db.session.commit()

    def block_rows(self):
        with self.app.app_context():
            return block_rows()

    def table_counts(self):
        with self.app.app_context():
            return table_counts()


class BlockWebCase(WebCase):
    def block(self, client, username, **kwargs):
        return client.post('/block/' + username, **kwargs)

    def unblock(self, client, username, **kwargs):
        return client.post('/unblock/' + username, **kwargs)

    def flashes(self, client):
        with client.session_transaction() as session:
            return session.pop('_flashes', [])

    def test_blocking_someone_who_blocks_you_answers_like_anyone_else(self):
        self.plant_block(self.bob, self.alice)
        mutual = self.block(self.alice_client, 'bob')
        mutual_flashes = self.flashes(self.alice_client)
        plain = self.block(self.alice_client, 'carol')
        plain_flashes = self.flashes(self.alice_client)
        self.assertEqual(mutual.status_code, plain.status_code)
        self.assertEqual(mutual.headers['Location'], '/user/bob')
        self.assertEqual(plain.headers['Location'], '/user/carol')
        self.assertEqual([message for _category, message in mutual_flashes],
                         [BLOCKED])
        self.assertEqual(mutual_flashes, plain_flashes)
        self.assertEqual(self.block_rows(), sorted([
            (self.bob, self.alice), (self.alice, self.bob),
            (self.alice, self.carol)]))

    def test_block_redirects_to_the_profile_and_flashes(self):
        response = self.block(self.alice_client, 'bob')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/bob')
        self.assertEqual(self.block_rows(), [(self.alice, self.bob)])
        page = self.alice_client.get('/user/bob')
        self.assertEqual(page.status_code, 200)
        self.assertIn(BLOCKED, page.get_data(as_text=True))

    def test_blocking_twice_is_not_an_error(self):
        for _attempt in range(2):
            response = self.block(self.alice_client, 'bob',
                                  follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn(BLOCKED, response.get_data(as_text=True))
        self.assertEqual(self.block_rows(), [(self.alice, self.bob)])

    def test_unblock_redirects_to_the_profile_and_flashes(self):
        self.plant_block(self.alice, self.bob)
        response = self.unblock(self.alice_client, 'bob')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/bob')
        self.assertEqual(self.block_rows(), [])
        page = self.alice_client.get('/user/bob')
        self.assertIn(UNBLOCKED, page.get_data(as_text=True))

    def test_unblocking_without_a_block_is_not_an_error(self):
        response = self.unblock(self.alice_client, 'bob',
                                follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(UNBLOCKED, response.get_data(as_text=True))
        self.assertEqual(self.block_rows(), [])

    def test_unblock_removes_only_the_blockers_own_block(self):
        self.plant_block(self.alice, self.bob)
        self.plant_block(self.bob, self.alice)
        self.unblock(self.alice_client, 'bob')
        self.assertEqual(self.block_rows(), [(self.bob, self.alice)])

    def test_blocking_yourself_flashes_the_400_message_and_redirects(self):
        response = self.block(self.alice_client, 'alice')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/alice')
        page = self.alice_client.get('/user/alice')
        html = page.get_data(as_text=True)
        self.assertIn(SELF_BLOCK, html)
        self.assertNotIn(BLOCKED, html)
        self.assertEqual(self.block_rows(), [])

    def test_an_unknown_username_is_a_404(self):
        self.plant_block(self.alice, self.bob)
        self.assertEqual(self.block(self.alice_client, 'nobody').status_code,
                         404)
        self.assertEqual(self.unblock(self.alice_client, 'nobody').status_code,
                         404)
        self.assertEqual(self.block_rows(), [(self.alice, self.bob)])

    def test_get_is_not_allowed(self):
        for path in ('/block/bob', '/unblock/bob'):
            response = self.alice_client.get(path)
            self.assertEqual(response.status_code, 405, path)
        self.assertEqual(self.block_rows(), [])

    def test_anonymous_is_redirected_to_login(self):
        self.plant_block(self.alice, self.bob)
        client = self.app.test_client()
        for response in (self.block(client, 'carol'),
                         self.unblock(client, 'bob')):
            self.assertEqual(response.status_code, 302)
            self.assertTrue(
                response.headers['Location'].startswith('/auth/login'))
        self.assertEqual(self.block_rows(), [(self.alice, self.bob)])

    def test_a_form_that_does_not_validate_changes_nothing(self):
        self.plant_block(self.alice, self.carol)
        with mock.patch('app.main.block_routes.EmptyForm') as form_class:
            form_class.return_value.validate_on_submit.return_value = False
            blocked = self.block(self.alice_client, 'bob')
            unblocked = self.unblock(self.alice_client, 'carol')
        self.assertEqual(form_class.call_count, 2)
        for response in (blocked, unblocked):
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], self.index_url)
        self.assertEqual(self.block_rows(), [(self.alice, self.carol)])

    def test_blocking_over_the_web_sends_and_writes_nothing_else(self):
        self.befriend(self.alice, self.bob)
        before = self.table_counts()
        self.block(self.alice_client, 'bob')
        self.unblock(self.alice_client, 'bob')
        self.block(self.alice_client, 'bob')
        self.assertEqual(self.table_counts(), before)
        with self.app.app_context():
            follows = follow_rows()
        self.assertEqual(follows, sorted([(self.alice, self.bob),
                                          (self.bob, self.alice)]))

    def test_blocking_over_the_web_hides_the_thread_from_the_blocker(self):
        self.befriend(self.alice, self.bob)
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            bob = db.session.get(User, self.bob)
            conversation, created = service.start_conversation(bob, alice)
            service.send_message(bob, conversation, 'hello')
            conversation_id = conversation.id
        self.block(self.alice_client, 'bob')
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            bob = db.session.get(User, self.bob)
            self.assertEqual(service.list_conversations(alice, 1).total, 0)
            self.refused(404, service.get_conversation_for, alice,
                         conversation_id)
            found = service.get_conversation_for(bob, conversation_id)
            self.assertEqual(found.id, conversation_id)
        self.unblock(self.alice_client, 'bob')
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            self.assertEqual(service.list_conversations(alice, 1).total, 1)
            found = service.get_conversation_for(alice, conversation_id)
            self.assertEqual(found.id, conversation_id)


class PrivacyWebCase(WebCase):
    def privacy_of(self, user_id):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(User.message_privacy).where(User.id == user_id))

    def set_privacy(self, user_id, value):
        with self.app.app_context():
            db.session.get(User, user_id).message_privacy = value
            db.session.commit()

    def username_of(self, user_id):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(User.username).where(User.id == user_id))

    def country_of(self, user_id):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(User.country).where(User.id == user_id))

    def edit_page(self):
        response = self.alice_client.get('/edit_profile')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def save(self, **fields):
        data = {'username': 'alice', 'about_me': ''}
        data.update(fields)
        response = self.alice_client.post('/edit_profile', data=data,
                                          follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_the_select_is_labelled_and_offers_both_choices(self):
        html = self.edit_page()
        self.assertRegex(
            html, r'<label[^>]*for="message_privacy"[^>]*>'
            r'Who can message me</label>')
        self.assertRegex(html, r'<select[^>]*name="message_privacy"[^>]*>')
        self.assertEqual(option_label(html, 'follow_back'),
                         'Everyone I follow back')
        self.assertEqual(option_label(html, 'nobody'), 'Nobody')
        self.assertLess(html.index('value="follow_back"'),
                        html.index('value="nobody"'))

    def test_a_new_user_defaults_to_everyone_i_follow_back(self):
        html = self.edit_page()
        self.assertIn('selected', option_tag(html, 'follow_back'))
        self.assertNotIn('selected', option_tag(html, 'nobody'))
        self.assertEqual(self.privacy_of(self.alice), 'follow_back')

    def test_the_select_prefills_from_the_saved_value(self):
        self.set_privacy(self.alice, 'nobody')
        html = self.edit_page()
        self.assertIn('selected', option_tag(html, 'nobody'))
        self.assertNotIn('selected', option_tag(html, 'follow_back'))

    def test_saving_nobody_keeps_it_and_the_page_shows_it(self):
        html = self.save(message_privacy='nobody')
        self.assertIn(SAVED, html)
        self.assertEqual(self.privacy_of(self.alice), 'nobody')
        self.assertIn('selected', option_tag(html, 'nobody'))

    def test_switching_back_to_follow_back_saves_it(self):
        self.set_privacy(self.alice, 'nobody')
        html = self.save(message_privacy='follow_back')
        self.assertIn(SAVED, html)
        self.assertEqual(self.privacy_of(self.alice), 'follow_back')

    def test_a_submission_without_the_field_keeps_the_saved_value(self):
        for saved in ('nobody', 'follow_back'):
            with self.subTest(saved=saved):
                self.set_privacy(self.alice, saved)
                html = self.save(about_me='still here')
                self.assertIn(SAVED, html)
                self.assertEqual(self.privacy_of(self.alice), saved)

    def test_an_unknown_value_is_a_form_error_and_saves_nothing(self):
        self.set_privacy(self.alice, 'nobody')
        for value in ('everyone', '', 'NOBODY', 'follow_back ', 'follow'):
            with self.subTest(value=value):
                html = self.save(username='renamed', message_privacy=value)
                self.assertIn(NOT_A_CHOICE, html)
                self.assertNotIn(SAVED, html)
                self.assertEqual(self.privacy_of(self.alice), 'nobody')
                self.assertEqual(self.username_of(self.alice), 'alice')

    def test_privacy_saves_with_the_country_and_does_not_disturb_it(self):
        self.save(country='FR', message_privacy='nobody')
        self.assertEqual(self.country_of(self.alice), 'FR')
        self.assertEqual(self.privacy_of(self.alice), 'nobody')
        self.save(message_privacy='follow_back')
        self.assertEqual(self.country_of(self.alice), 'FR')
        self.assertEqual(self.privacy_of(self.alice), 'follow_back')

    def test_the_select_still_works_while_the_country_list_is_down(self):
        self.get_countries.return_value = None
        html = self.edit_page()
        self.assertIn('country-unavailable', html)
        self.assertIsNotNone(option_tag(html, 'nobody'))
        self.assertIn(SAVED, self.save(message_privacy='nobody'))
        self.assertEqual(self.privacy_of(self.alice), 'nobody')

    def test_nobody_refuses_every_start_and_send_until_switched_back(self):
        self.befriend(self.alice, self.bob)
        self.befriend(self.alice, self.carol)
        with self.app.app_context():
            alice = db.session.get(User, self.alice)
            bob = db.session.get(User, self.bob)
            conversation, created = service.start_conversation(bob, alice)
            service.send_message(bob, conversation, 'earlier')
            conversation_id = conversation.id
        self.save(message_privacy='nobody')
        with self.app.app_context():
            alice, bob, carol = (db.session.get(User, user_id) for user_id in (
                self.alice, self.bob, self.carol))
            old = db.session.get(Conversation, conversation_id)
            conversations = count_rows(Conversation)
            messages = count_rows(DirectMessage)
            for sender in (bob, carol):
                with self.subTest(sender=sender.username):
                    error = self.refused(
                        403, service.start_conversation, sender, alice)
                    self.assertEqual(self.text(error), GENERIC)
            error = self.refused(403, service.send_message, bob, old, 'again')
            self.assertEqual(self.text(error), GENERIC)
            self.assertEqual(count_rows(Conversation), conversations)
            self.assertEqual(count_rows(DirectMessage), messages)
        self.save(message_privacy='follow_back')
        with self.app.app_context():
            alice, bob, carol = (db.session.get(User, user_id) for user_id in (
                self.alice, self.bob, self.carol))
            old = db.session.get(Conversation, conversation_id)
            started, created = service.start_conversation(carol, alice)
            self.assertTrue(created)
            service.send_message(bob, old, 'again')
            self.assertEqual(count_rows(DirectMessage), messages + 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
