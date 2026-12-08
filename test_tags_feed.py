#!/usr/bin/env python
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import re
import unittest
from unittest import mock
from flask_babel import lazy_gettext as _l
from flask import url_for
from flask_login import AnonymousUserMixin
import sqlalchemy as sa
from app import create_app, db
from app.feed import FeedError
from app.feed import mutes as feed_mutes
from app.feed import tags as feed_tags
from app.feed import trending as feed_trending
from app.feed.mutes import (
    MUTE_LIMIT, add_mute, is_muting_user, list_mutes, mute_user, remove_mute,
    unmute_user)
from app.feed.tags import (
    backfill_tags, followed_tags, follow_tag, get_tag, is_following_tag,
    parse_tags, sync_post_tags, tag_ids_named, tag_name_of, unfollow_tag,
    write_post_tags)
from app.feed.timelines import (
    explore_query, home_query, tag_posts_query, with_authors)
from app.feed.trending import (
    SHOWN, STORED, block_tag, trending_for, trending_job, unblock_tag)
from app.models import (
    Affinity, Article, AuditLog, Event, JobRun, MutedTerm, Post, PostTag, Tag,
    TagFollow, TrendingEntry, User, UserMute)
from config import Config

NOW = datetime(2026, 12, 7, 12, 0, 0)
# a statement that reads or writes the tag or the post_tag table
TAG_STATEMENT = re.compile(r'\b(post_)?tag\b')
# the statement that counts every post a select matches (CountlessPage.total)
POST_COUNT = re.compile(r'count\(\*\) AS count_1\s+FROM \(SELECT post\.')


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class FeedCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        self.admin = self.add_user('admin', is_admin=True)
        db.session.commit()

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

    def add_post(self, author, body, hours_old=0, **fields):
        post = Post(body=body, author=author,
                    timestamp=NOW - timedelta(hours=hours_old), **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def count(self, model):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model))

    def tags_of(self, post):
        return db.session.scalars(
            sa.select(Tag.name).join(PostTag, PostTag.tag_id == Tag.id)
            .where(PostTag.post_id == post.id).order_by(Tag.name)).all()

    def ids(self, query):
        return [post.id for post in db.session.scalars(query)]

    def error_of(self, call, *args):
        with self.assertRaises(FeedError) as caught:
            call(*args)
        return caught.exception

    @contextmanager
    def tag_statements(self):
        """The statements that touch the tag tables while the block runs."""
        seen = []

        def record(connection, cursor, statement, parameters, context,
                   executemany):
            if TAG_STATEMENT.search(statement):
                seen.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            yield seen
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', record)

    def lose_the_race(self, target, interfere):
        """Patch the lookup `target` of app.feed.tags so that the first time
        it runs, another request adds the tag after the lookup has looked:
        `interfere` gets the arguments of the lookup and inserts the row,
        and the lookup still answers what it found before."""
        real = getattr(feed_tags, target)
        raced = []

        def lookup(*args):
            found = real(*args)
            if not raced:
                raced.append(True)
                interfere(*args)
            return found

        return mock.patch('app.feed.tags.' + target, side_effect=lookup)


class ParseTagsTests(unittest.TestCase):
    def test_a_tag_is_a_hash_and_two_to_thirty_word_characters(self):
        self.assertEqual(parse_tags('#a'), [])
        self.assertEqual(parse_tags('#ab'), ['ab'])
        self.assertEqual(parse_tags('#' + 'a' * 30), ['a' * 30])
        self.assertEqual(parse_tags('#' + 'a' * 31), [])
        self.assertEqual(parse_tags('#a_1 and #42'), ['a_1', '42'])

    def test_a_hash_inside_a_word_or_after_a_hash_starts_no_tag(self):
        self.assertEqual(parse_tags('a#bc'), [])
        self.assertEqual(parse_tags('##x'), [])
        self.assertEqual(parse_tags('##xy'), [])
        self.assertEqual(parse_tags('# ab'), [])
        self.assertEqual(parse_tags('a #bc#de'), ['bc'])

    def test_a_tag_is_lower_case_and_kept_once_in_order(self):
        self.assertEqual(parse_tags('#Python and #python and #PYTHON'),
                         ['python'])
        self.assertEqual(parse_tags('#Zed #apple #Zed'), ['zed', 'apple'])

    def test_punctuation_ends_a_tag_and_letters_beyond_ascii_are_part_of_it(
            self):
        self.assertEqual(parse_tags('so #good, really! (#fun)'),
                         ['good', 'fun'])
        self.assertEqual(parse_tags('#café'), ['café'])

    def test_a_word_that_stops_being_a_name_once_lower_cased_is_no_tag(self):
        # a dotted capital I lower-cases to an i and a combining dot, which is
        # not a word character, so the tag page could not be opened
        self.assertIsNone(tag_name_of('\u0130\u0130'))
        self.assertEqual(parse_tags('#\u0130\u0130'), [])
        self.assertEqual(parse_tags('#\u0130\u0130 #ok #Stra\u00dfe'),
                         ['ok', 'stra\u00dfe'])
        for name in parse_tags('#\u0130\u0130 #\u00c0\u00c9 #ok'):
            self.assertEqual(tag_name_of(name), name)

    def test_a_tag_that_is_long_once_lower_cased_is_no_tag(self):
        self.assertEqual(parse_tags('#' + '\u0130' * 16), [])

    def test_text_without_tags_gives_none(self):
        self.assertEqual(parse_tags(''), [])
        self.assertEqual(parse_tags(None), [])
        self.assertEqual(parse_tags('plain words'), [])

    def test_a_name_a_person_typed_is_cleaned_or_refused(self):
        self.assertEqual(tag_name_of('  #Python '), 'python')
        self.assertEqual(tag_name_of('python'), 'python')
        for value in ('', '#', 'a', '##ab', 'two words', None, 5,
                      'a' * 31):
            self.assertIsNone(tag_name_of(value), repr(value))


