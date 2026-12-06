#!/usr/bin/env python
import ast
from datetime import datetime, timedelta
import inspect
from types import SimpleNamespace
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.messaging import MessagingError, rules, service
from app.models import (
    Conversation, ConversationParticipant, DirectMessage, DirectMessageImage,
    Notification, User, UserBlock)
from config import Config

NOON = datetime(2026, 6, 1, 12, 0, 0)
GENERIC = "You can't message this user."
GIF = 'https://media.giphy.com/media/abc123/giphy.gif'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class DmCase(unittest.TestCase):
    """Services against in-memory SQLite.

    alice follows and is followed by bob, carol, erin and frank; dave only
    follows alice. Time is injected by patching service.utcnow.
    """

    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        for name in ('alice', 'bob', 'carol', 'dave', 'erin', 'frank'):
            user = User(username=name, email=f'{name}@example.com')
            db.session.add(user)
            setattr(self, name, user)
        self.admin = User(username='admin', email='admin@example.com',
                          is_admin=True)
        db.session.add(self.admin)
        db.session.commit()
        for user in (self.bob, self.carol, self.erin, self.frank):
            self.befriend(self.alice, user)
        self.dave.follow(self.alice)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    # Building rows

    def befriend(self, a, b):
        a.follow(b)
        b.follow(a)
        db.session.commit()

    def make_friends(self, count, of=None):
        of = of or self.alice
        friends = []
        for number in range(count):
            friend = User(username=f'friend{number}',
                          email=f'friend{number}@example.com')
            db.session.add(friend)
            db.session.commit()
            self.befriend(of, friend)
            friends.append(friend)
        return friends

    def block(self, blocker, blocked):
        db.session.add(UserBlock(blocker_id=blocker.id,
                                 blocked_id=blocked.id))
        db.session.commit()

    def make_conversation(self, a, b, at=NOON):
        low, high = Conversation.pair_ids(a.id, b.id)
        conversation = Conversation(
            user_low_id=low, user_high_id=high, created_by_id=a.id,
            created_at=at)
        conversation.participants.append(ConversationParticipant(user_id=a.id))
        conversation.participants.append(ConversationParticipant(user_id=b.id))
        db.session.add(conversation)
        db.session.commit()
        return conversation

    def add_message(self, conversation, sender, body='hello', at=NOON,
                    **fields):
        message = DirectMessage(
            conversation_id=conversation.id, sender_id=sender.id, body=body,
            created_at=at, **fields)
        db.session.add(message)
        if (conversation.last_message_at is None
                or conversation.last_message_at < at):
            conversation.last_message_at = at
        db.session.commit()
        return message

    # Driving the service

    def clock(self, moment):
        return mock.patch.object(service, 'utcnow', return_value=moment)

    def send(self, sender, conversation, body='hi', at=NOON, **kwargs):
        with self.clock(at):
            return service.send_message(sender, conversation, body, **kwargs)

    def refused(self, status, func, *args, **kwargs):
        with self.assertRaises(MessagingError) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def text(self, error):
        with self.app.test_request_context():
            return str(error.message)

    # Reading state back

    def badge(self, user):
        """The payload of each unread_message_count notification the user
        has: one entry when the badge was refreshed in place."""
        query = sa.select(Notification).where(
            Notification.user_id == user.id,
            Notification.name == 'unread_message_count')
        return [row.get_data() for row in db.session.scalars(query)]

    def message_count(self):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(DirectMessage))

    def conversation_count(self):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(Conversation))

    def ids(self, items):
        return [item.id for item in items]


class CanMessageCase(DmCase):
    def test_a_mutual_follow_may_message(self):
        self.assertIs(service.can_message(self.alice, self.bob), True)
        self.assertIs(service.can_message(self.bob, self.alice), True)
        service.check_can_message(self.alice, self.bob)

    def test_a_one_way_follow_is_refused_both_ways(self):
        self.assertIs(service.can_message(self.dave, self.alice), False)
        self.assertIs(service.can_message(self.alice, self.dave), False)
        self.refused(403, service.check_can_message, self.dave, self.alice)
        self.refused(403, service.check_can_message, self.alice, self.dave)

    def test_two_users_who_follow_nobody_are_refused(self):
        self.assertIs(service.can_message(self.dave, self.erin), False)

    def test_a_user_cannot_message_themselves(self):
        self.assertIs(service.can_message(self.alice, self.alice), False)
        self.refused(403, service.check_can_message, self.alice, self.alice)

    def test_privacy_nobody_refuses_even_a_mutual_follow(self):
        self.bob.message_privacy = 'nobody'
        db.session.commit()
        self.assertIs(service.can_message(self.alice, self.bob), False)
        self.refused(403, service.check_can_message, self.alice, self.bob)

    def test_the_recipients_privacy_counts_not_the_senders(self):
        self.alice.message_privacy = 'nobody'
        db.session.commit()
        self.assertIs(service.can_message(self.alice, self.bob), True)
        self.assertIs(service.can_message(self.bob, self.alice), False)

    def test_a_block_in_either_direction_refuses_both_ways(self):
        self.block(self.alice, self.bob)
        self.block(self.carol, self.alice)
        for sender, recipient in ((self.alice, self.bob),
                                  (self.bob, self.alice),
                                  (self.alice, self.carol),
                                  (self.carol, self.alice)):
            with self.subTest(sender=sender.username,
                              recipient=recipient.username):
                self.assertIs(service.can_message(sender, recipient), False)
                self.refused(403, service.check_can_message, sender,
                             recipient)

    def test_a_block_does_not_reach_other_pairs(self):
        self.block(self.alice, self.bob)
        self.assertIs(service.can_message(self.alice, self.carol), True)

    def test_every_refusal_says_the_same_thing(self):
        self.befriend(self.carol, self.dave)
        self.erin.message_privacy = 'nobody'
        db.session.commit()
        self.block(self.alice, self.frank)
        self.block(self.dave, self.carol)
        cases = {
            'self': (self.alice, self.alice),
            'one-way follow': (self.dave, self.alice),
            'privacy nobody': (self.alice, self.erin),
            'sender blocked the recipient': (self.alice, self.frank),
            'recipient blocked the sender': (self.carol, self.dave),
        }
        texts = {}
        for name, (sender, recipient) in cases.items():
            error = self.refused(403, service.check_can_message, sender,
                                 recipient)
            texts[name] = self.text(error)
        self.assertEqual(set(texts.values()), {GENERIC}, texts)

    def test_the_refusal_is_the_generic_one_from_every_entry_point(self):
        self.block(self.alice, self.bob)
        conversation = self.make_conversation(self.alice, self.bob)
        errors = [
            self.refused(403, service.start_conversation, self.bob,
                         self.alice),
            self.refused(403, service.send_message, self.bob, conversation,
                         'hello'),
            self.refused(403, service.check_can_message, self.bob,
                         self.alice),
        ]
        self.assertEqual({self.text(error) for error in errors}, {GENERIC})


