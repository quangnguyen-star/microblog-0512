#!/usr/bin/env python
import base64
from datetime import timedelta, timezone
import inspect
import math
import time
import unittest
from unittest import mock
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app import create_app, db
from app.feed import FeedError
from app.feed.for_you import (
    JOB_BUDGET_SECONDS, decode_cursor, encode_cursor, for_you_job, read_page,
    refresh_user, show_less, why_text, why_texts)
from app.feed.likes import like_post, unlike_post
from app.feed.ranking import (
    BANDS, Ranked, WeekLikes, candidate_query, pooled_rows, rank_for_user)
from app.feed.signals import (
    AFFINITY_CEILING, AFFINITY_FLOOR, SIGNAL_WEIGHTS, affinity_scores,
    decayed, record_signal)
from app.models import (
    Affinity, Bookmark, ForYouEntry, ForYouRun, MutedTerm, Post, PostLike,
    PostTag, Tag, TagFollow, User, UserBlock, UserMute)
from app.moderation import utcnow
from config import Config


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class ForYouCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.test_request_context()
        self.app_context.push()
        db.create_all()
        self.now = utcnow()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        self.dave = self.add_user('dave')
        self.fans = [self.add_user(f'fan{n}') for n in range(8)]
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email=username + '@example.com')
        db.session.add(user)
        return user

    def tag(self, name):
        tag = db.session.scalar(sa.select(Tag).where(Tag.name == name))
        if tag is None:
            tag = Tag(name=name)
            db.session.add(tag)
            db.session.commit()
        return tag

    def add_post(self, author, hours_old=1, likes=0, tags=(), when=None,
                 **fields):
        post = Post(body=fields.pop('body', 'a post'), author=author,
                    timestamp=when or self.now - timedelta(hours=hours_old),
                    **fields)
        db.session.add(post)
        db.session.flush()
        for name in tags:
            db.session.add(PostTag(post_id=post.id,
                                   tag_id=self.tag(name).id))
        for fan in self.fans[:likes]:
            db.session.add(PostLike(user_id=fan.id, post_id=post.id))
        db.session.commit()
        return post

    def signal(self, kind, **kwargs):
        record_signal(self.alice.id, kind, now=self.now, **kwargs)
        db.session.commit()

    def affinity(self, kind, ref_id, now=None):
        return affinity_scores(self.alice.id, now or self.now).get(
            (kind, ref_id))

    def ids(self, ranked):
        return [entry.post.id for entry in ranked]

    def run_statements(self, work):
        """The statements `work()` sends to the database."""
        statements = []

        def note(connection, cursor, statement, parameters, context, many):
            statements.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', note)
        try:
            work()
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', note)
        return statements

    def count_statements(self, work):
        """How many statements `work()` sends to the database."""
        return len(self.run_statements(work))

    def stored_post_ids(self, user):
        return list(db.session.scalars(
            sa.select(ForYouEntry.post_id).where(
                ForYouEntry.user_id == user.id)
            .order_by(ForYouEntry.rank)))