class SyncTests(FeedCase):
    def test_a_new_post_gets_its_tags(self):
        post = self.add_post(self.alice, 'hello #Cats and #dogs')
        self.assertEqual(self.tags_of(post), ['cats', 'dogs'])

    def test_a_post_without_hashtags_gets_no_rows(self):
        self.add_post(self.alice, 'hello')
        self.assertEqual(self.count(Tag), 0)
        self.assertEqual(self.count(PostTag), 0)

    def test_posts_share_one_tag_row(self):
        first = self.add_post(self.alice, '#cats one')
        second = self.add_post(self.bob, '#CATS two')
        self.assertEqual(self.count(Tag), 1)
        self.assertEqual(self.tags_of(first), ['cats'])
        self.assertEqual(self.tags_of(second), ['cats'])

    def test_posts_added_in_one_flush_share_a_tag_that_is_new(self):
        db.session.add_all([Post(body='#cats one', author=self.alice),
                            Post(body='#cats two', author=self.bob)])
        db.session.commit()
        self.assertEqual(self.count(Tag), 1)
        self.assertEqual(self.count(PostTag), 2)

    def test_a_tag_added_in_the_same_flush_is_reused(self):
        db.session.add(Tag(name='cats'))
        db.session.add(Post(body='#cats one', author=self.alice))
        db.session.commit()
        self.assertEqual(self.count(Tag), 1)
        self.assertEqual(self.count(PostTag), 1)

    def test_a_post_with_a_tag_twice_is_tagged_once(self):
        post = self.add_post(self.alice, '#cats #cats #Cats')
        self.assertEqual(self.tags_of(post), ['cats'])

    def test_a_changed_body_moves_the_tags(self):
        post = self.add_post(self.alice, 'hi #cats #dogs')
        post.body = 'hi #dogs #birds'
        db.session.commit()
        self.assertEqual(self.tags_of(post), ['birds', 'dogs'])
        self.assertEqual(self.count(Tag), 3)

    def test_a_body_edited_to_no_tags_clears_them(self):
        post = self.add_post(self.alice, 'hi #cats')
        post.body = 'hi'
        db.session.commit()
        self.assertEqual(self.tags_of(post), [])

    def test_a_change_to_something_else_leaves_the_tags_alone(self):
        post = self.add_post(self.alice, 'hi #cats')
        post.hidden = True
        post.body = 'hi #cats'
        db.session.commit()
        self.assertEqual(self.tags_of(post), ['cats'])

    def test_called_with_a_post_it_tags_that_post_now(self):
        db.session.execute(sa.insert(Post.__table__), [{
            'body': 'old #cats', 'user_id': self.alice.id,
            'timestamp': NOW}])
        db.session.commit()
        post = db.session.scalars(sa.select(Post)).one()
        self.assertEqual(self.tags_of(post), [])
        sync_post_tags(post)
        self.assertEqual(self.tags_of(post), ['cats'])
        sync_post_tags(post)
        self.assertEqual(self.tags_of(post), ['cats'])

    def test_called_with_a_session_it_flushes_the_tags_of_its_posts(self):
        post = Post(body='new #cats', author=self.alice, timestamp=NOW)
        db.session.add(post)
        sync_post_tags(db.session)
        with db.session.no_autoflush:
            self.assertEqual(self.tags_of(post), ['cats'])
        post.body = 'edited #dogs'
        sync_post_tags(db.session)
        with db.session.no_autoflush:
            self.assertEqual(self.tags_of(post), ['dogs'])

    def test_tags_are_looked_up_and_inserted_in_sorted_order(self):
        # two transactions that add the same new tags in different orders
        # deadlock on Postgres, so the order is the same for everyone
        with mock.patch.object(
                feed_tags, 'find_tags', wraps=feed_tags.find_tags) as find, \
                mock.patch.object(
                    feed_tags, 'insert_ignoring_duplicates',
                    wraps=feed_tags.insert_ignoring_duplicates) as insert:
            ids = tag_ids_named(
                db.session.connection(), ['zebra', 'mango', 'apple', 'mango'])
        self.assertEqual(set(ids), {'apple', 'mango', 'zebra'})
        self.assertEqual(find.call_args_list[0].args[1],
                         ['apple', 'mango', 'zebra'])
        self.assertEqual(insert.call_args.args[2],
                         [{'name': name} for name in
                          ('apple', 'mango', 'zebra')])

    def test_a_flush_inserts_the_new_tags_of_its_posts_in_sorted_order(self):
        self.add_post(self.alice, '#mango one')
        with mock.patch.object(
                feed_tags, 'insert_ignoring_duplicates',
                wraps=feed_tags.insert_ignoring_duplicates) as insert:
            db.session.add_all([
                Post(body='#zebra #mango #kiwi', author=self.alice),
                Post(body='#quince #apple #zebra', author=self.bob)])
            db.session.commit()
        into_tag = [call.args[2] for call in insert.call_args_list
                    if call.args[1] is Tag.__table__]
        self.assertEqual(into_tag, [[{'name': name} for name in
                                     ('apple', 'kiwi', 'quince', 'zebra')]])

    def test_a_flush_takes_a_number_of_statements_that_does_not_grow(self):
        def posts(count, names):
            return [Post(body='post %d %s' % (number, ' '.join(
                        '#' + names[(number + step) % 5]
                        for step in range(3))),
                         author=self.alice, timestamp=NOW)
                    for number in range(count)]

        with self.tag_statements() as small:
            db.session.add_all(posts(20, ['a1', 'a2', 'a3', 'a4', 'a5']))
            db.session.commit()
        with self.tag_statements() as large:
            db.session.add_all(posts(200, ['b1', 'b2', 'b3', 'b4', 'b5']))
            db.session.commit()
        self.assertEqual(self.count(Tag), 10)
        self.assertEqual(self.count(PostTag), 3 * (20 + 200))
        self.assertLessEqual(len(large), 6)
        self.assertEqual(len(small), len(large))

    def test_posts_without_tags_take_no_tag_statement(self):
        with self.tag_statements() as seen:
            db.session.add_all([Post(body='post %d' % number,
                                     author=self.alice, timestamp=NOW)
                                for number in range(20)])
            db.session.commit()
        self.assertEqual(seen, [])

    def test_a_flush_of_new_and_edited_posts_is_one_set_of_statements(self):
        posts = [self.add_post(self.alice, 'old %d #cats' % number)
                 for number in range(5)]
        for post in posts:
            post.body = 'new #dogs #birds'
        db.session.add_all([Post(body='#cats #dogs', author=self.alice)
                            for _ in range(5)])
        with self.tag_statements() as seen:
            db.session.commit()
        self.assertLessEqual(len(seen), 6)
        for post in posts:
            self.assertEqual(self.tags_of(post), ['birds', 'dogs'])
        self.assertEqual(self.count(PostTag), 5 * 2 + 5 * 2)

    def test_a_tag_another_request_made_after_the_lookup_is_used(self):
        def add_cats(connection, names):
            connection.execute(sa.insert(Tag.__table__), [{'name': 'cats'}])

        with self.lose_the_race('find_tags', add_cats):
            post = self.add_post(self.alice, 'hi #cats #dogs')
        self.assertEqual(self.tags_of(post), ['cats', 'dogs'])
        self.assertEqual(self.count(Tag), 2)

    def test_a_row_a_deleted_post_left_behind_does_not_stop_the_next(self):
        first = self.add_post(self.alice, '#cats #dogs')
        next_id = first.id + 1
        # the rows a post of that id left when it was deleted: foreign keys
        # are not enforced on SQLite, so nothing took them away
        db.session.execute(sa.insert(PostTag.__table__), [
            {'post_id': next_id, 'tag_id': get_tag(name).id}
            for name in ('cats', 'dogs')])
        db.session.commit()
        post = self.add_post(self.alice, '#cats #birds')
        self.assertEqual(post.id, next_id)
        self.assertEqual(self.tags_of(post), ['birds', 'cats'])
        self.assertEqual(self.count(PostTag), 4)

    def test_both_listeners_are_attached(self):
        self.assertTrue(sa.event.contains(
            db.session, 'before_flush', sync_post_tags))
        self.assertTrue(sa.event.contains(
            db.session, 'after_flush', write_post_tags))

    def test_a_rolled_back_post_leaves_no_tags(self):
        db.session.add(Post(body='#cats', author=self.alice))
        db.session.flush()
        db.session.rollback()
        self.assertEqual(self.count(Tag), 0)
        self.assertEqual(self.count(PostTag), 0)

    def test_get_tag_ignores_case_and_the_hash(self):
        self.add_post(self.alice, '#cats')
        tag = get_tag('#Cats')
        self.assertEqual(tag.name, 'cats')
        self.assertEqual(get_tag('cats').id, tag.id)
        self.assertIsNone(get_tag('dogs'))
        self.assertIsNone(get_tag('a'))


