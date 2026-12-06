#!/usr/bin/env python
from datetime import timedelta
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    User, Post, Decision, Warning, Appeal, Notice, AuditLog)
from app.moderation import ModerationError, utcnow
from app.moderation.appeals import (
    decide_appeal, file_appeal, reviewable_appeals)
from app.moderation.rules import APPEAL_NOTE_MAX, APPEAL_WINDOW_DAYS
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class AppealCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = User(username='alice', email='alice@example.com')
        self.bob = User(username='bob', email='bob@example.com',
                        is_moderator=True)
        self.carol = User(username='carol', email='carol@example.com',
                          is_moderator=True)
        self.dave = User(username='dave', email='dave@example.com',
                         is_admin=True)
        self.erin = User(username='erin', email='erin@example.com')
        db.session.add_all(
            [self.alice, self.bob, self.carol, self.dave, self.erin])
        db.session.commit()
        self.post = self.remove_post(self.alice, self.bob)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def remove_post(self, author, remover, age=timedelta(0)):
        post = Post(body='removed', author=author)
        db.session.add(post)
        db.session.flush()
        decision = Decision(post=post, moderator=remover, action='remove',
                            reason='spam', created_at=utcnow() - age)
        db.session.add(decision)
        db.session.flush()
        post.moderation_status = 'removed'
        post.removal_decision = decision
        post.hidden = True
        db.session.commit()
        return post

    def open_appeal(self, post=None, created_at=None):
        post = post or self.post
        appeal = Appeal(post=post, author=post.author,
                        removal_decision_id=post.removal_decision_id,
                        note='this was fine')
        if created_at is not None:
            appeal.created_at = created_at
        db.session.add(appeal)
        db.session.commit()
        return appeal

    def count(self, model, *conditions):
        query = sa.select(sa.func.count()).select_from(model)
        for condition in conditions:
            query = query.where(condition)
        return db.session.scalar(query)

    def audit_rows(self, action):
        return list(db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)))


class FileAppealCase(AppealCase):
    def test_the_author_appeals_a_removed_post(self):
        appeal = file_appeal(self.alice, self.post, 'it was a joke')
        self.assertIsNotNone(appeal.id)
        self.assertEqual(appeal.status, 'open')
        self.assertEqual(appeal.note, 'it was a joke')
        self.assertEqual(appeal.post_id, self.post.id)
        self.assertEqual(appeal.author_id, self.alice.id)
        self.assertEqual(appeal.removal_decision_id,
                         self.post.removal_decision_id)
        self.assertIsNone(appeal.decided_at)
        self.assertIsNone(appeal.decided_by_id)

    def test_filing_writes_one_audit_row_and_no_notice(self):
        appeal = file_appeal(self.alice, self.post, 'it was a joke')
        rows = self.audit_rows('appeal_filed')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].actor_id, self.alice.id)
        self.assertEqual(rows[0].post_id, self.post.id)
        self.assertEqual(rows[0].target_type, 'appeal')
        self.assertEqual(rows[0].target_id, appeal.id)
        self.assertEqual(self.count(Notice), 0)

    def test_filing_leaves_the_post_removed(self):
        file_appeal(self.alice, self.post, 'it was a joke')
        self.assertEqual(self.post.moderation_status, 'removed')
        self.assertTrue(self.post.hidden)

    def test_the_note_is_stored_without_surrounding_whitespace(self):
        appeal = file_appeal(self.alice, self.post, '  it was a joke \n')
        self.assertEqual(appeal.note, 'it was a joke')

    def test_an_appeal_just_inside_the_window_is_accepted(self):
        post = self.remove_post(
            self.alice, self.bob,
            age=timedelta(days=APPEAL_WINDOW_DAYS) - timedelta(minutes=5))
        appeal = file_appeal(self.alice, post, 'still in time')
        self.assertEqual(appeal.status, 'open')

    def test_a_second_appeal_is_a_409(self):
        file_appeal(self.alice, self.post, 'first')
        with self.assertRaises(ModerationError) as caught:
            file_appeal(self.alice, self.post, 'second')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.count(Appeal), 1)
        self.assertEqual(len(self.audit_rows('appeal_filed')), 1)

    def test_a_second_appeal_after_a_decision_is_still_a_409(self):
        appeal = file_appeal(self.alice, self.post, 'first')
        decide_appeal(self.carol, appeal, 'uphold')
        with self.assertRaises(ModerationError) as caught:
            file_appeal(self.alice, self.post, 'second')
        self.assertEqual(caught.exception.status, 409)

    def test_the_unique_post_id_backstops_a_lost_race(self):
        self.open_appeal()
        with mock.patch.object(db.session, 'scalar', return_value=None):
            with self.assertRaises(ModerationError) as caught:
                file_appeal(self.alice, self.post, 'second')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.count(Appeal), 1)
        self.assertEqual(self.count(AuditLog), 0)

    def test_someone_else_cannot_appeal_for_the_author(self):
        for user in (self.erin, self.bob, self.dave):
            with self.assertRaises(ModerationError) as caught:
                file_appeal(user, self.post, 'not mine')
            self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.count(Appeal), 0)

    def test_a_post_that_is_not_removed_is_a_409(self):
        for status in ('visible', 'restored'):
            post = Post(body='fine', author=self.alice,
                        moderation_status=status)
            db.session.add(post)
            db.session.commit()
            with self.assertRaises(ModerationError) as caught:
                file_appeal(self.alice, post, 'why not')
            self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.count(Appeal), 0)

    def test_an_appeal_past_the_window_is_a_409(self):
        post = self.remove_post(
            self.alice, self.bob,
            age=timedelta(days=APPEAL_WINDOW_DAYS, minutes=5))
        with self.assertRaises(ModerationError) as caught:
            file_appeal(self.alice, post, 'too late')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.count(Appeal), 0)

    def test_an_empty_or_blank_note_is_a_400(self):
        for note in ('', '   ', '\n\t', None):
            with self.assertRaises(ModerationError) as caught:
                file_appeal(self.alice, self.post, note)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.count(Appeal), 0)

    def test_a_note_over_the_limit_is_a_400(self):
        with self.assertRaises(ModerationError) as caught:
            file_appeal(self.alice, self.post, 'x' * (APPEAL_NOTE_MAX + 1))
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.count(Appeal), 0)

    def test_a_note_at_the_limit_is_accepted(self):
        appeal = file_appeal(self.alice, self.post, 'x' * APPEAL_NOTE_MAX)
        self.assertEqual(len(appeal.note), APPEAL_NOTE_MAX)