class SignalTests(ForYouCase):
    def test_each_signal_adds_its_weight_to_the_author_and_the_tags(self):
        python = self.tag('python')
        post = self.add_post(self.bob, tags=['python'])
        cases = (
            ('follow_author', {'author_id': self.bob.id}, 5, None),
            ('like', {'post': post}, 2, 1),
            ('bookmark', {'post': post}, 3, 2),
            ('show_less', {'post': post}, -4, -3))
        for fan, (kind, target, author, tag) in zip(self.fans, cases):
            record_signal(fan.id, kind, now=self.now, **target)
            scores = affinity_scores(fan.id, self.now)
            self.assertEqual(scores.get(('author', self.bob.id)), author,
                             kind)
            self.assertEqual(scores.get(('tag', python.id)), tag, kind)
        self.assertEqual(SIGNAL_WEIGHTS['follow_tag'], (0, 5))

    def test_following_a_tag_adds_to_the_tag_alone(self):
        python = self.tag('python')
        rust = self.tag('rust')
        self.signal('follow_tag', tag_ids=[python.id, rust.id])
        self.assertEqual(self.affinity('tag', python.id), 5)
        self.assertEqual(self.affinity('tag', rust.id), 5)
        self.assertEqual(len(affinity_scores(self.alice.id, self.now)), 2)

    def test_a_like_adds_to_every_tag_of_the_post(self):
        python = self.tag('python')
        rust = self.tag('rust')
        post = self.add_post(self.bob, tags=['python', 'rust'])
        self.signal('like', post=post)
        self.signal('like', post=post)
        self.assertEqual(self.affinity('tag', python.id), 2)
        self.assertEqual(self.affinity('tag', rust.id), 2)
        self.assertEqual(self.affinity('author', self.bob.id), 4)

    def test_explicit_tag_ids_win_over_the_tags_of_the_post(self):
        python = self.tag('python')
        rust = self.tag('rust')
        post = self.add_post(self.bob, tags=['python'])
        self.signal('like', post=post, tag_ids=[rust.id])
        self.assertIsNone(self.affinity('tag', python.id))
        self.assertEqual(self.affinity('tag', rust.id), 1)

    def test_acting_on_your_own_post_adds_to_the_tags_alone(self):
        python = self.tag('python')
        own = self.add_post(self.alice, tags=['python'])
        self.signal('like', post=own)
        self.assertIsNone(self.affinity('author', self.alice.id))
        self.assertEqual(self.affinity('tag', python.id), 1)

    def test_a_signal_without_a_user_or_a_target_records_nothing(self):
        record_signal(None, 'like', author_id=self.bob.id)
        self.signal('like')
        self.signal('follow_tag')
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Affinity)), 0)

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(ValueError):
            record_signal(self.alice.id, 'share', author_id=self.bob.id)

    def test_a_signal_joins_the_callers_transaction(self):
        record_signal(self.alice.id, 'follow_author', author_id=self.bob.id)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Affinity)), 1)
        db.session.rollback()
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Affinity)), 0)

    def test_a_signal_leaves_what_the_caller_staged_unflushed(self):
        python = self.tag('python')
        post = self.add_post(self.bob, tags=['python'])
        for kind, target in (('like', {'post': post}),
                             ('follow_author', {'author_id': self.bob.id}),
                             ('follow_tag', {'tag_ids': [python.id]}),
                             ('show_less', {'post': post})):
            staged = PostLike(user_id=self.alice.id, post_id=post.id)
            db.session.add(staged)
            record_signal(self.alice.id, kind, now=self.now, **target)
            self.assertTrue(sa.inspect(staged).pending, kind)
            db.session.rollback()
        db.session.add(PostLike(user_id=self.alice.id, post_id=post.id))
        record_signal(self.alice.id, 'like', post=post, now=self.now)
        db.session.commit()
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(PostLike).where(
                PostLike.user_id == self.alice.id)), 1)
        self.assertEqual(self.affinity('author', self.bob.id), 2)

    def test_a_signal_never_commits_or_rolls_back(self):
        post = self.add_post(self.bob, tags=['python'])
        staged = PostLike(user_id=self.alice.id, post_id=post.id)
        db.session.add(staged)
        with mock.patch.object(Session, 'commit') as commit, \
                mock.patch.object(Session, 'rollback') as rollback, \
                mock.patch.object(Session, 'flush') as flush:
            record_signal(self.alice.id, 'like', post=post, now=self.now)
        commit.assert_not_called()
        rollback.assert_not_called()
        flush.assert_not_called()
        self.assertTrue(sa.inspect(staged).pending)

    def test_like_post_saves_the_real_signal_with_its_single_commit(self):
        python = self.tag('python')
        rust = self.tag('rust')
        post = self.add_post(self.bob, tags=['python', 'rust'])
        with mock.patch.object(Session, 'commit', autospec=True,
                               side_effect=Session.commit) as commit, \
                mock.patch.object(Session, 'rollback') as rollback:
            self.assertEqual(like_post(self.alice, post), 1)
        self.assertEqual(commit.call_count, 1)
        rollback.assert_not_called()
        # what survives a rollback is what the one commit saved
        db.session.rollback()
        db.session.expire_all()
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(PostLike).where(
                PostLike.user_id == self.alice.id)), 1)
        self.assertEqual(
            affinity_scores(self.alice.id, self.now),
            {('author', self.bob.id): 2, ('tag', python.id): 1,
             ('tag', rust.id): 1})
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Affinity)), 3)
        self.assertEqual(like_post(self.alice, post), 1)
        self.assertEqual(self.affinity('author', self.bob.id), 2)

    def test_two_signals_for_one_key_in_one_transaction_accumulate(self):
        python = self.tag('python')
        post = self.add_post(self.bob, tags=['python'])
        record_signal(self.alice.id, 'like', post=post, now=self.now)
        record_signal(self.alice.id, 'bookmark', post=post, now=self.now)
        record_signal(self.alice.id, 'follow_author', author_id=self.bob.id,
                      now=self.now)
        db.session.commit()
        self.assertEqual(self.affinity('author', self.bob.id), 2 + 3 + 5)
        self.assertEqual(self.affinity('tag', python.id), 1 + 2)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Affinity)), 2)

    def test_a_signal_on_a_row_the_session_already_holds_updates_it(self):
        self.signal('follow_author', author_id=self.bob.id)
        row = db.session.get(Affinity, (self.alice.id, 'author', self.bob.id))
        self.assertEqual(row.score, 5)
        record_signal(self.alice.id, 'like', author_id=self.bob.id,
                      now=self.now)
        self.assertEqual(row.score, 7)
        self.assertEqual(
            db.session.get(Affinity,
                           (self.alice.id, 'author', self.bob.id)).score, 7)

    def test_showing_less_again_and_again_stops_at_the_floor(self):
        python = self.tag('python')
        post = self.add_post(self.bob, tags=['python'])
        for _ in range(6):
            record_signal(self.alice.id, 'show_less', post=post,
                          now=self.now)
        db.session.commit()
        self.assertEqual(AFFINITY_FLOOR, -10)
        self.assertEqual(self.affinity('author', self.bob.id), -10)
        self.assertEqual(self.affinity('tag', python.id), -10)
        record_signal(self.alice.id, 'like', post=post, now=self.now)
        db.session.commit()
        self.assertEqual(self.affinity('author', self.bob.id), -8)
        self.assertEqual(self.affinity('tag', python.id), -9)

    def test_repeated_signals_stop_at_the_ceiling(self):
        python = self.tag('python')
        post = self.add_post(self.bob, tags=['python'])
        self.assertEqual(AFFINITY_CEILING, 50)
        for _ in range(30):
            record_signal(self.alice.id, 'bookmark', post=post, now=self.now)
        db.session.commit()
        self.assertEqual(self.affinity('author', self.bob.id), 50)
        self.assertEqual(self.affinity('tag', python.id), 50)
        record_signal(self.alice.id, 'show_less', post=post, now=self.now)
        db.session.commit()
        self.assertEqual(self.affinity('author', self.bob.id), 46)
        self.assertEqual(self.affinity('tag', python.id), 47)
        self.assertAlmostEqual(
            self.affinity('author', self.bob.id,
                          self.now + timedelta(days=14)), 23)

    def test_undoing_and_redoing_an_action_cannot_farm_an_affinity(self):
        post = self.add_post(self.bob, tags=['python'])
        python = self.tag('python')

        def like_again():
            unlike_post(self.alice, post)
            like_post(self.alice, post)

        def follow_again():
            self.alice.unfollow(self.bob)
            self.alice.follow(self.bob)
            db.session.commit()

        def bookmark_again():
            self.alice.remove_bookmark(post)
            self.alice.add_bookmark(post)
            db.session.commit()

        for name, again in (('like', like_again), ('follow', follow_again),
                            ('bookmark', bookmark_again)):
            db.session.execute(sa.delete(Affinity))
            db.session.commit()
            for _ in range(30):
                again()
            self.assertEqual(self.affinity('author', self.bob.id),
                             AFFINITY_CEILING, name)
            self.assertLessEqual(self.affinity('tag', python.id) or 0,
                                 AFFINITY_CEILING, name)

    def test_scores_halve_every_14_days(self):
        self.signal('follow_author', author_id=self.bob.id)
        for days, expected in ((0, 5), (14, 2.5), (28, 1.25)):
            self.assertAlmostEqual(
                self.affinity('author', self.bob.id,
                              self.now + timedelta(days=days)),
                expected, msg=days)

    def test_a_score_decays_smoothly_between_half_lives(self):
        self.signal('follow_author', author_id=self.bob.id)
        self.assertAlmostEqual(
            self.affinity('author', self.bob.id,
                          self.now + timedelta(days=7)),
            5 * 0.5 ** 0.5)

    def test_a_new_signal_adds_to_the_decayed_score(self):
        self.signal('follow_author', author_id=self.bob.id)
        later = self.now + timedelta(days=14)
        record_signal(self.alice.id, 'like', author_id=self.bob.id, now=later)
        db.session.commit()
        self.assertAlmostEqual(self.affinity('author', self.bob.id, later),
                               4.5)
        self.assertAlmostEqual(
            self.affinity('author', self.bob.id, later + timedelta(days=28)),
            4.5 / 4)
        row = db.session.get(Affinity, (self.alice.id, 'author', self.bob.id))
        self.assertEqual(row.updated_at, later)

    def test_decay_never_runs_backwards(self):
        self.assertEqual(decayed(5, self.now, self.now - timedelta(days=3)),
                         5)

    def test_a_timezone_aware_now_is_read_as_utc(self):
        record_signal(self.alice.id, 'follow_author', author_id=self.bob.id,
                      now=self.now.replace(tzinfo=timezone.utc))
        db.session.commit()
        row = db.session.get(Affinity, (self.alice.id, 'author', self.bob.id))
        self.assertEqual(row.updated_at, self.now)

    def test_following_and_bookmarking_record_their_signals(self):
        python = self.tag('python')
        post = self.add_post(self.bob, tags=['python'])
        self.alice.follow(self.bob)
        self.alice.follow(self.bob)
        db.session.commit()
        self.assertAlmostEqual(self.affinity('author', self.bob.id), 5,
                               places=3)
        self.alice.add_bookmark(post)
        self.alice.add_bookmark(post)
        db.session.commit()
        self.assertAlmostEqual(self.affinity('author', self.bob.id), 8,
                               places=3)
        self.assertAlmostEqual(self.affinity('tag', python.id), 2, places=3)

    def test_a_new_bookmark_stays_pending_for_the_callers_commit(self):
        python = self.tag('python')
        post = self.add_post(self.bob, tags=['python'])
        own = self.add_post(self.alice, tags=['python'])
        for target in (post, own):
            bookmark = self.alice.add_bookmark(target)
            self.assertTrue(sa.inspect(bookmark).pending)
        self.assertEqual(self.affinity('author', self.bob.id), 3)
        self.assertEqual(self.affinity('tag', python.id), 4)
        db.session.rollback()
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Bookmark)), 0)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Affinity)), 0)

    def test_a_duplicate_bookmark_race_fails_at_the_callers_commit(self):
        post = self.add_post(self.bob, tags=['python'])
        db.session.execute(sa.insert(Bookmark).values(
            user_id=self.alice.id, post_id=post.id))
        db.session.commit()
        with mock.patch.object(User, 'get_bookmark', return_value=None):
            bookmark = self.alice.add_bookmark(post)
        self.assertTrue(sa.inspect(bookmark).pending)
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Affinity)), 0)