class BackfillTests(FeedCase):
    def add_untagged(self, *bodies):
        db.session.execute(sa.insert(Post.__table__), [
            {'body': body, 'user_id': self.alice.id, 'timestamp': NOW}
            for body in bodies])
        db.session.commit()

    def test_it_tags_posts_that_have_no_tags(self):
        self.add_untagged('old #cats', 'plain', 'both #cats #dogs')
        result = backfill_tags()
        self.assertEqual(result, {'posts': 3, 'tagged': 2, 'new_tags': 2})
        self.assertEqual(self.count(PostTag), 3)
        self.assertEqual(self.count(Tag), 2)

    def test_a_second_run_changes_nothing(self):
        self.add_untagged('old #cats', 'plain')
        backfill_tags()
        result = backfill_tags()
        self.assertEqual(result['tagged'], 0)
        self.assertEqual(result['new_tags'], 0)
        self.assertEqual(self.count(PostTag), 1)

    def test_a_post_that_is_tagged_already_is_left_alone(self):
        post = self.add_post(self.alice, 'now #cats')
        self.add_untagged('then #dogs')
        result = backfill_tags()
        self.assertEqual(result['posts'], 1)
        self.assertEqual(self.tags_of(post), ['cats'])

    def test_it_reuses_the_tags_that_exist(self):
        self.add_post(self.alice, 'now #cats')
        self.add_untagged('then #cats')
        self.assertEqual(backfill_tags()['new_tags'], 0)
        self.assertEqual(self.count(Tag), 1)
        self.assertEqual(self.count(PostTag), 2)

    def test_it_works_through_several_batches(self):
        self.add_untagged(*['#cats %d' % number for number in range(5)])
        with mock.patch('app.feed.tags.BACKFILL_BATCH', 2):
            result = backfill_tags()
        self.assertEqual(result['posts'], 5)
        self.assertEqual(self.count(PostTag), 5)


class FollowTagTests(FeedCase):
    def test_following_a_tag_by_name_makes_it_and_records_the_signal(self):
        with mock.patch('app.feed.tags.record_signal') as record:
            tag = follow_tag(self.alice, '#Cats')
        self.assertEqual(tag.name, 'cats')
        self.assertTrue(is_following_tag(self.alice, tag))
        self.assertFalse(is_following_tag(self.bob, tag))
        record.assert_called_once_with(
            self.alice.id, 'follow_tag', tag_ids=(tag.id,))

    def test_following_twice_changes_nothing_and_signals_once(self):
        with mock.patch('app.feed.tags.record_signal') as record:
            follow_tag(self.alice, 'cats')
            follow_tag(self.alice, get_tag('cats'))
        self.assertEqual(self.count(TagFollow), 1)
        self.assertEqual(record.call_count, 1)

    def stage_affinity(self):
        """A record_signal that does what the ranking card's does: it stages
        a row on the session and leaves the commit to the caller."""
        def record(user_id, kind, *, tag_ids=()):
            db.session.add(Affinity(user_id=user_id, kind='tag',
                                    ref_id=tag_ids[0], score=5.0,
                                    updated_at=NOW))

        return mock.patch('app.feed.tags.record_signal', side_effect=record)

    def test_the_signal_is_saved_with_the_follow_by_one_commit(self):
        alice_id = self.alice.id
        with self.stage_affinity() as record:
            tag = follow_tag(self.alice, 'cats')
        record.assert_called_once_with(
            alice_id, 'follow_tag', tag_ids=(tag.id,))
        # the request ends and the session is rolled back: what was staged
        # and committed stays, what was not would be gone
        db.session.remove()
        self.assertEqual(self.count(TagFollow), 1)
        affinity = db.session.scalars(sa.select(Affinity)).one()
        self.assertEqual((affinity.user_id, affinity.kind, affinity.ref_id),
                         (alice_id, 'tag', get_tag('cats').id))

    def test_a_signal_that_fails_leaves_no_follow_behind(self):
        with mock.patch('app.feed.tags.record_signal',
                        side_effect=RuntimeError('broken')):
            with self.assertRaises(RuntimeError):
                follow_tag(self.alice, 'cats')
        db.session.rollback()
        self.assertEqual(self.count(TagFollow), 0)

    def test_a_follow_made_meanwhile_gives_the_tag_and_no_signal(self):
        cats = follow_tag(self.bob, 'cats')
        db.session.execute(sa.insert(TagFollow.__table__), [
            {'user_id': self.alice.id, 'tag_id': cats.id}])
        db.session.commit()
        with mock.patch('app.feed.tags.is_following_tag',
                        return_value=False), self.stage_affinity() as record:
            tag = follow_tag(self.alice, 'cats')
        record.assert_not_called()
        self.assertEqual(tag.name, 'cats')
        self.assertEqual(self.count(TagFollow), 2)
        self.assertEqual(self.count(Affinity), 0)
        # the session is still usable and the follow of the other stands
        self.assertTrue(is_following_tag(self.alice, tag))

    def test_a_new_tag_another_request_made_first_is_followed(self):
        def add_it(name):
            db.session.execute(sa.insert(Tag.__table__), [{'name': name}])

        with self.lose_the_race('stored_tag', add_it), \
                mock.patch('app.feed.tags.record_signal') as record:
            tag = follow_tag(self.alice, 'cats')
        self.assertEqual(self.count(Tag), 1)
        self.assertEqual(tag.name, 'cats')
        self.assertTrue(is_following_tag(self.alice, tag))
        record.assert_called_once_with(
            self.alice.id, 'follow_tag', tag_ids=(tag.id,))

    def test_unfollowing(self):
        tag = follow_tag(self.alice, 'cats')
        self.assertTrue(unfollow_tag(self.alice, tag))
        self.assertFalse(unfollow_tag(self.alice, 'cats'))
        self.assertFalse(is_following_tag(self.alice, tag))

    def test_a_name_that_cannot_be_a_tag_is_a_400(self):
        for call in (follow_tag, unfollow_tag):
            error = self.error_of(call, self.alice, 'a')
            self.assertEqual(error.status, 400)

    def test_unfollowing_an_unknown_tag_is_a_404(self):
        self.assertEqual(
            self.error_of(unfollow_tag, self.alice, 'nothing').status, 404)

    def test_the_followed_tags_come_by_name(self):
        follow_tag(self.alice, 'dogs')
        follow_tag(self.alice, 'cats')
        follow_tag(self.bob, 'birds')
        self.assertEqual([tag.name for tag in followed_tags(self.alice)],
                         ['cats', 'dogs'])

    def test_an_anonymous_viewer_follows_nothing(self):
        tag = follow_tag(self.alice, 'cats')
        self.assertFalse(is_following_tag(AnonymousUserMixin(), tag))


def find_value(user, value):
    return db.session.scalar(sa.select(MutedTerm).where(
        MutedTerm.user_id == user.id, MutedTerm.value == value))