class ReviewableAppealsCase(AppealCase):
    def setUp(self):
        super().setUp()
        self.other_post = self.remove_post(self.erin, self.carol)
        now = utcnow()
        self.first = self.open_appeal(
            self.post, created_at=now - timedelta(hours=2))
        self.second = self.open_appeal(
            self.other_post, created_at=now - timedelta(hours=1))

    def test_the_remover_does_not_see_their_own_removal(self):
        self.assertEqual(reviewable_appeals(self.bob), [self.second])
        self.assertEqual(reviewable_appeals(self.carol), [self.first])

    def test_an_admin_who_removed_nothing_sees_every_open_appeal_oldest_first(
            self):
        self.assertEqual(reviewable_appeals(self.dave),
                         [self.first, self.second])

    def test_the_appellant_does_not_see_their_own_appeal(self):
        self.alice.is_moderator = True
        db.session.commit()
        self.assertEqual(reviewable_appeals(self.alice), [self.second])

    def test_a_plain_user_gets_an_empty_list(self):
        self.assertEqual(reviewable_appeals(self.erin), [])
        self.assertEqual(reviewable_appeals(self.alice), [])

    def test_a_decided_appeal_drops_out(self):
        decide_appeal(self.dave, self.first, 'uphold')
        self.assertEqual(reviewable_appeals(self.carol), [])
        self.assertEqual(reviewable_appeals(self.dave), [self.second])

    def test_a_restored_appeal_drops_out_too(self):
        decide_appeal(self.dave, self.second, 'restore')
        self.assertEqual(reviewable_appeals(self.dave), [self.first])

    def test_nothing_is_listed_when_there_are_no_appeals(self):
        db.session.execute(sa.delete(Appeal))
        db.session.commit()
        self.assertEqual(reviewable_appeals(self.dave), [])