class RankingTests(ForYouCase):
    def test_the_score_is_affinity_plus_popularity_minus_age(self):
        python = self.tag('python')
        post = self.add_post(self.bob, hours_old=12, likes=3,
                             tags=['python'])
        self.signal('follow_author', author_id=self.bob.id)
        self.signal('follow_tag', tag_ids=[python.id])
        self.signal('follow_tag', tag_ids=[python.id])
        ranked = rank_for_user(self.alice, self.now)
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0].post.id, post.id)
        self.assertAlmostEqual(
            ranked[0].score, 5 + 10 + 2 * math.log(1 + 3) - 12 / 12)

    def test_every_tag_of_a_post_counts_and_a_muted_down_tag_subtracts(self):
        python = self.tag('python')
        rust = self.tag('rust')
        self.add_post(self.bob, hours_old=0, tags=['python', 'rust'])
        self.signal('follow_tag', tag_ids=[python.id])
        self.signal('show_less', tag_ids=[rust.id])
        ranked = rank_for_user(self.alice, self.now)
        self.assertAlmostEqual(ranked[0].score, 5 - 3)
        self.assertEqual((ranked[0].factor, ranked[0].factor_ref),
                         ('tag', python.id))

    def test_the_factor_is_the_largest_of_author_tag_and_popularity(self):
        python = self.tag('python')
        by_author = self.add_post(self.bob, hours_old=2)
        by_tag = self.add_post(self.carol, hours_old=2, tags=['python'])
        by_likes = self.add_post(self.dave, hours_old=2, likes=5)
        self.signal('follow_author', author_id=self.bob.id)
        self.signal('follow_tag', tag_ids=[python.id])
        self.signal('follow_tag', tag_ids=[python.id])
        ranked = {entry.post.id: entry
                  for entry in rank_for_user(self.alice, self.now)}
        self.assertEqual((ranked[by_author.id].factor,
                          ranked[by_author.id].factor_ref),
                         ('author', self.bob.id))
        self.assertEqual((ranked[by_tag.id].factor,
                          ranked[by_tag.id].factor_ref),
                         ('tag', python.id))
        self.assertEqual((ranked[by_likes.id].factor,
                          ranked[by_likes.id].factor_ref),
                         ('popular', None))

    def test_the_best_of_several_tags_is_the_factor(self):
        python = self.tag('python')
        rust = self.tag('rust')
        self.add_post(self.bob, tags=['python', 'rust'])
        self.signal('follow_tag', tag_ids=[python.id])
        self.signal('follow_tag', tag_ids=[rust.id])
        self.signal('like', author_id=self.dave.id, tag_ids=[rust.id])
        ranked = rank_for_user(self.alice, self.now)
        self.assertEqual((ranked[0].factor, ranked[0].factor_ref),
                         ('tag', rust.id))

    def test_a_liked_author_beats_a_more_popular_stranger(self):
        liked = self.add_post(self.bob, hours_old=3)
        popular = self.add_post(self.carol, hours_old=3, likes=8)
        self.signal('follow_author', author_id=self.bob.id)
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [liked.id, popular.id])

    def test_a_disliked_author_ranks_below_everyone_else(self):
        disliked = self.add_post(self.bob, hours_old=1, likes=2)
        other = self.add_post(self.carol, hours_old=1)
        self.signal('show_less', author_id=self.bob.id)
        ranked = rank_for_user(self.alice, self.now)
        self.assertEqual(self.ids(ranked), [other.id, disliked.id])
        self.assertEqual(ranked[1].factor, 'popular')

    def test_a_negative_affinity_alone_still_ranks_by_the_formula(self):
        old_popular = self.add_post(self.carol, hours_old=100, likes=8)
        fresh = self.add_post(self.dave, hours_old=0)
        self.signal('show_less', author_id=self.bob.id)
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [fresh.id, old_popular.id])

    def test_older_posts_lose_a_twelfth_of_a_point_an_hour(self):
        old = self.add_post(self.bob, hours_old=48, likes=2)
        fresh = self.add_post(self.carol, hours_old=1, likes=1)
        self.signal('follow_author', author_id=self.dave.id)
        ranked = rank_for_user(self.alice, self.now)
        self.assertEqual(self.ids(ranked), [fresh.id, old.id])
        self.assertAlmostEqual(ranked[1].score,
                               2 * math.log(3) - 48 / 12)

    def test_equal_scores_go_to_the_higher_post_id(self):
        when = self.now - timedelta(hours=2)
        lower = self.add_post(self.bob, when=when)
        higher = self.add_post(self.bob, when=when)
        self.signal('follow_author', author_id=self.bob.id)
        ranked = rank_for_user(self.alice, self.now)
        self.assertEqual(self.ids(ranked), [higher.id, lower.id])
        self.assertEqual(ranked[0].score, ranked[1].score)

    def test_equal_scores_ignore_which_post_is_newer(self):
        newer = self.add_post(self.carol, when=self.now)
        older = self.add_post(self.bob, hours_old=12)
        self.signal('follow_author', author_id=self.bob.id)
        self.signal('like', author_id=self.carol.id)
        self.signal('like', author_id=self.carol.id)
        ranked = rank_for_user(self.alice, self.now)
        self.assertEqual(ranked[0].score, ranked[1].score)
        self.assertGreater(older.id, newer.id)
        self.assertEqual(self.ids(ranked), [older.id, newer.id])

    def test_equal_likes_go_to_the_higher_post_id_for_a_new_user(self):
        lower = self.add_post(self.bob, hours_old=1, likes=2)
        higher = self.add_post(self.carol, hours_old=9, likes=2)
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [higher.id, lower.id])

    def test_a_users_own_posts_are_never_recommended_to_them(self):
        python = self.tag('python')
        self.add_post(self.alice, hours_old=1, likes=5, tags=['python'])
        other = self.add_post(self.bob, hours_old=2, likes=1)
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [other.id])
        self.signal('follow_tag', tag_ids=[python.id])
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [other.id])

    def test_only_the_last_seven_days_compete(self):
        inside = self.add_post(self.bob, hours_old=6.9 * 24)
        self.add_post(self.bob, hours_old=7.1 * 24)
        self.signal('follow_author', author_id=self.bob.id)
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [inside.id])

    def test_the_limit_cuts_the_list(self):
        for n in range(5):
            self.add_post(self.bob, hours_old=n + 1)
        self.signal('follow_author', author_id=self.bob.id)
        self.assertEqual(len(rank_for_user(self.alice, self.now, 3)), 3)
        self.assertEqual(rank_for_user(self.alice, self.now, 0), [])

    def test_a_new_user_gets_the_most_liked_posts_of_the_week(self):
        three = self.add_post(self.bob, hours_old=1, likes=3)
        five = self.add_post(self.bob, hours_old=100, likes=5)
        three_newer = self.add_post(self.carol, hours_old=0.5, likes=3)
        none = self.add_post(self.carol, hours_old=0.1)
        self.add_post(self.carol, hours_old=9 * 24, likes=7)
        ranked = rank_for_user(self.alice, self.now)
        self.assertEqual(self.ids(ranked),
                         [five.id, three_newer.id, three.id, none.id])
        for entry in ranked:
            self.assertEqual((entry.factor, entry.factor_ref),
                             ('popular', None))
        self.assertAlmostEqual(ranked[0].score, 2 * math.log(6))

    def test_an_affinity_of_zero_is_still_a_new_user(self):
        db.session.add(Affinity(user_id=self.alice.id, kind='author',
                                ref_id=self.bob.id, score=0.0,
                                updated_at=self.now))
        db.session.commit()
        liked = self.add_post(self.bob, hours_old=50, likes=2)
        fresh = self.add_post(self.carol, hours_old=0)
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [liked.id, fresh.id])

    def test_a_decayed_affinity_still_counts(self):
        self.signal('follow_author', author_id=self.bob.id)
        later = self.now + timedelta(days=100)
        by_author = self.add_post(self.bob,
                                  when=later - timedelta(minutes=62))
        newer = self.add_post(self.carol, when=later - timedelta(minutes=60))
        ranked = rank_for_user(self.alice, later)
        self.assertEqual(self.ids(ranked), [by_author.id, newer.id])
        self.assertEqual(ranked[0].factor, 'author')
        self.assertAlmostEqual(
            ranked[0].score, 5 * 0.5 ** (100 / 14) - (62 / 60) / 12)

    def test_a_timezone_aware_now_ranks_the_same(self):
        post = self.add_post(self.bob, likes=1)
        ranked = rank_for_user(self.alice,
                               self.now.replace(tzinfo=timezone.utc))
        self.assertEqual(self.ids(ranked), [post.id])

    def test_a_post_hidden_muted_or_blocked_never_ranks(self):
        visible = self.add_post(self.bob, body='fine')
        self.add_post(self.bob, body='hidden', hidden=True)
        self.add_post(self.bob, body='a big SPOILER here')
        self.add_post(self.bob, body='sporty', tags=['sports'])
        self.add_post(self.carol, body='by a muted person')
        self.add_post(self.dave, body='by a blocked person')
        blocker = self.fans[0]
        self.add_post(blocker, body='by someone who blocked me')
        db.session.add_all([
            MutedTerm(user_id=self.alice.id, kind='word', value='spoiler'),
            MutedTerm(user_id=self.alice.id, kind='tag', value='sports'),
            UserMute(user_id=self.alice.id, muted_user_id=self.carol.id),
            UserBlock(blocker_id=self.alice.id, blocked_id=self.dave.id),
            UserBlock(blocker_id=blocker.id, blocked_id=self.alice.id)])
        db.session.commit()
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [visible.id])
        self.signal('follow_author', author_id=self.carol.id)
        self.signal('follow_author', author_id=self.dave.id)
        self.assertEqual(self.ids(rank_for_user(self.alice, self.now)),
                         [visible.id])

    def test_the_pool_is_bounded_per_age_band_and_per_affinity(self):
        python = self.tag('python')
        top = self.add_post(self.dave, hours_old=50, likes=5)
        second = self.add_post(self.dave, hours_old=51, likes=4)
        third = self.add_post(self.dave, hours_old=52, likes=3)
        other_band = self.add_post(self.dave, hours_old=25, likes=1)
        unliked = self.add_post(self.dave, hours_old=26)
        newest = self.add_post(self.carol, hours_old=1)
        newer = self.add_post(self.carol, hours_old=2)
        by_author = [self.add_post(self.bob, hours_old=100 + n)
                     for n in range(3)]
        by_tag = [self.add_post(self.fans[0], hours_old=110 + n,
                                tags=['python']) for n in range(3)]
        self.add_post(self.alice, hours_old=0.1, likes=8)
        self.signal('follow_author', author_id=self.bob.id)
        self.signal('follow_tag', tag_ids=[python.id])
        query = candidate_query(self.alice, self.now)
        rows = pooled_rows(self.alice, query, WeekLikes(self.now), 2,
                           per_band=2, per_affinity=2)
        expected = [top, second, other_band, newest, newer,
                    *by_author[:2], *by_tag[:2]]
        self.assertEqual({row.id for row in rows},
                         {post.id for post in expected})
        self.assertEqual(len(rows), len(expected))
        left_out = [third, unliked, by_author[2], by_tag[2]]
        self.assertFalse({post.id for post in left_out}
                         & {row.id for row in rows})

    def test_a_balanced_post_makes_the_list_though_no_extreme_picks_it(self):
        self.signal('follow_author', author_id=self.carol.id)
        self.add_post(self.carol, hours_old=100)
        for n in range(3):
            self.add_post(self.dave, hours_old=150 + n, likes=8)
            self.add_post(self.dave, hours_old=1 + n / 10)
        balanced = self.add_post(self.dave, hours_old=30, likes=4)
        exact = rank_for_user(self.alice, self.now, 3)
        with mock.patch('app.feed.ranking.POOL_PER_BAND', 2), \
                mock.patch('app.feed.ranking.POOL_NEWEST', 2), \
                mock.patch('app.feed.ranking.POOL_PER_AFFINITY', 2):
            pooled = rank_for_user(self.alice, self.now, 3)
        self.assertEqual(exact[0].post.id, balanced.id)
        self.assertEqual(self.ids(pooled), self.ids(exact))

    def test_the_weeks_likes_are_counted_by_post_and_grouped_by_band(self):
        low = self.add_post(self.bob, hours_old=2, likes=1)
        high = self.add_post(self.bob, hours_old=3, likes=3)
        tie = self.add_post(self.carol, hours_old=4, likes=1)
        old = self.add_post(self.carol, hours_old=26, likes=2)
        self.add_post(self.dave, hours_old=5)
        self.add_post(self.dave, hours_old=24 * 8, likes=4)
        week = WeekLikes(self.now)
        self.assertEqual(week.counts, {low.id: 1, high.id: 3, tie.id: 1,
                                       old.id: 2})
        self.assertEqual(week.most_liked, [high.id, old.id, tie.id, low.id])
        self.assertEqual(week.bands, {0: [high.id, tie.id, low.id],
                                      4: [old.id]})
        self.assertEqual(week.likes(low.id), 1)
        self.assertEqual(week.likes(0), 0)
        self.assertEqual(week.top_of_each_band(1), [high.id, old.id])
        self.assertEqual(
            len(self.run_statements(lambda: WeekLikes(self.now))), 1)

    def test_there_is_a_band_for_every_six_hours_of_the_week(self):
        edge = self.add_post(self.bob, when=self.now - timedelta(days=7),
                             likes=1)
        inside = self.add_post(self.bob, when=self.now - timedelta(
            days=7, seconds=-1), likes=1)
        outside = self.add_post(self.bob, when=self.now - timedelta(
            days=7, seconds=1), likes=1)
        self.assertEqual(BANDS, 29)
        week = WeekLikes(self.now)
        self.assertEqual(week.bands, {28: [edge.id], 27: [inside.id]})
        self.assertNotIn(outside.id, week.counts)

    def test_a_shared_week_spares_each_user_the_grouped_count(self):
        self.add_post(self.bob, likes=2)
        self.signal('follow_author', author_id=self.bob.id)
        week = WeekLikes(self.now)
        for user in (self.alice, self.dave):
            statements = self.run_statements(
                lambda: rank_for_user(user, self.now, week_likes=week))
            self.assertFalse([sql for sql in statements if 'GROUP BY' in sql])
        statements = self.run_statements(
            lambda: rank_for_user(self.dave, self.now))
        self.assertEqual(
            len([sql for sql in statements if 'GROUP BY' in sql]), 1)

    def test_the_statements_per_user_do_not_grow_with_the_posts(self):
        python = self.tag('python')
        for n in range(4):
            self.add_post(self.bob, hours_old=n + 1, likes=n,
                          tags=['python'])
        self.signal('follow_author', author_id=self.bob.id)
        self.signal('follow_tag', tag_ids=[python.id])
        later = self.now + timedelta(minutes=1)
        users = (self.alice, self.dave)
        for user in users:
            refresh_user(user, self.now - timedelta(minutes=1))
        few = [self.count_statements(lambda: refresh_user(user, self.now))
               for user in users]
        for n in range(30):
            self.add_post(self.carol, hours_old=n + 1, likes=n % 5,
                          tags=['python'])
        many = [self.count_statements(lambda: refresh_user(user, later))
                for user in users]
        self.assertEqual(many, few)
        self.assertLessEqual(max(many), 20)

    def test_an_admin_does_not_see_hidden_posts_either(self):
        self.alice.is_admin = True
        self.add_post(self.bob, hidden=True)
        db.session.commit()
        self.assertEqual(rank_for_user(self.alice, self.now), [])