class MuteTests(FeedCase):
    def test_a_word_is_stored_lower_case_and_trimmed(self):
        term = add_mute(self.alice, 'word', '  Spoilers ')
        self.assertEqual((term.kind, term.value), ('word', 'spoilers'))

    def test_a_tag_loses_its_hash(self):
        term = add_mute(self.alice, 'tag', '#Politics')
        self.assertEqual((term.kind, term.value), ('tag', 'politics'))

    def test_muting_twice_keeps_one_term(self):
        first = add_mute(self.alice, 'word', 'spoilers')
        second = add_mute(self.alice, 'word', 'SPOILERS')
        self.assertEqual(first.id, second.id)
        self.assertEqual(self.count(MutedTerm), 1)

    def test_a_word_and_a_tag_of_the_same_text_are_two_terms(self):
        add_mute(self.alice, 'word', 'politics')
        add_mute(self.alice, 'tag', 'politics')
        self.assertEqual(self.count(MutedTerm), 2)

    def test_bad_terms_are_a_400(self):
        for kind, value in (('word', ''), ('word', '   '), ('word', None),
                            ('word', 'x' * 51), ('tag', 'a'),
                            ('tag', 'two words'), ('person', 'bob'),
                            (None, 'bob')):
            error = self.error_of(add_mute, self.alice, kind, value)
            self.assertEqual(error.status, 400, (kind, value))

    def test_fifty_characters_fit(self):
        add_mute(self.alice, 'word', 'x' * 50)
        self.assertEqual(self.count(MutedTerm), 1)

    def test_the_length_is_that_of_the_lower_case_form(self):
        # a dotted capital I is two characters once lower-cased
        term = add_mute(self.alice, 'word', '\u0130' * 25)
        self.assertEqual(len(term.value), 50)
        error = self.error_of(add_mute, self.alice, 'word', '\u0130' * 26)
        self.assertEqual(error.status, 400)
        self.assertEqual(self.count(MutedTerm), 1)

    def test_a_count_gone_stale_cannot_push_a_user_over_the_limit(self):
        for number in range(MUTE_LIMIT):
            add_mute(self.alice, 'word', 'word%d' % number)
        real = feed_mutes.held_count
        calls = []

        def stale(user):
            calls.append(user)
            return MUTE_LIMIT - 1 if len(calls) == 1 else real(user)

        with mock.patch('app.feed.mutes.held_count', side_effect=stale):
            error = self.error_of(add_mute, self.alice, 'word', 'onetoomany')
        self.assertEqual(error.status, 409)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.count(MutedTerm), MUTE_LIMIT)
        self.assertIsNone(find_value(self.alice, 'onetoomany'))

    def test_a_user_holds_a_hundred_terms_words_and_tags_together(self):
        for number in range(MUTE_LIMIT - 1):
            add_mute(self.alice, 'word', 'word%d' % number)
        add_mute(self.alice, 'tag', 'lastone')
        error = self.error_of(add_mute, self.alice, 'word', 'onetoomany')
        self.assertEqual(error.status, 409)
        self.assertEqual(self.count(MutedTerm), MUTE_LIMIT)

    def test_a_term_that_is_held_already_still_answers_at_the_limit(self):
        for number in range(MUTE_LIMIT):
            add_mute(self.alice, 'word', 'word%d' % number)
        self.assertEqual(add_mute(self.alice, 'word', 'word3').value, 'word3')

    def test_the_limit_is_per_user(self):
        for number in range(MUTE_LIMIT):
            add_mute(self.alice, 'word', 'word%d' % number)
        add_mute(self.bob, 'word', 'word0')
        self.assertEqual(self.count(MutedTerm), MUTE_LIMIT + 1)

    def test_removing_a_term(self):
        add_mute(self.alice, 'word', 'spoilers')
        add_mute(self.bob, 'word', 'spoilers')
        self.assertTrue(remove_mute(self.alice, 'word', 'Spoilers'))
        self.assertFalse(remove_mute(self.alice, 'word', 'spoilers'))
        self.assertEqual(self.count(MutedTerm), 1)

    def test_removing_a_tag_term_takes_a_hash_too(self):
        add_mute(self.alice, 'tag', 'politics')
        self.assertTrue(remove_mute(self.alice, 'tag', '#politics'))

    def test_muting_a_user_by_object_or_name(self):
        self.assertEqual(mute_user(self.alice, self.bob), self.bob)
        self.assertEqual(mute_user(self.alice, 'carol'), self.carol)
        self.assertTrue(is_muting_user(self.alice, self.bob))
        self.assertFalse(is_muting_user(self.bob, self.alice))
        self.assertEqual(self.count(UserMute), 2)

    def test_muting_a_user_twice_changes_nothing(self):
        mute_user(self.alice, self.bob)
        mute_user(self.alice, self.bob)
        self.assertEqual(self.count(UserMute), 1)

    def test_nobody_mutes_themselves_or_a_stranger(self):
        self.assertEqual(
            self.error_of(mute_user, self.alice, self.alice).status, 400)
        self.assertEqual(
            self.error_of(mute_user, self.alice, 'nobody').status, 404)
        self.assertEqual(
            self.error_of(mute_user, self.alice, None).status, 404)

    def test_unmuting_a_user(self):
        mute_user(self.alice, self.bob)
        self.assertTrue(unmute_user(self.alice, 'bob'))
        self.assertFalse(unmute_user(self.alice, self.bob))
        self.assertFalse(is_muting_user(self.alice, self.bob))

    def test_the_list_holds_words_tags_and_people_in_order(self):
        add_mute(self.alice, 'word', 'zebra')
        add_mute(self.alice, 'word', 'apple')
        add_mute(self.alice, 'tag', 'politics')
        add_mute(self.bob, 'word', 'other')
        mute_user(self.alice, self.carol)
        mute_user(self.alice, self.bob)
        listed = list_mutes(self.alice)
        self.assertEqual(listed['words'], ['apple', 'zebra'])
        self.assertEqual(listed['tags'], ['politics'])
        self.assertEqual(listed['users'], [self.bob, self.carol])
        self.assertEqual(list_mutes(self.admin),
                         {'words': [], 'tags': [], 'users': []})

    def test_the_messages_are_lazy(self):
        error = self.error_of(add_mute, self.alice, 'word', '')
        self.assertIsInstance(error.message, type(_l('x')))
        with self.app.test_request_context():
            self.assertEqual(str(error.message), 'Enter a word to mute.')