class StartConversationCase(DmCase):
    def test_a_new_pair_gets_a_conversation_and_both_participants(self):
        with self.clock(NOON):
            conversation, created = service.start_conversation(
                self.alice, self.bob)
        self.assertTrue(created)
        low, high = Conversation.pair_ids(self.alice.id, self.bob.id)
        self.assertEqual(
            (conversation.user_low_id, conversation.user_high_id),
            (low, high))
        self.assertEqual(conversation.created_by_id, self.alice.id)
        self.assertEqual(conversation.created_at, NOON)
        self.assertIsNone(conversation.last_message_at)
        self.assertEqual(
            {row.user_id for row in conversation.participants},
            {self.alice.id, self.bob.id})
        self.assertTrue(all(row.cleared_at is None
                            for row in conversation.participants))

    def test_the_lower_id_is_stored_first_whoever_starts(self):
        conversation, _ = service.start_conversation(self.bob, self.alice)
        self.assertLess(conversation.user_low_id, conversation.user_high_id)
        self.assertEqual(conversation.created_by_id, self.bob.id)

    def test_an_existing_pair_is_returned_not_created_again(self):
        first, created = service.start_conversation(self.alice, self.bob)
        again, created_again = service.start_conversation(self.alice,
                                                          self.bob)
        reverse, created_reverse = service.start_conversation(self.bob,
                                                              self.alice)
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertFalse(created_reverse)
        self.assertEqual(first.id, again.id)
        self.assertEqual(first.id, reverse.id)
        self.assertEqual(self.conversation_count(), 1)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count())
            .select_from(ConversationParticipant)), 2)

    def test_a_pair_who_may_not_message_gets_nothing(self):
        self.refused(403, service.start_conversation, self.dave, self.alice)
        self.refused(403, service.start_conversation, self.alice, self.alice)
        self.assertEqual(self.conversation_count(), 0)

    def test_a_legacy_pair_that_may_not_message_is_refused_too(self):
        self.make_conversation(self.dave, self.erin)
        self.refused(403, service.start_conversation, self.dave, self.erin)

    def test_the_eleventh_new_conversation_in_a_day_is_429(self):
        partners = self.make_friends(11)
        for number, partner in enumerate(partners[:10]):
            with self.clock(NOON + timedelta(minutes=number)):
                _, created = service.start_conversation(self.alice, partner)
            self.assertTrue(created)
        with self.clock(NOON + timedelta(minutes=10)):
            error = self.refused(429, service.start_conversation,
                                 self.alice, partners[10])
        self.assertEqual(error.retry_after, 24 * 3600 - 10 * 60)
        self.assertEqual(self.text(error), 'Slow down')
        self.assertEqual(self.conversation_count(), 10)

    def test_existing_pairs_never_count_and_are_not_limited(self):
        partners = self.make_friends(11)
        for partner in partners[:10]:
            with self.clock(NOON):
                service.start_conversation(self.alice, partner)
        with self.clock(NOON + timedelta(hours=1)):
            again, created = service.start_conversation(self.alice,
                                                        partners[0])
            reverse, created_reverse = service.start_conversation(
                partners[0], self.alice)
        self.assertFalse(created)
        self.assertFalse(created_reverse)
        self.assertEqual(again.id, reverse.id)

    def test_the_window_frees_a_place_when_the_oldest_ages_out(self):
        partners = self.make_friends(12)
        for number, partner in enumerate(partners[:10]):
            with self.clock(NOON + timedelta(minutes=number)):
                service.start_conversation(self.alice, partner)
        one_second_short = NOON + timedelta(hours=24, seconds=-1)
        with self.clock(one_second_short):
            error = self.refused(429, service.start_conversation,
                                 self.alice, partners[10])
        self.assertEqual(error.retry_after, 1)
        with self.clock(NOON + timedelta(hours=24)):
            _, created = service.start_conversation(self.alice, partners[10])
        self.assertTrue(created)
        with self.clock(NOON + timedelta(hours=24)):
            error = self.refused(429, service.start_conversation,
                                 self.alice, partners[11])
        self.assertEqual(error.retry_after, 60)

    def test_only_conversations_the_user_created_count(self):
        partners = self.make_friends(10)
        with self.clock(NOON):
            service.start_conversation(self.bob, self.alice)
            for partner in partners[:9]:
                service.start_conversation(self.alice, partner)
            _, created = service.start_conversation(self.alice,
                                                    partners[9])
        self.assertTrue(created)

    def test_the_limit_is_per_creator(self):
        partners = self.make_friends(10)
        for partner in partners:
            with self.clock(NOON):
                service.start_conversation(self.alice, partner)
        with self.clock(NOON):
            _, created = service.start_conversation(self.bob, self.alice)
        self.assertTrue(created)

    def test_a_refusal_comes_before_the_rate_limit(self):
        partners = self.make_friends(10)
        for partner in partners:
            with self.clock(NOON):
                service.start_conversation(self.alice, partner)
        with self.clock(NOON):
            self.refused(403, service.start_conversation, self.alice,
                         self.dave)

    def test_a_pair_started_in_the_meantime_is_returned(self):
        real_find = service.find_conversation
        calls = []

        def find_after_a_rival(low, high):
            calls.append((low, high))
            if len(calls) == 1:
                return None
            return real_find(low, high)

        rival = self.make_conversation(self.bob, self.alice)
        with mock.patch.object(service, 'find_conversation',
                               side_effect=find_after_a_rival):
            conversation, created = service.start_conversation(
                self.alice, self.bob)
        self.assertFalse(created)
        self.assertEqual(conversation.id, rival.id)
        self.assertEqual(self.conversation_count(), 1)


