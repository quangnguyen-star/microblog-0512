#!/usr/bin/env python
from datetime import datetime, timedelta
import threading
import unittest
from unittest import mock
from flask import has_app_context
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from app import create_app, db
from app.events import jobs
from app.messaging import retention, rules
from app.models import (
    Conversation, ConversationParticipant, DirectMessage, DirectMessageImage,
    MessageDecision, MessageReport, User)
from app.moderation import sweep, utcnow
from config import Config

NOW = datetime(2026, 3, 10, 12, 0, 0)
ZEROS = {'messages': 0, 'images': 0, 'conversations': 0}
AGE = timedelta(days=30)
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
MICROSECOND = timedelta(microseconds=1)
LONG_AGO = NOW - timedelta(days=120)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class PurgeCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        self.dave = self.add_user('dave')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email=f'{username}@example.com')
        db.session.add(user)
        db.session.commit()
        return user

    def add_conversation(self, a=None, b=None, cleared_a=None,
                         cleared_b=None, last_message_at=None):
        """A conversation between two users; `cleared_a` and `cleared_b` are
        when each side cleared it. Returns its id."""
        a = a or self.alice
        b = b or self.bob
        low, high = Conversation.pair_ids(a.id, b.id)
        conversation = Conversation(user_low_id=low, user_high_id=high,
                                    created_by_id=a.id,
                                    last_message_at=last_message_at)
        conversation.participants.append(
            ConversationParticipant(user_id=a.id, cleared_at=cleared_a))
        conversation.participants.append(
            ConversationParticipant(user_id=b.id, cleared_at=cleared_b))
        db.session.add(conversation)
        db.session.commit()
        return conversation.id

    def add_message(self, conversation_id, sender=None, created_at=LONG_AGO,
                    deleted_at=None, image=False, **fields):
        message = DirectMessage(
            conversation_id=conversation_id,
            sender_id=(sender or self.alice).id, body='hello',
            created_at=created_at, deleted_at=deleted_at, **fields)
        if image:
            message.image = DirectMessageImage(
                mime='image/png', width=1, height=1, data=b'png')
        db.session.add(message)
        db.session.commit()
        return message.id

    def add_report(self, message_id, status='open', reporter=None):
        report = MessageReport(
            message_id=message_id, reporter_id=(reporter or self.bob).id,
            reason='spam', status=status)
        db.session.add(report)
        db.session.commit()
        return report.id

    def add_decision(self, message_id):
        decision = MessageDecision(
            message_id=message_id, moderator_id=self.carol.id,
            action='remove')
        db.session.add(decision)
        db.session.commit()
        return decision.id

    def ids(self, column):
        return set(db.session.scalars(sa.select(column)))

    def wipe(self):
        """Empty the direct message tables between the rounds of a
        subtest."""
        for model in (MessageDecision, MessageReport, DirectMessageImage,
                      DirectMessage, ConversationParticipant, Conversation):
            db.session.execute(sa.delete(model))
        db.session.commit()

    def purge(self, now=NOW):
        return retention.purge_messages(now)


class UnsentTests(PurgeCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.add_conversation()

    def test_the_age_limit_is_thirty_days(self):
        self.assertEqual(rules.PURGE_AGE_DAYS, 30)

    def test_a_deleted_message_is_purged_only_after_more_than_thirty_days(
            self):
        exact = self.add_message(self.conversation, deleted_at=NOW - AGE)
        under = self.add_message(self.conversation,
                                 deleted_at=NOW - AGE + SECOND)
        self.add_message(self.conversation, deleted_at=NOW - AGE - SECOND)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(self.ids(DirectMessage.id), {exact, under})

    def test_one_microsecond_past_the_limit_is_enough(self):
        exact = self.add_message(self.conversation, deleted_at=NOW - AGE)
        self.add_message(self.conversation,
                         deleted_at=NOW - AGE - MICROSECOND)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(self.ids(DirectMessage.id), {exact})

    def test_a_message_nobody_deleted_is_never_purged(self):
        kept = self.add_message(self.conversation,
                                created_at=NOW - 10 * AGE)
        self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(DirectMessage.id), {kept})

    def test_a_message_an_admin_removed_goes_the_same_way(self):
        self.add_message(
            self.conversation, deleted_at=NOW - AGE - DAY,
            deleted_by_id=self.carol.id)
        recent = self.add_message(
            self.conversation, deleted_at=NOW - DAY,
            deleted_by_id=self.carol.id)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(self.ids(DirectMessage.id), {recent})

    def test_the_limit_counts_from_the_deletion_not_from_the_send(self):
        old_send = self.add_message(
            self.conversation, created_at=NOW - 10 * AGE,
            deleted_at=NOW - DAY)
        self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(DirectMessage.id), {old_send})