class HomeQueryTests(FeedCase):
    def home(self, viewer):
        return self.ids(home_query(viewer))

    def test_it_lists_own_followed_and_followed_tag_posts_newest_first(self):
        self.alice.follow(self.bob)
        db.session.commit()
        own = self.add_post(self.alice, 'mine', hours_old=5)
        followed = self.add_post(self.bob, 'followed', hours_old=3)
        self.add_post(self.carol, 'stranger', hours_old=2)
        tagged = self.add_post(self.carol, 'tagged #cats', hours_old=1)
        follow_tag(self.alice, 'cats')
        self.assertEqual(self.home(self.alice),
                         [tagged.id, followed.id, own.id])

    def test_a_post_reached_two_ways_is_listed_once(self):
        self.alice.follow(self.bob)
        db.session.commit()
        post = self.add_post(self.bob, '#cats #dogs')
        follow_tag(self.alice, 'cats')
        follow_tag(self.alice, 'dogs')
        self.assertEqual(self.home(self.alice), [post.id])

    def test_an_unfollowed_tag_leaves_the_home_timeline(self):
        self.add_post(self.carol, '#cats')
        follow_tag(self.alice, 'cats')
        self.assertEqual(len(self.home(self.alice)), 1)
        unfollow_tag(self.alice, 'cats')
        self.assertEqual(self.home(self.alice), [])

    def test_a_followed_tag_is_the_followers_own(self):
        self.add_post(self.carol, '#cats')
        follow_tag(self.alice, 'cats')
        self.assertEqual(self.home(self.bob), [])

    def test_hidden_posts_show_to_an_admin_only(self):
        self.admin.follow(self.bob)
        self.alice.follow(self.bob)
        db.session.commit()
        shown = self.add_post(self.bob, 'shown', hours_old=2)
        hidden = self.add_post(self.bob, 'hidden', hours_old=1, hidden=True)
        self.assertEqual(self.home(self.admin), [hidden.id, shown.id])
        self.assertEqual(self.home(self.alice), [shown.id])

    def test_a_muted_word_tag_or_user_leaves_the_home_timeline(self):
        self.alice.follow(self.bob)
        self.alice.follow(self.carol)
        db.session.commit()
        word = self.add_post(self.bob, 'a SPOILER here', hours_old=4)
        tag = self.add_post(self.bob, 'about #politics', hours_old=3)
        person = self.add_post(self.carol, 'carol says hi', hours_old=2)
        plain = self.add_post(self.bob, 'plain', hours_old=1)
        self.assertEqual(self.home(self.alice),
                         [plain.id, person.id, tag.id, word.id])
        add_mute(self.alice, 'word', 'spoiler')
        self.assertEqual(self.home(self.alice),
                         [plain.id, person.id, tag.id])
        add_mute(self.alice, 'tag', 'politics')
        self.assertEqual(self.home(self.alice), [plain.id, person.id])
        mute_user(self.alice, self.carol)
        self.assertEqual(self.home(self.alice), [plain.id])

    def test_a_mute_changes_nothing_for_anyone_else(self):
        self.bob.follow(self.carol)
        self.alice.follow(self.carol)
        db.session.commit()
        post = self.add_post(self.carol, 'spoiler #politics')
        add_mute(self.alice, 'word', 'spoiler')
        add_mute(self.alice, 'tag', 'politics')
        mute_user(self.alice, self.carol)
        self.assertEqual(self.home(self.alice), [])
        self.assertEqual(self.home(self.bob), [post.id])

    def test_a_muted_user_is_left_out_even_through_a_followed_tag(self):
        self.add_post(self.carol, '#cats')
        follow_tag(self.alice, 'cats')
        mute_user(self.alice, self.carol)
        self.assertEqual(self.home(self.alice), [])

    def test_an_anonymous_viewer_has_no_home_timeline(self):
        self.add_post(self.alice, 'mine')
        self.assertEqual(self.home(AnonymousUserMixin()), [])

    def test_the_announcement_of_an_unpublished_article_is_left_out(self):
        post = self.add_post(self.alice, 'My article')
        db.session.add(Article(author_id=self.alice.id, title='My article',
                               slug='my-article', status='draft',
                               companion_post_id=post.id))
        db.session.commit()
        self.assertEqual(self.home(self.alice), [])

    def test_a_post_that_names_an_unpublished_article_is_left_out(self):
        draft = Article(author_id=self.alice.id, title='Draft', slug='draft',
                        status='draft')
        live = Article(author_id=self.alice.id, title='Live', slug='live',
                       status='published')
        db.session.add_all([draft, live])
        db.session.commit()
        self.add_post(self.alice, 'Draft', hours_old=2, article_id=draft.id)
        shown = self.add_post(self.alice, 'Live', hours_old=1,
                              article_id=live.id)
        plain = self.add_post(self.alice, 'Plain')
        self.assertEqual(self.home(self.alice), [plain.id, shown.id])

    def test_a_page_loads_the_authors_of_its_posts_in_one_query(self):
        self.alice.follow(self.bob)
        self.alice.follow(self.carol)
        db.session.commit()
        self.add_post(self.alice, 'mine', hours_old=3)
        self.add_post(self.bob, 'bobs', hours_old=2)
        self.add_post(self.carol, 'carols', hours_old=1)
        alice_id = self.alice.id
        db.session.expunge_all()
        viewer = db.session.get(User, alice_id)
        seen = []

        def record(connection, cursor, statement, parameters, context,
                   executemany):
            if re.search(r'\bFROM "?user"?(\s|$)', statement):
                seen.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            posts = db.session.scalars(
                with_authors(home_query(viewer))).all()
            names = [post.author.username for post in posts]
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', record)
        self.assertEqual(names, ['carol', 'bob', 'alice'])
        self.assertEqual(len(seen), 1, seen)