class WhyTests(ForYouCase):
    def entry(self, factor, ref=None):
        return Ranked(post=None, score=0.0, factor=factor, factor_ref=ref)

    def test_an_author_the_user_likes(self):
        self.assertEqual(
            why_text(self.entry('author', self.bob.id), self.alice),
            'You often like posts from @bob')

    def test_a_tag_the_user_follows(self):
        python = self.tag('python')
        db.session.add(TagFollow(user_id=self.alice.id, tag_id=python.id))
        db.session.commit()
        self.assertEqual(
            why_text(self.entry('tag', python.id), self.alice),
            'Tagged #python, which you follow')

    def test_a_tag_the_user_only_likes(self):
        rust = self.tag('rust')
        self.assertEqual(
            why_text(self.entry('tag', rust.id), self.alice),
            'You often like posts tagged #rust')

    def test_popular_posts(self):
        self.assertEqual(why_text(self.entry('popular'), self.alice),
                         'Popular this week')

    def test_a_reason_that_has_gone_falls_back_to_popular(self):
        self.assertEqual(why_text(self.entry('author', 9999), self.alice),
                         'Popular this week')
        self.assertEqual(why_text(self.entry('tag', 9999), self.alice),
                         'Popular this week')

    def test_a_page_of_lines_costs_two_queries(self):
        python = self.tag('python')
        rust = self.tag('rust')
        db.session.add(TagFollow(user_id=self.alice.id, tag_id=python.id))
        db.session.commit()
        entries = [self.entry('author', self.bob.id),
                   self.entry('author', self.carol.id),
                   self.entry('tag', python.id), self.entry('tag', rust.id),
                   self.entry('popular'), self.entry('tag', 9999)]
        self.assertIsNotNone(self.alice.id)
        lines = []
        statements = self.count_statements(
            lambda: lines.extend(why_texts(entries, self.alice)))
        self.assertEqual(lines, [
            'You often like posts from @bob',
            'You often like posts from @carol',
            'Tagged #python, which you follow',
            'You often like posts tagged #rust',
            'Popular this week', 'Popular this week'])
        self.assertEqual(statements, 2)

    def test_a_stored_entry_reads_the_same_as_a_ranked_one(self):
        entry = ForYouEntry(user_id=self.alice.id, rank=1, post_id=1,
                            score=1.0, factor='author',
                            factor_ref=self.bob.id)
        self.assertEqual(why_text(entry, self.alice),
                         'You often like posts from @bob')