class ClearedTests(PurgeCase):
    """Case (b): both sides cleared the conversation. A message created after
    both clears keeps each conversation here from being emptied."""

    def conversation_with_keeper(self, cleared_a, cleared_b):
        conversation = self.add_conversation(
            cleared_a=cleared_a, cleared_b=cleared_b)
        keeper = self.add_message(conversation, created_at=NOW - DAY)
        return conversation, keeper

    def test_both_clears_older_than_the_limit_purge_the_message(self):
        conversation, keeper = self.conversation_with_keeper(
            NOW - 3 * AGE, NOW - 2 * AGE)
        self.add_message(conversation, created_at=NOW - 4 * AGE)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(self.ids(DirectMessage.id), {keeper})

    def test_the_later_clear_is_judged_against_exactly_thirty_days(self):
        for later, purged in ((NOW - AGE, False),
                              (NOW - AGE + SECOND, False),
                              (NOW - AGE - SECOND, True),
                              (NOW - AGE - MICROSECOND, True)):
            with self.subTest(later=later):
                self.wipe()
                conversation, keeper = self.conversation_with_keeper(
                    NOW - 3 * AGE, later)
                message = self.add_message(
                    conversation, created_at=NOW - 4 * AGE)
                self.assertEqual(self.purge(), {
                    **ZEROS, 'messages': 1 if purged else 0})
                expected = {keeper} if purged else {keeper, message}
                self.assertEqual(
                    set(db.session.scalars(sa.select(DirectMessage.id).where(
                        DirectMessage.conversation_id == conversation))),
                    expected)

    def test_the_later_of_the_two_clears_counts_whichever_side_it_is(self):
        cases = ((NOW - 2 * AGE, NOW - AGE + DAY, False),
                 (NOW - AGE + DAY, NOW - 2 * AGE, False),
                 (NOW - 2 * AGE, NOW - AGE - DAY, True),
                 (NOW - AGE - DAY, NOW - 2 * AGE, True))
        for cleared_a, cleared_b, purged in cases:
            with self.subTest(a=cleared_a, b=cleared_b):
                self.wipe()
                conversation, keeper = self.conversation_with_keeper(
                    cleared_a, cleared_b)
                message = self.add_message(
                    conversation, created_at=NOW - 4 * AGE)
                self.assertEqual(self.purge(), {
                    **ZEROS, 'messages': 1 if purged else 0})
                self.assertEqual(
                    message in self.ids(DirectMessage.id), not purged)
                self.assertIn(keeper, self.ids(DirectMessage.id))

    def test_one_side_clearing_is_not_enough(self):
        for cleared_a, cleared_b in ((NOW - 10 * AGE, None),
                                     (None, NOW - 10 * AGE)):
            with self.subTest(a=cleared_a, b=cleared_b):
                self.wipe()
                conversation = self.add_conversation(
                    cleared_a=cleared_a, cleared_b=cleared_b)
                message = self.add_message(conversation)
                self.assertEqual(self.purge(), ZEROS)
                self.assertIn(message, self.ids(DirectMessage.id))

    def test_a_clear_before_the_message_was_created_does_not_count(self):
        conversation = self.add_conversation(
            cleared_a=NOW - 3 * AGE, cleared_b=NOW - 2 * AGE)
        after_one_clear = self.add_message(
            conversation, created_at=NOW - 3 * AGE + SECOND)
        self.add_message(conversation, created_at=NOW - 4 * AGE)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(self.ids(DirectMessage.id), {after_one_clear})

    def test_a_clear_at_the_same_instant_as_the_send_counts(self):
        sent = NOW - 4 * AGE
        conversation = self.add_conversation(
            cleared_a=sent, cleared_b=NOW - 2 * AGE)
        self.add_message(conversation, created_at=sent)
        just_after = self.add_message(
            conversation, created_at=sent + MICROSECOND)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(self.ids(DirectMessage.id), {just_after})

    def test_a_missing_participant_row_means_not_cleared_by_both(self):
        conversation = self.add_conversation(
            cleared_a=NOW - 3 * AGE, cleared_b=NOW - 3 * AGE)
        message = self.add_message(conversation)
        db.session.execute(sa.delete(ConversationParticipant).where(
            ConversationParticipant.conversation_id == conversation,
            ConversationParticipant.user_id == self.bob.id))
        db.session.commit()
        self.assertEqual(self.purge(), ZEROS)
        self.assertIn(message, self.ids(DirectMessage.id))


class ReportTests(PurgeCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.add_conversation()

    def test_a_message_with_an_open_report_is_kept(self):
        unsent = self.add_message(self.conversation,
                                  deleted_at=NOW - 2 * AGE)
        cleared = self.add_conversation(
            self.carol, self.dave, NOW - 3 * AGE, NOW - 2 * AGE)
        cleared_message = self.add_message(cleared, self.carol)
        reports = [self.add_report(unsent),
                   self.add_report(cleared_message, reporter=self.dave)]
        self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(DirectMessage.id),
                         {unsent, cleared_message})
        self.assertEqual(self.ids(MessageReport.id), set(reports))
        self.assertEqual(self.ids(Conversation.id),
                         {self.conversation, cleared})

    def test_a_decided_report_lets_the_message_go_and_keeps_its_rows(self):
        message = self.add_message(self.conversation,
                                   deleted_at=NOW - 2 * AGE, image=True)
        report = self.add_report(message, status='decided')
        decision = self.add_decision(message)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1, 'images': 1})
        self.assertEqual(self.ids(DirectMessage.id), set())
        self.assertEqual(self.ids(MessageReport.id), {report})
        self.assertEqual(self.ids(MessageDecision.id), {decision})
        self.assertIsNone(db.session.get(MessageReport, report).message_id)
        self.assertEqual(db.session.get(MessageReport, report).status,
                         'decided')
        self.assertIsNone(db.session.get(MessageDecision, decision).message_id)

    def test_every_closed_report_and_decision_of_the_message_is_unlinked(self):
        message = self.add_message(self.conversation,
                                   deleted_at=NOW - 2 * AGE)
        reports = [self.add_report(message, 'decided', self.bob),
                   self.add_report(message, 'dismissed', self.carol)]
        decisions = [self.add_decision(message), self.add_decision(message)]
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(self.ids(MessageReport.id), set(reports))
        self.assertEqual(self.ids(MessageDecision.id), set(decisions))
        self.assertEqual(
            set(db.session.scalars(sa.select(MessageReport.message_id))),
            {None})
        self.assertEqual(
            set(db.session.scalars(sa.select(MessageDecision.message_id))),
            {None})

    def test_one_open_report_keeps_the_message_and_every_link(self):
        message = self.add_message(self.conversation,
                                   deleted_at=NOW - 2 * AGE)
        closed = self.add_report(message, 'decided', self.bob)
        self.add_report(message, 'open', self.carol)
        decision = self.add_decision(message)
        self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(DirectMessage.id), {message})
        self.assertEqual(db.session.get(MessageReport, closed).message_id,
                         message)
        self.assertEqual(db.session.get(MessageDecision, decision).message_id,
                         message)

    def test_the_message_goes_once_its_report_is_decided(self):
        message = self.add_message(self.conversation,
                                   deleted_at=NOW - 2 * AGE)
        report = self.add_report(message)
        self.assertEqual(self.purge(), ZEROS)
        db.session.execute(sa.update(MessageReport).where(
            MessageReport.id == report).values(status='decided'))
        db.session.commit()
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertIsNone(db.session.get(MessageReport, report).message_id)

    def test_reports_and_decisions_of_other_messages_are_not_touched(self):
        gone = self.add_message(self.conversation, deleted_at=NOW - 2 * AGE)
        kept = self.add_message(self.conversation, deleted_at=NOW - DAY)
        gone_report = self.add_report(gone, 'decided', self.bob)
        kept_report = self.add_report(kept, 'decided', self.carol)
        kept_decision = self.add_decision(kept)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertIsNone(
            db.session.get(MessageReport, gone_report).message_id)
        self.assertEqual(db.session.get(MessageReport, kept_report).message_id,
                         kept)
        self.assertEqual(db.session.get(MessageDecision, kept_decision)
                         .message_id, kept)