class DecideAppealCase(AppealCase):
    def setUp(self):
        super().setUp()
        self.appeal = self.open_appeal()

    def test_the_remover_cannot_decide(self):
        with self.assertRaises(ModerationError) as caught:
            decide_appeal(self.bob, self.appeal, 'restore')
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.appeal.status, 'open')

    def test_the_appellant_cannot_decide_even_as_a_moderator(self):
        self.alice.is_moderator = True
        db.session.commit()
        with self.assertRaises(ModerationError) as caught:
            decide_appeal(self.alice, self.appeal, 'restore')
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.appeal.status, 'open')
        self.assertEqual(self.post.moderation_status, 'removed')

    def test_a_plain_user_cannot_decide(self):
        with self.assertRaises(ModerationError) as caught:
            decide_appeal(self.erin, self.appeal, 'restore')
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.appeal.status, 'open')

    def test_an_outcome_outside_the_list_is_a_400(self):
        for outcome in ('', 'dismiss', 'RESTORE', None):
            with self.assertRaises(ModerationError) as caught:
                decide_appeal(self.carol, self.appeal, outcome)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.appeal.status, 'open')

    def test_another_moderator_may_decide(self):
        decide_appeal(self.carol, self.appeal, 'uphold')
        self.assertEqual(self.appeal.status, 'upheld')
        self.assertEqual(self.appeal.decided_by_id, self.carol.id)

    def test_an_admin_who_did_not_remove_it_may_decide(self):
        decide_appeal(self.dave, self.appeal, 'restore')
        self.assertEqual(self.appeal.status, 'restored')
        self.assertEqual(self.appeal.decided_by_id, self.dave.id)

    def test_an_admin_who_removed_it_cannot_decide(self):
        post = self.remove_post(self.erin, self.dave)
        appeal = self.open_appeal(post)
        with self.assertRaises(ModerationError) as caught:
            decide_appeal(self.dave, appeal, 'restore')
        self.assertEqual(caught.exception.status, 403)

    def test_restore_shows_the_post_again(self):
        before = utcnow()
        returned = decide_appeal(self.carol, self.appeal, 'restore')
        self.assertIs(returned, self.appeal)
        self.assertEqual(self.appeal.status, 'restored')
        self.assertEqual(self.appeal.decided_by_id, self.carol.id)
        self.assertGreaterEqual(self.appeal.decided_at, before)
        self.assertEqual(self.post.moderation_status, 'restored')
        self.assertFalse(self.post.hidden)

    def test_restore_leaves_warnings_and_the_removal_decision_alone(self):
        decision = self.post.removal_decision
        db.session.add(Warning(user=self.alice, decision=decision))
        db.session.commit()
        decide_appeal(self.carol, self.appeal, 'restore')
        self.assertEqual(self.count(Warning), 1)
        self.assertEqual(self.count(Warning, Warning.user_id == self.alice.id),
                         1)
        self.assertEqual(self.post.removal_decision_id, decision.id)
        self.assertEqual(self.count(Decision), 1)
        self.assertEqual(decision.action, 'remove')

    def test_restore_notifies_the_author_and_writes_an_audit_row(self):
        decide_appeal(self.carol, self.appeal, 'restore')
        notices = list(db.session.scalars(sa.select(Notice)))
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].user_id, self.alice.id)
        self.assertEqual(notices[0].kind, 'post_restored')
        self.assertEqual(notices[0].post_id, self.post.id)
        rows = self.audit_rows('appeal_restored')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].actor_id, self.carol.id)
        self.assertEqual(rows[0].post_id, self.post.id)
        self.assertEqual(rows[0].target_type, 'appeal')
        self.assertEqual(rows[0].target_id, self.appeal.id)

    def test_uphold_keeps_the_post_removed(self):
        decide_appeal(self.carol, self.appeal, 'uphold')
        self.assertEqual(self.appeal.status, 'upheld')
        self.assertEqual(self.appeal.decided_by_id, self.carol.id)
        self.assertIsNotNone(self.appeal.decided_at)
        self.assertEqual(self.post.moderation_status, 'removed')
        self.assertTrue(self.post.hidden)

    def test_uphold_notifies_the_author_and_writes_an_audit_row(self):
        decide_appeal(self.carol, self.appeal, 'uphold')
        notices = list(db.session.scalars(sa.select(Notice)))
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].user_id, self.alice.id)
        self.assertEqual(notices[0].kind, 'appeal_upheld')
        self.assertEqual(notices[0].post_id, self.post.id)
        rows = self.audit_rows('appeal_upheld')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].actor_id, self.carol.id)
        self.assertEqual(rows[0].post_id, self.post.id)
        self.assertEqual(rows[0].target_type, 'appeal')
        self.assertEqual(rows[0].target_id, self.appeal.id)

    def test_uphold_is_final(self):
        decide_appeal(self.carol, self.appeal, 'uphold')
        for moderator in (self.carol, self.dave):
            for outcome in ('restore', 'uphold'):
                with self.assertRaises(ModerationError) as caught:
                    decide_appeal(moderator, self.appeal, outcome)
                self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.appeal.status, 'upheld')
        self.assertEqual(self.post.moderation_status, 'removed')
        self.assertEqual(self.count(Notice), 1)
        self.assertEqual(self.count(AuditLog), 1)

    def test_a_restored_appeal_cannot_be_decided_again(self):
        decide_appeal(self.carol, self.appeal, 'restore')
        with self.assertRaises(ModerationError) as caught:
            decide_appeal(self.dave, self.appeal, 'uphold')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.appeal.status, 'restored')
        self.assertEqual(self.post.moderation_status, 'restored')
        self.assertEqual(self.count(Notice), 1)

    def test_a_decision_made_elsewhere_is_caught_by_the_conditional_update(
            self):
        self.assertEqual(self.appeal.status, 'open')
        db.session.execute(
            sa.update(Appeal).where(Appeal.id == self.appeal.id)
            .values(status='upheld', decided_by_id=self.dave.id)
            .execution_options(synchronize_session=False))
        with self.assertRaises(ModerationError) as caught:
            decide_appeal(self.carol, self.appeal, 'restore')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.count(Notice), 0)
        self.assertEqual(self.count(AuditLog), 0)
        self.assertEqual(self.post.moderation_status, 'removed')
        self.assertTrue(self.post.hidden)


if __name__ == '__main__':
    unittest.main(verbosity=2)