class SendMessageCase(DmCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.make_conversation(self.alice, self.bob)

    def test_a_text_message_is_stored_trimmed(self):
        message = self.send(self.alice, self.conversation, '  hello there  ',
                            at=NOON)
        self.assertEqual(message.body, 'hello there')
        self.assertEqual(message.sender_id, self.alice.id)
        self.assertEqual(message.conversation_id, self.conversation.id)
        self.assertEqual(message.created_at, NOON)
        self.assertIsNone(message.gif_url)
        self.assertIsNone(message.image)
        self.assertIsNone(message.seen_at)
        self.assertIsNone(message.deleted_at)
        self.assertEqual(self.conversation.last_message_at, NOON)

    def test_last_message_at_follows_each_send(self):
        self.send(self.alice, self.conversation, 'one', at=NOON)
        self.send(self.bob, self.conversation, 'two',
                  at=NOON + timedelta(minutes=3))
        self.assertEqual(self.conversation.last_message_at,
                         NOON + timedelta(minutes=3))

    def test_the_recipient_badge_is_refreshed_in_place(self):
        self.send(self.alice, self.conversation, 'one', at=NOON)
        self.assertEqual(self.badge(self.bob), [1])
        self.send(self.alice, self.conversation, 'two',
                  at=NOON + timedelta(seconds=1))
        self.assertEqual(self.badge(self.bob), [2])
        self.assertEqual(self.bob.unread_message_count(), 2)
        self.assertEqual(self.badge(self.alice), [])

    def test_a_gif_alone_is_a_message(self):
        message = self.send(self.alice, self.conversation, '', gif_url=GIF)
        self.assertEqual(message.gif_url, GIF)
        self.assertEqual(message.body, '')

    def test_a_body_with_a_gif_is_a_message(self):
        message = self.send(self.alice, self.conversation, 'look',
                            gif_url=GIF)
        self.assertEqual((message.body, message.gif_url), ('look', GIF))

    def test_a_blank_gif_url_counts_as_none(self):
        message = self.send(self.alice, self.conversation, 'hi', gif_url='')
        self.assertIsNone(message.gif_url)

    def test_an_image_alone_is_a_message_with_an_image_row(self):
        image = SimpleNamespace(data=b'png-bytes', mime='image/png',
                                width=40, height=30)
        message = self.send(self.alice, self.conversation, None, image=image)
        self.assertEqual(message.body, '')
        stored = db.session.get(DirectMessageImage, message.id)
        self.assertIsNotNone(stored)
        self.assertEqual(
            (stored.data, stored.mime, stored.width, stored.height),
            (b'png-bytes', 'image/png', 40, 30))
        self.assertEqual(message.image.message_id, message.id)

    def test_a_body_with_an_image_is_a_message(self):
        image = SimpleNamespace(data=b'jpg', mime='image/jpeg', width=1,
                                height=2)
        message = self.send(self.alice, self.conversation, 'see', image=image)
        self.assertEqual(message.body, 'see')
        self.assertEqual(message.image.mime, 'image/jpeg')

    def test_a_body_of_the_maximum_length_is_accepted(self):
        self.assertEqual(rules.BODY_MAX, 1000)
        message = self.send(self.alice, self.conversation,
                            'x' * rules.BODY_MAX)
        self.assertEqual(len(message.body), 1000)

    def test_the_length_limit_is_on_the_trimmed_body(self):
        message = self.send(self.alice, self.conversation,
                            ' ' + 'x' * rules.BODY_MAX + ' ')
        self.assertEqual(len(message.body), 1000)

    def test_a_body_one_over_the_maximum_is_400(self):
        self.refused(400, service.send_message, self.alice,
                     self.conversation, 'x' * (rules.BODY_MAX + 1))
        self.assertEqual(self.message_count(), 0)

    def test_nothing_to_send_is_400(self):
        for body in ('', '   ', None):
            with self.subTest(body=body):
                self.refused(400, service.send_message, self.alice,
                             self.conversation, body)
        self.refused(400, service.send_message, self.alice,
                     self.conversation, '  ', gif_url='  ')
        self.assertEqual(self.message_count(), 0)

    def test_a_body_that_is_not_text_is_400(self):
        self.refused(400, service.send_message, self.alice,
                     self.conversation, 12)

    def test_a_gif_and_an_image_together_are_400(self):
        image = SimpleNamespace(data=b'png', mime='image/png', width=1,
                                height=1)
        self.refused(400, service.send_message, self.alice,
                     self.conversation, 'both', gif_url=GIF, image=image)
        self.refused(400, service.send_message, self.alice,
                     self.conversation, '', gif_url=GIF, image=image)
        self.assertEqual(self.message_count(), 0)

    def test_a_gif_url_that_is_not_giphy_is_400(self):
        for url in ('https://example.com/a.gif',
                    'http://media.giphy.com/media/a/giphy.gif',
                    'https://evilgiphy.com/a.gif', 'not a url', 7):
            with self.subTest(url=url):
                self.refused(400, service.send_message, self.alice,
                             self.conversation, 'hi', gif_url=url)
        self.assertEqual(self.message_count(), 0)

    def test_a_refused_send_changes_nothing(self):
        self.refused(400, service.send_message, self.alice,
                     self.conversation, '')
        self.assertEqual(self.message_count(), 0)
        self.assertIsNone(self.conversation.last_message_at)
        self.assertEqual(self.badge(self.bob), [])

    def test_the_other_participant_can_reply(self):
        message = self.send(self.bob, self.conversation, 'hi alice')
        self.assertEqual(message.sender_id, self.bob.id)
        self.assertEqual(self.badge(self.alice), [1])

    def test_someone_outside_the_conversation_is_403_admin_included(self):
        for user in (self.carol, self.admin, self.dave):
            with self.subTest(user=user.username):
                self.refused(403, service.send_message, user,
                             self.conversation, 'hello')
        self.assertEqual(self.message_count(), 0)

    def test_the_follow_is_checked_on_every_send(self):
        self.send(self.alice, self.conversation, 'while we follow')
        self.bob.unfollow(self.alice)
        db.session.commit()
        error = self.refused(403, service.send_message, self.alice,
                             self.conversation, 'one-way now')
        self.assertEqual(self.text(error), GENERIC)
        self.refused(403, service.send_message, self.bob,
                     self.conversation, 'from the other side')
        self.assertEqual(self.message_count(), 1)

    def test_a_block_stops_a_send_in_either_direction(self):
        self.block(self.bob, self.alice)
        for sender in (self.alice, self.bob):
            with self.subTest(sender=sender.username):
                error = self.refused(403, service.send_message, sender,
                                     self.conversation, 'hello')
                self.assertEqual(self.text(error), GENERIC)

    def test_privacy_nobody_stops_a_send(self):
        self.bob.message_privacy = 'nobody'
        db.session.commit()
        self.refused(403, service.send_message, self.alice,
                     self.conversation, 'hello')

    def test_a_legacy_thread_between_non_mutual_users_reads_but_cannot_grow(
            self):
        legacy = self.make_conversation(self.dave, self.erin)
        old = self.add_message(legacy, self.dave, 'from the old days')
        self.assertEqual(self.ids(
            service.thread_messages(self.dave, legacy, 1).items), [old.id])
        self.assertEqual(self.ids(
            service.thread_messages(self.erin, legacy, 1).items), [old.id])
        self.assertEqual(
            len(service.list_conversations(self.erin, 1).items), 1)
        self.assertEqual(service.mark_seen(self.erin, legacy), 1)
        error = self.refused(403, service.send_message, self.dave, legacy,
                             'continuing')
        self.assertEqual(self.text(error), GENERIC)
        self.refused(403, service.send_message, self.erin, legacy, 'reply')

    def test_a_refusal_to_message_comes_before_a_body_error(self):
        self.refused(403, service.send_message, self.carol,
                     self.conversation, '')
        self.bob.unfollow(self.alice)
        db.session.commit()
        self.refused(403, service.send_message, self.alice,
                     self.conversation, '')

    def test_a_body_error_comes_before_the_rate_limit(self):
        for number in range(rules.RATE_MESSAGES):
            self.send(self.alice, self.conversation, f'm{number}',
                      at=NOON + timedelta(seconds=number))
        at = NOON + timedelta(seconds=rules.RATE_MESSAGES)
        with self.clock(at):
            self.refused(400, service.send_message, self.alice,
                         self.conversation, '')
            self.refused(400, service.send_message, self.alice,
                         self.conversation, 'x' * (rules.BODY_MAX + 1))
            self.refused(429, service.send_message, self.alice,
                         self.conversation, 'fine')


class MessageRateCase(DmCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.make_conversation(self.alice, self.bob)

    def fill(self, conversation=None, sender=None, count=30):
        for number in range(count):
            self.send(sender or self.alice, conversation or self.conversation,
                      f'm{number}', at=NOON + timedelta(seconds=number))

    def test_the_31st_message_in_a_minute_is_429(self):
        self.fill()
        self.assertEqual(self.message_count(), 30)
        with self.clock(NOON + timedelta(seconds=30)):
            error = self.refused(429, service.send_message, self.alice,
                                 self.conversation, 'one more')
        self.assertEqual(error.retry_after, 30)
        self.assertEqual(self.text(error), 'Slow down')
        self.assertEqual(self.message_count(), 30)

    def test_the_window_reopens_as_the_oldest_ages_out(self):
        self.fill()
        with self.clock(NOON + timedelta(seconds=59)):
            error = self.refused(429, service.send_message, self.alice,
                                 self.conversation, 'too soon')
        self.assertEqual(error.retry_after, 1)
        message = self.send(self.alice, self.conversation, 'now',
                            at=NOON + timedelta(seconds=60))
        self.assertEqual(message.body, 'now')

    def test_deleted_messages_still_count(self):
        self.fill()
        first = db.session.scalar(
            sa.select(DirectMessage).order_by(DirectMessage.id).limit(1))
        with self.clock(NOON + timedelta(seconds=30)):
            service.unsend_message(self.alice, first)
            self.refused(429, service.send_message, self.alice,
                         self.conversation, 'still too many')
        self.assertEqual(self.message_count(), 30)

    def test_the_count_spans_every_conversation_of_the_sender(self):
        other = self.make_conversation(self.alice, self.carol)
        self.fill(self.conversation, count=15)
        for number in range(15):
            self.send(self.alice, other, f'c{number}',
                      at=NOON + timedelta(seconds=15 + number))
        with self.clock(NOON + timedelta(seconds=30)):
            self.refused(429, service.send_message, self.alice,
                         self.conversation, 'one more')
            self.refused(429, service.send_message, self.alice, other,
                         'one more')

    def test_the_other_participants_messages_do_not_count(self):
        self.fill()
        message = self.send(self.bob, self.conversation, 'my turn',
                            at=NOON + timedelta(seconds=30))
        self.assertEqual(message.sender_id, self.bob.id)

    def test_more_rows_than_the_limit_wait_for_enough_to_age_out(self):
        for number in range(32):
            self.add_message(self.conversation, self.alice, f'm{number}',
                             at=NOON + timedelta(seconds=number))
        with self.clock(NOON + timedelta(seconds=40)):
            error = self.refused(429, service.send_message, self.alice,
                                 self.conversation, 'wait')
        self.assertEqual(error.retry_after, 22)
        message = self.send(self.alice, self.conversation, 'later',
                            at=NOON + timedelta(seconds=62))
        self.assertEqual(message.body, 'later')


class MarkSeenCase(DmCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.make_conversation(self.alice, self.bob)

    def seen(self, message):
        db.session.refresh(message)
        return message.seen_at

    def test_it_stamps_the_other_participants_unseen_messages(self):
        first = self.add_message(self.conversation, self.alice, 'a1')
        second = self.add_message(self.conversation, self.alice, 'a2')
        with self.clock(NOON + timedelta(minutes=1)):
            count = service.mark_seen(self.bob, self.conversation)
        self.assertEqual(count, 2)
        for message in (first, second):
            self.assertEqual(self.seen(message), NOON + timedelta(minutes=1))

    def test_it_never_touches_the_viewers_own_messages(self):
        mine = self.add_message(self.conversation, self.bob, 'b1')
        theirs = self.add_message(self.conversation, self.alice, 'a1')
        with self.clock(NOON + timedelta(minutes=1)):
            count = service.mark_seen(self.bob, self.conversation)
        self.assertEqual(count, 1)
        self.assertIsNone(self.seen(mine))
        self.assertIsNotNone(self.seen(theirs))

    def test_only_the_senders_own_messages_ever_show_seen_at(self):
        mine = self.add_message(self.conversation, self.alice, 'a1')
        theirs = self.add_message(self.conversation, self.bob, 'b1')
        with self.clock(NOON + timedelta(minutes=1)):
            service.mark_seen(self.bob, self.conversation)
        with self.clock(NOON + timedelta(minutes=2)):
            service.mark_seen(self.alice, self.conversation)
        self.assertEqual(self.seen(mine), NOON + timedelta(minutes=1))
        self.assertEqual(self.seen(theirs), NOON + timedelta(minutes=2))

    def test_a_message_is_stamped_once(self):
        message = self.add_message(self.conversation, self.alice, 'a1')
        with self.clock(NOON + timedelta(minutes=1)):
            self.assertEqual(
                service.mark_seen(self.bob, self.conversation), 1)
        with self.clock(NOON + timedelta(minutes=5)):
            self.assertEqual(
                service.mark_seen(self.bob, self.conversation), 0)
        self.assertEqual(self.seen(message), NOON + timedelta(minutes=1))

    def test_a_rival_stamp_between_the_read_and_the_update_is_kept(self):
        first = self.add_message(self.conversation, self.alice, 'a1')
        self.add_message(self.conversation, self.alice, 'a2')
        self.add_message(self.conversation, self.alice, 'a3')
        first_id = first.id

        def rival_stamps_first():
            db.session.execute(
                sa.update(DirectMessage)
                .where(DirectMessage.id == first_id)
                .values(seen_at=NOON)
                .execution_options(synchronize_session=False))
            db.session.commit()
            return NOON + timedelta(minutes=5)

        with mock.patch.object(service, 'utcnow',
                               side_effect=rival_stamps_first):
            count = service.mark_seen(self.bob, self.conversation)
        self.assertEqual(count, 2)
        stamps = [seen for seen, in db.session.execute(
            sa.select(DirectMessage.seen_at).order_by(DirectMessage.id))]
        self.assertEqual(stamps, [NOON, NOON + timedelta(minutes=5),
                                  NOON + timedelta(minutes=5)])

    def test_deleted_messages_are_left_alone(self):
        gone = self.add_message(self.conversation, self.alice, 'oops',
                                deleted_at=NOON, deleted_by_id=self.alice.id)
        kept = self.add_message(self.conversation, self.alice, 'kept')
        self.assertEqual(service.mark_seen(self.bob, self.conversation), 1)
        self.assertIsNone(self.seen(gone))
        self.assertIsNotNone(self.seen(kept))

    def test_messages_before_a_clear_are_left_alone(self):
        old = self.add_message(self.conversation, self.alice, 'old', at=NOON)
        with self.clock(NOON + timedelta(minutes=1)):
            service.clear_conversation(self.bob, self.conversation)
        new = self.add_message(self.conversation, self.alice, 'new',
                               at=NOON + timedelta(minutes=2))
        with self.clock(NOON + timedelta(minutes=3)):
            self.assertEqual(
                service.mark_seen(self.bob, self.conversation), 1)
        self.assertIsNone(self.seen(old))
        self.assertIsNotNone(self.seen(new))

    def test_the_badge_matches_the_unread_count_afterwards(self):
        other = self.make_conversation(self.carol, self.bob)
        for number in range(2):
            self.add_message(self.conversation, self.alice, f'a{number}',
                             at=NOON + timedelta(seconds=number))
        for number in range(3):
            self.add_message(other, self.carol, f'c{number}',
                             at=NOON + timedelta(seconds=number))
        self.assertEqual(self.bob.unread_message_count(), 5)
        service.mark_seen(self.bob, self.conversation)
        self.assertEqual(self.badge(self.bob), [3])
        self.assertEqual(self.badge(self.bob),
                         [self.bob.unread_message_count()])
        self.assertEqual(self.badge(self.alice), [])

    def test_with_nothing_to_stamp_it_returns_zero_and_still_sets_the_badge(
            self):
        self.assertEqual(service.mark_seen(self.bob, self.conversation), 0)
        self.assertEqual(self.badge(self.bob), [0])

    def test_someone_outside_the_conversation_is_403_admin_included(self):
        message = self.add_message(self.conversation, self.alice, 'a1')
        for user in (self.carol, self.admin):
            with self.subTest(user=user.username):
                self.refused(403, service.mark_seen, user, self.conversation)
        self.assertIsNone(self.seen(message))


class UnsendCase(DmCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.make_conversation(self.alice, self.bob)
        self.message = self.send(self.alice, self.conversation, 'oops',
                                 at=NOON)

    def window(self):
        return timedelta(minutes=rules.UNSEND_WINDOW_MINUTES)

    def test_the_sender_can_unsend_and_the_row_becomes_a_tombstone(self):
        with self.clock(NOON + timedelta(minutes=1)):
            result = service.unsend_message(self.alice, self.message)
        self.assertEqual(result.id, self.message.id)
        self.assertEqual(result.deleted_at, NOON + timedelta(minutes=1))
        self.assertEqual(result.deleted_by_id, self.alice.id)
        self.assertEqual(result.body, 'oops')
        self.assertEqual(self.message_count(), 1)

    def test_the_exact_window_boundary_is_allowed(self):
        self.assertEqual(rules.UNSEND_WINDOW_MINUTES, 10)
        with self.clock(NOON + self.window()):
            result = service.unsend_message(self.alice, self.message)
        self.assertEqual(result.deleted_at, NOON + self.window())

    def test_the_next_instant_is_409(self):
        for step in (timedelta(microseconds=1), timedelta(seconds=1)):
            with self.subTest(step=step):
                with self.clock(NOON + self.window() + step):
                    self.refused(409, service.unsend_message, self.alice,
                                 self.message)
        db.session.refresh(self.message)
        self.assertIsNone(self.message.deleted_at)
        self.assertIsNone(self.message.deleted_by_id)

    def test_a_second_unsend_is_409(self):
        with self.clock(NOON + timedelta(minutes=1)):
            service.unsend_message(self.alice, self.message)
            self.refused(409, service.unsend_message, self.alice,
                         self.message)
        db.session.refresh(self.message)
        self.assertEqual(self.message.deleted_at,
                         NOON + timedelta(minutes=1))

    def test_only_the_sender_can_unsend(self):
        for user in (self.bob, self.carol, self.admin):
            with self.subTest(user=user.username):
                with self.clock(NOON + timedelta(minutes=1)):
                    self.refused(403, service.unsend_message, user,
                                 self.message)
        db.session.refresh(self.message)
        self.assertIsNone(self.message.deleted_at)

    def test_a_non_sender_is_403_before_it_is_409(self):
        with self.clock(NOON + timedelta(minutes=1)):
            service.unsend_message(self.alice, self.message)
            self.refused(403, service.unsend_message, self.bob, self.message)
        with self.clock(NOON + timedelta(hours=2)):
            self.refused(403, service.unsend_message, self.bob, self.message)

    def test_a_rival_unsend_between_the_check_and_the_update_is_409(self):
        message_id = self.message.id

        def rival_unsends():
            db.session.execute(
                sa.update(DirectMessage)
                .where(DirectMessage.id == message_id)
                .values(deleted_at=NOON, deleted_by_id=self.alice.id)
                .execution_options(synchronize_session=False))
            db.session.commit()
            return NOON + timedelta(minutes=1)

        with mock.patch.object(service, 'utcnow', side_effect=rival_unsends):
            self.refused(409, service.unsend_message, self.alice,
                         self.message)
        self.assertEqual(
            db.session.get(DirectMessage, message_id).deleted_at, NOON)

    def test_the_recipient_badge_is_refreshed(self):
        self.assertEqual(self.badge(self.bob), [1])
        with self.clock(NOON + timedelta(minutes=5)):
            service.unsend_message(self.alice, self.message)
        self.assertEqual(self.badge(self.bob), [0])
        self.assertEqual(self.bob.unread_message_count(), 0)

    def test_the_tombstone_stays_in_both_threads(self):
        with self.clock(NOON + timedelta(minutes=1)):
            service.unsend_message(self.alice, self.message)
        for viewer in (self.alice, self.bob):
            with self.subTest(viewer=viewer.username):
                items = service.thread_messages(
                    viewer, self.conversation, 1).items
                self.assertEqual(self.ids(items), [self.message.id])
                self.assertIsNotNone(items[0].deleted_at)
        row = service.list_conversations(self.bob, 1).items[0]
        self.assertEqual(row.last_message.id, self.message.id)
        self.assertIsNotNone(row.last_message.deleted_at)

    def test_an_unsend_still_works_after_the_follow_ends(self):
        self.bob.unfollow(self.alice)
        self.block(self.bob, self.alice)
        with self.clock(NOON + timedelta(minutes=1)):
            result = service.unsend_message(self.alice, self.message)
        self.assertIsNotNone(result.deleted_at)


class ClearConversationCase(DmCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.make_conversation(self.alice, self.bob)
        self.first = self.add_message(self.conversation, self.alice, 'one',
                                      at=NOON)
        self.second = self.add_message(self.conversation, self.bob, 'two',
                                       at=NOON + timedelta(minutes=1))

    def clear(self, user, at=NOON + timedelta(minutes=2)):
        with self.clock(at):
            service.clear_conversation(user, self.conversation)

    def thread(self, viewer):
        return self.ids(
            service.thread_messages(viewer, self.conversation, 1).items)

    def test_older_messages_disappear_for_the_one_who_cleared(self):
        self.clear(self.bob)
        self.assertEqual(self.thread(self.bob), [])
        row = db.session.get(ConversationParticipant,
                             (self.conversation.id, self.bob.id))
        self.assertEqual(row.cleared_at, NOON + timedelta(minutes=2))

    def test_the_other_participant_is_unaffected(self):
        self.clear(self.bob)
        self.assertEqual(self.thread(self.alice),
                         [self.second.id, self.first.id])
        row = db.session.get(ConversationParticipant,
                             (self.conversation.id, self.alice.id))
        self.assertIsNone(row.cleared_at)

    def test_a_message_sent_afterwards_appears_alone(self):
        self.clear(self.bob)
        sent = self.send(self.alice, self.conversation, 'three',
                         at=NOON + timedelta(minutes=3))
        self.assertEqual(self.thread(self.bob), [sent.id])
        self.assertEqual(self.thread(self.alice),
                         [sent.id, self.second.id, self.first.id])

    def test_the_conversation_leaves_the_list_until_something_new_arrives(
            self):
        self.clear(self.bob)
        self.assertEqual(service.list_conversations(self.bob, 1).items, [])
        self.assertEqual(
            len(service.list_conversations(self.alice, 1).items), 1)
        sent = self.send(self.alice, self.conversation, 'three',
                         at=NOON + timedelta(minutes=3))
        items = service.list_conversations(self.bob, 1).items
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].last_message.id, sent.id)

    def test_the_badge_is_refreshed_and_cleared_messages_stop_counting(self):
        self.assertEqual(self.alice.unread_message_count(), 1)
        self.clear(self.alice)
        self.assertEqual(self.badge(self.alice), [0])
        self.assertEqual(self.alice.unread_message_count(), 0)

    def test_clearing_again_moves_the_cut_forward(self):
        self.clear(self.bob, at=NOON + timedelta(minutes=2))
        sent = self.send(self.alice, self.conversation, 'three',
                         at=NOON + timedelta(minutes=3))
        self.clear(self.bob, at=NOON + timedelta(minutes=4))
        self.assertEqual(self.thread(self.bob), [])
        self.assertEqual(sent.body, 'three')

    def test_someone_outside_the_conversation_is_403_admin_included(self):
        for user in (self.carol, self.admin):
            with self.subTest(user=user.username):
                self.refused(403, service.clear_conversation, user,
                             self.conversation)
        self.assertEqual(self.thread(self.alice),
                         [self.second.id, self.first.id])


class ListConversationsCase(DmCase):
    def test_newest_last_message_first_with_the_last_message_and_other(self):
        with_bob = self.make_conversation(self.alice, self.bob)
        with_carol = self.make_conversation(self.alice, self.carol)
        with_erin = self.make_conversation(self.erin, self.alice)
        self.add_message(with_bob, self.bob, 'older',
                         at=NOON + timedelta(hours=1))
        newest = self.add_message(with_carol, self.alice, 'newest',
                                  at=NOON + timedelta(hours=3))
        self.add_message(with_erin, self.erin, 'middle',
                         at=NOON + timedelta(hours=2))
        page = service.list_conversations(self.alice, 1)
        self.assertEqual([row.other.username for row in page.items],
                         ['carol', 'erin', 'bob'])
        self.assertEqual(
            [row.conversation.id for row in page.items],
            [with_carol.id, with_erin.id, with_bob.id])
        self.assertEqual(page.items[0].last_message.id, newest.id)
        self.assertEqual(page.items[1].last_message.body, 'middle')

    def test_the_last_message_is_the_newest_one(self):
        conversation = self.make_conversation(self.alice, self.bob)
        self.add_message(conversation, self.bob, 'before',
                         at=NOON + timedelta(minutes=1))
        newest = self.add_message(conversation, self.bob, 'after',
                                  at=NOON + timedelta(minutes=2))
        row = service.list_conversations(self.alice, 1).items[0]
        self.assertEqual(row.last_message.id, newest.id)

    def test_a_tombstone_can_be_the_last_message(self):
        conversation = self.make_conversation(self.alice, self.bob)
        self.add_message(conversation, self.bob, 'kept', at=NOON)
        gone = self.add_message(
            conversation, self.bob, 'unsent', at=NOON + timedelta(minutes=1),
            deleted_at=NOON + timedelta(minutes=2), deleted_by_id=self.bob.id)
        row = service.list_conversations(self.alice, 1).items[0]
        self.assertEqual(row.last_message.id, gone.id)
        self.assertIsNotNone(row.last_message.deleted_at)

    def test_unread_count_follows_the_rule_of_the_user_count(self):
        conversation = self.make_conversation(self.alice, self.bob)
        other = self.make_conversation(self.alice, self.carol)
        self.add_message(conversation, self.bob, 'unseen 1', at=NOON)
        self.add_message(conversation, self.bob, 'unseen 2',
                         at=NOON + timedelta(minutes=1))
        self.add_message(conversation, self.bob, 'seen',
                         at=NOON + timedelta(minutes=2), seen_at=NOON)
        self.add_message(conversation, self.bob, 'unsent',
                         at=NOON + timedelta(minutes=3), deleted_at=NOON,
                         deleted_by_id=self.bob.id)
        self.add_message(conversation, self.alice, 'mine',
                         at=NOON + timedelta(minutes=4))
        self.add_message(other, self.carol, 'carol 1',
                         at=NOON + timedelta(minutes=5))
        rows = {row.other.username: row.unread_count
                for row in service.list_conversations(self.alice, 1).items}
        self.assertEqual(rows, {'bob': 2, 'carol': 1})
        self.assertEqual(sum(rows.values()),
                         self.alice.unread_message_count())

    def test_messages_before_a_clear_do_not_count_as_unread(self):
        conversation = self.make_conversation(self.alice, self.bob)
        self.add_message(conversation, self.bob, 'old', at=NOON)
        with self.clock(NOON + timedelta(minutes=1)):
            service.clear_conversation(self.alice, conversation)
        self.add_message(conversation, self.bob, 'new',
                         at=NOON + timedelta(minutes=2))
        row = service.list_conversations(self.alice, 1).items[0]
        self.assertEqual(row.unread_count, 1)
        self.assertEqual(self.alice.unread_message_count(), 1)

    def test_a_conversation_the_user_blocked_is_hidden_from_them_only(self):
        hidden = self.make_conversation(self.alice, self.bob)
        self.add_message(hidden, self.bob, 'hello', at=NOON)
        shown = self.make_conversation(self.alice, self.carol)
        self.add_message(shown, self.carol, 'hello', at=NOON)
        self.block(self.alice, self.bob)
        mine = service.list_conversations(self.alice, 1)
        self.assertEqual([row.conversation.id for row in mine.items],
                         [shown.id])
        self.assertEqual(mine.total, 1)
        theirs = service.list_conversations(self.bob, 1)
        self.assertEqual([row.conversation.id for row in theirs.items],
                         [hidden.id])

    def test_a_conversation_with_no_messages_is_not_listed(self):
        service.start_conversation(self.alice, self.bob)
        page = service.list_conversations(self.alice, 1)
        self.assertEqual((page.items, page.total), ([], 0))

    def test_an_empty_list_has_one_page(self):
        page = service.list_conversations(self.alice, 1)
        self.assertEqual(
            (page.items, page.page, page.per_page, page.total, page.pages,
             page.has_next, page.has_prev),
            ([], 1, 25, 0, 1, False, False))

    def test_conversations_of_other_users_are_not_listed(self):
        elsewhere = self.make_conversation(self.carol, self.bob)
        self.add_message(elsewhere, self.carol, 'not for alice')
        self.assertEqual(service.list_conversations(self.alice, 1).items, [])

    def test_paging_walks_the_list_newest_first(self):
        partners = (self.bob, self.carol, self.dave, self.erin, self.frank)
        for number, partner in enumerate(partners):
            conversation = self.make_conversation(self.alice, partner)
            self.add_message(conversation, partner, 'hi',
                             at=NOON + timedelta(minutes=number))
        first = service.list_conversations(self.alice, 1, per_page=2)
        second = service.list_conversations(self.alice, 2, per_page=2)
        third = service.list_conversations(self.alice, 3, per_page=2)
        beyond = service.list_conversations(self.alice, 4, per_page=2)
        self.assertEqual([row.other.username for row in first.items],
                         ['frank', 'erin'])
        self.assertEqual([row.other.username for row in second.items],
                         ['dave', 'carol'])
        self.assertEqual([row.other.username for row in third.items],
                         ['bob'])
        self.assertEqual(beyond.items, [])
        for page in (first, second, third, beyond):
            self.assertEqual((page.total, page.pages, page.per_page),
                             (5, 3, 2))
        self.assertEqual((first.has_prev, first.has_next), (False, True))
        self.assertEqual((second.has_prev, second.has_next), (True, True))
        self.assertEqual((third.has_prev, third.has_next), (True, False))
        self.assertEqual((beyond.page, beyond.has_next), (4, False))

    def test_the_default_page_holds_25_conversations(self):
        partners = self.make_friends(26)
        for number, partner in enumerate(partners):
            conversation = self.make_conversation(self.alice, partner)
            self.add_message(conversation, partner, 'hi',
                             at=NOON + timedelta(minutes=number))
        first = service.list_conversations(self.alice, 1)
        second = service.list_conversations(self.alice, 2)
        self.assertEqual(len(first.items), 25)
        self.assertEqual(len(second.items), 1)
        self.assertEqual(second.items[0].other.username, 'friend0')
        self.assertEqual((first.total, first.pages), (26, 2))


class ThreadMessagesCase(DmCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.make_conversation(self.alice, self.bob)

    def fill(self, count):
        messages = []
        for number in range(count):
            sender = self.alice if number % 2 == 0 else self.bob
            messages.append(DirectMessage(
                conversation_id=self.conversation.id, sender_id=sender.id,
                body=f'm{number}',
                created_at=NOON + timedelta(seconds=number)))
        db.session.add_all(messages)
        db.session.commit()
        return messages

    def test_the_newest_come_first_and_page_two_holds_the_51st(self):
        self.fill(51)
        first = service.thread_messages(self.alice, self.conversation, 1)
        second = service.thread_messages(self.alice, self.conversation, 2)
        self.assertEqual(len(first.items), 50)
        self.assertEqual(first.items[0].body, 'm50')
        self.assertEqual(first.items[-1].body, 'm1')
        self.assertEqual([m.body for m in second.items], ['m0'])
        self.assertEqual((first.total, first.pages, first.per_page),
                         (51, 2, 50))
        self.assertEqual((first.page, first.has_prev, first.has_next),
                         (1, False, True))
        self.assertEqual((second.page, second.has_prev, second.has_next),
                         (2, True, False))

    def test_the_page_size_can_be_changed(self):
        self.fill(5)
        page = service.thread_messages(self.bob, self.conversation, 2,
                                       per_page=2)
        self.assertEqual([m.body for m in page.items], ['m2', 'm1'])
        self.assertEqual((page.pages, page.has_next), (3, True))

    def test_a_page_past_the_end_is_empty(self):
        self.fill(3)
        page = service.thread_messages(self.alice, self.conversation, 9)
        self.assertEqual(page.items, [])
        self.assertFalse(page.has_next)

    def test_an_empty_thread_has_one_page(self):
        page = service.thread_messages(self.alice, self.conversation, 1)
        self.assertEqual((page.items, page.total, page.pages), ([], 0, 1))

    def test_messages_with_the_same_instant_keep_a_stable_order(self):
        for number in range(3):
            self.add_message(self.conversation, self.alice, f'm{number}',
                             at=NOON)
        page = service.thread_messages(self.alice, self.conversation, 1)
        self.assertEqual([m.body for m in page.items], ['m2', 'm1', 'm0'])

    def test_deleted_messages_stay_as_tombstones(self):
        self.add_message(self.conversation, self.alice, 'one', at=NOON)
        gone = self.add_message(
            self.conversation, self.bob, 'two', at=NOON + timedelta(seconds=1),
            deleted_at=NOON + timedelta(seconds=2), deleted_by_id=self.bob.id)
        page = service.thread_messages(self.alice, self.conversation, 1)
        self.assertEqual(page.items[0].id, gone.id)
        self.assertEqual(len(page.items), 2)

    def test_it_honors_the_viewers_clear_only(self):
        self.fill(4)
        with self.clock(NOON + timedelta(seconds=1, milliseconds=500)):
            service.clear_conversation(self.alice, self.conversation)
        mine = service.thread_messages(self.alice, self.conversation, 1)
        theirs = service.thread_messages(self.bob, self.conversation, 1)
        self.assertEqual([m.body for m in mine.items], ['m3', 'm2'])
        self.assertEqual(mine.total, 2)
        self.assertEqual(len(theirs.items), 4)

    def test_someone_outside_the_conversation_is_403_admin_included(self):
        self.fill(1)
        for user in (self.carol, self.admin):
            with self.subTest(user=user.username):
                self.refused(403, service.thread_messages, user,
                             self.conversation, 1)


class AccessCase(DmCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.make_conversation(self.alice, self.bob)
        self.message = self.add_message(self.conversation, self.alice, 'hi')

    def test_a_missing_conversation_is_404(self):
        self.refused(404, service.get_conversation_for, self.alice, 9999)

    def test_a_participant_gets_the_conversation(self):
        for viewer in (self.alice, self.bob):
            with self.subTest(viewer=viewer.username):
                found = service.get_conversation_for(
                    viewer, self.conversation.id)
                self.assertEqual(found.id, self.conversation.id)

    def test_someone_outside_is_403_admin_included(self):
        for viewer in (self.carol, self.dave, self.admin):
            with self.subTest(viewer=viewer.username):
                self.refused(403, service.get_conversation_for, viewer,
                             self.conversation.id)

    def test_the_blocker_gets_404_and_the_blocked_user_still_gets_it(self):
        self.block(self.alice, self.bob)
        self.refused(404, service.get_conversation_for, self.alice,
                     self.conversation.id)
        found = service.get_conversation_for(self.bob, self.conversation.id)
        self.assertEqual(found.id, self.conversation.id)

    def test_a_block_by_someone_else_changes_nothing(self):
        self.block(self.carol, self.alice)
        found = service.get_conversation_for(self.alice,
                                             self.conversation.id)
        self.assertEqual(found.id, self.conversation.id)

    def test_the_not_found_text_does_not_depend_on_why(self):
        self.block(self.alice, self.bob)
        missing = self.refused(404, service.get_conversation_for,
                               self.alice, 9999)
        blocked = self.refused(404, service.get_conversation_for,
                               self.alice, self.conversation.id)
        self.assertEqual(self.text(missing), self.text(blocked))

    def test_a_missing_message_is_404(self):
        self.refused(404, service.get_message_for, self.alice, 9999)

    def test_a_participant_gets_the_message(self):
        for viewer in (self.alice, self.bob):
            with self.subTest(viewer=viewer.username):
                found = service.get_message_for(viewer, self.message.id)
                self.assertEqual(found.id, self.message.id)

    def test_a_message_is_403_for_someone_outside_admin_included(self):
        for viewer in (self.carol, self.dave, self.admin):
            with self.subTest(viewer=viewer.username):
                self.refused(403, service.get_message_for, viewer,
                             self.message.id)

    def test_a_message_is_404_for_the_blocker_not_the_blocked_user(self):
        self.block(self.bob, self.alice)
        self.refused(404, service.get_message_for, self.bob,
                     self.message.id)
        found = service.get_message_for(self.alice, self.message.id)
        self.assertEqual(found.id, self.message.id)

    def test_a_deleted_message_can_still_be_fetched(self):
        gone = self.add_message(
            self.conversation, self.alice, 'unsent', deleted_at=NOON,
            deleted_by_id=self.alice.id)
        self.assertEqual(
            service.get_message_for(self.bob, gone.id).id, gone.id)


class SourceCase(unittest.TestCase):
    def test_the_service_never_reaches_for_the_request(self):
        tree = ast.parse(inspect.getsource(service))
        imported = {alias.name for node in ast.walk(tree)
                    if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in node.names}
        self.assertFalse(
            imported & {'request', 'current_user', 'url_for', 'current_app'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