class JobTests(ForYouCase):
    def see(self, *users):
        db.session.execute(sa.update(User).values(last_seen=None))
        for user, days in users:
            user.last_seen = self.now - timedelta(days=days)
        db.session.commit()

    def test_the_job_covers_users_seen_in_the_last_week(self):
        self.see((self.alice, 1), (self.bob, 6.9), (self.carol, 8))
        post = self.add_post(self.dave, likes=1)
        counts = for_you_job(self.now)
        self.assertEqual(counts, {'processed': 2, 'skipped': 0,
                                  'entries': 2, 'failed': 0})
        self.assertEqual(self.stored_post_ids(self.alice), [post.id])
        self.assertEqual(self.stored_post_ids(self.bob), [post.id])
        self.assertEqual(self.stored_post_ids(self.carol), [])
        runs = set(db.session.scalars(sa.select(ForYouRun.user_id)))
        self.assertEqual(runs, {self.alice.id, self.bob.id})

    def test_the_job_counts_the_weeks_likes_once_for_every_user(self):
        self.see((self.alice, 0), (self.bob, 0), (self.carol, 0))
        self.add_post(self.dave, likes=2)
        statements = self.run_statements(lambda: for_you_job(self.now))
        grouped = [sql for sql in statements
                   if 'GROUP BY' in sql and 'post_like' in sql]
        self.assertEqual(len(grouped), 1)
        self.assertEqual(len(self.stored_post_ids(self.alice)), 1)
        self.assertEqual(len(self.stored_post_ids(self.carol)), 1)

    def test_the_entries_hold_rank_score_and_factor(self):
        self.see((self.alice, 0))
        first = self.add_post(self.bob, hours_old=1, likes=4)
        second = self.add_post(self.carol, hours_old=1, likes=1)
        self.signal('follow_author', author_id=self.carol.id)
        for_you_job(self.now)
        rows = db.session.execute(
            sa.select(ForYouEntry).where(
                ForYouEntry.user_id == self.alice.id)
            .order_by(ForYouEntry.rank)).scalars().all()
        self.assertEqual([row.rank for row in rows], [1, 2])
        self.assertEqual([row.post_id for row in rows],
                         [second.id, first.id])
        self.assertEqual((rows[0].factor, rows[0].factor_ref),
                         ('author', self.carol.id))
        self.assertEqual((rows[1].factor, rows[1].factor_ref),
                         ('popular', None))
        self.assertAlmostEqual(rows[0].score,
                               5 + 2 * math.log(2) - 1 / 12)

    def test_running_twice_leaves_each_user_one_list(self):
        self.see((self.alice, 0), (self.bob, 0))
        for n in range(3):
            self.add_post(self.carol, hours_old=n + 1, likes=n)
        for_you_job(self.now)
        first = self.stored_post_ids(self.alice)
        for_you_job(self.now)
        self.assertEqual(self.stored_post_ids(self.alice), first)
        self.assertEqual(len(first), 3)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(ForYouEntry)), 6)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(ForYouRun)), 2)

    def test_a_rebuild_replaces_what_the_list_held(self):
        self.see((self.alice, 0))
        old = self.add_post(self.bob, hours_old=2, likes=1)
        for_you_job(self.now)
        self.assertEqual(self.stored_post_ids(self.alice), [old.id])
        db.session.execute(sa.update(Post).where(Post.id == old.id).values(
            hidden=True))
        new = self.add_post(self.bob, hours_old=1, likes=2)
        db.session.commit()
        for_you_job(self.now)
        self.assertEqual(self.stored_post_ids(self.alice), [new.id])

    def test_a_list_holds_the_top_two_hundred(self):
        self.see((self.alice, 0))
        db.session.add_all([
            Post(body=f'post {n}', author=self.bob,
                 timestamp=self.now - timedelta(minutes=n))
            for n in range(205)])
        db.session.commit()
        self.assertEqual(for_you_job(self.now)['entries'], 200)
        ranks = list(db.session.scalars(
            sa.select(ForYouEntry.rank).where(
                ForYouEntry.user_id == self.alice.id)
            .order_by(ForYouEntry.rank)))
        self.assertEqual(ranks, list(range(1, 201)))

    def test_one_users_failure_leaves_the_others_running(self):
        self.see((self.alice, 0), (self.bob, 0))
        self.add_post(self.carol, likes=1)
        real = rank_for_user

        def fail_for_alice(user, now, limit, week_likes):
            if user.id == self.alice.id:
                raise RuntimeError('secret detail')
            return real(user, now, limit, week_likes)

        with mock.patch('app.feed.for_you.rank_for_user', fail_for_alice), \
                mock.patch.object(self.app.logger, 'error') as log:
            counts = for_you_job(self.now)
        self.assertEqual(counts, {'processed': 1, 'skipped': 0,
                                  'entries': 1, 'failed': 1})
        self.assertEqual(len(self.stored_post_ids(self.bob)), 1)
        self.assertEqual(self.stored_post_ids(self.alice), [])
        self.assertNotIn('secret detail', str(log.call_args))
        self.assertIn('RuntimeError', str(log.call_args))

    def test_the_job_serves_the_oldest_list_first(self):
        self.see((self.alice, 0), (self.bob, 0), (self.carol, 0))
        db.session.add_all([
            ForYouRun(user_id=self.alice.id,
                      computed_at=self.now - timedelta(hours=1)),
            ForYouRun(user_id=self.bob.id,
                      computed_at=self.now - timedelta(hours=3))])
        db.session.commit()
        order = []
        real = refresh_user

        def record(user, now=None, week_likes=None):
            order.append(user.id)
            return real(user, now, week_likes)

        with mock.patch('app.feed.for_you.refresh_user', record):
            for_you_job(self.now)
        self.assertEqual(order, [self.carol.id, self.bob.id, self.alice.id])

    def test_the_job_stops_when_its_time_budget_is_spent(self):
        self.see((self.alice, 0), (self.bob, 0), (self.carol, 0),
                 (self.dave, 0))
        self.add_post(self.fans[0], likes=1)
        ticks = [0.0]
        order = []
        real = refresh_user

        def slow(user, now=None, week_likes=None):
            ticks[0] += 200
            order.append(user.id)
            return real(user, now, week_likes)

        with mock.patch('app.feed.for_you.refresh_user', slow):
            counts = for_you_job(self.now, clock=lambda: ticks[0],
                                 budget=300)
        self.assertEqual(counts, {'processed': 2, 'skipped': 2,
                                  'entries': 2, 'failed': 0})
        self.assertEqual(order, [self.alice.id, self.bob.id])
        order.clear()
        with mock.patch('app.feed.for_you.refresh_user', slow):
            counts = for_you_job(self.now)
        self.assertEqual(order[:2], [self.carol.id, self.dave.id])
        self.assertEqual(counts['processed'], 4)
        self.assertEqual(counts['skipped'], 0)

    def test_the_default_budget_is_five_minutes_of_wall_clock(self):
        self.assertEqual(JOB_BUDGET_SECONDS, 300)
        parameters = inspect.signature(for_you_job).parameters
        self.assertEqual(parameters['budget'].default, 300)
        self.assertIs(parameters['clock'].default, time.monotonic)

    def test_the_job_with_nobody_to_serve_does_nothing(self):
        self.see()
        self.assertEqual(for_you_job(self.now),
                         {'processed': 0, 'skipped': 0, 'entries': 0,
                          'failed': 0})

    def test_refreshing_a_user_with_nothing_to_show_still_records_a_run(self):
        self.assertEqual(refresh_user(self.alice, self.now), 0)
        self.assertIsNotNone(db.session.get(ForYouRun, self.alice.id))