class ImageTests(PurgeCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.add_conversation()

    def test_the_image_row_goes_with_its_message(self):
        gone = self.add_message(self.conversation, deleted_at=NOW - 2 * AGE,
                                image=True)
        kept = self.add_message(self.conversation, deleted_at=NOW - DAY,
                                image=True)
        self.add_message(self.conversation, deleted_at=NOW - 2 * AGE)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 2, 'images': 1})
        self.assertEqual(self.ids(DirectMessageImage.message_id), {kept})
        self.assertNotIn(gone, self.ids(DirectMessageImage.message_id))

    def test_a_kept_message_keeps_its_image(self):
        kept = self.add_message(self.conversation, deleted_at=NOW - AGE,
                                image=True)
        self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(DirectMessageImage.message_id), {kept})


class ConversationTests(PurgeCase):
    def test_an_emptied_conversation_both_sides_cleared_is_deleted(self):
        conversation = self.add_conversation(
            cleared_a=NOW - 3 * AGE, cleared_b=NOW - 2 * AGE)
        self.add_message(conversation, created_at=NOW - 4 * AGE)
        self.add_message(conversation, created_at=NOW - 5 * AGE,
                         image=True)
        self.assertEqual(self.purge(), {
            'messages': 2, 'images': 1, 'conversations': 1})
        self.assertEqual(self.ids(Conversation.id), set())
        self.assertEqual(
            self.ids(ConversationParticipant.conversation_id), set())

    def test_a_cleared_conversation_with_no_messages_is_deleted_at_once(self):
        conversation = self.add_conversation(
            cleared_a=NOW - DAY, cleared_b=NOW - SECOND)
        self.assertEqual(self.purge(), {**ZEROS, 'conversations': 1})
        self.assertNotIn(conversation, self.ids(Conversation.id))
        self.assertEqual(
            self.ids(ConversationParticipant.conversation_id), set())

    def test_the_deleted_conversation_is_gone_and_a_second_run_does_nothing(
            self):
        gone = self.add_conversation(
            cleared_a=NOW - 3 * AGE, cleared_b=NOW - 2 * AGE)
        self.add_message(gone, created_at=NOW - 4 * AGE)
        kept = self.add_conversation(self.alice, self.carol)
        self.assertEqual(self.purge(), {
            'messages': 1, 'images': 0, 'conversations': 1})
        self.assertEqual(self.ids(Conversation.id), {kept})
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Conversation)
            .where(Conversation.id == gone)), 0)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(ConversationParticipant)
            .where(ConversationParticipant.conversation_id == gone)), 0)
        self.assertEqual(self.purge(), ZEROS)
        with mock.patch.object(retention, 'abandoned_conversation_ids',
                               return_value=[gone, kept]):
            self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(Conversation.id), {kept})
        self.assertEqual(
            self.ids(ConversationParticipant.conversation_id), {kept})

    def test_the_other_conversations_are_kept(self):
        still_has_a_message = self.add_conversation(
            self.alice, self.bob, NOW - 3 * AGE, NOW - 2 * AGE)
        self.add_message(still_has_a_message, created_at=NOW - 4 * AGE)
        self.add_message(still_has_a_message, created_at=NOW - DAY)
        one_side_cleared = self.add_conversation(
            self.alice, self.carol, cleared_a=NOW - 3 * AGE)
        self.add_message(one_side_cleared, deleted_at=NOW - 2 * AGE)
        other_side_cleared = self.add_conversation(
            self.bob, self.carol, cleared_b=NOW - 3 * AGE)
        never_cleared_empty = self.add_conversation(self.alice, self.dave)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 2})
        self.assertEqual(self.ids(Conversation.id), {
            still_has_a_message, one_side_cleared, other_side_cleared,
            never_cleared_empty})
        self.assertEqual(
            self.ids(ConversationParticipant.conversation_id),
            {still_has_a_message, one_side_cleared, other_side_cleared,
             never_cleared_empty})
        self.assertEqual(len(db.session.scalars(
            sa.select(ConversationParticipant)).all()), 8)

    def test_a_deletion_leaves_the_neighbours_participants_alone(self):
        self.add_conversation(self.alice, self.bob, NOW - DAY, NOW - DAY)
        kept = self.add_conversation(
            self.alice, self.carol, NOW - DAY, NOW - DAY)
        self.add_message(kept, created_at=NOW - SECOND)
        self.assertEqual(self.purge(), {**ZEROS, 'conversations': 1})
        self.assertEqual(self.ids(Conversation.id), {kept})
        self.assertEqual(
            self.ids(ConversationParticipant.conversation_id), {kept})


