#!/usr/bin/env python
from datetime import datetime, timedelta
import json
import unittest
from unittest import mock
import sqlalchemy as sa
from sqlalchemy import event
from app import create_app, db
from app.lists import ListError
from app.lists import csvio
from app.lists import lists as list_service
from app.lists.lists import (
    DESCRIPTION_MAX, LIST_LIMIT, MAX_ID, MEMBER_LIMIT, NAME_MAX, SLUG_TRIES,
    create_list, delete_list, get_list, get_list_by_slug, get_owned_list,
    list_dict, list_dicts, update_list)
from app.lists.members import (
    USERNAME_MAX, add_member, get_list_to_leave, is_member, leave_list,
    members_query, remove_member)
from app.lists.share import (
    copy_list, followed_lists_query, follow_list, get_list_to_unfollow,
    list_page, unfollow_list)
from app.lists.text import has_override, is_plain
from app.lists.timeline import followed_posts_query, list_posts_query
from app.models import (
    Article, ListFollow, ListMember, Notice, Post, User, UserBlock, UserList,
    UserMute)
from config import Config

NOW = datetime(2026, 12, 7, 12, 0, 0)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class ListCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        self.dave = self.add_user('dave')
        self.admin = self.add_user('admin', is_admin=True)
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, **fields):
        user = User(username=username, email=username + '@example.com',
                    **fields)
        db.session.add(user)
        return user

    def add_users(self, count, prefix='user'):
        users = [User(username='%s%d' % (prefix, number),
                      email='%s%d@example.com' % (prefix, number))
                 for number in range(count)]
        db.session.add_all(users)
        db.session.commit()
        return users

    def add_post(self, author, body, hours_old=0, **fields):
        post = Post(body=body, author=author,
                    timestamp=NOW - timedelta(hours=hours_old), **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def make_list(self, owner=None, name='Friends', **fields):
        return create_list(owner or self.alice, name, **fields)

    def count(self, model):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model))

    def refused(self, status, function, *args, **kwargs):
        with self.assertRaises(ListError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def longest_walked(self, *checks):
        """The length of the longest value that any of the mocked is_plain
        `checks` was called with."""
        return max((len(call.args[0]) for check in checks
                    for call in check.call_args_list), default=0)

    def ids(self, query):
        return [post.id for post in db.session.scalars(query)]

    def usernames(self, user_list):
        return [user.username
                for user in db.session.scalars(members_query(user_list))]

    def auth(self, user):
        token = user.get_token()
        db.session.commit()
        return {'Authorization': 'Bearer ' + token}

    def block(self, blocker, blocked):
        db.session.add(UserBlock(blocker_id=blocker.id,
                                 blocked_id=blocked.id))
        db.session.commit()

    def unblock_all(self):
        db.session.execute(sa.delete(UserBlock))
        db.session.commit()


class CreateTests(ListCase):
    def test_a_new_list_is_private_and_has_a_slug(self):
        user_list = self.make_list()
        self.assertFalse(user_list.is_public)
        self.assertEqual(user_list.owner_id, self.alice.id)
        self.assertRegex(user_list.slug, r'^friends-[0-9a-f]{8}$')
        self.assertIsNone(user_list.description)

    def test_two_lists_of_one_name_get_two_slugs(self):
        first = self.make_list()
        second = self.make_list(self.bob)
        self.assertNotEqual(first.slug, second.slug)

    def test_a_name_without_letters_still_gets_a_slug(self):
        user_list = self.make_list(name='!!!')
        self.assertRegex(user_list.slug, r'^list-[0-9a-f]{8}$')

    def test_a_long_name_keeps_the_slug_within_the_column(self):
        user_list = self.make_list(name='x' * NAME_MAX)
        self.assertLessEqual(len(user_list.slug), 64)

    def test_the_name_is_trimmed_and_checked(self):
        self.assertEqual(self.make_list(name='  Friends  ').name, 'Friends')
        for bad in ('', '   ', None, 5, 'x' * (NAME_MAX + 1)):
            self.refused(400, create_list, self.alice, bad)
        self.assertEqual(self.make_list(name='x' * NAME_MAX).name,
                         'x' * NAME_MAX)

    def test_the_description_is_checked(self):
        with_text = self.make_list(description='  close friends ')
        self.assertEqual(with_text.description, 'close friends')
        self.assertIsNone(self.make_list(description='  ').description)
        self.assertEqual(
            len(self.make_list(
                description='d' * DESCRIPTION_MAX).description),
            DESCRIPTION_MAX)
        self.refused(400, create_list, self.alice, 'Friends',
                     'd' * (DESCRIPTION_MAX + 1))
        self.refused(400, create_list, self.alice, 'Friends', 7)

    def test_visibility_must_be_a_boolean(self):
        self.assertTrue(self.make_list(is_public=True).is_public)
        for bad in ('yes', 1, None):
            self.refused(400, create_list, self.alice, 'Friends', None, bad)

    def test_the_21st_list_is_refused(self):
        for number in range(LIST_LIMIT):
            self.make_list(name='List %d' % number)
        self.refused(409, create_list, self.alice, 'One more')
        self.assertEqual(self.count(UserList), LIST_LIMIT)
        self.assertIsNotNone(self.make_list(self.bob))

    def test_a_deleted_list_makes_room(self):
        lists = [self.make_list(name='List %d' % number)
                 for number in range(LIST_LIMIT)]
        delete_list(lists[0], self.alice)
        self.make_list(name='Room again')
        self.assertEqual(self.count(UserList), LIST_LIMIT)

    def test_a_removed_list_does_not_count(self):
        lists = [self.make_list(name='List %d' % number)
                 for number in range(LIST_LIMIT)]
        lists[0].moderation_status = 'removed'
        db.session.commit()
        self.make_list(name='Room again')


class ChangeTests(ListCase):
    def test_a_rename_keeps_the_slug(self):
        user_list = self.make_list()
        slug = user_list.slug
        update_list(user_list, self.alice, name='Close friends',
                    description='Few', is_public=True)
        self.assertEqual(user_list.name, 'Close friends')
        self.assertEqual(user_list.description, 'Few')
        self.assertTrue(user_list.is_public)
        self.assertEqual(user_list.slug, slug)

    def test_only_the_fields_given_change(self):
        user_list = self.make_list(description='Few', is_public=True)
        update_list(user_list, self.alice, name='Other')
        self.assertEqual(user_list.description, 'Few')
        self.assertTrue(user_list.is_public)
        update_list(user_list, self.alice, description=None)
        self.assertIsNone(user_list.description)

    def test_a_change_is_validated_like_a_new_list(self):
        user_list = self.make_list()
        self.refused(400, update_list, user_list, self.alice, name='')
        self.refused(400, update_list, user_list, self.alice,
                     description='d' * (DESCRIPTION_MAX + 1))
        self.refused(400, update_list, user_list, self.alice, is_public='x')
        self.refused(400, update_list, user_list, self.alice, slug='mine')

    def test_only_the_owner_changes_or_deletes_a_list(self):
        user_list = self.make_list(is_public=True)
        self.refused(404, update_list, user_list, self.bob, name='Mine')
        self.refused(404, delete_list, user_list, self.bob)
        self.assertEqual(user_list.name, 'Friends')
        self.assertEqual(self.count(UserList), 1)

    def test_a_delete_takes_the_members_and_follows_with_it(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        follow_list(self.carol, user_list)
        delete_list(user_list, self.alice)
        self.assertEqual(self.count(UserList), 0)
        self.assertEqual(self.count(ListMember), 0)
        self.assertEqual(self.count(ListFollow), 0)


class VisibilityTests(ListCase):
    def test_a_private_list_is_the_owners_alone(self):
        user_list = self.make_list()
        self.assertEqual(get_list(user_list.id, self.alice).id, user_list.id)
        for viewer in (self.bob, self.admin, None):
            self.refused(404, get_list, user_list.id, viewer)
            self.refused(404, get_list_by_slug, user_list.slug, viewer)
        self.assertEqual(
            get_list_by_slug(user_list.slug, self.alice).id, user_list.id)

    def test_a_public_list_is_everyones(self):
        user_list = self.make_list(is_public=True)
        for viewer in (self.alice, self.bob, None):
            self.assertEqual(get_list(user_list.id, viewer).id, user_list.id)

    def test_a_removed_list_is_a_404_to_all_including_the_owner(self):
        user_list = self.make_list(is_public=True)
        user_list.moderation_status = 'removed'
        db.session.commit()
        for viewer in (self.alice, self.bob, None):
            self.refused(404, get_list, user_list.id, viewer)
            self.refused(404, get_list_by_slug, user_list.slug, viewer)

    def test_an_id_or_slug_that_cannot_match_is_a_404(self):
        for bad in (0, -1, MAX_ID + 1, 2 ** 63, 'x', None, True):
            self.refused(404, get_list, bad, self.alice)
        for bad in ('', 'x' * 65, None, 7):
            self.refused(404, get_list_by_slug, bad, self.alice)

    def test_an_owned_list_is_a_404_for_a_public_list_of_someone_else(self):
        public = self.make_list(is_public=True)
        private = self.make_list(name='Mine')
        public_error = self.refused(404, get_owned_list, public.id, self.bob)
        private_error = self.refused(404, get_owned_list, private.id, self.bob)
        unknown_error = self.refused(404, get_owned_list, 99999, self.bob)
        with self.app.test_request_context():
            self.assertEqual(str(public_error.message),
                             str(private_error.message))
            self.assertEqual(str(public_error.message),
                             str(unknown_error.message))
        self.assertEqual(get_owned_list(public.id, self.alice).id, public.id)
        self.assertEqual(get_owned_list(private.id, self.alice).id,
                         private.id)

    def test_the_list_json(self):
        user_list = self.make_list(description='Few', is_public=True)
        add_member(user_list, self.alice, self.bob)
        follow_list(self.carol, user_list)
        data = list_dict(user_list, self.carol)
        self.assertEqual(data['id'], user_list.id)
        self.assertEqual(data['owner'], 'alice')
        self.assertEqual(data['member_count'], 1)
        self.assertEqual(data['follower_count'], 1)
        self.assertTrue(data['following'])
        self.assertFalse(list_dict(user_list, self.bob)['following'])
        self.assertFalse(list_dict(user_list, None)['following'])

    def test_the_page_of_a_list(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        follow_list(self.carol, user_list)
        page = list_page(user_list.slug, self.carol)
        self.assertEqual(page.owner.id, self.alice.id)
        self.assertEqual((page.is_owner, page.following), (False, True))
        self.assertEqual((page.member_count, page.follower_count), (1, 1))
        self.assertTrue(list_page(user_list.slug, self.alice).is_owner)
        self.assertFalse(list_page(user_list.slug, None).is_owner)
        update_list(user_list, self.alice, is_public=False)
        self.refused(404, list_page, user_list.slug, self.carol)


class MemberTests(ListCase):
    def test_an_account_is_added_by_object_id_or_name(self):
        user_list = self.make_list()
        row, created = add_member(user_list, self.alice, self.bob)
        self.assertTrue(created)
        self.assertEqual(row.user_id, self.bob.id)
        self.assertTrue(add_member(user_list, self.alice, self.carol.id)[1])
        self.assertTrue(add_member(user_list, self.alice, '@dave')[1])
        self.assertEqual(sorted(self.usernames(user_list)),
                         ['bob', 'carol', 'dave'])

    def test_adding_an_account_twice_changes_nothing(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        row, created = add_member(user_list, self.alice, self.bob)
        self.assertFalse(created)
        self.assertEqual(self.count(ListMember), 1)
        self.assertEqual(self.count(Notice), 1)

    def test_an_unknown_account_is_a_404(self):
        user_list = self.make_list()
        for target in ('nobody', '', '@', 0, 2 ** 63, None, True):
            self.refused(404, add_member, user_list, self.alice, target)
        self.assertEqual(self.count(ListMember), 0)

    def test_only_the_owner_adds_or_removes(self):
        user_list = self.make_list(is_public=True)
        self.refused(404, add_member, user_list, self.bob, self.carol)
        add_member(user_list, self.alice, self.carol)
        self.refused(404, remove_member, user_list, self.bob, self.carol)
        self.assertTrue(is_member(user_list, self.carol))

    def test_the_501st_account_is_refused(self):
        user_list = self.make_list()
        users = self.add_users(MEMBER_LIMIT, 'member')
        db.session.add_all([
            ListMember(list_id=user_list.id, user_id=user.id, added_at=NOW)
            for user in users])
        db.session.commit()
        self.refused(409, add_member, user_list, self.alice, self.bob)
        self.assertEqual(self.count(ListMember), MEMBER_LIMIT)
        remove_member(user_list, self.alice, users[0])
        add_member(user_list, self.alice, self.bob)
        self.assertEqual(list_service.member_count(user_list), MEMBER_LIMIT)

    def test_a_public_list_tells_the_added_account_once(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        notices = db.session.scalars(sa.select(Notice)).all()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].user_id, self.bob.id)
        self.assertEqual(notices[0].kind, 'list_added')
        data = json.loads(notices[0].data_json)
        self.assertEqual(data['url'], '/l/' + user_list.slug)
        self.assertIn('alice', data['text'])
        self.assertIn('Friends', data['text'])

    def test_being_removed_and_added_again_is_not_told_again(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        remove_member(user_list, self.alice, self.bob)
        row, created = add_member(user_list, self.alice, self.bob)
        self.assertTrue(created)
        self.assertIsNone(row.removed_at)
        self.assertEqual(self.count(Notice), 1)

    def test_a_private_list_tells_nobody(self):
        user_list = self.make_list()
        row, _created = add_member(user_list, self.alice, self.bob)
        self.assertEqual(self.count(Notice), 0)
        self.assertIsNone(row.notified_at)

    def test_the_owner_is_not_told_about_their_own_list(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.alice)
        self.assertEqual(self.count(Notice), 0)

    def test_an_account_that_left_cannot_be_added_again(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        leave_list(user_list, self.bob)
        self.assertFalse(is_member(user_list, self.bob))
        row = db.session.get(ListMember, (user_list.id, self.bob.id))
        self.assertIsNotNone(row.left_by_self_at)
        self.refused(409, add_member, user_list, self.alice, self.bob)
        self.assertFalse(is_member(user_list, self.bob))
        self.assertEqual(self.count(Notice), 1)

    def test_an_account_the_owner_removed_can_be_added_again(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        remove_member(user_list, self.alice, self.bob)
        row = db.session.get(ListMember, (user_list.id, self.bob.id))
        self.assertIsNotNone(row.removed_at)
        self.assertIsNone(row.left_by_self_at)
        add_member(user_list, self.alice, self.bob)
        self.assertTrue(is_member(user_list, self.bob))

    def test_the_owner_leaving_their_own_list_is_a_plain_removal(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.alice)
        leave_list(user_list, self.alice)
        add_member(user_list, self.alice, self.alice)
        self.assertTrue(is_member(user_list, self.alice))

    def test_leaving_or_removing_an_account_that_is_not_on_the_list(self):
        user_list = self.make_list(is_public=True)
        self.refused(404, leave_list, user_list, self.bob)
        self.refused(404, remove_member, user_list, self.alice, self.bob)
        add_member(user_list, self.alice, self.bob)
        remove_member(user_list, self.alice, self.bob)
        self.refused(404, remove_member, user_list, self.alice, self.bob)

    def test_an_account_that_blocked_the_owner_cannot_be_added(self):
        user_list = self.make_list(is_public=True)
        db.session.add(UserBlock(blocker_id=self.bob.id,
                                 blocked_id=self.alice.id))
        db.session.commit()
        error = self.refused(409, add_member, user_list, self.alice, self.bob)
        self.assertEqual(self.count(ListMember), 0)
        self.assertEqual(self.count(Notice), 0)
        with self.app.test_request_context():
            self.assertNotIn('block', str(error.message).lower())

    def test_an_account_the_owner_blocked_cannot_be_added(self):
        user_list = self.make_list(is_public=True)
        self.block(self.alice, self.bob)
        owner_error = self.refused(409, add_member, user_list, self.alice,
                                   self.bob)
        self.block(self.carol, self.alice)
        account_error = self.refused(409, add_member, user_list, self.alice,
                                     self.carol)
        self.assertEqual(self.count(ListMember), 0)
        self.assertEqual(self.count(Notice), 0)
        with self.app.test_request_context():
            self.assertEqual(str(owner_error.message),
                             str(account_error.message))
            self.assertNotIn('block', str(owner_error.message).lower())
        self.assertTrue(add_member(user_list, self.alice, self.dave)[1])

    def test_a_block_that_ends_lets_the_account_be_added(self):
        user_list = self.make_list()
        self.block(self.alice, self.bob)
        self.refused(409, add_member, user_list, self.alice, self.bob)
        self.unblock_all()
        self.assertTrue(add_member(user_list, self.alice, self.bob)[1])

    def test_the_members_newest_added_first(self):
        user_list = self.make_list()
        for index, user in enumerate((self.bob, self.carol, self.dave)):
            db.session.add(ListMember(
                list_id=user_list.id, user_id=user.id,
                added_at=NOW + timedelta(minutes=index)))
        db.session.commit()
        self.assertEqual(self.usernames(user_list),
                         ['dave', 'carol', 'bob'])


class TimelineTests(ListCase):
    def setUp(self):
        super().setUp()
        self.user_list = self.make_list(is_public=True)
        add_member(self.user_list, self.alice, self.bob)
        add_member(self.user_list, self.alice, self.carol)

    def test_the_members_posts_newest_first(self):
        old = self.add_post(self.bob, 'old', hours_old=5)
        new = self.add_post(self.carol, 'new', hours_old=1)
        mid = self.add_post(self.bob, 'mid', hours_old=3)
        self.add_post(self.dave, 'not a member')
        self.add_post(self.alice, 'the owner is not a member')
        query = list_posts_query(self.user_list, self.alice)
        self.assertEqual(self.ids(query), [new.id, mid.id, old.id])

    def test_a_removed_member_leaves_the_timeline(self):
        post = self.add_post(self.bob, 'hello')
        remove_member(self.user_list, self.alice, self.bob)
        self.assertNotIn(post.id, self.ids(
            list_posts_query(self.user_list, self.alice)))

    def test_the_companion_post_of_an_unpublished_article_is_left_out(self):
        shown = self.add_post(self.bob, 'plain')
        by_link = self.add_post(self.bob, 'announces a draft')
        by_article = self.add_post(self.carol, 'announces another draft')
        follow_list(self.dave, self.user_list)
        first = Article(author_id=self.bob.id, title='One', slug='one',
                        status='draft', companion_post_id=by_link.id)
        second = Article(author_id=self.carol.id, title='Two', slug='two',
                         status='scheduled')
        db.session.add_all([first, second])
        db.session.flush()
        by_article.article_id = second.id
        db.session.commit()
        for viewer in (self.alice, self.admin, None):
            self.assertEqual(
                self.ids(list_posts_query(self.user_list, viewer)),
                [shown.id])
        self.assertEqual(self.ids(followed_posts_query(self.dave)),
                         [shown.id])
        first.status = 'published'
        second.status = 'published'
        db.session.commit()
        expected = sorted([shown.id, by_link.id, by_article.id])
        self.assertEqual(
            sorted(self.ids(list_posts_query(self.user_list, self.alice))),
            expected)
        self.assertEqual(
            sorted(self.ids(followed_posts_query(self.dave))), expected)

    def test_a_hidden_post_is_left_out_for_everyone(self):
        shown = self.add_post(self.bob, 'shown')
        self.add_post(self.bob, 'hidden', hidden=True)
        for viewer in (self.alice, self.admin, None):
            self.assertEqual(
                self.ids(list_posts_query(self.user_list, viewer)),
                [shown.id])

    def test_the_viewers_blocks_apply_in_both_directions(self):
        by_bob = self.add_post(self.bob, 'by bob')
        by_carol = self.add_post(self.carol, 'by carol')
        db.session.add(UserBlock(blocker_id=self.dave.id,
                                 blocked_id=self.bob.id))
        db.session.add(UserBlock(blocker_id=self.carol.id,
                                 blocked_id=self.dave.id))
        db.session.commit()
        self.assertEqual(
            self.ids(list_posts_query(self.user_list, self.dave)), [])
        self.assertEqual(
            self.ids(list_posts_query(self.user_list, self.alice)),
            [by_carol.id, by_bob.id])

    def test_the_viewers_mutes_do_not_apply(self):
        post = self.add_post(self.bob, 'by bob')
        db.session.add(UserMute(user_id=self.dave.id,
                                muted_user_id=self.bob.id))
        db.session.commit()
        self.assertEqual(
            self.ids(list_posts_query(self.user_list, self.dave)), [post.id])

    def test_a_locked_post_shows_the_lock_text(self):
        self.add_post(self.bob, 'secret')
        headers = self.auth(self.alice)
        with mock.patch('app.creator.gating.locked_for',
                        return_value=True):
            response = self.client.get(
                '/api/lists/%d/timeline' % self.user_list.id,
                headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['items'][0]['body'],
                         'Subscribe to see this post')
        self.assertIsNone(response.get_json()['items'][0]['gif_url'])

    def test_a_follower_sees_posts_of_followed_public_lists(self):
        post = self.add_post(self.bob, 'hello')
        follow_list(self.dave, self.user_list)
        self.assertEqual(self.ids(followed_posts_query(self.dave)),
                         [post.id])
        self.assertEqual(self.ids(followed_posts_query(self.carol)), [])
        self.assertEqual(self.ids(followed_posts_query(None)), [])

    def test_a_private_list_drops_out_of_the_lists_tab_and_comes_back(self):
        post = self.add_post(self.bob, 'hello')
        follow_list(self.dave, self.user_list)
        update_list(self.user_list, self.alice, is_public=False)
        self.assertEqual(self.ids(followed_posts_query(self.dave)), [])
        update_list(self.user_list, self.alice, is_public=True)
        self.assertEqual(self.ids(followed_posts_query(self.dave)),
                         [post.id])


class FollowTests(ListCase):
    def test_following_is_idempotent(self):
        user_list = self.make_list(is_public=True)
        self.assertTrue(follow_list(self.bob, user_list))
        self.assertFalse(follow_list(self.bob, user_list))
        self.assertEqual(self.count(ListFollow), 1)
        self.assertTrue(unfollow_list(self.bob, user_list))
        self.assertFalse(unfollow_list(self.bob, user_list))

    def test_the_owner_cannot_follow_their_own_list(self):
        user_list = self.make_list(is_public=True)
        self.refused(400, follow_list, self.alice, user_list)

    def test_a_followed_list_that_turns_private_hides_and_returns(self):
        user_list = self.make_list(is_public=True)
        follow_list(self.bob, user_list)
        self.assertEqual(
            [item.id for item in db.session.scalars(
                followed_lists_query(self.bob))], [user_list.id])
        update_list(user_list, self.alice, is_public=False)
        self.refused(404, get_list, user_list.id, self.bob)
        self.assertEqual(list(db.session.scalars(
            followed_lists_query(self.bob))), [])
        self.assertEqual(self.count(ListFollow), 1)
        update_list(user_list, self.alice, is_public=True)
        self.assertEqual(get_list(user_list.id, self.bob).id, user_list.id)
        self.assertEqual(len(list(db.session.scalars(
            followed_lists_query(self.bob)))), 1)

    def test_a_removed_list_is_not_in_the_followed_lists(self):
        user_list = self.make_list(is_public=True)
        follow_list(self.bob, user_list)
        user_list.moderation_status = 'removed'
        db.session.commit()
        self.assertEqual(list(db.session.scalars(
            followed_lists_query(self.bob))), [])

    def test_the_latest_follow_comes_first(self):
        first = self.make_list(name='First', is_public=True)
        second = self.make_list(name='Second', is_public=True)
        follow_list(self.bob, first)
        follow_list(self.bob, second)
        row = db.session.get(ListFollow, (self.bob.id, first.id))
        row.created_at = NOW
        row = db.session.get(ListFollow, (self.bob.id, second.id))
        row.created_at = NOW + timedelta(hours=1)
        db.session.commit()
        self.assertEqual(
            [item.id for item in db.session.scalars(
                followed_lists_query(self.bob))], [second.id, first.id])


class CopyTests(ListCase):
    def test_a_copy_is_a_private_list_of_the_copier(self):
        source = self.make_list(description='Few', is_public=True)
        add_member(source, self.alice, self.carol)
        add_member(source, self.alice, self.dave)
        remove_member(source, self.alice, self.dave)
        notices = self.count(Notice)
        copy = copy_list(self.bob, source)
        self.assertEqual(copy.owner_id, self.bob.id)
        self.assertFalse(copy.is_public)
        self.assertNotEqual(copy.slug, source.slug)
        self.assertEqual((copy.name, copy.description), ('Friends', 'Few'))
        self.assertEqual(self.usernames(copy), ['carol'])
        self.assertEqual(self.usernames(source), ['carol'])
        self.assertEqual(self.count(Notice), notices)

    def test_a_copy_leaves_out_accounts_that_blocked_the_copier(self):
        source = self.make_list(is_public=True)
        add_member(source, self.alice, self.carol)
        add_member(source, self.alice, self.dave)
        db.session.add(UserBlock(blocker_id=self.carol.id,
                                 blocked_id=self.bob.id))
        db.session.commit()
        self.assertEqual(self.usernames(copy_list(self.bob, source)),
                         ['dave'])

    def test_a_copy_leaves_out_accounts_the_copier_blocked(self):
        source = self.make_list(is_public=True)
        add_member(source, self.alice, self.carol)
        add_member(source, self.alice, self.dave)
        self.block(self.bob, self.carol)
        copy = copy_list(self.bob, source)
        self.assertEqual(self.usernames(copy), ['dave'])
        self.assertEqual(self.count(Notice), 2)

    def test_a_private_list_of_someone_else_cannot_be_copied_by_a_route(self):
        source = self.make_list()
        headers = self.auth(self.bob)
        response = self.client.post('/api/lists/%d/copy' % source.id,
                                    headers=headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.count(UserList), 1)

    def test_a_copy_counts_toward_the_limit_of_lists(self):
        source = self.make_list(is_public=True)
        for number in range(LIST_LIMIT):
            self.make_list(self.bob, name='List %d' % number)
        self.refused(409, copy_list, self.bob, source)
        self.assertEqual(self.count(UserList), LIST_LIMIT + 1)

    def test_an_owner_can_copy_their_own_list(self):
        source = self.make_list()
        add_member(source, self.alice, self.bob)
        copy = copy_list(self.alice, source)
        self.assertEqual(self.usernames(copy), ['bob'])


class CsvTests(ListCase):
    def test_the_export_is_one_handle_per_line_in_the_order_added(self):
        user_list = self.make_list()
        for index, user in enumerate((self.carol, self.bob)):
            db.session.add(ListMember(
                list_id=user_list.id, user_id=user.id,
                added_at=NOW + timedelta(minutes=index)))
        db.session.commit()
        self.assertEqual(csvio.export_csv(user_list, self.alice),
                         'carol\nbob\n')

    def test_an_empty_list_exports_nothing(self):
        user_list = self.make_list()
        self.assertEqual(csvio.export_csv(user_list, self.alice), '')

    def test_only_the_owner_exports_or_imports(self):
        user_list = self.make_list(is_public=True)
        self.refused(404, csvio.export_csv, user_list, self.bob)
        self.refused(404, csvio.import_csv, user_list, self.bob, 'carol')
        self.assertEqual(self.count(ListMember), 0)

    def test_the_valid_handles_are_added_and_the_rest_listed_by_line(self):
        user_list = self.make_list()
        db.session.add(UserBlock(blocker_id=self.dave.id,
                                 blocked_id=self.alice.id))
        db.session.commit()
        text = 'bob\n@carol\nnobody\n\ndave\nghost,extra\n'
        result = csvio.import_csv(user_list, self.alice, text)
        self.assertEqual(result.added, 2)
        self.assertEqual(result.already, 0)
        self.assertEqual(result.rejected, [
            {'line': 3, 'handle': 'nobody', 'reason': 'unknown'},
            {'line': 5, 'handle': 'dave', 'reason': 'blocked'},
            {'line': 6, 'handle': 'ghost', 'reason': 'unknown'}])
        self.assertEqual(sorted(self.usernames(user_list)), ['bob', 'carol'])

    def test_a_handle_on_the_list_or_named_twice_counts_once(self):
        user_list = self.make_list()
        add_member(user_list, self.alice, self.bob)
        result = csvio.import_csv(user_list, self.alice,
                                  'bob\ncarol\ncarol\r\n@carol')
        self.assertEqual((result.added, result.already), (1, 3))
        self.assertEqual(result.rejected, [])
        self.assertEqual(sorted(self.usernames(user_list)), ['bob', 'carol'])

    def test_bytes_and_a_byte_order_mark_are_read(self):
        user_list = self.make_list()
        data = '﻿bob\nghost\n'.encode('utf-8')
        result = csvio.import_csv(user_list, self.alice, data)
        self.assertEqual(result.added, 1)
        self.assertEqual(result.rejected[0]['line'], 2)

    def test_an_account_that_left_is_listed_and_not_added(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        leave_list(user_list, self.bob)
        result = csvio.import_csv(user_list, self.alice, 'bob')
        self.assertEqual(result.added, 0)
        self.assertEqual(result.rejected,
                         [{'line': 1, 'handle': 'bob', 'reason': 'left'}])

    def test_a_removed_account_comes_back_through_an_import(self):
        user_list = self.make_list()
        add_member(user_list, self.alice, self.bob)
        remove_member(user_list, self.alice, self.bob)
        result = csvio.import_csv(user_list, self.alice, 'bob')
        self.assertEqual(result.added, 1)
        self.assertTrue(is_member(user_list, self.bob))

    def test_500_handles_are_imported_and_501_refused(self):
        users = self.add_users(501, 'person')
        user_list = self.make_list()
        text = '\n'.join(user.username for user in users[:500])
        result = csvio.import_csv(user_list, self.alice, text)
        self.assertEqual(result.added, 500)
        other = self.make_list(name='Other')
        text = '\n'.join(user.username for user in users)
        self.refused(400, csvio.import_csv, other, self.alice, text)
        self.assertEqual(list_service.member_count(other), 0)

    def test_blank_lines_do_not_count_toward_the_limit(self):
        user_list = self.make_list()
        result = csvio.import_csv(user_list, self.alice,
                                  'bob\n' + '\n' * 700 + 'carol')
        self.assertEqual(result.added, 2)

    def test_what_does_not_fit_is_listed_as_full(self):
        user_list = self.make_list()
        users = self.add_users(MEMBER_LIMIT - 1, 'member')
        db.session.add_all([
            ListMember(list_id=user_list.id, user_id=user.id, added_at=NOW)
            for user in users])
        db.session.commit()
        result = csvio.import_csv(user_list, self.alice,
                                  'bob\ncarol\ndave')
        self.assertEqual(result.added, 1)
        self.assertEqual(result.rejected, [
            {'line': 2, 'handle': 'carol', 'reason': 'full'},
            {'line': 3, 'handle': 'dave', 'reason': 'full'}])
        self.assertEqual(list_service.member_count(user_list), MEMBER_LIMIT)

    def test_a_file_that_is_not_text_or_too_large_is_refused(self):
        user_list = self.make_list()
        self.refused(400, csvio.import_csv, user_list, self.alice,
                     b'\xff\xfe\x00')
        self.refused(400, csvio.import_csv, user_list, self.alice, None)
        self.refused(400, csvio.import_csv, user_list, self.alice,
                     {'csv': 'bob'})
        self.refused(400, csvio.import_csv, user_list, self.alice,
                     'x' * (csvio.CSV_MAX_CHARS + 1))
        self.assertEqual(self.count(ListMember), 0)

    def test_an_import_into_a_public_list_tells_each_account_once(self):
        user_list = self.make_list(is_public=True)
        csvio.import_csv(user_list, self.alice, 'bob\ncarol')
        self.assertEqual(self.count(Notice), 2)
        remove_member(user_list, self.alice, self.bob)
        csvio.import_csv(user_list, self.alice, 'bob')
        self.assertEqual(self.count(Notice), 2)

    def test_the_export_can_be_imported_again(self):
        user_list = self.make_list()
        csvio.import_csv(user_list, self.alice, 'bob\ncarol')
        text = csvio.export_csv(user_list, self.alice)
        other = self.make_list(name='Other')
        result = csvio.import_csv(other, self.alice, text)
        self.assertEqual(result.added, 2)
        self.assertEqual(sorted(self.usernames(other)), ['bob', 'carol'])


class SlugTests(ListCase):
    def test_a_slug_that_is_taken_is_retried(self):
        taken = self.make_list()
        slug = taken.slug
        with mock.patch('app.lists.lists.make_slug',
                        side_effect=[slug, 'friends-fresh']) as make_slug:
            user_list = self.make_list(self.bob)
        self.assertEqual(user_list.slug, 'friends-fresh')
        self.assertEqual(make_slug.call_count, 2)
        self.assertEqual(self.count(UserList), 2)

    def test_five_taken_slugs_in_a_row_are_a_409(self):
        taken = self.make_list()
        slug = taken.slug
        with mock.patch('app.lists.lists.make_slug',
                        return_value=slug) as make_slug:
            self.refused(409, create_list, self.bob, 'Friends')
        self.assertEqual(make_slug.call_count, SLUG_TRIES)
        self.assertEqual(self.count(UserList), 1)
        self.assertEqual(self.make_list(self.bob).owner_id, self.bob.id)

    def test_the_count_after_the_insert_is_a_second_guard(self):
        with mock.patch('app.lists.lists.owned_count',
                        side_effect=[LIST_LIMIT - 1, LIST_LIMIT + 1]):
            self.refused(409, create_list, self.alice, 'Racing')
        self.assertEqual(self.count(UserList), 0)
        self.assertEqual(self.make_list().owner_id, self.alice.id)

    def test_only_a_slug_that_could_have_been_made_is_looked_up(self):
        user_list = self.make_list(is_public=True)
        slug = user_list.slug
        for bad in ('x\x00', 'x\ud800', 'X', 'a b', 'a/b', 'a\n',
                    slug + '\n', slug.upper()):
            with self.subTest(slug=bad):
                self.refused(404, get_list_by_slug, bad, self.bob)
        self.assertEqual(get_list_by_slug(slug, self.bob).id, user_list.id)


class TextTests(ListCase):
    NAMES = ('nul\x00name', 'bell\x07', 'del\x7f', 'next\x85line',
             'two\nlines', 'Friends\n', '\nFriends', 'tab\there',
             'carriage\rreturn', 'form\x0cfeed', 'sep\x1cator',
             'lone\ud800surrogate', 'low\udfffsurrogate',
             'embedding\u202atext', 'flip\u202etext', 'isolate\u2066text',
             '\u2069')
    DESCRIPTIONS = ('nul\x00', 'bell\x07', 'del\x7f', 'next\x85line',
                    'carriage\r\nreturn', 'vertical\x0btab',
                    'separator\x1f', 'lone\ud800surrogate',
                    'low\udfffsurrogate')

    def test_a_name_refuses_control_characters_surrogates_and_overrides(self):
        user_list = self.make_list()
        for bad in self.NAMES:
            with self.subTest(name=bad):
                self.refused(400, create_list, self.alice, bad)
                self.refused(400, update_list, user_list, self.alice,
                             name=bad)
        self.assertEqual(self.count(UserList), 1)
        self.assertEqual(user_list.name, 'Friends')

    def test_a_name_may_hold_other_text(self):
        name = 'Caf\u00e9 \u65e5\u672c\u8a9e, %'
        user_list = self.make_list(name=name)
        self.assertEqual(user_list.name, name)
        self.assertRegex(user_list.slug, r'^cafe-[0-9a-f]{8}$')

    def test_a_name_may_hold_emoji_and_joined_sequences(self):
        # a woman technologist, a family, a heart with its variation
        # selector and a rainbow flag: all joined by U+200D or selected by
        # U+FE0F, which are format characters and not controls
        names = ('Team \U0001f469\u200d\U0001f4bb',
                 '\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d'
                 '\U0001f466',
                 'Heart \u2764\ufe0f',
                 'Flag \U0001f3f3\ufe0f\u200d\U0001f308')
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(is_plain(name))
                self.assertFalse(has_override(name))
                user_list = self.make_list(name=name)
                self.assertEqual(user_list.name, name)
                self.assertRegex(user_list.slug, r'^[a-z0-9-]+-[0-9a-f]{8}$')
                update_list(user_list, self.alice, name=name + '!',
                            description=name)
                self.assertEqual(user_list.name, name + '!')
                self.assertEqual(user_list.description, name)

    def test_a_description_refuses_control_characters_and_surrogates(self):
        user_list = self.make_list()
        for bad in self.DESCRIPTIONS:
            with self.subTest(description=bad):
                self.refused(400, create_list, self.alice, 'Friends', bad)
                self.refused(400, update_list, user_list, self.alice,
                             description=bad)
        self.assertEqual(self.count(UserList), 1)
        self.assertIsNone(user_list.description)

    def test_a_description_may_hold_line_feeds_and_tabs(self):
        text = 'first line\n\tsecond line\n\nthird'
        user_list = self.make_list(description=text)
        self.assertEqual(user_list.description, text)
        update_list(user_list, self.alice, description='\n  other\n')
        self.assertEqual(user_list.description, 'other')

    def test_a_value_far_over_its_limit_is_refused_before_it_is_walked(self):
        user_list = self.make_list()
        name = 'x' * (NAME_MAX * 10 + 1)
        description = 'd' * (DESCRIPTION_MAX * 10 + 1)
        username = 'u' * (USERNAME_MAX * 10 + 1)
        with mock.patch('app.lists.lists.is_plain',
                        wraps=is_plain) as in_lists, \
                mock.patch('app.lists.members.is_plain',
                           wraps=is_plain) as in_members:
            self.refused(400, create_list, self.alice, name)
            self.refused(400, update_list, user_list, self.alice, name=name)
            self.refused(400, create_list, self.alice, 'Friends', description)
            self.refused(400, update_list, user_list, self.alice,
                         description=description)
            self.refused(400, add_member, user_list, self.alice, username)
            self.refused(400, remove_member, user_list, self.alice, username)
        self.assertLessEqual(self.longest_walked(in_lists, in_members),
                             NAME_MAX)
        self.assertEqual(self.count(UserList), 1)

    def test_a_value_at_ten_times_its_limit_is_still_checked_and_trimmed(self):
        padded = ' ' * (NAME_MAX * 10 - 7) + 'Friends'
        self.assertEqual(self.make_list(name=padded).name, 'Friends')
        self.refused(400, create_list, self.alice, ' ' + padded)
        padded = ' ' * (DESCRIPTION_MAX * 10 - 4) + 'text'
        self.assertEqual(
            self.make_list(description=padded).description, 'text')
        self.refused(400, create_list, self.alice, 'Friends', ' ' + padded)
        user_list = self.make_list()
        padded = ' ' * (USERNAME_MAX * 10 - 3) + 'bob'
        row, created = add_member(user_list, self.alice, padded)
        self.assertEqual((row.user_id, created), (self.bob.id, True))
        self.refused(400, add_member, user_list, self.alice, ' ' + padded)
        self.refused(400, create_list, self.alice,
                     'x' * (NAME_MAX * 10 - 1) + '\x00')
        self.assertEqual(self.count(UserList), 3)

    def test_a_username_target_with_such_a_character_is_a_400(self):
        user_list = self.make_list()
        add_member(user_list, self.alice, self.bob)
        for bad in ('bob\x00', 'bo\nb', 'bob\ud800', '\x07', 'bob\x7f',
                    '@bob\x00', 'bob\x85', 'bob\t', 'bob\r'):
            with self.subTest(username=bad):
                self.refused(400, add_member, user_list, self.alice, bad)
                self.refused(400, remove_member, user_list, self.alice, bad)
        self.assertEqual(self.count(ListMember), 1)
        self.assertTrue(is_member(user_list, self.bob))

    def test_the_check_follows_the_unicode_categories(self):
        # Cc is U+0000 to U+001F and U+007F to U+009F; Cs is U+D800 to U+DFFF
        refused = (list(range(0x20)) + list(range(0x7f, 0xa0))
                   + [0xd800, 0xdbff, 0xdc00, 0xdfff])
        # the rest is text, the format characters (Cf: the soft hyphen, the
        # zero width joiner, the byte order mark) and an unassigned code point
        # (Cn: U+10FFFF) included
        accepted = (list(range(0x20, 0x7f)) + list(range(0xa0, 0x100))
                    + [0x200d, 0xd7ff, 0xe000, 0xfeff, 0x10ffff])
        for code in refused:
            self.assertFalse(is_plain(chr(code)), hex(code))
        for code in accepted:
            self.assertTrue(is_plain(chr(code)), hex(code))
        self.assertTrue(is_plain('\n\t', allow='\n\t'))
        self.assertFalse(is_plain('\n\r', allow='\n\t'))
        self.assertTrue(has_override('x\u202ey'))
        self.assertFalse(has_override('x\u200ey'))


class CsvTextTests(ListCase):
    def test_a_control_character_or_surrogate_anywhere_is_a_400(self):
        user_list = self.make_list()
        for bad in ('bob\x00\n', 'bob\n\x07', 'bob,note\x0b', 'bob\x1c',
                    'bob\x85\n', 'bob\ud800', 'bob\tbob', 'bo\x7fb',
                    'carol\nbob\x00', 'bob,"quoted\x00"', '\x00',
                    '"bo\nb"\n', 'bo\x0cb'):
            with self.subTest(text=bad):
                self.refused(400, csvio.import_csv, user_list, self.alice,
                             bad)
        self.assertEqual(self.count(ListMember), 0)
        self.assertEqual(self.count(Notice), 0)

    def test_a_bytes_upload_is_checked_too(self):
        user_list = self.make_list()
        for bad in (b'bob\x00\n', b'bob\n\x07', b'\xef\xbb\xbfbob\x00',
                    'bob\x85'.encode('utf-8'), b'\xed\xa0\x80',
                    b'bob\n\xff', 'bob,\x1c'.encode('utf-8')):
            with self.subTest(data=bad):
                self.refused(400, csvio.import_csv, user_list, self.alice,
                             bad)
        self.assertEqual(self.count(ListMember), 0)

    def test_line_breaks_and_quoting_are_still_read(self):
        user_list = self.make_list()
        result = csvio.import_csv(
            user_list, self.alice, '"bob"\r\n"carol",\r\n\r\ndave\r')
        self.assertEqual((result.added, result.rejected), (3, []))

    def test_line_numbers_are_the_files_own_lines(self):
        # str.splitlines() also breaks at U+2028 and U+2029, which a CSV does
        # not, so they stay inside the handle on line 1
        user_list = self.make_list()
        text = 'bob\u2028x\u2029y\nnobody\r\n\rghost'
        result = csvio.import_csv(user_list, self.alice, text)
        self.assertEqual(result.added, 0)
        self.assertEqual(result.rejected, [
            {'line': 1, 'handle': 'bob\u2028x\u2029y', 'reason': 'unknown'},
            {'line': 2, 'handle': 'nobody', 'reason': 'unknown'},
            {'line': 4, 'handle': 'ghost', 'reason': 'unknown'}])

    def test_a_record_spread_over_lines_is_reported_where_it_starts(self):
        user_list = self.make_list()
        text = 'bob,"a note\nover two lines"\nnobody\n\nghost'
        result = csvio.import_csv(user_list, self.alice, text)
        self.assertEqual(result.added, 1)
        self.assertEqual(result.rejected, [
            {'line': 3, 'handle': 'nobody', 'reason': 'unknown'},
            {'line': 5, 'handle': 'ghost', 'reason': 'unknown'}])

    def test_a_handle_broken_over_lines_is_a_400(self):
        user_list = self.make_list()
        self.refused(400, csvio.import_csv, user_list, self.alice,
                     '"bo\nb"\ncarol')
        self.refused(400, csvio.import_csv, user_list, self.alice,
                     '"bob\ncarol\ndave')
        self.refused(400, csvio.import_csv, user_list, self.alice,
                     '"bo\rb"')
        self.assertEqual(self.count(ListMember), 0)


    def test_the_export_leaves_out_a_name_the_import_would_refuse(self):
        user_list = self.make_list()
        odd = [self.add_user(name) for name in (
            'bel\x07l', 'two\nlines', 'del\x7f', 'next\x85line', 'tab\there',
            'cr\rname')]
        db.session.commit()
        for user in [self.bob] + odd + [self.carol]:
            add_member(user_list, self.alice, user)
        self.assertEqual(len(self.usernames(user_list)), 8)
        text = csvio.export_csv(user_list, self.alice)
        self.assertEqual(text, 'bob\ncarol\n')
        other = self.make_list(name='Other')
        result = csvio.import_csv(other, self.alice, text)
        self.assertEqual((result.added, result.rejected), (2, []))
        self.assertEqual(len(self.usernames(user_list)), 8)


class CsvInjectionTests(ListCase):
    NAMES = ('=cmd|x', '+x', '-x', '@x', '@bob', '@@bob', "'=x", "''@y",
             "'plain", 'a,b', 'q"r')

    def members_named(self, user_list, names):
        users = [self.add_user(name) for name in names]
        db.session.commit()
        for user in users:
            add_member(user_list, self.alice, user)
        return users

    def test_a_formula_start_is_escaped_on_export(self):
        user_list = self.make_list()
        self.members_named(user_list, self.NAMES)
        text = csvio.export_csv(user_list, self.alice)
        self.assertEqual(text, "'=cmd|x\n'+x\n'-x\n'@x\n'@bob\n'@@bob\n"
                               "''=x\n'''@y\n'plain\n\"a,b\"\n\"q\"\"r\"\n")
        for line in text.splitlines():
            self.assertNotIn(line[0], '=+-@\t\r')

    def test_every_username_exports_and_imports_as_itself(self):
        user_list = self.make_list()
        self.members_named(user_list, self.NAMES)
        other = self.make_list(name='Other')
        result = csvio.import_csv(
            other, self.alice, csvio.export_csv(user_list, self.alice))
        self.assertEqual((result.added, result.already, result.rejected),
                         (len(self.NAMES), 0, []))
        self.assertEqual(sorted(self.usernames(other)), sorted(self.NAMES))

    def test_an_at_name_does_not_import_as_the_account_without_it(self):
        user_list = self.make_list()
        self.members_named(user_list, ('@bob',))
        other = self.make_list(name='Other')
        csvio.import_csv(other, self.alice,
                         csvio.export_csv(user_list, self.alice))
        self.assertEqual(self.usernames(other), ['@bob'])

    def test_a_typed_at_still_names_the_account_without_it(self):
        user_list = self.make_list()
        self.members_named(user_list, ('@bob',))
        result = csvio.import_csv(user_list, self.alice, "@bob\n'@bob\n@@bob")
        self.assertEqual((result.added, result.already, result.rejected),
                         (1, 2, []))
        self.assertEqual(sorted(self.usernames(user_list)), ['@bob', 'bob'])

    def test_a_quote_that_does_not_hide_a_formula_stays(self):
        user_list = self.make_list()
        self.members_named(user_list, ("'plain", "'=x"))
        text = csvio.export_csv(user_list, self.alice)
        self.assertEqual(text, "'plain\n''=x\n")
        other = self.make_list(name='Other')
        csvio.import_csv(other, self.alice, text)
        self.assertEqual(sorted(self.usernames(other)), ["'=x", "'plain"])


class ImportAccountingTests(ListCase):
    def test_a_refused_handle_named_twice_is_listed_twice(self):
        user_list = self.make_list()
        self.block(self.dave, self.alice)
        result = csvio.import_csv(user_list, self.alice, 'dave\ndave\n@dave')
        self.assertEqual((result.added, result.already), (0, 0))
        self.assertEqual(result.rejected, [
            {'line': number, 'handle': 'dave', 'reason': 'blocked'}
            for number in (1, 2, 3)])

    def test_an_account_the_owner_blocked_is_listed_each_time(self):
        user_list = self.make_list()
        self.block(self.alice, self.dave)
        result = csvio.import_csv(user_list, self.alice,
                                  'bob\ndave\nbob\ndave')
        self.assertEqual((result.added, result.already), (1, 1))
        self.assertEqual(result.rejected, [
            {'line': 2, 'handle': 'dave', 'reason': 'blocked'},
            {'line': 4, 'handle': 'dave', 'reason': 'blocked'}])

    def test_an_account_that_left_is_listed_each_time(self):
        user_list = self.make_list(is_public=True)
        add_member(user_list, self.alice, self.bob)
        leave_list(user_list, self.bob)
        result = csvio.import_csv(user_list, self.alice, 'bob\nbob')
        self.assertEqual((result.added, result.already), (0, 0))
        self.assertEqual([item['line'] for item in result.rejected], [1, 2])

    def test_a_handle_that_did_not_fit_is_listed_each_time(self):
        user_list = self.make_list()
        users = self.add_users(MEMBER_LIMIT, 'member')
        db.session.add_all([
            ListMember(list_id=user_list.id, user_id=user.id, added_at=NOW)
            for user in users])
        db.session.commit()
        result = csvio.import_csv(user_list, self.alice, 'bob\nbob')
        self.assertEqual((result.added, result.already), (0, 0))
        self.assertEqual(result.rejected, [
            {'line': 1, 'handle': 'bob', 'reason': 'full'},
            {'line': 2, 'handle': 'bob', 'reason': 'full'}])

    def test_the_accounts_in_a_block_with_the_owner_are_listed(self):
        user_list = self.make_list()
        self.block(self.alice, self.dave)
        self.block(self.carol, self.alice)
        result = csvio.import_csv(user_list, self.alice, 'bob\ndave\ncarol')
        self.assertEqual(result.added, 1)
        self.assertEqual(result.rejected, [
            {'line': 2, 'handle': 'dave', 'reason': 'blocked'},
            {'line': 3, 'handle': 'carol', 'reason': 'blocked'}])
        self.assertEqual(self.usernames(user_list), ['bob'])


class BatchTests(ListCase):
    def test_a_batch_of_list_dicts_counts_each_list_apart(self):
        first = self.make_list(name='First', is_public=True)
        second = self.make_list(name='Second', is_public=True)
        add_member(first, self.alice, self.bob)
        add_member(first, self.alice, self.carol)
        remove_member(first, self.alice, self.carol)
        add_member(second, self.alice, self.dave)
        follow_list(self.bob, second)
        follow_list(self.carol, second)
        follow_list(self.dave, first)
        data = {item['name']: item
                for item in list_dicts([first, second], self.bob)}
        self.assertEqual(
            [data['First'][key] for key in
             ('member_count', 'follower_count', 'following')],
            [1, 1, False])
        self.assertEqual(
            [data['Second'][key] for key in
             ('member_count', 'follower_count', 'following')],
            [1, 2, True])
        self.assertEqual(data['First']['owner'], 'alice')
        self.assertEqual(list_dicts([], self.bob), [])
        self.assertEqual(list_dicts([first], None)[0]['following'], False)

    def test_a_batch_of_list_dicts_names_the_owner_of_each_list(self):
        mine = self.make_list(self.alice, 'Mine', is_public=True)
        theirs = self.make_list(self.bob, 'Theirs', is_public=True)
        also = self.make_list(self.bob, 'Also theirs', is_public=True)
        owners = {item['name']: (item['owner'], item['owner_id'])
                  for item in list_dicts([mine, theirs, also], self.carol)}
        self.assertEqual(owners, {
            'Mine': ('alice', self.alice.id),
            'Theirs': ('bob', self.bob.id),
            'Also theirs': ('bob', self.bob.id)})


class BlockVisibilityTests(ListCase):
    def setUp(self):
        super().setUp()
        self.user_list = self.make_list(is_public=True)

    def test_a_viewer_in_a_block_with_the_owner_gets_a_404_either_way(self):
        self.block(self.alice, self.bob)
        self.block(self.carol, self.alice)
        for viewer in (self.bob, self.carol):
            with self.subTest(viewer=viewer.username):
                self.refused(404, get_list, self.user_list.id, viewer)
                self.refused(404, get_list_by_slug, self.user_list.slug,
                             viewer)
                self.refused(404, list_page, self.user_list.slug, viewer)
        for viewer in (self.alice, self.dave, None):
            self.assertEqual(get_list(self.user_list.id, viewer).id,
                             self.user_list.id)

    def test_the_block_ending_brings_the_list_back(self):
        self.block(self.alice, self.bob)
        self.refused(404, get_list, self.user_list.id, self.bob)
        self.unblock_all()
        self.assertEqual(get_list(self.user_list.id, self.bob).id,
                         self.user_list.id)

    def test_a_block_after_a_follow_hides_the_list_until_it_ends(self):
        add_member(self.user_list, self.alice, self.carol)
        post = self.add_post(self.carol, 'hello')
        follow_list(self.dave, self.user_list)
        self.assertEqual(self.ids(followed_posts_query(self.dave)),
                         [post.id])
        self.block(self.dave, self.alice)
        self.assertEqual(list(db.session.scalars(
            followed_lists_query(self.dave))), [])
        self.assertEqual(self.ids(followed_posts_query(self.dave)), [])
        self.assertEqual(self.count(ListFollow), 1)
        self.unblock_all()
        self.assertEqual(len(list(db.session.scalars(
            followed_lists_query(self.dave)))), 1)
        self.assertEqual(self.ids(followed_posts_query(self.dave)),
                         [post.id])
        self.block(self.alice, self.dave)
        self.assertEqual(list(db.session.scalars(
            followed_lists_query(self.dave))), [])
        self.assertEqual(self.ids(followed_posts_query(self.dave)), [])

    def test_a_block_made_after_an_add_keeps_the_row_and_hides_the_posts(self):
        add_member(self.user_list, self.alice, self.bob)
        add_member(self.user_list, self.alice, self.carol)
        by_bob = self.add_post(self.bob, 'by bob')
        by_carol = self.add_post(self.carol, 'by carol')
        self.block(self.bob, self.alice)
        self.assertTrue(is_member(self.user_list, self.bob))
        self.assertEqual(
            self.ids(list_posts_query(self.user_list, self.alice)),
            [by_carol.id])
        self.assertEqual(
            sorted(self.ids(list_posts_query(self.user_list, self.dave))),
            sorted([by_bob.id, by_carol.id]))
        self.unblock_all()
        self.block(self.alice, self.carol)
        self.assertTrue(is_member(self.user_list, self.carol))
        self.assertEqual(
            self.ids(list_posts_query(self.user_list, self.alice)),
            [by_bob.id])

    def test_a_follower_in_a_block_can_still_unfollow(self):
        follow_list(self.bob, self.user_list)
        follow_list(self.dave, self.user_list)
        self.block(self.alice, self.bob)
        self.block(self.dave, self.alice)
        self.assertEqual(list_service.follower_count(self.user_list), 2)
        for follower in (self.bob, self.dave):
            with self.subTest(follower=follower.username):
                self.refused(404, get_list, self.user_list.id, follower)
                found = get_list_to_unfollow(self.user_list.id, follower)
                self.assertEqual(found.id, self.user_list.id)
                self.assertTrue(unfollow_list(follower, found))
        self.assertEqual(list_service.follower_count(self.user_list), 0)
        self.assertEqual(self.count(ListFollow), 0)

    def test_without_a_follow_a_viewer_in_a_block_still_gets_a_404(self):
        self.block(self.alice, self.bob)
        follow_list(self.dave, self.user_list)
        self.refused(404, get_list_to_unfollow, self.user_list.id, self.bob)
        self.refused(404, get_list, self.user_list.id, self.bob)
        self.assertEqual(get_list_to_unfollow(
            self.user_list.id, self.dave).id, self.user_list.id)
        self.assertEqual(list_service.follower_count(self.user_list), 1)

    def test_a_follower_can_unfollow_a_private_or_removed_list(self):
        follow_list(self.bob, self.user_list)
        update_list(self.user_list, self.alice, is_public=False)
        self.refused(404, get_list, self.user_list.id, self.bob)
        found = get_list_to_unfollow(self.user_list.id, self.bob)
        self.assertTrue(unfollow_list(self.bob, found))
        self.refused(404, get_list_to_unfollow, self.user_list.id, self.bob)
        update_list(self.user_list, self.alice, is_public=True)
        follow_list(self.carol, self.user_list)
        self.user_list.moderation_status = 'removed'
        db.session.commit()
        found = get_list_to_unfollow(self.user_list.id, self.carol)
        self.assertTrue(unfollow_list(self.carol, found))
        self.assertEqual(self.count(ListFollow), 0)
        self.refused(404, get_list_to_unfollow, 2 ** 63, self.carol)

    def test_a_member_in_a_block_can_still_leave(self):
        add_member(self.user_list, self.alice, self.bob)
        add_member(self.user_list, self.alice, self.dave)
        self.block(self.alice, self.bob)
        self.block(self.dave, self.alice)
        for member in (self.bob, self.dave):
            with self.subTest(member=member.username):
                self.refused(404, get_list, self.user_list.id, member)
                found = get_list_to_leave(self.user_list.id, member)
                self.assertEqual(found.id, self.user_list.id)
                leave_list(found, member)
                self.assertFalse(is_member(self.user_list, member))
                row = db.session.get(ListMember,
                                     (self.user_list.id, member.id))
                self.assertIsNotNone(row.left_by_self_at)
                self.refused(404, get_list_to_leave, self.user_list.id,
                             member)

    def test_a_viewer_who_is_not_a_member_gets_a_404_when_leaving(self):
        add_member(self.user_list, self.alice, self.carol)
        self.block(self.alice, self.bob)
        self.refused(404, get_list_to_leave, self.user_list.id, self.bob)
        update_list(self.user_list, self.alice, is_public=False)
        self.refused(404, get_list_to_leave, self.user_list.id, self.dave)
        self.assertEqual(get_list_to_leave(
            self.user_list.id, self.carol).id, self.user_list.id)


class ApiCase(ListCase):
    def setUp(self):
        super().setUp()
        self.alice_h = self.auth(self.alice)
        self.bob_h = self.auth(self.bob)
        self.carol_h = self.auth(self.carol)
        self.dave_h = self.auth(self.dave)

    def create(self, headers=None, **body):
        body.setdefault('name', 'Friends')
        return self.client.post('/api/lists', json=body,
                                headers=headers or self.alice_h)


class ApiListTests(ApiCase):
    def test_every_route_needs_a_token(self):
        user_list = self.make_list(is_public=True)
        base = '/api/lists/%d' % user_list.id
        for method, url in (
                ('get', '/api/lists'), ('post', '/api/lists'),
                ('get', '/api/lists/following'), ('get', base),
                ('put', base), ('delete', base),
                ('get', base + '/members'), ('post', base + '/members'),
                ('delete', base + '/members/1'),
                ('get', base + '/timeline'), ('post', base + '/follow'),
                ('delete', base + '/follow'), ('post', base + '/copy'),
                ('get', base + '/export'), ('post', base + '/import')):
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 401, url)

    def test_create_and_read_a_list(self):
        response = self.create(description='Few', is_public=True)
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(data['name'], 'Friends')
        self.assertEqual(data['description'], 'Few')
        self.assertTrue(data['is_public'])
        self.assertEqual(data['owner'], 'alice')
        self.assertEqual(data['member_count'], 0)
        read = self.client.get('/api/lists/%d' % data['id'],
                               headers=self.bob_h)
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.get_json()['slug'], data['slug'])

    def test_a_page_of_lists_names_the_owner_of_each_list(self):
        shared = self.create(name='Shared', is_public=True).get_json()
        self.client.post('/api/lists/%d/follow' % shared['id'],
                         headers=self.bob_h)
        own = self.client.get('/api/lists', headers=self.alice_h)
        self.assertEqual(own.status_code, 200)
        self.assertEqual(
            [(item['id'], item['owner']) for item in own.get_json()['items']],
            [(shared['id'], 'alice')])
        followed = self.client.get('/api/lists/following',
                                   headers=self.bob_h)
        self.assertEqual(followed.status_code, 200)
        self.assertEqual(
            [(item['id'], item['owner'], item['following'])
             for item in followed.get_json()['items']],
            [(shared['id'], 'alice', True)])

    def test_a_new_list_is_private_by_default(self):
        data = self.create().get_json()
        self.assertFalse(data['is_public'])

    def test_bad_input_is_a_400_with_a_message(self):
        for body in ({'name': ''}, {'name': 'x' * 41}, {'name': 5},
                     {'name': 'ok', 'is_public': 'yes'},
                     {'name': 'ok', 'description': 'd' * 201}, {}):
            response = self.client.post('/api/lists', json=body,
                                        headers=self.alice_h)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json()['error'], 'Bad Request')
            self.assertTrue(response.get_json()['message'])
        response = self.client.post(
            '/api/lists', data='not json', headers=self.alice_h)
        self.assertEqual(response.status_code, 400)

    def test_the_21st_list_is_a_409(self):
        for number in range(LIST_LIMIT):
            self.assertEqual(self.create(name='List %d' % number)
                             .status_code, 201)
        response = self.create(name='One more')
        self.assertEqual(response.status_code, 409)
        self.assertIn('20', response.get_json()['message'])

    def test_my_lists_are_paged_newest_first(self):
        first = self.create(name='First').get_json()
        second = self.create(name='Second').get_json()
        self.create(headers=self.bob_h, name='Bob')
        response = self.client.get('/api/lists', headers=self.alice_h)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual([item['id'] for item in data['items']],
                         [second['id'], first['id']])
        self.assertEqual(data['_meta']['total_items'], 2)
        page = self.client.get('/api/lists?per_page=1&page=2',
                               headers=self.alice_h).get_json()
        self.assertEqual([item['id'] for item in page['items']],
                         [first['id']])

    def test_a_private_list_is_a_404_to_everyone_else(self):
        data = self.create().get_json()
        base = '/api/lists/%d' % data['id']
        for method, url in (
                ('get', base), ('get', base + '/members'),
                ('get', base + '/timeline'), ('post', base + '/follow'),
                ('delete', base + '/follow'), ('post', base + '/copy'),
                ('get', base + '/export'), ('put', base),
                ('delete', base), ('post', base + '/members'),
                ('post', base + '/import'),
                ('delete', base + '/members/%d' % self.bob.id)):
            response = getattr(self.client, method)(
                url, headers=self.bob_h, json={})
            self.assertEqual(response.status_code, 404, url)
        admin_h = self.auth(self.admin)
        self.assertEqual(
            self.client.get(base, headers=admin_h).status_code, 404)

    def test_an_oversize_or_unknown_id_is_a_404(self):
        for list_id in (0, 2 ** 63, 2 ** 63 - 1, 99999):
            base = '/api/lists/%d' % list_id
            for method, url in (
                    ('get', base), ('put', base), ('delete', base),
                    ('get', base + '/members'), ('post', base + '/members'),
                    ('get', base + '/timeline'), ('post', base + '/follow'),
                    ('delete', base + '/follow'), ('post', base + '/copy'),
                    ('get', base + '/export'), ('post', base + '/import')):
                response = getattr(self.client, method)(
                    url, headers=self.alice_h, json={})
                self.assertEqual(response.status_code, 404, url)
        data = self.create(is_public=True).get_json()
        response = self.client.delete(
            '/api/lists/%d/members/%d' % (data['id'], 2 ** 63),
            headers=self.alice_h)
        self.assertEqual(response.status_code, 404)

    def test_change_a_list(self):
        data = self.create().get_json()
        base = '/api/lists/%d' % data['id']
        response = self.client.put(base, headers=self.alice_h, json={
            'name': 'Close', 'is_public': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['name'], 'Close')
        self.assertTrue(response.get_json()['is_public'])
        self.assertEqual(response.get_json()['slug'], data['slug'])
        response = self.client.patch(base, headers=self.alice_h,
                                     json={'description': 'Few'})
        self.assertEqual(response.get_json()['description'], 'Few')
        self.assertEqual(response.get_json()['name'], 'Close')
        response = self.client.put(base, headers=self.alice_h,
                                   json={'name': ''})
        self.assertEqual(response.status_code, 400)

    def test_a_public_list_of_someone_else_is_a_404_to_change(self):
        data = self.create(is_public=True).get_json()
        base = '/api/lists/%d' % data['id']
        self.assertEqual(self.client.put(
            base, headers=self.bob_h, json={'name': 'Mine'}).status_code, 404)
        self.assertEqual(self.client.patch(
            base, headers=self.bob_h, json={'name': 'Mine'}).status_code, 404)
        self.assertEqual(self.client.delete(
            base, headers=self.bob_h).status_code, 404)
        self.assertEqual(self.client.get(
            base + '/export', headers=self.bob_h).status_code, 404)
        self.assertEqual(self.client.post(
            base + '/members', headers=self.bob_h,
            json={'username': 'carol'}).status_code, 404)
        self.assertEqual(self.client.post(
            base + '/import', headers=self.bob_h,
            json={'csv': 'carol'}).status_code, 404)
        read = self.client.get(base, headers=self.alice_h).get_json()
        self.assertEqual(read['name'], 'Friends')
        self.assertEqual(read['member_count'], 0)

    def test_delete_a_list(self):
        data = self.create().get_json()
        base = '/api/lists/%d' % data['id']
        self.assertEqual(self.client.delete(
            base, headers=self.alice_h).status_code, 204)
        self.assertEqual(self.client.get(
            base, headers=self.alice_h).status_code, 404)

    def test_a_bot_cannot_write(self):
        bot = self.add_user('helper', is_bot=True)
        db.session.commit()
        response = self.create(headers=self.auth(bot))
        self.assertEqual(response.status_code, 403)


class ApiMemberTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.data = self.create(is_public=True).get_json()
        self.base = '/api/lists/%d' % self.data['id']

    def add(self, **body):
        return self.client.post(self.base + '/members', json=body,
                                headers=self.alice_h)

    def test_add_by_username_and_by_id(self):
        response = self.add(username='bob')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json(),
                         {'id': self.bob.id, 'username': 'bob'})
        self.assertEqual(self.add(username='bob').status_code, 200)
        self.assertEqual(self.add(user_id=self.carol.id).status_code, 201)
        response = self.client.get(self.base + '/members',
                                   headers=self.bob_h)
        self.assertEqual(
            [item['username'] for item in response.get_json()['items']],
            ['carol', 'bob'])
        self.assertEqual(response.get_json()['_meta']['total_items'], 2)

    def test_an_unknown_account_is_a_404_and_no_target_is_a_404(self):
        self.assertEqual(self.add(username='nobody').status_code, 404)
        self.assertEqual(self.add(user_id=2 ** 63).status_code, 404)
        self.assertEqual(self.add().status_code, 404)

    def test_the_501st_account_is_a_409(self):
        user_list = db.session.get(UserList, self.data['id'])
        users = self.add_users(MEMBER_LIMIT, 'member')
        db.session.add_all([
            ListMember(list_id=user_list.id, user_id=user.id, added_at=NOW)
            for user in users])
        db.session.commit()
        response = self.add(username='bob')
        self.assertEqual(response.status_code, 409)
        self.assertIn('500', response.get_json()['message'])

    def test_a_blocked_owner_is_a_409(self):
        self.block(self.bob, self.alice)
        self.assertEqual(self.add(username='bob').status_code, 409)

    def test_an_account_the_owner_blocked_is_a_409_and_is_not_told(self):
        self.block(self.alice, self.bob)
        self.assertEqual(self.add(username='bob').status_code, 409)
        self.assertEqual(self.add(user_id=self.bob.id).status_code, 409)
        self.assertEqual(self.count(ListMember), 0)
        self.assertEqual(self.count(Notice), 0)

    def test_the_owner_removes_a_member(self):
        self.add(username='bob')
        url = self.base + '/members/%d' % self.bob.id
        self.assertEqual(self.client.delete(
            url, headers=self.alice_h).status_code, 204)
        self.assertEqual(self.client.delete(
            url, headers=self.alice_h).status_code, 404)
        self.assertEqual(self.add(username='bob').status_code, 201)

    def test_a_member_leaves_and_cannot_be_added_again(self):
        self.add(username='bob')
        url = self.base + '/members/%d' % self.bob.id
        self.assertEqual(self.client.delete(
            url, headers=self.bob_h).status_code, 204)
        response = self.add(username='bob')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()['error'], 'Conflict')

    def test_nobody_removes_someone_else(self):
        self.add(username='bob')
        self.add(username='carol')
        response = self.client.delete(
            self.base + '/members/%d' % self.carol.id, headers=self.bob_h)
        self.assertEqual(response.status_code, 404)
        response = self.client.delete(
            self.base + '/members/%d' % self.carol.id, headers=self.dave_h)
        self.assertEqual(response.status_code, 404)
        members = self.client.get(self.base + '/members', headers=self.bob_h)
        self.assertEqual(members.get_json()['_meta']['total_items'], 2)

    def test_a_public_list_tells_the_added_account_once(self):
        self.add(username='bob')
        self.client.delete(self.base + '/members/%d' % self.bob.id,
                           headers=self.alice_h)
        self.add(username='bob')
        notices = db.session.scalars(sa.select(Notice)).all()
        self.assertEqual([notice.kind for notice in notices], ['list_added'])


class ApiTimelineTests(ApiCase):
    def test_the_timeline_is_newest_first_in_the_post_shape(self):
        data = self.create(is_public=True).get_json()
        base = '/api/lists/%d' % data['id']
        for name in ('bob', 'carol'):
            self.client.post(base + '/members', json={'username': name},
                             headers=self.alice_h)
        old = self.add_post(self.bob, 'old #tag', hours_old=2)
        new = self.add_post(self.carol, 'new', hours_old=1)
        self.add_post(self.dave, 'elsewhere')
        response = self.client.get(base + '/timeline', headers=self.bob_h)
        self.assertEqual(response.status_code, 200)
        items = response.get_json()['items']
        self.assertEqual([item['id'] for item in items], [new.id, old.id])
        self.assertEqual(items[1]['tags'], ['tag'])
        self.assertEqual(items[0]['username'], 'carol')
        self.assertEqual(response.get_json()['_meta']['total_items'], 2)

    def test_an_empty_timeline(self):
        data = self.create().get_json()
        response = self.client.get(
            '/api/lists/%d/timeline' % data['id'], headers=self.alice_h)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['items'], [])


class ApiShareTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.data = self.create(is_public=True).get_json()
        self.base = '/api/lists/%d' % self.data['id']

    def test_follow_and_unfollow(self):
        response = self.client.post(self.base + '/follow',
                                    headers=self.bob_h)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'following': True, 'follower_count': 1})
        again = self.client.post(self.base + '/follow', headers=self.bob_h)
        self.assertEqual(again.get_json()['follower_count'], 1)
        read = self.client.get(self.base, headers=self.bob_h).get_json()
        self.assertTrue(read['following'])
        response = self.client.delete(self.base + '/follow',
                                      headers=self.bob_h)
        self.assertEqual(response.get_json(),
                         {'following': False, 'follower_count': 0})

    def test_the_owner_cannot_follow(self):
        response = self.client.post(self.base + '/follow',
                                    headers=self.alice_h)
        self.assertEqual(response.status_code, 400)

    def test_the_lists_a_user_follows(self):
        self.client.post(self.base + '/follow', headers=self.bob_h)
        response = self.client.get('/api/lists/following',
                                   headers=self.bob_h)
        self.assertEqual(
            [item['id'] for item in response.get_json()['items']],
            [self.data['id']])
        self.client.put(self.base, headers=self.alice_h,
                        json={'is_public': False})
        self.assertEqual(self.client.get(
            self.base, headers=self.bob_h).status_code, 404)
        self.assertEqual(self.client.post(
            self.base + '/follow', headers=self.bob_h).status_code, 404)
        response = self.client.get('/api/lists/following',
                                   headers=self.bob_h)
        self.assertEqual(response.get_json()['items'], [])
        self.client.put(self.base, headers=self.alice_h,
                        json={'is_public': True})
        response = self.client.get('/api/lists/following',
                                   headers=self.bob_h)
        self.assertEqual(len(response.get_json()['items']), 1)

    def test_a_follower_gets_a_404_everywhere_while_it_is_private(self):
        self.client.post(self.base + '/members', json={'username': 'carol'},
                         headers=self.alice_h)
        self.add_post(self.carol, 'hello')
        self.assertEqual(self.client.post(
            self.base + '/follow', headers=self.bob_h).status_code, 200)
        timeline = self.client.get(self.base + '/timeline',
                                   headers=self.bob_h)
        self.assertEqual(len(timeline.get_json()['items']), 1)
        response = self.client.put(self.base, headers=self.alice_h,
                                   json={'is_public': False})
        self.assertEqual(response.status_code, 200)
        for method, url in (
                ('get', self.base), ('get', self.base + '/members'),
                ('get', self.base + '/timeline'),
                ('post', self.base + '/follow'),
                ('post', self.base + '/copy')):
            response = getattr(self.client, method)(url, headers=self.bob_h)
            self.assertEqual(response.status_code, 404, url)
        following = self.client.get('/api/lists/following',
                                    headers=self.bob_h)
        self.assertEqual(following.get_json()['items'], [])
        self.assertEqual(self.count(ListFollow), 1)
        self.assertEqual(self.count(UserList), 1)
        self.client.put(self.base, headers=self.alice_h,
                        json={'is_public': True})
        read = self.client.get(self.base, headers=self.bob_h)
        self.assertEqual(read.status_code, 200)
        self.assertTrue(read.get_json()['following'])
        self.assertEqual(read.get_json()['follower_count'], 1)
        timeline = self.client.get(self.base + '/timeline',
                                   headers=self.bob_h)
        self.assertEqual(len(timeline.get_json()['items']), 1)
        following = self.client.get('/api/lists/following',
                                    headers=self.bob_h)
        self.assertEqual(len(following.get_json()['items']), 1)

    def test_a_follower_can_unfollow_while_the_list_is_private(self):
        self.client.post(self.base + '/follow', headers=self.bob_h)
        self.client.put(self.base, headers=self.alice_h,
                        json={'is_public': False})
        self.assertEqual(self.client.get(
            self.base, headers=self.bob_h).status_code, 404)
        response = self.client.delete(self.base + '/follow',
                                      headers=self.bob_h)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'following': False})
        self.assertEqual(self.count(ListFollow), 0)
        for headers in (self.bob_h, self.carol_h):
            response = self.client.delete(self.base + '/follow',
                                          headers=headers)
            self.assertEqual(response.status_code, 404)
        self.client.put(self.base, headers=self.alice_h,
                        json={'is_public': True})
        read = self.client.get(self.base, headers=self.bob_h).get_json()
        self.assertEqual((read['following'], read['follower_count']),
                         (False, 0))

    def test_copy_a_public_list(self):
        self.client.post(self.base + '/members', json={'username': 'carol'},
                         headers=self.alice_h)
        response = self.client.post(self.base + '/copy', headers=self.bob_h)
        self.assertEqual(response.status_code, 201)
        copy = response.get_json()
        self.assertFalse(copy['is_public'])
        self.assertEqual(copy['owner'], 'bob')
        self.assertEqual(copy['member_count'], 1)
        self.assertNotEqual(copy['slug'], self.data['slug'])
        self.assertEqual(self.client.get(
            '/api/lists/%d' % copy['id'],
            headers=self.carol_h).status_code, 404)

    def test_copy_over_the_limit_is_a_409(self):
        for number in range(LIST_LIMIT):
            self.create(headers=self.bob_h, name='List %d' % number)
        response = self.client.post(self.base + '/copy', headers=self.bob_h)
        self.assertEqual(response.status_code, 409)


class ApiCsvTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.data = self.create().get_json()
        self.base = '/api/lists/%d' % self.data['id']

    def test_export_is_a_csv_attachment_of_handles(self):
        for name in ('bob', 'carol'):
            self.client.post(self.base + '/members', json={'username': name},
                             headers=self.alice_h)
        response = self.client.get(self.base + '/export',
                                   headers=self.alice_h)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertIn('attachment', response.headers['Content-Disposition'])
        self.assertEqual(sorted(response.get_data(as_text=True).split()),
                         ['bob', 'carol'])

    def test_export_leaves_out_a_name_the_import_would_refuse(self):
        odd = self.add_user('bel\x07l')
        db.session.commit()
        for target in ({'username': 'bob'}, {'user_id': odd.id},
                       {'username': 'carol'}):
            response = self.client.post(self.base + '/members', json=target,
                                        headers=self.alice_h)
            self.assertEqual(response.status_code, 201)
        response = self.client.get(self.base + '/export',
                                   headers=self.alice_h)
        self.assertEqual(response.get_data(as_text=True), 'bob\ncarol\n')
        members = self.client.get(self.base + '/members',
                                  headers=self.alice_h).get_json()
        self.assertEqual(members['_meta']['total_items'], 3)

    def test_a_handle_broken_over_lines_says_that_and_nothing_else(self):
        for text in ('"bo\nb"\ncarol', '"bo\rb"', 'carol\n"bob,\nx"'):
            response = self.client.post(
                self.base + '/import', headers=self.alice_h,
                json={'csv': text})
            self.assertEqual(response.status_code, 400, text)
            self.assertEqual(response.get_json()['message'],
                             'A handle cannot contain a line break.')
        response = self.client.post(
            self.base + '/import', headers=self.alice_h,
            json={'csv': 'bob\x07'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('Only line breaks are allowed',
                      response.get_json()['message'])
        self.assertEqual(self.count(ListMember), 0)

    def test_import_json(self):
        db.session.add(UserBlock(blocker_id=self.dave.id,
                                 blocked_id=self.alice.id))
        db.session.commit()
        response = self.client.post(
            self.base + '/import', headers=self.alice_h,
            json={'csv': 'bob\n@carol\nnobody\ndave\n'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'added': 2, 'already_members': 0, 'rejected': [
                {'line': 3, 'handle': 'nobody', 'reason': 'unknown'},
                {'line': 4, 'handle': 'dave', 'reason': 'blocked'}]})

    def test_import_a_csv_body(self):
        response = self.client.post(
            self.base + '/import', headers=self.alice_h,
            data='bob\nnobody\n', content_type='text/csv')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['added'], 1)
        self.assertEqual(response.get_json()['rejected'][0]['line'], 2)

    def test_import_over_500_handles_is_a_400(self):
        text = '\n'.join('person%d' % number for number in range(501))
        response = self.client.post(
            self.base + '/import', headers=self.alice_h, json={'csv': text})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(list_service.member_count(
            db.session.get(UserList, self.data['id'])), 0)

    def test_import_without_csv_is_a_400(self):
        for body in ({}, {'csv': 5}, {'csv': None}):
            response = self.client.post(
                self.base + '/import', headers=self.alice_h, json=body)
            self.assertEqual(response.status_code, 400, body)


class ApiPagingTests(ApiCase):
    def statements_of(self, call):
        statements = []

        def record(connection, cursor, statement, parameters, context,
                   executemany):
            statements.append(statement)

        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            response = call()
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        return response, len(statements)

    def seed_101_of_each(self):
        """alice owns 101 public lists, bob follows all of them, the first has
        101 members and each of them has posted once. Returns its URL."""
        data = self.create(is_public=True).get_json()
        lists = [db.session.get(UserList, data['id'])]
        lists += [UserList(owner_id=self.alice.id, name='List %d' % number,
                           slug='bulk-%d' % number, is_public=True)
                  for number in range(100)]
        db.session.add_all(lists[1:])
        members = self.add_users(101, 'member')
        db.session.add_all(
            [ListMember(list_id=lists[0].id, user_id=user.id, added_at=NOW)
             for user in members]
            + [Post(body='post %d' % number, author=user,
                    timestamp=NOW - timedelta(minutes=number))
               for number, user in enumerate(members)])
        db.session.flush()
        db.session.add_all([ListFollow(user_id=self.bob.id, list_id=item.id)
                            for item in lists])
        db.session.commit()
        return '/api/lists/%d' % data['id']

    def test_per_page_is_clamped_to_between_1_and_100(self):
        base = self.seed_101_of_each()
        for url, headers in (
                ('/api/lists', self.alice_h),
                ('/api/lists/following', self.bob_h),
                (base + '/members', self.alice_h),
                (base + '/timeline', self.alice_h)):
            for asked, used in (('1000', 100), ('101', 100), ('100', 100),
                                ('0', 1), ('-5', 1)):
                response = self.client.get(
                    '%s?per_page=%s' % (url, asked), headers=headers)
                self.assertEqual(response.status_code, 200, url)
                data = response.get_json()
                label = '%s %s' % (url, asked)
                self.assertEqual(data['_meta']['per_page'], used, label)
                self.assertEqual(len(data['items']), used, label)
                self.assertEqual(data['_meta']['total_items'], 101, label)
            rest = self.client.get(url + '?per_page=1000&page=2',
                                   headers=headers).get_json()
            self.assertEqual(len(rest['items']), 1, url)

    def test_posts_with_the_same_timestamp_page_in_a_fixed_order(self):
        data = self.create(is_public=True).get_json()
        base = '/api/lists/%d' % data['id']
        for name in ('bob', 'carol'):
            self.client.post(base + '/members', json={'username': name},
                             headers=self.alice_h)
        posts = [self.add_post(author, 'same time %d' % number)
                 for number, author in enumerate(
                     (self.bob, self.carol, self.bob, self.carol,
                      self.bob))]
        expected = sorted((post.id for post in posts), reverse=True)
        seen = []
        for page in range(1, len(posts) + 2):
            response = self.client.get(
                '%s/timeline?per_page=1&page=%d' % (base, page),
                headers=self.dave_h)
            seen += [item['id'] for item in response.get_json()['items']]
        self.assertEqual(seen, expected)
        response = self.client.get(base + '/timeline?per_page=2&page=2',
                                   headers=self.dave_h)
        self.assertEqual([item['id'] for item in response.get_json()['items']],
                         expected[2:4])

    def test_lists_made_at_the_same_time_page_in_a_fixed_order(self):
        ids = [self.create(name='List %d' % number).get_json()['id']
               for number in range(4)]
        db.session.execute(sa.update(UserList).values(created_at=NOW))
        db.session.commit()
        seen = []
        for page in range(1, 6):
            response = self.client.get(
                '/api/lists?per_page=1&page=%d' % page, headers=self.alice_h)
            seen += [item['id'] for item in response.get_json()['items']]
        self.assertEqual(seen, sorted(ids, reverse=True))

    def test_a_page_of_lists_takes_the_same_queries_for_one_list_or_many(self):
        url = '/api/lists/following?per_page=100'
        lists = []
        for owner in (self.alice, self.carol, self.dave):
            for number in range(12):
                user_list = create_list(owner, 'List %d' % number,
                                        is_public=True)
                add_member(user_list, owner, self.admin)
                follow_list(self.admin, user_list)
                lists.append(user_list)
        follow_list(self.bob, lists[0])
        self.client.get(url, headers=self.bob_h)
        response, one = self.statements_of(
            lambda: self.client.get(url, headers=self.bob_h))
        self.assertEqual(len(response.get_json()['items']), 1)
        for user_list in lists[1:]:
            follow_list(self.bob, user_list)
        self.client.get(url, headers=self.bob_h)
        response, many = self.statements_of(
            lambda: self.client.get(url, headers=self.bob_h))
        items = response.get_json()['items']
        self.assertEqual(len(items), 36)
        self.assertEqual(many, one)
        for item in items:
            self.assertEqual(
                (item['member_count'], item['follower_count'],
                 item['following']), (1, 2, True))
        self.assertEqual({item['owner'] for item in items},
                         {'alice', 'carol', 'dave'})


class ApiBodyTests(ApiCase):
    def test_a_body_over_the_size_limit_is_a_413(self):
        data = self.create().get_json()
        base = '/api/lists/%d' % data['id']
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        big = 'x' * 4096
        responses = (
            self.client.post('/api/lists', json={'name': big},
                             headers=self.alice_h),
            self.client.put(base, json={'description': big},
                            headers=self.alice_h),
            self.client.post(base + '/members', json={'username': big},
                             headers=self.alice_h),
            self.client.post(base + '/import', json={'csv': big},
                             headers=self.alice_h),
            self.client.post(base + '/import', data=big,
                             content_type='text/csv', headers=self.alice_h),
            self.client.post(base + '/import', data=big,
                             content_type='text/plain', headers=self.alice_h))
        for response in responses:
            self.assertEqual(response.status_code, 413)
            self.assertTrue(response.get_json()['error'])
        self.app.config['MAX_CONTENT_LENGTH'] = Config.MAX_CONTENT_LENGTH
        self.assertEqual(self.count(UserList), 1)
        self.assertEqual(self.count(ListMember), 0)
        read = self.client.get(base, headers=self.alice_h).get_json()
        self.assertEqual((read['name'], read['description']),
                         ('Friends', None))

    def test_a_csv_over_the_character_limit_is_a_400_not_a_413(self):
        data = self.create().get_json()
        response = self.client.post(
            '/api/lists/%d/import' % data['id'], data='x' * 100_001,
            content_type='text/csv', headers=self.alice_h)
        self.assertEqual(response.status_code, 400)


class ApiTextTests(ApiCase):
    def post_json_text(self, url, body):
        return self.client.post(url, data=body,
                                content_type='application/json',
                                headers=self.alice_h)

    def test_a_name_or_description_with_such_a_character_is_a_400(self):
        for body in ('{"name": "a\\u0000b"}', '{"name": "a\\ud800b"}',
                     '{"name": "a\\nb"}', '{"name": "a\\u202eb"}',
                     '{"name": "ok", "description": "a\\u0000b"}',
                     '{"name": "ok", "description": "a\\udfffb"}',
                     '{"name": "ok", "description": "a\\rb"}'):
            with self.subTest(body=body):
                response = self.post_json_text('/api/lists', body)
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.get_json()['message'])
        self.assertEqual(self.count(UserList), 0)
        response = self.post_json_text(
            '/api/lists', '{"name": "ok", "description": "a\\nb\\tc"}')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['description'], 'a\nb\tc')

    def test_a_huge_name_description_or_username_is_a_400_with_a_message(self):
        data = self.create().get_json()
        base = '/api/lists/%d' % data['id']
        huge = 'x' * 1_000_000
        with mock.patch('app.lists.lists.is_plain',
                        wraps=is_plain) as in_lists, \
                mock.patch('app.lists.members.is_plain',
                           wraps=is_plain) as in_members:
            for method, url, body, message in (
                    ('post', '/api/lists', {'name': huge},
                     'A list name is at most 40 characters.'),
                    ('post', '/api/lists',
                     {'name': 'ok', 'description': huge},
                     'A list description is at most 200 characters.'),
                    ('put', base, {'name': huge},
                     'A list name is at most 40 characters.'),
                    ('put', base, {'description': huge},
                     'A list description is at most 200 characters.'),
                    ('post', base + '/members', {'username': huge},
                     'A username is at most 64 characters.')):
                response = getattr(self.client, method)(
                    url, json=body, headers=self.alice_h)
                self.assertEqual(response.status_code, 400, url)
                self.assertEqual(response.get_json()['message'], message)
        self.assertLessEqual(self.longest_walked(in_lists, in_members),
                             NAME_MAX)
        self.assertEqual(self.count(UserList), 1)

    def test_a_change_with_such_a_character_is_a_400(self):
        data = self.create().get_json()
        base = '/api/lists/%d' % data['id']
        for body in ('{"name": "a\\u0000b"}', '{"name": "a\\ud800b"}',
                     '{"description": "a\\u0000b"}'):
            response = self.client.put(base, data=body,
                                       content_type='application/json',
                                       headers=self.alice_h)
            self.assertEqual(response.status_code, 400, body)
        read = self.client.get(base, headers=self.alice_h).get_json()
        self.assertEqual((read['name'], read['description']),
                         ('Friends', None))

    def test_a_username_with_such_a_character_is_a_400(self):
        data = self.create().get_json()
        url = '/api/lists/%d/members' % data['id']
        for body in ('{"username": "bob\\u0000"}',
                     '{"username": "bob\\ud800"}',
                     '{"username": "bo\\nb"}'):
            response = self.post_json_text(url, body)
            self.assertEqual(response.status_code, 400, body)
        self.assertEqual(self.count(ListMember), 0)

    def test_a_csv_with_such_a_character_is_a_400_in_every_form(self):
        data = self.create().get_json()
        url = '/api/lists/%d/import' % data['id']
        for body in ('{"csv": "bob\\u0000"}', '{"csv": "bob\\ud800"}',
                     '{"csv": "bob\\u001c\\ncarol"}'):
            response = self.post_json_text(url, body)
            self.assertEqual(response.status_code, 400, body)
        for raw in (b'bob\x00', b'bob\n\x07', b'\xed\xa0\x80', b'bob\xff'):
            response = self.client.post(
                url, data=raw, content_type='text/csv',
                headers=self.alice_h)
            self.assertEqual(response.status_code, 400, raw)
        self.assertEqual(self.count(ListMember), 0)


class ApiBlockTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.data = self.create(is_public=True).get_json()
        self.base = '/api/lists/%d' % self.data['id']
        self.client.post(self.base + '/members', json={'username': 'carol'},
                         headers=self.alice_h)
        self.add_post(self.carol, 'hello')

    def test_a_viewer_in_a_block_with_the_owner_gets_a_404(self):
        self.block(self.alice, self.bob)
        self.block(self.dave, self.alice)
        for headers in (self.bob_h, self.dave_h):
            for method, url in (
                    ('get', self.base), ('get', self.base + '/members'),
                    ('get', self.base + '/timeline'),
                    ('post', self.base + '/follow'),
                    ('delete', self.base + '/follow'),
                    ('post', self.base + '/copy')):
                response = getattr(self.client, method)(url, headers=headers)
                self.assertEqual(response.status_code, 404, url)
        self.assertEqual(self.count(UserList), 1)
        self.assertEqual(self.count(ListFollow), 0)
        self.assertEqual(self.client.get(
            self.base, headers=self.carol_h).status_code, 200)
        self.unblock_all()
        self.assertEqual(self.client.post(
            self.base + '/copy', headers=self.bob_h).status_code, 201)

    def follower_count_seen_by_owner(self):
        read = self.client.get(self.base, headers=self.alice_h)
        return read.get_json()['follower_count']

    def test_a_follower_in_a_block_can_still_unfollow(self):
        for headers in (self.bob_h, self.dave_h):
            self.client.post(self.base + '/follow', headers=headers)
        self.block(self.alice, self.bob)
        self.block(self.dave, self.alice)
        self.assertEqual(self.follower_count_seen_by_owner(), 2)
        for headers in (self.bob_h, self.dave_h):
            self.assertEqual(self.client.get(
                self.base, headers=headers).status_code, 404)
            response = self.client.delete(self.base + '/follow',
                                          headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(), {'following': False})
        self.assertEqual(self.count(ListFollow), 0)
        self.assertEqual(self.follower_count_seen_by_owner(), 0)

    def test_a_blocked_viewer_cannot_follow_and_has_nothing_to_unfollow(self):
        self.block(self.alice, self.bob)
        self.block(self.dave, self.alice)
        for headers in (self.bob_h, self.dave_h):
            for method in ('post', 'delete'):
                response = getattr(self.client, method)(
                    self.base + '/follow', headers=headers)
                self.assertEqual(response.status_code, 404, method)
        self.assertEqual(self.count(ListFollow), 0)

    def test_a_follower_in_a_block_gets_the_404_once_the_follow_is_gone(self):
        self.client.post(self.base + '/follow', headers=self.bob_h)
        self.block(self.alice, self.bob)
        self.assertEqual(self.client.delete(
            self.base + '/follow', headers=self.bob_h).status_code, 200)
        self.assertEqual(self.client.delete(
            self.base + '/follow', headers=self.bob_h).status_code, 404)
        self.assertEqual(self.client.post(
            self.base + '/follow', headers=self.bob_h).status_code, 404)
        self.unblock_all()
        self.assertEqual(self.client.post(
            self.base + '/follow', headers=self.bob_h).status_code, 200)
        self.assertEqual(self.follower_count_seen_by_owner(), 1)

    def test_a_member_in_a_block_can_still_leave(self):
        for name in ('bob', 'dave'):
            self.client.post(self.base + '/members', json={'username': name},
                             headers=self.alice_h)
        self.block(self.alice, self.bob)
        self.block(self.dave, self.alice)
        for user, headers in ((self.bob, self.bob_h),
                              (self.dave, self.dave_h)):
            url = self.base + '/members/%d' % user.id
            self.assertEqual(self.client.get(
                self.base + '/members', headers=headers).status_code, 404)
            self.assertEqual(self.client.delete(
                url, headers=headers).status_code, 204)
            self.assertEqual(self.client.delete(
                url, headers=headers).status_code, 404)
            left = db.session.scalar(sa.select(ListMember.left_by_self_at)
                                     .where(ListMember.user_id == user.id))
            self.assertIsNotNone(left)
        members = self.client.get(self.base + '/members',
                                  headers=self.alice_h).get_json()
        self.assertEqual([item['username'] for item in members['items']],
                         ['carol'])

    def test_a_blocked_member_still_cannot_remove_someone_else(self):
        self.client.post(self.base + '/members', json={'username': 'bob'},
                         headers=self.alice_h)
        self.block(self.alice, self.bob)
        response = self.client.delete(
            self.base + '/members/%d' % self.carol.id, headers=self.bob_h)
        self.assertEqual(response.status_code, 404)
        members = self.client.get(self.base + '/members',
                                  headers=self.alice_h).get_json()
        self.assertEqual(members['_meta']['total_items'], 2)

    def test_a_blocked_viewer_who_is_not_a_member_cannot_leave(self):
        self.block(self.alice, self.bob)
        response = self.client.delete(
            self.base + '/members/%d' % self.bob.id, headers=self.bob_h)
        self.assertEqual(response.status_code, 404)

    def test_a_follower_who_blocks_the_owner_loses_the_list_until_it_ends(
            self):
        self.client.post(self.base + '/follow', headers=self.bob_h)
        self.block(self.bob, self.alice)
        response = self.client.get('/api/lists/following',
                                   headers=self.bob_h)
        self.assertEqual(response.get_json()['items'], [])
        self.assertEqual(self.count(ListFollow), 1)
        self.unblock_all()
        response = self.client.get('/api/lists/following',
                                   headers=self.bob_h)
        self.assertEqual(len(response.get_json()['items']), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