class HomePagingTests(unittest.TestCase):
    """GET /index reads a page of the home timeline without counting the
    posts behind it, and counts them only to send a page past the end to the
    last one."""

    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            alice = User(username='alice', email='alice@example.com')
            alice.set_password('cat')
            db.session.add(alice)
            db.session.commit()
            self.alice_id = alice.id
        self.writers = 0
        self.client = self.app.test_client()
        response = self.client.post(
            '/auth/login', data={'username': 'alice', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_posts(self, count):
        """`count` more posts of alice's own, which her home timeline lists."""
        started = datetime(2026, 1, 1)
        with self.app.app_context():
            db.session.add_all([
                Post(body='post %02d' % n, user_id=self.alice_id,
                     language='en', timestamp=started + timedelta(minutes=n))
                for n in range(count)])
            db.session.commit()

    def follow_writers(self, count):
        """`count` more users that alice follows, each with one post that
        names an event of their own."""
        starts_at = datetime(2026, 12, 20, 18, 0)
        with self.app.app_context():
            alice = db.session.get(User, self.alice_id)
            for _ in range(count):
                self.writers += 1
                name = 'writer%02d' % self.writers
                writer = User(username=name, email=name + '@example.com')
                event = Event(creator=writer, title='Meetup ' + name,
                              place='The roof', starts_at=starts_at,
                              ends_at=starts_at + timedelta(hours=2),
                              status='published')
                db.session.add_all([writer, event])
                db.session.flush()
                db.session.add(Post(body='post of ' + name, author=writer,
                                    language='en', event_id=event.id,
                                    timestamp=datetime(2026, 1, 2)))
                alice.follow(writer)
            db.session.commit()

    def url(self, page=None):
        with self.app.test_request_context():
            return url_for('main.index', page=page)

    def fetch(self, url, status=200):
        """The response to a GET of `url` and the SQL it ran."""
        statements = []

        def record(connection, cursor, statement, *args):
            statements.append(statement)

        with self.app.app_context():
            sa.event.listen(db.engine, 'before_cursor_execute', record)
            try:
                response = self.client.get(url)
            finally:
                sa.event.remove(db.engine, 'before_cursor_execute', record)
        self.assertEqual(response.status_code, status)
        return response, statements

    def shown(self, response):
        """The ids of the posts a page lists, and the target of its Older
        and Newer links (None for a link that is not there)."""
        body = response.get_data(as_text=True)
        return (
            [int(post_id) for post_id in
             re.findall(r'<span id="post(\d+)">', body)],
            {label: self.pager_href(body, label)
             for label in ('Older posts', 'Newer posts')})

    def pager_href(self, body, label):
        match = re.search(
            r'<a class="page-link" href="([^"]*)">\s*'
            r'(?:<span[^>]*>[^<]*</span>)?\s*%s' % label, body)
        return match.group(1) if match else None

    def counts_of(self, statements):
        return len([statement for statement in statements
                    if POST_COUNT.search(statement)])

    def test_a_page_that_is_exactly_full_has_no_older_link(self):
        self.make_posts(25)
        response, statements = self.fetch(self.url())
        ids, links = self.shown(response)
        self.assertEqual(len(ids), 25)
        self.assertEqual(links, {'Older posts': None, 'Newer posts': None})
        self.assertEqual(self.counts_of(statements), 0)

    def test_one_post_more_than_a_page_goes_on_a_second_page(self):
        self.make_posts(26)
        first, statements = self.fetch(self.url())
        first_ids, links = self.shown(first)
        self.assertEqual(len(first_ids), 25)
        self.assertEqual(links, {'Older posts': self.url(2),
                                 'Newer posts': None})
        self.assertEqual(self.counts_of(statements), 0)
        second, statements = self.fetch(self.url(2))
        second_ids, links = self.shown(second)
        self.assertEqual(len(second_ids), 1)
        self.assertTrue(set(first_ids).isdisjoint(second_ids))
        self.assertEqual(links, {'Older posts': None,
                                 'Newer posts': self.url(1)})
        self.assertEqual(self.counts_of(statements), 0)

    def test_an_empty_feed_is_one_page_with_no_links(self):
        response, statements = self.fetch(self.url())
        ids, links = self.shown(response)
        self.assertEqual(ids, [])
        self.assertEqual(links, {'Older posts': None, 'Newer posts': None})
        self.assertEqual(self.counts_of(statements), 0)

    def test_a_page_past_the_end_redirects_to_the_last_page(self):
        # (posts added first, page asked for, last page): an empty feed, a
        # feed of exactly one full page, one post more, and a far page
        for added, past, last in ((0, 2, 1), (25, 2, 1), (1, 3, 2),
                                  (0, 999, 2)):
            with self.subTest(posts_added=added, page=past):
                self.make_posts(added)
                response, statements = self.fetch(self.url(past), 302)
                self.assertEqual(response.headers['Location'],
                                 self.url(last))
                self.assertEqual(self.counts_of(statements), 1)

    def test_queries_do_not_grow_with_the_authors_and_events_on_the_page(self):
        # nine posts or fewer, so the page has no room for a promoted item
        # and the same statements run whatever the hour
        self.make_posts(1)
        self.follow_writers(1)
        url = self.url()
        self.fetch(url)
        _, with_one_writer = self.fetch(url)
        self.follow_writers(7)
        self.fetch(url)
        response, with_many_writers = self.fetch(url)
        self.assertEqual(len(self.shown(response)[0]), 9)
        self.assertEqual(len(with_many_writers), len(with_one_writer))


class TagPostsQueryTests(FeedCase):
    def listed(self, viewer, tag='cats'):
        return self.ids(tag_posts_query(viewer, tag))

    def test_it_lists_the_posts_with_the_tag_newest_first(self):
        old = self.add_post(self.alice, 'old #cats', hours_old=3)
        new = self.add_post(self.bob, 'new #Cats', hours_old=1)
        self.add_post(self.bob, 'other #dogs', hours_old=2)
        self.assertEqual(self.listed(self.carol), [new.id, old.id])

    def test_the_tag_may_be_given_as_a_row_or_a_name_with_a_hash(self):
        post = self.add_post(self.alice, '#cats')
        self.assertEqual(self.listed(self.bob, get_tag('cats')), [post.id])
        self.assertEqual(self.listed(self.bob, '#CATS'), [post.id])

    def test_an_unknown_or_invalid_name_lists_nothing(self):
        self.add_post(self.alice, '#cats')
        self.assertEqual(self.listed(self.bob, 'dogs'), [])
        self.assertEqual(self.listed(self.bob, 'x'), [])
        self.assertEqual(self.listed(self.bob, None), [])

    def test_a_hidden_post_is_left_out_for_an_admin_too(self):
        shown = self.add_post(self.alice, 'shown #cats', hours_old=2)
        self.add_post(self.alice, 'hidden #cats', hours_old=1, hidden=True)
        self.assertEqual(self.listed(self.admin), [shown.id])
        self.assertEqual(self.listed(self.bob), [shown.id])

    def test_a_removed_post_is_left_out(self):
        post = self.add_post(self.alice, 'gone #cats')
        post.hidden = True
        post.moderation_status = 'removed'
        db.session.commit()
        self.assertEqual(self.listed(self.bob), [])

    def test_the_viewers_mutes_leave_posts_out_and_nobody_elses(self):
        word = self.add_post(self.alice, 'a spoiler #cats', hours_old=4)
        tag = self.add_post(self.alice, '#cats #politics', hours_old=3)
        person = self.add_post(self.carol, 'from carol #cats', hours_old=2)
        plain = self.add_post(self.alice, 'plain #cats', hours_old=1)
        add_mute(self.bob, 'word', 'spoiler')
        add_mute(self.bob, 'tag', 'politics')
        mute_user(self.bob, self.carol)
        self.assertEqual(self.listed(self.bob), [plain.id])
        self.assertEqual(self.listed(self.alice),
                         [plain.id, person.id, tag.id, word.id])

    def test_the_tag_page_of_a_muted_tag_is_empty_for_the_viewer(self):
        self.add_post(self.alice, '#cats')
        add_mute(self.bob, 'tag', 'cats')
        self.assertEqual(self.listed(self.bob), [])


class ExploreQueryTests(FeedCase):
    def test_it_lists_everything_newest_first_less_the_viewers_mutes(self):
        old = self.add_post(self.alice, 'old', hours_old=3)
        spoiler = self.add_post(self.bob, 'spoiler', hours_old=2)
        new = self.add_post(self.carol, 'new', hours_old=1)
        self.assertEqual(self.ids(explore_query(self.alice)),
                         [new.id, spoiler.id, old.id])
        add_mute(self.alice, 'word', 'spoiler')
        self.assertEqual(self.ids(explore_query(self.alice)),
                         [new.id, old.id])
        self.assertEqual(self.ids(explore_query(self.bob)),
                         [new.id, spoiler.id, old.id])

    def test_an_admin_still_sees_hidden_posts(self):
        shown = self.add_post(self.alice, 'shown', hours_old=2)
        hidden = self.add_post(self.alice, 'hidden', hours_old=1,
                               hidden=True)
        self.assertEqual(self.ids(explore_query(self.admin)),
                         [hidden.id, shown.id])
        self.assertEqual(self.ids(explore_query(self.bob)), [shown.id])


class TrendingJobTests(FeedCase):
    def stored(self):
        rows = db.session.execute(
            sa.select(TrendingEntry.rank, Tag.name, TrendingEntry.score,
                      TrendingEntry.post_count)
            .join(Tag, Tag.id == TrendingEntry.tag_id)
            .order_by(TrendingEntry.rank)).all()
        return [tuple(row) for row in rows]

    def test_newer_posts_count_more_and_the_best_tag_is_first(self):
        self.add_post(self.alice, '#cats one', hours_old=0)
        self.add_post(self.bob, '#cats two', hours_old=6)
        self.add_post(self.carol, '#dogs one', hours_old=0)
        self.add_post(self.carol, '#birds one', hours_old=12)
        trending_job(NOW)
        stored = self.stored()
        self.assertEqual([row[1] for row in stored],
                         ['cats', 'dogs', 'birds'])
        self.assertEqual([row[0] for row in stored], [1, 2, 3])
        self.assertAlmostEqual(stored[0][2], 1.5)
        self.assertAlmostEqual(stored[1][2], 1.0)
        self.assertAlmostEqual(stored[2][2], 0.25)
        self.assertEqual([row[3] for row in stored], [2, 1, 1])

    def test_a_tag_with_more_older_posts_can_beat_a_newer_one(self):
        for author in (self.alice, self.bob, self.carol):
            self.add_post(author, '#cats', hours_old=6)
        self.add_post(self.alice, '#dogs', hours_old=0)
        trending_job(NOW)
        self.assertEqual([row[1] for row in self.stored()], ['cats', 'dogs'])

    def test_posts_older_than_a_day_do_not_count(self):
        self.add_post(self.alice, '#cats', hours_old=23)
        self.add_post(self.alice, '#cats', hours_old=24)
        self.add_post(self.alice, '#dogs', hours_old=30)
        trending_job(NOW)
        stored = self.stored()
        self.assertEqual([(row[1], row[3]) for row in stored], [('cats', 1)])

    def test_a_post_counts_once_for_each_tag_however_often_it_names_it(self):
        self.add_post(self.alice, '#cats #cats #Cats #dogs')
        trending_job(NOW)
        self.assertEqual([(row[1], row[3]) for row in self.stored()],
                         [('cats', 1), ('dogs', 1)])

    def test_a_hidden_or_removed_post_never_counts(self):
        self.add_post(self.alice, '#cats', hidden=True)
        self.add_post(self.alice, '#dogs', hidden=True,
                      moderation_status='removed')
        self.add_post(self.alice, '#dogs')
        self.add_post(self.alice, '#dogs', hours_old=1, hidden=True)
        trending_job(NOW)
        self.assertEqual([(row[1], row[3]) for row in self.stored()],
                         [('dogs', 1)])

    def test_a_post_hidden_after_the_run_stops_counting_at_the_next(self):
        post = self.add_post(self.alice, '#cats')
        trending_job(NOW)
        self.assertEqual(len(self.stored()), 1)
        post.hidden = True
        db.session.commit()
        trending_job(NOW)
        self.assertEqual(self.stored(), [])

    def test_the_announcement_of_an_unpublished_article_does_not_count(self):
        draft = self.add_post(self.alice, 'Draft #cats')
        live = self.add_post(self.alice, 'Live #dogs')
        db.session.add_all([
            Article(author_id=self.alice.id, title='Draft', slug='draft',
                    status='draft', companion_post_id=draft.id),
            Article(author_id=self.alice.id, title='Live', slug='live',
                    status='published', companion_post_id=live.id)])
        db.session.commit()
        trending_job(NOW)
        self.assertEqual([row[1] for row in self.stored()], ['dogs'])

    def test_a_blocked_tag_never_trends(self):
        self.add_post(self.alice, '#cats #dogs')
        block_tag(self.admin, 'cats')
        trending_job(NOW)
        self.assertEqual([row[1] for row in self.stored()], ['dogs'])
        unblock_tag(self.admin, 'cats')
        trending_job(NOW)
        self.assertEqual([row[1] for row in self.stored()], ['cats', 'dogs'])

    def test_it_stores_the_best_thirty(self):
        for number in range(STORED + 5):
            self.add_post(self.alice, '#tag%02d' % number,
                          hours_old=number / 6)
        result = trending_job(NOW)
        stored = self.stored()
        self.assertEqual(len(stored), STORED)
        self.assertEqual(stored[0][1], 'tag00')
        self.assertEqual(stored[-1][1], 'tag%02d' % (STORED - 1))
        self.assertEqual(result, {'stored': STORED, 'scored': STORED + 5})

    def test_running_it_twice_leaves_one_consistent_list(self):
        self.add_post(self.alice, '#cats one')
        self.add_post(self.bob, '#cats two', hours_old=3)
        self.add_post(self.bob, '#dogs', hours_old=1)
        trending_job(NOW)
        first = self.stored()
        trending_job(NOW)
        self.assertEqual(self.stored(), first)
        self.assertEqual(self.count(TrendingEntry), 2)

    def test_a_run_replaces_the_list_it_found(self):
        self.add_post(self.alice, '#cats', hours_old=20)
        trending_job(NOW)
        self.assertEqual([row[1] for row in self.stored()], ['cats'])
        trending_job(NOW + timedelta(hours=10))
        self.assertEqual(self.stored(), [])

    def test_a_run_with_nothing_to_count_empties_the_list(self):
        trending_job(NOW)
        self.assertEqual(self.stored(), [])

    def test_a_post_stamped_after_the_moment_does_not_count(self):
        self.add_post(self.alice, '#cats', hours_old=-1)
        self.add_post(self.alice, '#dogs', hours_old=0)
        trending_job(NOW)
        stored = self.stored()
        self.assertEqual([(row[1], row[3]) for row in stored], [('dogs', 1)])
        self.assertAlmostEqual(stored[0][2], 1.0)

    def test_an_empty_run_still_says_when_it_ran(self):
        self.assertEqual(trending_for(self.bob), ([], None))
        trending_job(NOW)
        self.assertEqual(trending_for(self.bob), ([], NOW))
        later = NOW + timedelta(hours=1)
        trending_job(later)
        self.assertEqual(trending_for(self.bob), ([], later))
        self.assertEqual(self.count(JobRun), 1)

    def test_a_list_that_became_empty_keeps_the_time_of_its_run(self):
        self.add_post(self.alice, '#cats', hours_old=20)
        trending_job(NOW)
        self.assertEqual(len(trending_for(self.bob)[0]), 1)
        later = NOW + timedelta(hours=10)
        trending_job(later)
        self.assertEqual(trending_for(self.bob), ([], later))

    def test_a_failed_run_keeps_the_old_list_and_the_session_usable(self):
        self.add_post(self.alice, '#cats')
        trending_job(NOW)
        before = self.stored()
        with mock.patch('app.feed.trending.insert_ignoring_duplicates',
                        side_effect=RuntimeError('broken')):
            with self.assertRaises(RuntimeError):
                trending_job(NOW + timedelta(hours=1))
        self.assertEqual(self.stored(), before)
        self.assertEqual(trending_for(self.bob)[1], NOW)
        self.assertEqual(trending_job(NOW), {'stored': 1, 'scored': 1})

    def test_a_run_that_meets_the_rows_of_another_run_does_not_fail(self):
        self.add_post(self.alice, '#cats', hours_old=30)
        self.add_post(self.alice, '#dogs', hours_old=0)
        self.add_post(self.alice, '#birds', hours_old=1)
        cats_id = get_tag('cats').id
        real = feed_trending.insert_ignoring_duplicates

        def other_run_first(connection, table, rows, key):
            if table.name == 'trending_entry':
                connection.execute(sa.insert(table), [{
                    'rank': 1, 'tag_id': cats_id, 'score': 9.0,
                    'post_count': 9, 'computed_at': NOW}])
            return real(connection, table, rows, key)

        with mock.patch('app.feed.trending.insert_ignoring_duplicates',
                        side_effect=other_run_first):
            trending_job(NOW)
        self.assertEqual([(row[0], row[1]) for row in self.stored()],
                         [(1, 'cats'), (2, 'birds')])

    def test_an_aware_moment_is_the_same_as_a_naive_utc_one(self):
        self.add_post(self.alice, '#cats')
        trending_job(NOW.replace(tzinfo=timezone.utc))
        self.assertEqual(self.stored()[0][1], 'cats')
        entry = db.session.scalars(sa.select(TrendingEntry)).one()
        self.assertEqual(entry.computed_at, NOW)

    def test_without_a_moment_it_runs_as_of_now(self):
        post = Post(body='#cats', author=self.alice)
        db.session.add(post)
        db.session.commit()
        result = trending_job()
        self.assertEqual(result, {'stored': 1, 'scored': 1})


class TrendingForTests(FeedCase):
    def setUp(self):
        super().setUp()
        for number in range(SHOWN + 3):
            self.add_post(self.alice, '#tag%02d' % number,
                          hours_old=number / 6)

    def names(self, entries):
        return [entry['name'] for entry in entries]

    def test_before_the_first_run_there_is_nothing_and_no_time(self):
        self.assertEqual(trending_for(self.bob), ([], None))

    def test_it_lists_ten_in_rank_order_with_the_time_of_the_run(self):
        trending_job(NOW)
        entries, computed_at = trending_for(self.bob)
        self.assertEqual(computed_at, NOW)
        self.assertEqual(len(entries), SHOWN)
        self.assertEqual(self.names(entries),
                         ['tag%02d' % number for number in range(SHOWN)])
        self.assertEqual([entry['rank'] for entry in entries],
                         list(range(1, SHOWN + 1)))
        first = entries[0]
        self.assertEqual(set(first),
                         {'rank', 'tag_id', 'name', 'score', 'post_count'})
        self.assertAlmostEqual(first['score'], 1.0)
        self.assertEqual(first['post_count'], 1)
        self.assertEqual(first['tag_id'], get_tag('tag00').id)

    def test_a_muted_tag_or_a_word_in_the_name_hides_the_entry(self):
        trending_job(NOW)
        add_mute(self.bob, 'tag', '#TAG00')
        add_mute(self.bob, 'word', 'G02')
        entries, _ = trending_for(self.bob)
        self.assertEqual(
            self.names(entries),
            ['tag%02d' % number for number in range(1, SHOWN + 3)
             if number != 2][:SHOWN])
        self.assertEqual([entry['rank'] for entry in entries],
                         list(range(1, SHOWN + 1)))

    def test_a_mute_hides_entries_from_that_viewer_only(self):
        trending_job(NOW)
        add_mute(self.bob, 'tag', 'tag00')
        add_mute(self.bob, 'word', 'tag')
        self.assertEqual(trending_for(self.bob)[0], [])
        self.assertEqual(len(trending_for(self.carol)[0]), SHOWN)
        self.assertEqual(len(trending_for(AnonymousUserMixin())[0]), SHOWN)

    def test_a_muted_user_does_not_change_the_list(self):
        trending_job(NOW)
        mute_user(self.bob, self.alice)
        self.assertEqual(len(trending_for(self.bob)[0]), SHOWN)

    def test_a_tag_stored_at_two_ranks_shows_once_at_its_best(self):
        trending_job(NOW)
        # what two overlapping runs can leave: tag05 at rank 6 and again at 1
        db.session.execute(
            sa.update(TrendingEntry).where(TrendingEntry.rank == 1)
            .values(tag_id=get_tag('tag05').id))
        db.session.commit()
        entries, _ = trending_for(self.bob)
        self.assertEqual(
            self.names(entries),
            ['tag05'] + ['tag%02d' % number for number in (1, 2, 3, 4)]
            + ['tag%02d' % number for number in range(6, 11)])
        self.assertEqual([entry['rank'] for entry in entries],
                         list(range(1, SHOWN + 1)))
        self.assertAlmostEqual(entries[0]['score'], 1.0)

    def test_a_blocked_tag_goes_at_once_and_the_next_one_takes_its_place(self):
        trending_job(NOW)
        block_tag(self.admin, 'tag03')
        entries, _ = trending_for(self.carol)
        self.assertNotIn('tag03', self.names(entries))
        self.assertEqual(len(entries), SHOWN)
        self.assertEqual(entries[-1]['name'], 'tag%02d' % SHOWN)

    def test_a_quiet_day_leaves_no_list_but_the_time_of_the_run(self):
        trending_job(NOW)
        later = NOW + timedelta(hours=48)
        trending_job(later)
        self.assertEqual(trending_for(self.bob), ([], later))

    def test_the_time_survives_a_block(self):
        trending_job(NOW)
        block_tag(self.admin, 'tag00')
        self.assertEqual(trending_for(self.carol)[1], NOW)


class BlockTagTests(FeedCase):
    def audit(self):
        return db.session.scalars(
            sa.select(AuditLog).order_by(AuditLog.id)).all()

    def test_an_admin_blocks_a_tag_and_it_is_audited(self):
        self.add_post(self.alice, '#cats')
        tag = block_tag(self.admin, '#Cats')
        self.assertEqual(tag.name, 'cats')
        self.assertIsNotNone(tag.trend_blocked_at)
        self.assertEqual(tag.trend_blocked_by_id, self.admin.id)
        entry, = self.audit()
        self.assertEqual(entry.action, 'tag_blocked')
        self.assertEqual(entry.actor_id, self.admin.id)
        self.assertEqual((entry.target_type, entry.target_id),
                         ('tag', tag.id))

    def test_a_new_tag_another_request_made_first_is_blocked(self):
        def add_it(name):
            db.session.execute(sa.insert(Tag.__table__), [{'name': name}])

        with self.lose_the_race('stored_tag', add_it):
            tag = block_tag(self.admin, 'brandnew')
        self.assertEqual(self.count(Tag), 1)
        self.assertEqual(tag.name, 'brandnew')
        self.assertIsNotNone(tag.trend_blocked_at)
        self.assertEqual(len(self.audit()), 1)

    def test_blocking_a_blocked_tag_changes_nothing(self):
        tag = block_tag(self.admin, 'cats')
        stamp = tag.trend_blocked_at
        block_tag(self.admin, tag)
        self.assertEqual(tag.trend_blocked_at, stamp)
        self.assertEqual(len(self.audit()), 1)

    def test_a_tag_nobody_used_yet_can_be_blocked(self):
        block_tag(self.admin, 'brandnew')
        self.assertIsNotNone(get_tag('brandnew').trend_blocked_at)

    def test_unblocking_clears_the_block_and_is_audited(self):
        tag = block_tag(self.admin, 'cats')
        unblock_tag(self.admin, 'cats')
        self.assertIsNone(tag.trend_blocked_at)
        self.assertIsNone(tag.trend_blocked_by_id)
        self.assertEqual([entry.action for entry in self.audit()],
                         ['tag_blocked', 'tag_unblocked'])

    def test_unblocking_a_tag_that_is_not_blocked_changes_nothing(self):
        self.add_post(self.alice, '#cats')
        unblock_tag(self.admin, 'cats')
        self.assertEqual(self.audit(), [])

    def test_unblocking_an_unknown_tag_is_a_404(self):
        self.assertEqual(
            self.error_of(unblock_tag, self.admin, 'nothing').status, 404)

    def test_only_an_admin_may_do_either(self):
        self.add_post(self.alice, '#cats')
        for call in (block_tag, unblock_tag):
            error = self.error_of(call, self.alice, 'cats')
            self.assertEqual(error.status, 403)
        self.assertIsNone(get_tag('cats').trend_blocked_at)
        self.assertEqual(self.audit(), [])

    def test_a_name_that_cannot_be_a_tag_is_a_400(self):
        self.assertEqual(
            self.error_of(block_tag, self.admin, 'a').status, 400)

    def test_the_message_is_lazy(self):
        error = self.error_of(block_tag, self.alice, 'cats')
        self.assertIsInstance(error.message, type(_l('x')))
        with self.app.test_request_context():
            self.assertEqual(str(error.message),
                             'Only admins can block a tag from trending.')


if __name__ == '__main__':
    unittest.main(verbosity=2)