class LastMessageTests(PurgeCase):
    def test_last_message_at_moves_to_the_newest_message_left(self):
        older = NOW - 50 * DAY
        newer = NOW - 40 * DAY
        conversation = self.add_conversation(last_message_at=newer)
        self.add_message(conversation, created_at=older)
        self.add_message(conversation, created_at=newer,
                         deleted_at=NOW - AGE - DAY)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(
            db.session.get(Conversation, conversation).last_message_at,
            older)

    def test_it_is_left_alone_when_the_newest_message_stays(self):
        older = NOW - 50 * DAY
        newer = NOW - 40 * DAY
        conversation = self.add_conversation(last_message_at=newer)
        self.add_message(conversation, created_at=older,
                         deleted_at=NOW - AGE - DAY)
        self.add_message(conversation, created_at=newer)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1})
        self.assertEqual(
            db.session.get(Conversation, conversation).last_message_at,
            newer)

    def test_it_is_cleared_when_no_message_is_left_in_a_kept_conversation(
            self):
        newest = NOW - 40 * DAY
        conversation = self.add_conversation(last_message_at=newest)
        self.add_message(conversation, created_at=NOW - 50 * DAY,
                         deleted_at=NOW - AGE - DAY)
        self.add_message(conversation, created_at=newest,
                         deleted_at=NOW - AGE - DAY)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 2})
        self.assertEqual(self.ids(Conversation.id), {conversation})
        self.assertIsNone(
            db.session.get(Conversation, conversation).last_message_at)

    def test_a_conversation_the_purge_did_not_touch_keeps_its_value(self):
        stamp = NOW - 3 * DAY
        untouched = self.add_conversation(
            self.carol, self.dave, last_message_at=stamp)
        self.add_message(untouched, self.carol, created_at=NOW - 10 * DAY)
        self.add_conversation(last_message_at=NOW - 60 * DAY)
        self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(
            db.session.get(Conversation, untouched).last_message_at, stamp)

    def test_every_conversation_that_lost_its_newest_is_refreshed(self):
        first = self.add_conversation(
            self.alice, self.bob, last_message_at=NOW - 40 * DAY)
        self.add_message(first, created_at=NOW - 50 * DAY)
        self.add_message(first, created_at=NOW - 40 * DAY,
                         deleted_at=NOW - AGE - DAY)
        second = self.add_conversation(
            self.alice, self.carol, last_message_at=NOW - 41 * DAY)
        self.add_message(second, self.carol, created_at=NOW - 60 * DAY)
        self.add_message(second, self.carol, created_at=NOW - 41 * DAY,
                         deleted_at=NOW - AGE - DAY)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 2})
        self.assertEqual(
            db.session.get(Conversation, first).last_message_at,
            NOW - 50 * DAY)
        self.assertEqual(
            db.session.get(Conversation, second).last_message_at,
            NOW - 60 * DAY)


class UnrelatedTests(PurgeCase):
    def snapshot(self):
        return (
            db.session.execute(sa.select(
                DirectMessage.id, DirectMessage.conversation_id,
                DirectMessage.created_at, DirectMessage.deleted_at
            ).order_by(DirectMessage.id)).all(),
            db.session.execute(sa.select(
                Conversation.id, Conversation.last_message_at
            ).order_by(Conversation.id)).all(),
            db.session.execute(sa.select(
                ConversationParticipant.conversation_id,
                ConversationParticipant.user_id,
                ConversationParticipant.cleared_at
            ).order_by(ConversationParticipant.conversation_id,
                       ConversationParticipant.user_id)).all(),
            self.ids(DirectMessageImage.message_id),
            db.session.execute(sa.select(
                MessageReport.id, MessageReport.message_id,
                MessageReport.status).order_by(MessageReport.id)).all())

    def test_messages_nobody_is_done_with_are_never_touched(self):
        live = self.add_conversation(
            self.carol, self.dave, last_message_at=NOW - DAY)
        self.add_message(live, self.carol, created_at=NOW - DAY, image=True)
        self.add_message(live, self.dave, created_at=NOW - 40 * DAY,
                         deleted_at=NOW - AGE + SECOND)
        one_clear = self.add_conversation(
            self.alice, self.carol, cleared_a=NOW - 100 * DAY,
            last_message_at=NOW - 90 * DAY)
        self.add_message(one_clear, self.carol, created_at=NOW - 90 * DAY)
        reported = self.add_message(live, self.dave, created_at=NOW - 2 * DAY)
        self.add_report(reported, 'open', self.carol)
        before = self.snapshot()
        self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.snapshot(), before)

    def test_a_purge_elsewhere_leaves_these_rows_as_they_were(self):
        busy = self.add_conversation(self.carol, self.dave)
        keep = [self.add_message(busy, self.carol, created_at=NOW - DAY),
                self.add_message(busy, self.dave, created_at=NOW - 2 * DAY,
                                 deleted_at=NOW - DAY, image=True)]
        old = self.add_conversation()
        self.add_message(old, deleted_at=NOW - 2 * AGE, image=True)
        self.assertEqual(self.purge(), {**ZEROS, 'messages': 1, 'images': 1})
        self.assertEqual(self.ids(DirectMessage.id), set(keep))
        self.assertEqual(self.ids(DirectMessageImage.message_id), {keep[1]})
        self.assertEqual(self.ids(Conversation.id), {busy, old})