class ReaderTests(ForYouCase):
    def posts_by_likes(self, count):
        return [self.add_post(self.bob, hours_old=1, likes=likes)
                for likes in range(count, 0, -1)]

    def test_a_new_user_with_no_list_yet_gets_the_most_liked_posts(self):
        posts = self.posts_by_likes(3)
        self.assertIsNone(db.session.get(ForYouRun, self.alice.id))
        items, cursor = read_page(self.alice)
        self.assertEqual([item['id'] for item in items],
                         [post.id for post in posts])
        self.assertEqual({item['why'] for item in items},
                         {'Popular this week'})
        self.assertIsNone(cursor)
        self.assertIsNotNone(db.session.get(ForYouRun, self.alice.id))

    def test_an_item_is_the_post_as_the_api_shows_it_with_a_why_line(self):
        python = self.tag('python')
        post = self.add_post(self.bob, likes=2, tags=['python'])
        self.signal('follow_tag', tag_ids=[python.id])
        refresh_user(self.alice, self.now)
        (item,), _ = read_page(self.alice)
        self.assertEqual(
            set(item) - {'why'},
            {'id', 'body', 'timestamp', 'language', 'gif_url',
             'content_warning', 'user_id', 'username', 'tags', 'like_count',
             'edited_at', 'article_id', 'bot', 'sponsored_by'})
        self.assertEqual(item['id'], post.id)
        self.assertEqual(item['tags'], ['python'])
        self.assertEqual(item['like_count'], 2)
        self.assertEqual(item['why'], 'You often like posts tagged #python')

    def test_pages_follow_the_cursor_to_the_end(self):
        posts = self.posts_by_likes(5)
        refresh_user(self.alice, self.now)
        seen, cursor, cursors = [], None, []
        while True:
            items, cursor = read_page(self.alice, cursor, 2)
            seen.append([item['id'] for item in items])
            if cursor is None:
                break
            cursors.append(cursor)
        self.assertEqual(seen, [[posts[0].id, posts[1].id],
                                [posts[2].id, posts[3].id], [posts[4].id]])
        self.assertEqual(len(set(cursors)), 2)
        self.assertTrue(all(isinstance(cursor, str) for cursor in cursors))

    def test_a_list_that_ends_on_a_page_boundary_has_no_next_cursor(self):
        self.posts_by_likes(4)
        refresh_user(self.alice, self.now)
        _, cursor = read_page(self.alice, None, 2)
        items, cursor = read_page(self.alice, cursor, 2)
        self.assertEqual(len(items), 2)
        self.assertIsNone(cursor)

    def test_a_cursor_that_is_not_ours_is_the_first_page(self):
        self.posts_by_likes(3)
        refresh_user(self.alice, self.now)
        first, _ = read_page(self.alice, None, 2)
        old_rank_cursor = base64.urlsafe_b64encode(b'r2').decode().rstrip('=')
        wrong_shapes = [base64.urlsafe_b64encode(text).decode().rstrip('=')
                        for text in (b's1.5', b's:3', b'sx:3', b's1.5:x',
                                     b's1e+999:3', b's1.5:99999999999')]
        for cursor in ('not a cursor', 'eDE', 'cg', '!!!!', 'cjEyYw',
                       '\u00e9', 'caf\u00e9==', '\u0660\u0661\u0662',
                       old_rank_cursor, *wrong_shapes):
            items, _ = read_page(self.alice, cursor, 2)
            self.assertEqual(items, first, cursor)

    def test_a_cursor_takes_every_score_the_code_can_emit(self):
        for score in (0.0, -0.0833, 12345.5, -123456.789, 99999999999999.9,
                      123456789012345.0, 1e16, 1.5e-7, 5e-324, 0.1 + 0.2,
                      0.00012345678901234567, 1.7976931348623157e308, -1e-5):
            self.assertEqual(decode_cursor(encode_cursor(score, 42)),
                             (score, 42), score)

    def test_paging_survives_scores_of_five_or_more_digits(self):
        posts = [self.add_post(self.bob, hours_old=n + 1) for n in range(5)]
        refresh_user(self.alice, self.now)
        for rank, post in enumerate(posts):
            db.session.execute(sa.update(ForYouEntry).where(
                ForYouEntry.user_id == self.alice.id,
                ForYouEntry.post_id == post.id
            ).values(score=250000.5 - 100000 * rank))
        db.session.commit()
        seen, cursor = [], None
        for _ in range(len(posts)):
            items, cursor = read_page(self.alice, cursor, 2)
            seen += [item['id'] for item in items]
            if cursor is None:
                break
        self.assertEqual(seen, [post.id for post in posts])
        self.assertIsNone(cursor)

    def test_a_cursor_is_opaque_and_names_the_last_post_shown(self):
        posts = self.posts_by_likes(3)
        refresh_user(self.alice, self.now)
        _, cursor = read_page(self.alice, None, 1)
        self.assertRegex(cursor, r'^[A-Za-z0-9_-]+$')
        text = base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4))
        self.assertEqual(text.decode(),
                         f's{2 * math.log1p(3)!r}:{posts[0].id}')

    def test_a_rebuild_between_two_pages_neither_skips_nor_repeats(self):
        posts = self.posts_by_likes(5)
        refresh_user(self.alice, self.now)
        items, cursor = read_page(self.alice, None, 2)
        self.assertEqual([item['id'] for item in items],
                         [posts[0].id, posts[1].id])
        newcomer = self.add_post(self.carol, hours_old=0.5, likes=8)
        refresh_user(self.alice, self.now)
        self.assertEqual(self.stored_post_ids(self.alice)[0], newcomer.id)
        items, cursor = read_page(self.alice, cursor, 2)
        self.assertEqual([item['id'] for item in items],
                         [posts[2].id, posts[3].id])
        items, cursor = read_page(self.alice, cursor, 2)
        self.assertEqual([item['id'] for item in items], [posts[4].id])
        self.assertIsNone(cursor)

    def test_a_rebuild_that_drops_a_seen_post_does_not_skip_an_unseen_one(
            self):
        posts = self.posts_by_likes(5)
        refresh_user(self.alice, self.now)
        _, cursor = read_page(self.alice, None, 2)
        posts[0].hidden = True
        db.session.commit()
        refresh_user(self.alice, self.now)
        items, cursor = read_page(self.alice, cursor, 2)
        self.assertEqual([item['id'] for item in items],
                         [posts[2].id, posts[3].id])
        items, cursor = read_page(self.alice, cursor, 2)
        self.assertEqual([item['id'] for item in items], [posts[4].id])

    def test_a_page_follows_the_cursor_through_equal_scores(self):
        posts = [self.add_post(self.bob, hours_old=1, likes=2)
                 for _ in range(5)]
        refresh_user(self.alice, self.now)
        seen, cursor = [], None
        while True:
            items, cursor = read_page(self.alice, cursor, 2)
            seen += [item['id'] for item in items]
            if cursor is None:
                break
        self.assertEqual(seen, [post.id for post in reversed(posts)])

    def test_the_page_size_is_kept_between_one_and_fifty(self):
        db.session.add_all([
            Post(body=f'post {n}', author=self.bob,
                 timestamp=self.now - timedelta(minutes=n))
            for n in range(55)])
        db.session.commit()
        items, cursor = read_page(self.alice, None, 500)
        self.assertEqual(len(items), 50)
        self.assertIsNotNone(cursor)
        self.assertEqual(len(read_page(self.alice, None, -3)[0]), 1)
        self.assertEqual(len(read_page(self.alice, None, 0)[0]), 1)
        self.assertEqual(len(read_page(self.alice, None, 7)[0]), 7)

    def test_a_users_own_posts_are_not_in_their_feed(self):
        self.add_post(self.alice, likes=5)
        other = self.add_post(self.bob, likes=1)
        items, _ = read_page(self.alice)
        self.assertEqual([item['id'] for item in items], [other.id])

    def test_a_post_hidden_since_the_run_never_shows(self):
        posts = self.posts_by_likes(4)
        refresh_user(self.alice, self.now)
        posts[1].hidden = True
        db.session.commit()
        self.assertEqual(len(self.stored_post_ids(self.alice)), 4)
        items, cursor = read_page(self.alice, None, 2)
        self.assertEqual([item['id'] for item in items],
                         [posts[0].id, posts[2].id])
        items, cursor = read_page(self.alice, cursor, 2)
        self.assertEqual([item['id'] for item in items], [posts[3].id])
        self.assertIsNone(cursor)

    def test_a_post_muted_or_blocked_since_the_run_never_shows(self):
        self.add_post(self.bob, likes=3)
        self.add_post(self.carol, likes=2)
        by_dave = self.add_post(self.dave, likes=1)
        self.add_post(self.fans[0], body='a loud word', likes=0)
        refresh_user(self.alice, self.now)
        db.session.add_all([
            UserMute(user_id=self.alice.id, muted_user_id=self.bob.id),
            UserBlock(blocker_id=self.carol.id, blocked_id=self.alice.id),
            MutedTerm(user_id=self.alice.id, kind='word', value='LOUD')])
        db.session.commit()
        items, _ = read_page(self.alice)
        self.assertEqual([item['id'] for item in items], [by_dave.id])
        self.assertEqual(len(self.stored_post_ids(self.alice)), 4)

    def test_an_empty_feed_is_an_empty_page(self):
        self.assertEqual(read_page(self.alice), ([], None))

    def test_the_page_size_defaults_to_the_site_setting(self):
        self.app.config['POSTS_PER_PAGE'] = 2
        self.posts_by_likes(3)
        items, cursor = read_page(self.alice)
        self.assertEqual(len(items), 2)
        self.assertIsNotNone(cursor)

    def test_one_users_list_is_not_anothers(self):
        post = self.add_post(self.bob, likes=1)
        refresh_user(self.alice, self.now)
        refresh_user(self.carol, self.now)
        db.session.execute(sa.delete(ForYouEntry).where(
            ForYouEntry.user_id == self.carol.id))
        db.session.commit()
        self.assertEqual([item['id'] for item in read_page(self.alice)[0]],
                         [post.id])
        self.assertEqual(read_page(self.carol)[0], [])