class OneRunTests(PurgeCase):
    def populate(self):
        """Two purgeable messages with one image, one empty conversation both
        sides cleared, and one conversation that loses its newest message."""
        emptied = self.add_conversation(
            cleared_a=NOW - 3 * AGE, cleared_b=NOW - 2 * AGE)
        self.add_message(emptied, created_at=NOW - 4 * AGE, image=True)
        trimmed = self.add_conversation(
            self.alice, self.carol, last_message_at=NOW - 40 * DAY)
        self.add_message(trimmed, self.carol, created_at=NOW - 50 * DAY)
        self.add_message(trimmed, self.carol, created_at=NOW - 40 * DAY,
                         deleted_at=NOW - 2 * AGE)
        return emptied, trimmed

    def test_a_second_run_changes_nothing(self):
        emptied, trimmed = self.populate()
        self.assertEqual(self.purge(), {
            'messages': 2, 'images': 1, 'conversations': 1})
        left = (self.ids(DirectMessage.id), self.ids(Conversation.id),
                db.session.get(Conversation, trimmed).last_message_at)
        self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.purge(NOW + 10 * AGE), ZEROS)
        self.assertEqual(
            (self.ids(DirectMessage.id), self.ids(Conversation.id),
             db.session.get(Conversation, trimmed).last_message_at), left)
        self.assertNotIn(emptied, self.ids(Conversation.id))

    def test_a_run_on_stale_leads_does_nothing_and_raises_nothing(self):
        self.populate()
        stale_messages = retention.purgeable_messages(NOW)
        stale_conversations = retention.abandoned_conversation_ids()
        self.assertEqual(len(stale_messages), 2)
        self.assertEqual(len(stale_conversations), 0)
        self.assertEqual(self.purge(), {
            'messages': 2, 'images': 1, 'conversations': 1})
        with mock.patch.object(retention, 'purgeable_messages',
                               return_value=stale_messages), \
                mock.patch.object(
                    retention, 'abandoned_conversation_ids',
                    return_value=sorted(self.ids(Conversation.id) | {99})):
            self.assertEqual(self.purge(), ZEROS)

    def test_a_message_that_gained_an_open_report_since_the_read_stays(self):
        conversation = self.add_conversation()
        message = self.add_message(conversation, deleted_at=NOW - 2 * AGE,
                                   image=True)
        stale = retention.purgeable_messages(NOW)
        self.assertEqual([tuple(row) for row in stale],
                         [(message, conversation)])
        report = self.add_report(message, 'open')
        decision = self.add_decision(message)
        with mock.patch.object(retention, 'purgeable_messages',
                               return_value=stale):
            self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(DirectMessage.id), {message})
        self.assertEqual(self.ids(DirectMessageImage.message_id), {message})
        self.assertEqual(db.session.get(MessageReport, report).message_id,
                         message)
        self.assertEqual(db.session.get(MessageDecision, decision).message_id,
                         message)

    def test_a_conversation_that_got_a_message_since_the_read_stays(self):
        conversation = self.add_conversation(
            cleared_a=NOW - DAY, cleared_b=NOW - DAY)
        stale = retention.abandoned_conversation_ids()
        self.assertEqual(stale, [conversation])
        self.add_message(conversation, created_at=NOW - SECOND)
        with mock.patch.object(retention, 'abandoned_conversation_ids',
                               return_value=stale):
            self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(Conversation.id), {conversation})
        self.assertEqual(
            self.ids(ConversationParticipant.conversation_id),
            {conversation})

    def test_a_conversation_cleared_again_since_the_read_keeps_its_message(
            self):
        conversation = self.add_conversation(
            cleared_a=NOW - 3 * AGE, cleared_b=NOW - 2 * AGE)
        message = self.add_message(conversation, image=True)
        report = self.add_report(message, 'decided')
        decision = self.add_decision(message)
        stale = retention.purgeable_messages(NOW)
        self.assertEqual([tuple(row) for row in stale],
                         [(message, conversation)])
        db.session.execute(sa.update(ConversationParticipant).where(
            ConversationParticipant.conversation_id == conversation,
            ConversationParticipant.user_id == self.bob.id
        ).values(cleared_at=NOW - DAY))
        db.session.commit()
        with mock.patch.object(retention, 'purgeable_messages',
                               return_value=stale):
            self.assertEqual(self.purge(), ZEROS)
        self.assertEqual(self.ids(DirectMessage.id), {message})
        self.assertEqual(self.ids(DirectMessageImage.message_id), {message})
        self.assertEqual(db.session.get(MessageReport, report).message_id,
                         message)
        self.assertEqual(db.session.get(MessageDecision, decision).message_id,
                         message)
        self.assertEqual(self.ids(Conversation.id), {conversation})
        self.assertEqual(
            self.ids(ConversationParticipant.user_id),
            {self.alice.id, self.bob.id})

    def test_a_message_deleted_by_another_run_is_not_counted_again(self):
        conversation = self.add_conversation()
        message = self.add_message(conversation, deleted_at=NOW - 2 * AGE)
        stale = retention.purgeable_messages(NOW)
        db.session.execute(sa.delete(DirectMessage).where(
            DirectMessage.id == message))
        db.session.commit()
        with mock.patch.object(retention, 'purgeable_messages',
                               return_value=stale):
            self.assertEqual(self.purge(), ZEROS)

    def test_the_run_commits_once_at_the_end(self):
        self.populate()
        with mock.patch.object(db.session, 'commit',
                               wraps=db.session.commit) as commit:
            self.assertEqual(self.purge(), {
                'messages': 2, 'images': 1, 'conversations': 1})
        commit.assert_called_once_with()

    def test_a_failed_run_changes_nothing(self):
        _, trimmed = self.populate()
        before = (self.ids(DirectMessage.id), self.ids(Conversation.id),
                  self.ids(DirectMessageImage.message_id))
        with mock.patch.object(retention, 'delete_abandoned',
                               side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.purge()
        self.assertEqual(
            (self.ids(DirectMessage.id), self.ids(Conversation.id),
             self.ids(DirectMessageImage.message_id)), before)
        self.assertEqual(
            db.session.get(Conversation, trimmed).last_message_at,
            NOW - 40 * DAY)
        self.assertEqual(self.purge(), {
            'messages': 2, 'images': 1, 'conversations': 1})

    def test_now_defaults_to_the_current_time(self):
        now = utcnow()
        conversation = self.add_conversation()
        self.add_message(
            conversation, deleted_at=now - AGE - timedelta(minutes=1))
        kept = self.add_message(
            conversation, deleted_at=now - AGE + timedelta(minutes=1))
        self.assertEqual(retention.purge_messages(), {**ZEROS, 'messages': 1})
        self.assertEqual(self.ids(DirectMessage.id), {kept})

    def test_more_rows_than_one_batch_are_all_purged(self):
        conversations = [
            self.add_conversation(
                self.alice, user, cleared_a=NOW - 3 * AGE,
                cleared_b=NOW - 2 * AGE)
            for user in (self.bob, self.carol, self.dave)]
        for conversation in conversations:
            for _ in range(3):
                self.add_message(conversation, image=True,
                                 created_at=NOW - 4 * AGE)
        with mock.patch.object(retention, 'BATCH', 2):
            self.assertEqual(self.purge(), {
                'messages': 9, 'images': 9, 'conversations': 3})
        self.assertEqual(self.ids(DirectMessage.id), set())
        self.assertEqual(self.ids(Conversation.id), set())
        self.assertEqual(
            self.ids(ConversationParticipant.conversation_id), set())


class LockOrderTests(PurgeCase):
    def test_conversations_then_participants_then_messages_lowest_id_first(
            self):
        first = self.add_conversation(self.alice, self.bob)
        second = self.add_conversation(self.alice, self.carol)
        third = self.add_conversation(self.alice, self.dave)
        abandoned = self.add_conversation(
            self.bob, self.carol, NOW - DAY, NOW - DAY)
        for conversation in (third, first, second, third, first):
            self.add_message(conversation, deleted_at=NOW - 2 * AGE)
        order = []
        arguments = {}
        results = {}
        real = {name: getattr(retention, name) for name in (
            'lock_conversations', 'participant_lock', 'lock_messages')}

        def spy(name):
            def record(ids):
                order.append(name)
                arguments[name] = list(ids)
                results[name] = real[name](ids)
                return results[name]
            return record

        with mock.patch.object(
                retention, 'lock_conversations',
                side_effect=spy('lock_conversations')), \
                mock.patch.object(
                    retention, 'participant_lock',
                    side_effect=spy('participant_lock')), \
                mock.patch.object(
                    retention, 'lock_messages',
                    side_effect=spy('lock_messages')):
            self.assertEqual(self.purge(), {
                **ZEROS, 'messages': 5, 'conversations': 1})
        self.assertEqual(order, ['lock_conversations', 'participant_lock',
                                 'lock_messages'])
        every = sorted({first, second, third, abandoned})
        self.assertEqual(results['lock_conversations'], every)
        self.assertEqual(arguments['participant_lock'], every)
        self.assertEqual(results['lock_messages'],
                         sorted(results['lock_messages']))
        self.assertEqual(len(results['lock_messages']), 5)

    def test_the_participant_lock_is_for_update_in_key_order(self):
        sql = str(retention.participant_lock([3, 1, 2]).compile(
            dialect=postgresql.dialect()))
        self.assertIn('FROM conversation_participant', sql)
        self.assertIn('ORDER BY conversation_participant.conversation_id, '
                      'conversation_participant.user_id', sql)
        self.assertTrue(sql.rstrip().endswith('FOR UPDATE'), sql)

    def test_the_other_locks_are_for_update_too(self):
        with mock.patch.object(db.session, 'scalars',
                               wraps=db.session.scalars) as scalars:
            retention.lock_conversations({1, 2})
            retention.lock_messages([1, 2])
        statements = [str(call.args[0].compile(dialect=postgresql.dialect()))
                      for call in scalars.call_args_list]
        self.assertEqual(len(statements), 2)
        for sql in statements:
            self.assertTrue(sql.rstrip().endswith('FOR UPDATE'), sql)
            self.assertIn('ORDER BY', sql)

    def test_nothing_is_changed_before_the_locks_are_taken(self):
        conversation = self.add_conversation()
        self.add_message(conversation, deleted_at=NOW - 2 * AGE)
        seen = []

        def lock_then_look(ids):
            seen.append(self.ids(DirectMessage.id))
            return list(ids)

        with mock.patch.object(retention, 'lock_conversations',
                               side_effect=lock_then_look):
            self.purge()
        self.assertEqual(len(seen[0]), 1)


class CommandTests(PurgeCase):
    def test_the_command_runs_the_purge_and_prints_the_counts(self):
        now = utcnow()
        conversation = self.add_conversation(
            cleared_a=now - 35 * DAY, cleared_b=now - 32 * DAY)
        self.add_message(conversation, deleted_at=now - 31 * DAY, image=True)
        self.add_message(conversation, created_at=now - 60 * DAY)
        live = self.add_conversation(self.carol, self.dave)
        kept = self.add_message(live, self.carol, created_at=now - DAY)
        runner = self.app.test_cli_runner()
        first = runner.invoke(args=['purge-messages'])
        self.assertEqual(first.exit_code, 0, first.output)
        self.assertEqual(first.output.splitlines(), [
            'messages: 2', 'images: 1', 'conversations: 1'])
        second = runner.invoke(args=['purge-messages'])
        self.assertEqual(second.exit_code, 0, second.output)
        self.assertEqual(second.output.splitlines(), [
            'messages: 0', 'images: 0', 'conversations: 0'])
        self.assertEqual(self.ids(DirectMessage.id), {kept})


class WaitTests(unittest.TestCase):
    def wait(self, now, hour):
        return retention.seconds_until_purge(now, hour)

    def test_before_the_hour_it_waits_for_today(self):
        self.assertEqual(self.wait(datetime(2026, 3, 10, 1, 30), 3), 5400.0)
        self.assertEqual(self.wait(datetime(2026, 3, 10, 2, 59, 59), 3), 1.0)
        self.assertEqual(self.wait(datetime(2026, 3, 10, 0, 0), 3), 10800.0)

    def test_after_the_hour_it_waits_for_tomorrow(self):
        self.assertEqual(self.wait(datetime(2026, 3, 10, 4, 0), 3),
                         23 * 3600.0)
        self.assertEqual(self.wait(datetime(2026, 3, 10, 23, 59, 59), 3),
                         3 * 3600.0 + 1)

    def test_at_the_hour_it_waits_a_whole_day(self):
        self.assertEqual(self.wait(datetime(2026, 3, 10, 3, 0, 0), 3),
                         86400.0)

    def test_a_moment_after_the_hour_is_nearly_a_whole_day(self):
        self.assertAlmostEqual(
            self.wait(datetime(2026, 3, 10, 3, 0, 0, 1), 3),
            86400.0 - 0.000001, places=6)
        self.assertEqual(self.wait(datetime(2026, 3, 10, 3, 0, 1), 3),
                         86399.0)

    def test_minutes_and_seconds_past_the_hour_do_not_move_the_target(self):
        now = datetime(2026, 3, 10, 2, 45, 30, 500000)
        self.assertEqual(self.wait(now, 3), 14 * 60 + 29.5)

    def test_the_first_and_last_hours_of_the_day(self):
        self.assertEqual(self.wait(datetime(2026, 3, 10, 23, 59, 59), 0), 1.0)
        self.assertEqual(self.wait(datetime(2026, 3, 10, 0, 0, 0), 0),
                         86400.0)
        self.assertEqual(self.wait(datetime(2026, 3, 10, 22, 0), 23), 3600.0)
        self.assertEqual(self.wait(datetime(2026, 3, 10, 23, 0), 23),
                         86400.0)

    def test_across_a_month_end(self):
        cases = (
            (datetime(2026, 1, 31, 23, 0), 3, 4 * 3600.0),
            (datetime(2026, 4, 30, 22, 0), 1, 3 * 3600.0),
            (datetime(2026, 2, 28, 13, 0), 12, 23 * 3600.0),
            (datetime(2026, 3, 31, 3, 0), 3, 86400.0),
        )
        for now, hour, expected in cases:
            with self.subTest(now=now, hour=hour):
                self.assertEqual(self.wait(now, hour), expected)

    def test_across_a_year_end_and_a_leap_day(self):
        self.assertEqual(self.wait(datetime(2026, 12, 31, 23, 30), 0), 1800.0)
        self.assertEqual(self.wait(datetime(2028, 2, 28, 13, 0), 12),
                         23 * 3600.0)
        self.assertEqual(self.wait(datetime(2028, 2, 29, 13, 0), 12),
                         23 * 3600.0)


class SchedulerCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        started = mock.patch.object(retention, '_scheduler_started', False)
        started.start()
        self.addCleanup(started.stop)

    def live_app(self, hour=3):
        app = create_app(TestConfig)
        app.config.update(TESTING=False, MESSAGE_PURGE_HOUR_UTC=hour)
        return app


class StartSchedulerTests(SchedulerCase):
    def test_create_app_under_testing_starts_nothing(self):
        with mock.patch('app.messaging.retention.Thread') as thread:
            create_app(TestConfig)
        thread.assert_not_called()

    def test_create_app_hands_the_app_to_start_purge_scheduler(self):
        with mock.patch('app.messaging.retention.start_purge_scheduler') \
                as start:
            app = create_app(TestConfig)
        start.assert_called_once_with(app)

    def test_create_app_starts_it_right_after_the_events_scheduler(self):
        with mock.patch('app.events.jobs.start_events_scheduler') as events, \
                mock.patch('app.messaging.retention.start_purge_scheduler') \
                as purge:
            manager = mock.Mock()
            manager.attach_mock(events, 'events')
            manager.attach_mock(purge, 'purge')
            create_app(TestConfig)
        self.assertEqual([name for name, _, _ in manager.mock_calls],
                         ['events', 'purge'])

    def test_nothing_starts_under_testing(self):
        self.app.config['MESSAGE_PURGE_HOUR_UTC'] = 3
        with mock.patch('app.messaging.retention.Thread') as thread:
            self.assertIsNone(retention.start_purge_scheduler(self.app))
        thread.assert_not_called()

    def test_nothing_starts_with_a_negative_hour(self):
        for hour in (-1, -24):
            with self.subTest(hour=hour):
                with mock.patch('app.messaging.retention.Thread') as thread:
                    result = retention.start_purge_scheduler(
                        self.live_app(hour))
                self.assertIsNone(result)
                thread.assert_not_called()

    def test_nothing_starts_with_an_hour_the_day_does_not_have(self):
        for hour in (24, 99):
            with self.subTest(hour=hour):
                with mock.patch('app.messaging.retention.Thread') as thread:
                    result = retention.start_purge_scheduler(
                        self.live_app(hour))
                self.assertIsNone(result)
                thread.assert_not_called()

    def test_a_daemon_thread_waits_for_the_configured_hour(self):
        for hour in (0, 3, 23):
            with self.subTest(hour=hour):
                app = self.live_app(hour)
                with mock.patch.object(retention, '_scheduler_started',
                                       False), \
                        mock.patch('app.messaging.retention.Thread') as thread:
                    result = retention.start_purge_scheduler(app)
                thread.assert_called_once()
                kwargs = thread.call_args.kwargs
                self.assertIs(kwargs['target'], retention.purge_loop)
                self.assertTrue(kwargs['daemon'])
                loop_app, loop_hour, stop = kwargs['args']
                self.assertIs(loop_app, app)
                self.assertEqual(loop_hour, hour)
                self.assertIsInstance(stop, threading.Event)
                thread.return_value.start.assert_called_once_with()
                self.assertIs(result, thread.return_value)

    def test_a_second_start_in_the_same_process_does_nothing(self):
        with mock.patch('app.messaging.retention.Thread') as thread:
            self.assertIsNotNone(retention.start_purge_scheduler(
                self.live_app()))
            self.assertIsNone(retention.start_purge_scheduler(
                self.live_app()))
            self.assertIsNone(retention.start_purge_scheduler(
                self.live_app()))
        thread.assert_called_once()

    def test_the_other_schedulers_guards_do_not_stop_this_one(self):
        with mock.patch.object(sweep, '_scheduler_started', True), \
                mock.patch.object(jobs, '_scheduler_started', True):
            with mock.patch('app.messaging.retention.Thread') as thread:
                result = retention.start_purge_scheduler(self.live_app())
        self.assertIs(result, thread.return_value)

    def test_this_guard_does_not_stop_the_other_schedulers(self):
        with mock.patch.object(sweep, '_scheduler_started', False), \
                mock.patch.object(jobs, '_scheduler_started', False):
            with mock.patch('app.messaging.retention.Thread'):
                retention.start_purge_scheduler(self.live_app())
            moderation = self.live_app()
            moderation.config['MODERATION_SWEEP_SECONDS'] = 900
            with mock.patch('app.moderation.sweep.Thread') as sweep_thread:
                self.assertIs(sweep.start_scheduler(moderation),
                              sweep_thread.return_value)
            events = self.live_app()
            events.config['EVENTS_JOB_SECONDS'] = 300
            with mock.patch('app.events.jobs.Thread') as events_thread:
                self.assertIs(jobs.start_events_scheduler(events),
                              events_thread.return_value)

    def test_a_thread_that_fails_to_start_does_not_claim_the_process(self):
        app = self.live_app()
        with mock.patch('app.messaging.retention.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                retention.start_purge_scheduler(app)
            thread.return_value.start.side_effect = None
            self.assertIsNotNone(retention.start_purge_scheduler(app))


class LoopTests(SchedulerCase):
    def run_loop(self, runs=1, now=datetime(2026, 3, 10, 1, 30), hour=3):
        stop = mock.Mock()
        stop.wait.side_effect = [False] * runs + [True]
        with mock.patch.object(retention, 'utcnow', return_value=now):
            retention.purge_loop(self.app, hour, stop)
        return stop

    def test_it_waits_for_the_hour_then_purges_inside_an_app_context(self):
        seen = []

        def purge():
            seen.append(has_app_context())
            return ZEROS

        with mock.patch.object(retention, 'purge_messages',
                               side_effect=purge) as run:
            stop = self.run_loop()
        self.assertEqual(stop.wait.call_args_list,
                         [mock.call(5400.0), mock.call(5400.0)])
        run.assert_called_once_with()
        self.assertEqual(seen, [True])

    def test_it_never_purges_before_the_first_wait_is_over(self):
        with mock.patch.object(retention, 'purge_messages') as run:
            stop = mock.Mock()
            stop.wait.return_value = True
            retention.purge_loop(self.app, 3, stop)
        run.assert_not_called()
        stop.wait.assert_called_once()

    def test_a_failure_is_logged_by_class_name_only_and_the_loop_goes_on(self):
        with mock.patch.object(
                retention, 'purge_messages',
                side_effect=[RuntimeError('secret detail'), ZEROS]) as run, \
                mock.patch.object(self.app.logger, 'error') as error:
            self.run_loop(runs=2)
        self.assertEqual(run.call_count, 2)
        error.assert_called_once_with('message purge failed: %s',
                                      'RuntimeError')


if __name__ == '__main__':
    unittest.main(verbosity=2)