class ShowLessTests(ForYouCase):
    def test_show_less_lowers_the_authors_posts_at_the_next_rebuild(self):
        python = self.tag('python')
        first = self.add_post(self.bob, hours_old=1, tags=['python'])
        second = self.add_post(self.bob, hours_old=2)
        other = self.add_post(self.carol, hours_old=1, likes=1)
        self.signal('follow_author', author_id=self.bob.id)
        refresh_user(self.alice, self.now)
        self.assertEqual(self.stored_post_ids(self.alice),
                         [first.id, second.id, other.id])
        show_less(self.alice, first)
        self.assertAlmostEqual(
            self.affinity('author', self.bob.id, self.now), 1, places=3)
        self.assertAlmostEqual(
            self.affinity('tag', python.id, self.now), -3, places=3)
        refresh_user(self.alice, self.now)
        self.assertEqual(self.stored_post_ids(self.alice),
                         [other.id, second.id, first.id])

    def test_the_post_is_gone_from_the_list_at_once(self):
        first = self.add_post(self.bob, hours_old=1, likes=2)
        second = self.add_post(self.bob, hours_old=1, likes=1)
        refresh_user(self.alice, self.now)
        show_less(self.alice, first)
        self.assertEqual(self.stored_post_ids(self.alice), [second.id])
        self.assertEqual([item['id'] for item in read_page(self.alice)[0]],
                         [second.id])

    def test_it_leaves_other_users_lists_alone(self):
        post = self.add_post(self.bob, likes=1)
        refresh_user(self.alice, self.now)
        refresh_user(self.carol, self.now)
        show_less(self.alice, post)
        self.assertEqual(self.stored_post_ids(self.carol), [post.id])

    def test_showing_less_of_your_own_post_is_a_400(self):
        python = self.tag('python')
        own = self.add_post(self.alice, tags=['python'])
        with self.assertRaises(FeedError) as caught:
            show_less(self.alice, own)
        self.assertEqual(caught.exception.status, 400)
        self.assertIsNone(self.affinity('author', self.alice.id))
        self.assertIsNone(self.affinity('tag', python.id))

    def test_a_missing_hidden_or_blocked_post_is_a_404(self):
        hidden = self.add_post(self.bob, hidden=True)
        blocked = self.add_post(self.carol)
        unsaved = Post(body='never saved', user_id=self.bob.id)
        db.session.add(UserBlock(blocker_id=self.alice.id,
                                 blocked_id=self.carol.id))
        db.session.commit()
        for post in (None, unsaved, hidden, blocked):
            with self.assertRaises(FeedError) as caught:
                show_less(self.alice, post)
            self.assertEqual(caught.exception.status, 404)
            self.assertIn('post', str(caught.exception.message))
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Affinity)), 0)

    def test_repeating_show_less_cannot_compound_below_the_floor(self):
        python = self.tag('python')
        post = self.add_post(self.bob, hours_old=1, likes=1, tags=['python'])
        refresh_user(self.alice, self.now)
        for _ in range(5):
            show_less(self.alice, post)
        self.assertAlmostEqual(self.affinity('author', self.bob.id), -10,
                               places=6)
        self.assertAlmostEqual(self.affinity('tag', python.id), -10,
                               places=6)
        self.assertEqual(self.stored_post_ids(self.alice), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
