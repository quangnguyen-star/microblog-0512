#!/usr/bin/env python
import itertools
import unittest
from unittest import mock
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from app import create_app, db
from app.lists import ListError, order
from app.lists import collections as service
from app.lists.collections import (
    COLLECTION_LIMIT, DESCRIPTION_MAX, ITEM_LIMIT, NAME_MAX, UNAVAILABLE)
from app.lists.lists import MAX_ID
from app.models import (
    Bookmark, Collection, CollectionFollow, CollectionItem, ContentReport,
    Post, User, UserBlock)
from config import Config

GIF = 'https://media.giphy.com/media/abc123/giphy.gif'
SECRET = 'a text nobody may read from a collection'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class QueryCounter:
    """The SQL statements the engine runs inside a `with` block."""
    def __enter__(self):
        self.statements = []
        event.listen(db.engine, 'before_cursor_execute', self.record)
        return self

    def __exit__(self, *exc_info):
        event.remove(db.engine, 'before_cursor_execute', self.record)

    def record(self, conn, cursor, statement, parameters, context,
               executemany):
        self.statements.append(statement)


class CollectionCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        self.dana = self.add_user('dana')
        self.root = self.add_user('root', is_admin=True)
        db.session.commit()
        self.tokens = {user.id: user.get_token() for user in (
            self.alice, self.bob, self.carol, self.root)}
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

    def add_post(self, body='a post', author=None, **fields):
        post = Post(body=body, user_id=(author or self.dana).id, **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def make(self, owner=None, name='Saved', **fields):
        return service.create_collection(owner or self.alice, name, **fields)

    def save(self, post, user=None):
        db.session.add(Bookmark(user_id=(user or self.alice).id,
                                post_id=post.id))
        db.session.commit()

    def fill(self, collection, posts):
        for post in posts:
            self.save(post)
            service.add_post(collection, self.alice, post.id)

    def count(self, model):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model))

    def order_of(self, collection):
        return list(db.session.scalars(
            sa.select(CollectionItem.post_id).where(
                CollectionItem.collection_id == collection.id)
            .order_by(CollectionItem.position, CollectionItem.id)))

    def call(self, method, url, user=None, **kwargs):
        headers = {}
        if user is not None:
            headers['Authorization'] = 'Bearer ' + self.tokens[user.id]
        return getattr(self.client, method)(url, headers=headers, **kwargs)

    def refused(self, status, function, *args, **kwargs):
        with self.assertRaises(ListError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def url(self, collection, tail=''):
        return '/api/collections/%d%s' % (collection.id, tail)


class CollectionServiceTests(CollectionCase):
    def test_a_new_collection_is_private_with_a_slug(self):
        collection = self.make(name='  Best reads  ', description='  ok  ')
        self.assertEqual(collection.name, 'Best reads')
        self.assertEqual(collection.description, 'ok')
        self.assertFalse(collection.is_public)
        self.assertRegex(collection.slug, r'^best-reads-[0-9a-f]{8}$')
        self.assertIsNone(collection.cover_gif_url)

    def test_two_collections_of_one_name_get_two_slugs(self):
        first, second = self.make(), self.make()
        self.assertNotEqual(first.slug, second.slug)

    def test_a_name_with_no_ascii_words_falls_back(self):
        self.assertRegex(self.make(name='★★').slug, r'^list-[0-9a-f]{8}$')

    def test_the_slug_stays_when_the_collection_is_renamed(self):
        collection = self.make()
        slug = collection.slug
        service.update_collection(collection, self.alice, name='Renamed')
        self.assertEqual(collection.name, 'Renamed')
        self.assertEqual(collection.slug, slug)

    def test_the_fields_are_checked(self):
        for name in (None, '', '   ', 5, 'x' * (NAME_MAX + 1)):
            self.refused(400, service.create_collection, self.alice, name)
        self.refused(400, service.create_collection, self.alice, 'a',
                     description=5)
        self.refused(400, service.create_collection, self.alice, 'a',
                     description='x' * (DESCRIPTION_MAX + 1))
        self.refused(400, service.create_collection, self.alice, 'a',
                     is_public='yes')
        self.assertEqual(self.count(Collection), 0)
        self.assertEqual(
            self.make(name='x' * NAME_MAX, description='d' * DESCRIPTION_MAX
                      ).description, 'd' * DESCRIPTION_MAX)

    def test_a_cover_must_be_a_giphy_gif(self):
        for cover in ('https://example.com/a.gif', 'http://giphy.com/a.gif',
                      'https://evilgiphy.com/a.gif', 5, ['x'],
                      'https://giphy.com.example.com/a.gif'):
            self.refused(400, service.create_collection, self.alice, 'a',
                         cover_gif_url=cover)
        self.assertEqual(self.count(Collection), 0)
        collection = self.make(cover_gif_url=GIF)
        self.assertEqual(collection.cover_gif_url, GIF)
        self.refused(400, service.update_collection, collection, self.alice,
                     cover_gif_url='https://example.com/a.gif')
        self.assertEqual(collection.cover_gif_url, GIF)
        service.update_collection(collection, self.alice, cover_gif_url=None)
        self.assertIsNone(collection.cover_gif_url)

    def test_the_51st_collection_is_refused(self):
        db.session.add_all(
            Collection(owner_id=self.alice.id, name='c%d' % number,
                       slug='c%d' % number)
            for number in range(COLLECTION_LIMIT))
        db.session.commit()
        error = self.refused(409, service.create_collection, self.alice,
                             'one too many')
        self.assertNotIsInstance(error.message, str)
        self.assertEqual(self.count(Collection), COLLECTION_LIMIT)
        self.assertEqual(self.make(self.bob).owner_id, self.bob.id)

    def test_a_removed_collection_does_not_count(self):
        db.session.add_all(
            Collection(owner_id=self.alice.id, name='c%d' % number,
                       slug='c%d' % number,
                       moderation_status='removed' if number == 0
                       else 'visible')
            for number in range(COLLECTION_LIMIT))
        db.session.commit()
        self.assertEqual(self.make().owner_id, self.alice.id)
        self.refused(409, service.create_collection, self.alice, 'again')

    def test_a_collection_is_shown_to_its_owner_and_while_public(self):
        collection = self.make()
        self.assertIs(service.get_collection(collection.id, self.alice),
                      collection)
        self.refused(404, service.get_collection, collection.id, self.bob)
        self.refused(404, service.get_collection, collection.id, None)
        self.refused(404, service.get_collection_by_slug, collection.slug,
                     self.bob)
        self.assertIs(
            service.get_collection_by_slug(collection.slug, self.alice),
            collection)
        service.update_collection(collection, self.alice, is_public=True)
        self.assertIs(service.get_collection(collection.id, self.bob),
                      collection)
        self.assertIs(service.get_collection(collection.id, None),
                      collection)
        self.assertIs(
            service.get_collection_by_slug(collection.slug, self.bob),
            collection)

    def test_a_removed_collection_is_a_404_to_everyone(self):
        collection = self.make(is_public=True)
        collection.moderation_status = 'removed'
        db.session.commit()
        for viewer in (self.alice, self.bob, self.root, None):
            self.refused(404, service.get_collection, collection.id, viewer)
        self.assertEqual(
            list(db.session.scalars(service.collections_query(self.alice))),
            [])

    def test_ids_beyond_the_database_range_are_404s(self):
        for bad in (0, -1, MAX_ID + 1, 2 ** 80, True, '1', None):
            self.refused(404, service.get_collection, bad, self.alice)
        self.refused(404, service.get_collection_by_slug, 'x' * 65,
                     self.alice)
        self.refused(404, service.get_collection_by_slug, None, self.alice)

    def test_only_the_owner_changes_a_collection(self):
        collection = self.make(is_public=True)
        post = self.add_post()
        self.save(post, self.bob)
        self.refused(404, service.get_owned_collection, collection.id,
                     self.bob)
        self.refused(404, service.update_collection, collection, self.bob,
                     name='mine')
        self.refused(404, service.delete_collection, collection, self.bob)
        self.refused(404, service.add_post, collection, self.bob, post.id)
        self.refused(404, service.remove_post, collection, self.bob, 1)
        self.refused(404, service.export_csv, collection, self.bob)
        self.refused(404, order.set_order, collection, self.bob, [])
        self.assertEqual(collection.name, 'Saved')
        self.assertEqual(self.count(CollectionItem), 0)
        self.assertIs(
            service.get_owned_collection(collection.id, self.alice),
            collection)

    def test_an_unknown_field_is_refused(self):
        collection = self.make()
        self.refused(400, service.update_collection, collection, self.alice,
                     slug='mine')
        self.refused(400, service.update_collection, collection, self.alice,
                     is_public=1)

    def test_deleting_takes_the_posts_and_follows_with_it(self):
        collection = self.make(is_public=True)
        post = self.add_post()
        self.fill(collection, [post])
        service.follow_collection(self.bob, collection)
        service.delete_collection(collection, self.alice)
        self.assertEqual(self.count(Collection), 0)
        self.assertEqual(self.count(CollectionItem), 0)
        self.assertEqual(self.count(CollectionFollow), 0)
        self.assertEqual(self.count(Post), 1)

    def test_a_post_is_added_at_the_end_and_only_once(self):
        collection = self.make()
        first, second = self.add_post('one'), self.add_post('two')
        self.save(first)
        self.save(second)
        item, created = service.add_post(collection, self.alice, first.id)
        self.assertTrue(created)
        self.assertEqual(item.position, 0)
        item, created = service.add_post(collection, self.alice, second.id)
        self.assertEqual((created, item.position), (True, 1))
        item, created = service.add_post(collection, self.alice, first.id)
        self.assertEqual((created, item.position), (False, 0))
        self.assertEqual(self.order_of(collection), [first.id, second.id])

    def test_a_post_the_owner_cannot_read_is_refused(self):
        collection = self.make()
        hidden = self.add_post(hidden=True)
        removed = self.add_post(hidden=True, moderation_status='removed')
        blocked = self.add_post(author=self.carol)
        db.session.add(UserBlock(blocker_id=self.alice.id,
                                 blocked_id=self.carol.id))
        db.session.commit()
        for post_id in (hidden.id, removed.id, blocked.id, 987654,
                        MAX_ID + 1, 0):
            self.refused(404, service.add_post, collection, self.alice,
                         post_id)
        for bad in ('1', None, True, 1.5):
            self.refused(400, service.add_post, collection, self.alice, bad)
        self.assertEqual(self.count(CollectionItem), 0)
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            self.refused(404, service.add_post, collection, self.alice,
                         self.add_post().id)
        self.assertEqual(self.count(CollectionItem), 0)

    def test_an_admin_cannot_add_a_hidden_post_either(self):
        collection = self.make(self.root)
        hidden = self.add_post(hidden=True)
        self.refused(404, service.add_post, collection, self.root, hidden.id)

    def test_the_1001st_post_is_refused(self):
        collection = self.make()
        posts = [Post(body='p', user_id=self.dana.id)
                 for _ in range(ITEM_LIMIT + 1)]
        db.session.add_all(posts)
        db.session.commit()
        db.session.add_all(
            CollectionItem(collection_id=collection.id, post_id=post.id,
                           position=number)
            for number, post in enumerate(posts[:ITEM_LIMIT]))
        db.session.commit()
        self.save(posts[0])
        self.save(posts[ITEM_LIMIT])
        error = self.refused(409, service.add_post, collection, self.alice,
                             posts[ITEM_LIMIT].id)
        self.assertNotIsInstance(error.message, str)
        self.assertEqual(self.count(CollectionItem), ITEM_LIMIT)
        item, created = service.add_post(collection, self.alice, posts[0].id)
        self.assertFalse(created)
        service.remove_post(collection, self.alice, posts[1].id)
        item, created = service.add_post(collection, self.alice,
                                         posts[ITEM_LIMIT].id)
        self.assertTrue(created)
        self.assertEqual(item.position, ITEM_LIMIT)

    def test_removing_a_post_that_is_not_there_is_a_404(self):
        collection = self.make()
        post = self.add_post()
        self.refused(404, service.remove_post, collection, self.alice,
                     post.id)
        self.refused(404, service.remove_post, collection, self.alice,
                     MAX_ID + 1)
        self.fill(collection, [post])
        service.remove_post(collection, self.alice, post.id)
        self.assertEqual(self.count(CollectionItem), 0)

    def test_an_unreadable_post_can_still_be_removed(self):
        collection = self.make()
        post = self.add_post()
        self.fill(collection, [post])
        post.hidden = True
        db.session.commit()
        service.remove_post(collection, self.alice, post.id)
        self.assertEqual(self.count(CollectionItem), 0)

    def test_the_manual_order_is_stored(self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(4)]
        self.fill(collection, posts)
        wanted = [posts[2].id, posts[0].id, posts[3].id, posts[1].id]
        order.set_order(collection, self.alice, wanted)
        self.assertEqual(self.order_of(collection), wanted)
        positions = list(db.session.scalars(
            sa.select(CollectionItem.position).where(
                CollectionItem.collection_id == collection.id)
            .order_by(CollectionItem.position)))
        self.assertEqual(positions, [0, 1, 2, 3])
        later = self.add_post('later')
        service.add_post(collection, self.alice, later.id)
        self.assertEqual(self.order_of(collection), wanted + [later.id])

    def test_an_order_must_name_every_post_once(self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(3)]
        outside = self.add_post('outside')
        self.fill(collection, posts)
        before = self.order_of(collection)
        ids = [post.id for post in posts]
        for bad in (None, 'x', {}, [], ids[:2], ids + [outside.id],
                    ids + [ids[0]], [ids[0], ids[0], ids[1]], ids + [True],
                    [str(number) for number in ids], ids[::-1] + [0],
                    ids[::-1] + [MAX_ID + 1], [-number for number in ids]):
            self.refused(400, order.set_order, collection, self.alice, bad)
            self.assertEqual(self.order_of(collection), before)

    def test_an_empty_collection_takes_an_empty_order(self):
        collection = self.make()
        order.set_order(collection, self.alice, [])
        self.assertEqual(self.order_of(collection), [])
        self.refused(400, order.set_order, collection, self.alice, [1])

    def test_an_unavailable_post_is_a_placeholder_for_the_owner_only(self):
        collection = self.make(is_public=True)
        shown = self.add_post('this one shows', gif_url=GIF)
        hidden = self.add_post(SECRET, hidden=True, gif_url=GIF)
        removed = self.add_post(SECRET, hidden=True,
                                moderation_status='removed')
        self.fill(collection, [shown])
        db.session.add_all(
            CollectionItem(collection_id=collection.id, post_id=post.id,
                           position=number)
            for number, post in ((1, hidden), (2, removed)))
        db.session.commit()
        items = list(db.session.scalars(
            service.items_query(collection, self.alice)))
        self.assertEqual(len(items), 3)
        for viewer in (self.bob, self.root, None):
            data = service.item_dicts(collection, items, viewer)
            self.assertEqual([item['post_id'] for item in data], [shown.id],
                             viewer)
            self.assertEqual(data[0]['post']['body'], 'this one shows')
            self.assertEqual(data[0]['url'], '/post/%d' % shown.id)
            self.assertNotIn(SECRET, repr(data))
            self.assertEqual(
                list(db.session.scalars(
                    service.items_query(collection, viewer))), items[:1])
        owner_view = service.item_dicts(collection, items, self.alice)
        self.assertEqual([item['post_id'] for item in owner_view],
                         [shown.id, hidden.id, removed.id])
        self.assertEqual([item['available'] for item in owner_view],
                         [True, False, False])
        for item in owner_view[1:]:
            self.assertIsNone(item['post'])
            self.assertIsNone(item['url'])
            self.assertIs(item['message'], UNAVAILABLE)
            self.assertNotIsInstance(item['message'], str)
        self.assertNotIn(SECRET, repr(owner_view))
        with self.app.test_request_context():
            self.assertEqual(str(UNAVAILABLE), 'Post unavailable')

    def test_a_blocked_author_is_unavailable_both_ways(self):
        collection = self.make(is_public=True)
        by_carol = self.add_post('carol writes', author=self.carol)
        self.fill(collection, [by_carol])
        items = list(db.session.scalars(
            service.items_query(collection, self.alice)))
        self.assertTrue(
            service.item_dicts(collection, items, self.bob)[0]['available'])
        db.session.add(UserBlock(blocker_id=self.bob.id,
                                 blocked_id=self.carol.id))
        db.session.commit()
        self.assertEqual(service.item_dicts(collection, items, self.bob), [])
        db.session.add(UserBlock(blocker_id=self.carol.id,
                                 blocked_id=self.dana.id))
        db.session.commit()
        self.assertEqual(service.item_dicts(collection, items, self.dana),
                         [])
        db.session.add(UserBlock(blocker_id=self.alice.id,
                                 blocked_id=self.carol.id))
        db.session.commit()
        mine = service.item_dicts(collection, items, self.alice)
        self.assertEqual([(item['post_id'], item['available'], item['post'])
                          for item in mine], [(by_carol.id, False, None)])

    def test_a_locked_post_shows_the_locked_placeholder(self):
        collection = self.make(is_public=True)
        locked = self.add_post(SECRET, gif_url=GIF)
        self.fill(collection, [locked])
        items = list(db.session.scalars(
            service.items_query(collection, self.alice)))
        with self.app.test_request_context():
            with mock.patch('app.creator.gating.locked_for',
                            return_value=True):
                data = service.item_dicts(collection, items, self.bob)[0]
        self.assertTrue(data['available'])
        self.assertEqual(data['post']['body'], 'Subscribe to see this post')
        self.assertIsNone(data['post']['gif_url'])
        self.assertNotIn(SECRET, repr(data))

    def test_a_follow_is_made_once_and_not_on_your_own(self):
        collection = self.make(is_public=True)
        self.assertTrue(service.follow_collection(self.bob, collection))
        self.assertFalse(service.follow_collection(self.bob, collection))
        self.assertEqual(service.follower_count(collection), 1)
        self.refused(400, service.follow_collection, self.alice, collection)
        self.assertTrue(service.unfollow_collection(self.bob, collection))
        self.assertFalse(service.unfollow_collection(self.bob, collection))
        self.assertEqual(service.follower_count(collection), 0)

    def test_a_private_collection_is_gone_for_followers_and_comes_back(self):
        collection = self.make(is_public=True)
        service.follow_collection(self.bob, collection)

        def followed():
            return list(db.session.scalars(
                service.followed_collections_query(self.bob)))

        self.assertEqual(followed(), [collection])
        service.update_collection(collection, self.alice, is_public=False)
        self.refused(404, service.get_collection, collection.id, self.bob)
        self.assertEqual(followed(), [])
        self.assertEqual(service.follower_count(collection), 1)
        service.update_collection(collection, self.alice, is_public=True)
        self.assertIs(service.get_collection(collection.id, self.bob),
                      collection)
        self.assertEqual(followed(), [collection])

    def test_the_csv_lists_the_links_in_order(self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(3)]
        self.fill(collection, posts)
        order.set_order(collection, self.alice,
                        [posts[2].id, posts[0].id, posts[1].id])
        self.assertEqual(
            service.export_csv(collection, self.alice),
            '/post/%d\n/post/%d\n/post/%d\n' % (
                posts[2].id, posts[0].id, posts[1].id))
        posts[0].hidden = True
        db.session.commit()
        self.assertEqual(
            service.export_csv(collection, self.alice),
            '/post/%d\n/post/%d\n' % (posts[2].id, posts[1].id))
        self.assertEqual(service.export_csv(self.make(name='empty'),
                                            self.alice), '')


class CollectionApiTests(CollectionCase):
    def test_a_token_is_needed(self):
        collection = self.make(is_public=True)
        for method, tail in (('get', ''), ('post', ''), ('get', '/1'),
                             ('put', '/1/order'), ('post', '/1/follow'),
                             ('get', '/following'), ('get', '/1/export'),
                             ('get', '/1/posts'), ('post', '/1/posts')):
            response = self.call(method, '/api/collections' + tail)
            self.assertEqual(response.status_code, 401, (method, tail))
        self.assertEqual(
            self.call('get', self.url(collection)).status_code, 401)

    def test_a_collection_is_made_and_read(self):
        response = self.call('post', '/api/collections', self.alice, json={
            'name': 'Reading', 'description': 'long reads',
            'cover_gif_url': GIF, 'is_public': True})
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(
            set(data), {'id', 'slug', 'name', 'description',
                        'cover_gif_url', 'is_public', 'owner_id', 'owner',
                        'post_count', 'follower_count', 'following',
                        'created_at', 'updated_at'})
        self.assertEqual((data['name'], data['description'],
                          data['cover_gif_url'], data['is_public']),
                         ('Reading', 'long reads', GIF, True))
        self.assertEqual((data['owner'], data['post_count'],
                          data['follower_count'], data['following']),
                         ('alice', 0, 0, False))
        read = self.call('get', '/api/collections/%d' % data['id'], self.bob)
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.get_json()['slug'], data['slug'])

    def test_a_collection_is_private_unless_made_public(self):
        data = self.call('post', '/api/collections', self.alice,
                         json={'name': 'Quiet'}).get_json()
        self.assertFalse(data['is_public'])

    def test_a_bad_body_is_a_400(self):
        for body in ({}, {'name': ''}, {'name': 'x' * (NAME_MAX + 1)},
                     {'name': 'a', 'is_public': 'yes'},
                     {'name': 'a', 'cover_gif_url': 'https://example.com/a'},
                     {'name': 'a', 'description': 5}, [], 'text'):
            response = self.call('post', '/api/collections', self.alice,
                                 json=body)
            self.assertEqual(response.status_code, 400, body)
        self.assertEqual(self.count(Collection), 0)

    def test_the_51st_collection_is_a_409(self):
        db.session.add_all(
            Collection(owner_id=self.alice.id, name='c%d' % number,
                       slug='c%d' % number)
            for number in range(COLLECTION_LIMIT))
        db.session.commit()
        response = self.call('post', '/api/collections', self.alice,
                             json={'name': 'one too many'})
        self.assertEqual(response.status_code, 409)
        self.assertIn('50', response.get_json()['message'])
        self.assertEqual(self.count(Collection), COLLECTION_LIMIT)

    def test_my_collections_are_listed_newest_first(self):
        first, second = self.make(name='first'), self.make(name='second')
        self.make(self.bob, name='not mine')
        data = self.call('get', '/api/collections', self.alice).get_json()
        self.assertEqual([item['id'] for item in data['items']],
                         [second.id, first.id])
        self.assertEqual(data['_meta']['total_items'], 2)

    def test_a_collection_is_changed_by_its_owner_only(self):
        collection = self.make(is_public=True, description='old')
        slug = collection.slug
        response = self.call('put', self.url(collection), self.alice,
                             json={'name': 'New name'})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual((data['name'], data['description'], data['slug']),
                         ('New name', 'old', slug))
        response = self.call('patch', self.url(collection), self.alice,
                             json={'description': None, 'is_public': False,
                                   'cover_gif_url': GIF})
        data = response.get_json()
        self.assertEqual((data['description'], data['is_public'],
                          data['cover_gif_url']), (None, False, GIF))
        for method in ('put', 'delete'):
            response = self.call(method, self.url(collection), self.bob,
                                 json={'name': 'mine'})
            self.assertEqual(response.status_code, 404)
        service.update_collection(collection, self.alice, is_public=True)
        for method in ('put', 'delete'):
            response = self.call(method, self.url(collection), self.bob,
                                 json={'name': 'mine'})
            self.assertEqual(response.status_code, 404)
        self.assertEqual(collection.name, 'New name')

    def test_a_collection_is_deleted(self):
        collection = self.make(is_public=True)
        self.fill(collection, [self.add_post()])
        service.follow_collection(self.bob, collection)
        response = self.call('delete', self.url(collection), self.alice)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            self.call('get', self.url(collection),
                      self.alice).status_code, 404)
        self.assertEqual(self.count(CollectionItem), 0)
        self.assertEqual(self.count(CollectionFollow), 0)

    def test_a_post_is_added_listed_and_removed(self):
        collection = self.make()
        post = self.add_post('worth keeping', gif_url=GIF)
        self.save(post)
        response = self.call('post', self.url(collection, '/posts'),
                             self.alice, json={'post_id': post.id})
        self.assertEqual(response.status_code, 201)
        item = response.get_json()
        self.assertEqual((item['post_id'], item['position'],
                          item['available'], item['message']),
                         (post.id, 0, True, None))
        self.assertEqual(item['post']['body'], 'worth keeping')
        self.assertEqual(item['post']['gif_url'], GIF)
        again = self.call('post', self.url(collection, '/posts'), self.alice,
                          json={'post_id': post.id})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(self.count(CollectionItem), 1)
        listed = self.call('get', self.url(collection, '/posts'),
                           self.alice).get_json()
        self.assertEqual([entry['post_id'] for entry in listed['items']],
                         [post.id])
        self.assertEqual(listed['_meta']['total_items'], 1)
        read = self.call('get', self.url(collection), self.alice)
        self.assertEqual(read.get_json()['post_count'], 1)
        removed = self.call('delete',
                            self.url(collection, '/posts/%d' % post.id),
                            self.alice)
        self.assertEqual(removed.status_code, 204)
        self.assertEqual(
            self.call('delete', self.url(collection, '/posts/%d' % post.id),
                      self.alice).status_code, 404)

    def test_a_bad_post_to_add_is_refused(self):
        collection = self.make()
        hidden = self.add_post(hidden=True)
        for body, status in (({}, 400), ({'post_id': 'x'}, 400),
                             ({'post_id': True}, 400),
                             ({'post_id': hidden.id}, 404),
                             ({'post_id': 987654}, 404),
                             ({'post_id': MAX_ID + 1}, 404),
                             ({'post_id': 0}, 404)):
            response = self.call('post', self.url(collection, '/posts'),
                                 self.alice, json=body)
            self.assertEqual(response.status_code, status, body)
        self.assertEqual(self.count(CollectionItem), 0)

    def test_the_1001st_post_is_a_409(self):
        collection = self.make()
        posts = [Post(body='p', user_id=self.dana.id)
                 for _ in range(ITEM_LIMIT + 1)]
        db.session.add_all(posts)
        db.session.commit()
        db.session.add_all(
            CollectionItem(collection_id=collection.id, post_id=post.id,
                           position=number)
            for number, post in enumerate(posts[:ITEM_LIMIT]))
        db.session.commit()
        self.save(posts[-1])
        response = self.call('post', self.url(collection, '/posts'),
                             self.alice, json={'post_id': posts[-1].id})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.count(CollectionItem), ITEM_LIMIT)

    def test_put_order_stores_a_manual_order(self):
        collection = self.make(is_public=True)
        posts = [self.add_post('p%d' % number) for number in range(4)]
        self.fill(collection, posts)
        wanted = [posts[3].id, posts[1].id, posts[0].id, posts[2].id]
        response = self.call('put', self.url(collection, '/order'),
                             self.alice, json={'post_ids': wanted})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.order_of(collection), wanted)
        listed = self.call('get', self.url(collection, '/posts'),
                           self.bob).get_json()
        self.assertEqual([entry['post_id'] for entry in listed['items']],
                         wanted)
        self.assertEqual([entry['position'] for entry in listed['items']],
                         [0, 1, 2, 3])

    def test_a_bad_order_is_a_400_and_changes_nothing(self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(3)]
        self.fill(collection, posts)
        before = self.order_of(collection)
        for body in ({}, {'post_ids': 'x'}, {'post_ids': []},
                     {'post_ids': before[:2]},
                     {'post_ids': before + [before[0]]},
                     {'post_ids': before + [987654]}, []):
            response = self.call('put', self.url(collection, '/order'),
                                 self.alice, json=body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(self.order_of(collection), before)

    def test_only_the_owner_orders_a_collection(self):
        collection = self.make()
        body = {'post_ids': []}
        self.assertEqual(self.call('put', self.url(collection, '/order'),
                                   self.bob, json=body).status_code, 404)
        service.update_collection(collection, self.alice, is_public=True)
        self.assertEqual(self.call('put', self.url(collection, '/order'),
                                   self.bob, json=body).status_code, 404)

    def test_a_post_that_becomes_hidden_is_unavailable_in_place(self):
        collection = self.make(is_public=True)
        first = self.add_post('first shows', gif_url=GIF)
        second = self.add_post(SECRET, gif_url=GIF)
        third = self.add_post('third shows')
        for post in (first, second, third):
            self.save(post)
            self.call('post', self.url(collection, '/posts'), self.alice,
                      json={'post_id': post.id})
        second.hidden = True
        db.session.commit()
        for viewer in (self.alice, self.bob, self.root):
            response = self.call('get', self.url(collection, '/posts'),
                                 viewer)
            self.assertEqual(response.status_code, 200)
            text = response.get_data(as_text=True)
            self.assertNotIn(SECRET, text)
            data = response.get_json()
            items = data['items']
            self.assertEqual(items[0]['post']['body'], 'first shows')
            if viewer is self.alice:
                self.assertEqual([item['available'] for item in items],
                                 [True, False, True])
                self.assertEqual(items[2]['post']['body'], 'third shows')
                self.assertEqual(items[1]['message'], 'Post unavailable')
                self.assertIsNone(items[1]['post'])
                self.assertEqual(items[1]['post_id'], second.id)
                self.assertEqual(data['_meta']['total_items'], 3)
            else:
                self.assertEqual([item['post_id'] for item in items],
                                 [first.id, third.id])
                self.assertTrue(all(item['available'] for item in items))
                self.assertEqual(data['_meta']['total_items'], 2)
        second.hidden = False
        db.session.commit()
        items = self.call('get', self.url(collection, '/posts'),
                          self.bob).get_json()['items']
        self.assertEqual(items[1]['post']['body'], SECRET)

    def test_a_removed_or_blocked_post_is_unavailable_too(self):
        collection = self.make(is_public=True)
        removed = self.add_post(SECRET)
        blocked = self.add_post('by a blocked author', author=self.carol)
        self.fill(collection, [removed, blocked])
        removed.hidden = True
        removed.moderation_status = 'removed'
        db.session.add(UserBlock(blocker_id=self.bob.id,
                                 blocked_id=self.carol.id))
        db.session.commit()
        response = self.call('get', self.url(collection, '/posts'), self.bob)
        self.assertNotIn(SECRET, response.get_data(as_text=True))
        self.assertNotIn('by a blocked author',
                         response.get_data(as_text=True))
        self.assertEqual(response.get_json()['items'], [])
        self.assertEqual(response.get_json()['_meta']['total_items'], 0)
        seen = self.call('get', self.url(collection, '/posts'),
                         self.root).get_json()['items']
        self.assertEqual([item['post_id'] for item in seen], [blocked.id])
        mine = self.call('get', self.url(collection, '/posts'),
                         self.alice).get_json()['items']
        self.assertEqual([item['available'] for item in mine], [False, True])
        self.assertEqual([item['post_id'] for item in mine],
                         [removed.id, blocked.id])

    def test_a_locked_post_shows_the_locked_placeholder(self):
        collection = self.make(is_public=True)
        post = self.add_post(SECRET, gif_url=GIF)
        self.fill(collection, [post])
        with mock.patch('app.creator.gating.locked_for', return_value=True):
            response = self.call('get', self.url(collection, '/posts'),
                                 self.bob)
        self.assertNotIn(SECRET, response.get_data(as_text=True))
        self.assertNotIn(GIF, response.get_data(as_text=True))
        item = response.get_json()['items'][0]
        self.assertEqual(item['post']['body'], 'Subscribe to see this post')
        self.assertIsNone(item['post']['gif_url'])

    def test_a_private_collection_is_a_404_to_others(self):
        collection = self.make()
        self.fill(collection, [self.add_post()])
        for method, tail in (('get', ''), ('get', '/posts'),
                             ('post', '/follow'), ('delete', '/follow')):
            response = self.call(method, self.url(collection, tail),
                                 self.bob)
            self.assertEqual(response.status_code, 404, (method, tail))
        self.assertEqual(
            self.call('get', self.url(collection), self.alice).status_code,
            200)

    def test_following_and_unfollowing(self):
        collection = self.make(is_public=True)
        response = self.call('post', self.url(collection, '/follow'),
                             self.bob)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(),
                         {'following': True, 'follower_count': 1})
        again = self.call('post', self.url(collection, '/follow'), self.bob)
        self.assertEqual(again.get_json()['follower_count'], 1)
        self.call('post', self.url(collection, '/follow'), self.carol)
        read = self.call('get', self.url(collection), self.bob).get_json()
        self.assertEqual((read['following'], read['follower_count']),
                         (True, 2))
        listed = self.call('get', '/api/collections/following',
                           self.bob).get_json()
        self.assertEqual([item['id'] for item in listed['items']],
                         [collection.id])
        response = self.call('delete', self.url(collection, '/follow'),
                             self.bob)
        self.assertEqual(response.get_json(),
                         {'following': False, 'follower_count': 1})
        self.call('delete', self.url(collection, '/follow'), self.bob)
        self.assertEqual(
            self.call('get', '/api/collections/following',
                      self.bob).get_json()['items'], [])

    def test_you_cannot_follow_your_own_collection(self):
        collection = self.make(is_public=True)
        response = self.call('post', self.url(collection, '/follow'),
                             self.alice)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.count(CollectionFollow), 0)

    def test_a_private_collection_is_404_to_followers_at_once(self):
        collection = self.make(is_public=True)
        self.fill(collection, [self.add_post('kept')])
        self.call('post', self.url(collection, '/follow'), self.bob)
        self.call('put', self.url(collection), self.alice,
                  json={'is_public': False})
        for tail in ('', '/posts'):
            self.assertEqual(
                self.call('get', self.url(collection, tail),
                          self.bob).status_code, 404, tail)
        self.assertEqual(
            self.call('get', '/api/collections/following',
                      self.bob).get_json()['items'], [])
        self.call('put', self.url(collection), self.alice,
                  json={'is_public': True})
        read = self.call('get', self.url(collection), self.bob)
        self.assertEqual(read.status_code, 200)
        self.assertTrue(read.get_json()['following'])
        posts = self.call('get', self.url(collection, '/posts'), self.bob)
        self.assertEqual(posts.get_json()['items'][0]['post']['body'], 'kept')
        self.assertEqual(
            len(self.call('get', '/api/collections/following',
                          self.bob).get_json()['items']), 1)

    def test_the_csv_export_lists_post_links(self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(3)]
        self.fill(collection, posts)
        order.set_order(collection, self.alice,
                        [posts[1].id, posts[2].id, posts[0].id])
        posts[2].hidden = True
        db.session.commit()
        response = self.call('get', self.url(collection, '/export'),
                             self.alice)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertIn(collection.slug,
                      response.headers['Content-Disposition'])
        self.assertEqual(response.get_data(as_text=True),
                         '/post/%d\n/post/%d\n' % (posts[1].id, posts[0].id))

    def test_only_the_owner_exports(self):
        collection = self.make()
        self.assertEqual(
            self.call('get', self.url(collection, '/export'),
                      self.bob).status_code, 404)
        service.update_collection(collection, self.alice, is_public=True)
        self.assertEqual(
            self.call('get', self.url(collection, '/export'),
                      self.bob).status_code, 404)

    def test_an_oversize_id_is_a_404(self):
        collection = self.make()
        post = self.add_post()
        self.fill(collection, [post])
        for bad in (MAX_ID + 1, 2 ** 80, 0):
            base = '/api/collections/%d' % bad
            for method, tail, body in (
                    ('get', '', None), ('put', '', {'name': 'x'}),
                    ('delete', '', None), ('get', '/posts', None),
                    ('post', '/posts', {'post_id': post.id}),
                    ('put', '/order', {'post_ids': []}),
                    ('post', '/follow', None), ('delete', '/follow', None),
                    ('get', '/export', None)):
                response = self.call(method, base + tail, self.alice,
                                     json=body)
                self.assertEqual(response.status_code, 404,
                                 (method, base + tail))
            response = self.call(
                'delete', self.url(collection, '/posts/%d' % bad),
                self.alice)
            self.assertEqual(response.status_code, 404, bad)
        self.assertEqual(self.count(CollectionItem), 1)


class SavedPostTests(CollectionCase):
    def test_a_post_must_be_saved_before_it_is_added(self):
        collection = self.make()
        post = self.add_post()
        self.save(post, self.bob)
        error = self.refused(409, service.add_post, collection, self.alice,
                             post.id)
        self.assertNotIsInstance(error.message, str)
        with self.app.test_request_context():
            self.assertEqual(str(error.message), 'Save the post first.')
        self.assertEqual(self.count(CollectionItem), 0)
        response = self.call('post', self.url(collection, '/posts'),
                             self.alice, json={'post_id': post.id})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()['message'],
                         'Save the post first.')
        self.assertEqual(self.count(CollectionItem), 0)
        self.save(post)
        item, created = service.add_post(collection, self.alice, post.id)
        self.assertTrue(created)
        self.assertEqual(self.order_of(collection), [post.id])

    def test_taking_a_post_out_of_the_bookmarks_keeps_it_in_the_collection(
            self):
        collection = self.make()
        post = self.add_post()
        self.fill(collection, [post])
        self.assertTrue(self.alice.remove_bookmark(post))
        db.session.commit()
        self.assertEqual(self.order_of(collection), [post.id])
        items = list(db.session.scalars(
            service.items_query(collection, self.alice)))
        self.assertTrue(
            service.item_dicts(collection, items, self.alice)[0]['available'])
        self.refused(409, service.add_post, collection, self.alice, post.id)
        self.assertEqual(self.order_of(collection), [post.id])
        self.save(post)
        self.assertFalse(
            service.add_post(collection, self.alice, post.id)[1])

    def test_a_post_that_cannot_be_read_is_a_404_saved_or_not(self):
        collection = self.make()
        saved = self.add_post(hidden=True)
        self.save(saved)
        unsaved = self.add_post(hidden=True)
        for post in (saved, unsaved):
            self.refused(404, service.add_post, collection, self.alice,
                         post.id)
        self.assertEqual(self.count(CollectionItem), 0)


class TextTests(CollectionCase):
    BAD_NAMES = ('a\x00b', '\x00', 'a\x07b', 'a\x7fb', 'a\x85b', 'name\x1f',
                 'two\nlines', 'a\tb', 'a\rb', '‮evil', 'a⁦b',
                 'a⁩', 'lone \ud800 surrogate', '\udfff')
    BAD_DESCRIPTIONS = ('a\x00b', '\x00', 'a\x07b', 'a\x7fb', 'a\x85b',
                        'text\x1f', 'a\rb', 'a\r\nb', '‮evil',
                        'a‪b', 'lone \ud800 surrogate')

    def test_a_name_with_a_control_or_direction_character_is_refused(self):
        collection = self.make()
        for name in self.BAD_NAMES:
            self.refused(400, service.create_collection, self.alice, name)
            self.refused(400, service.update_collection, collection,
                         self.alice, name=name)
            response = self.call('post', '/api/collections', self.alice,
                                 json={'name': name})
            self.assertEqual(response.status_code, 400, repr(name))
            response = self.call('patch', self.url(collection), self.alice,
                                 json={'name': name})
            self.assertEqual(response.status_code, 400, repr(name))
        self.assertEqual(self.count(Collection), 1)
        self.assertEqual(collection.name, 'Saved')

    def test_a_description_with_a_control_or_direction_character_is_refused(
            self):
        collection = self.make()
        for text in self.BAD_DESCRIPTIONS:
            self.refused(400, service.create_collection, self.alice, 'a',
                         description=text)
            self.refused(400, service.update_collection, collection,
                         self.alice, description=text)
            response = self.call('post', '/api/collections', self.alice,
                                 json={'name': 'a', 'description': text})
            self.assertEqual(response.status_code, 400, repr(text))
            response = self.call('patch', self.url(collection), self.alice,
                                 json={'description': text})
            self.assertEqual(response.status_code, 400, repr(text))
        self.assertEqual(self.count(Collection), 1)
        self.assertIsNone(collection.description)

    def test_a_description_may_have_line_feeds_and_tabs(self):
        text = 'line one\nline\ttwo\n\nline three'
        collection = self.make(description=text)
        self.assertEqual(collection.description, text)
        response = self.call('patch', self.url(collection), self.alice,
                             json={'description': 'a\tb\nc'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['description'], 'a\tb\nc')

    def test_a_slug_that_cannot_exist_is_a_404_without_a_query(self):
        collection = self.make(is_public=True)
        for slug in ('', 'x' * 65, 'UPPER', collection.slug.upper(),
                     'has space', 'a/b', '../x', 'a_b', 'café',
                     'a\x00b', 'a\ud800b', collection.slug + '\n',
                     collection.slug + ' ', 5, None):
            with QueryCounter() as queries:
                self.refused(404, service.get_collection_by_slug, slug,
                             self.alice)
            self.assertEqual(queries.statements, [], repr(slug))
        with QueryCounter() as queries:
            self.refused(404, service.get_collection_by_slug,
                         'unknown-slug', self.alice)
        self.assertGreaterEqual(len(queries.statements), 1)
        self.assertIs(
            service.get_collection_by_slug(collection.slug, self.bob),
            collection)


class BlockTests(CollectionCase):
    def block(self, blocker, blocked):
        db.session.add(UserBlock(blocker_id=blocker.id,
                                 blocked_id=blocked.id))
        db.session.commit()

    def unblock(self):
        db.session.execute(sa.delete(UserBlock))
        db.session.commit()

    def test_a_block_makes_a_public_collection_a_404_either_way(self):
        collection = self.make(is_public=True)
        for blocker, blocked in ((self.bob, self.alice),
                                 (self.alice, self.bob)):
            self.block(blocker, blocked)
            self.refused(404, service.get_collection, collection.id,
                         self.bob)
            self.refused(404, service.get_collection_by_slug,
                         collection.slug, self.bob)
            self.refused(404, service.follow_collection, self.bob,
                         collection)
            self.assertEqual(self.count(CollectionFollow), 0)
            self.assertIs(
                service.get_collection(collection.id, self.alice), collection)
            self.assertIs(
                service.get_collection(collection.id, self.carol), collection)
            self.assertIs(
                service.get_collection(collection.id, None), collection)
            self.unblock()
            self.assertIs(
                service.get_collection(collection.id, self.bob), collection)
            self.assertIs(
                service.get_collection_by_slug(collection.slug, self.bob),
                collection)

    def test_the_api_answers_a_block_like_a_missing_collection(self):
        collection = self.make(is_public=True)
        self.fill(collection, [self.add_post('kept')])
        missing = self.call('get', '/api/collections/987654', self.bob)
        for blocker, blocked in ((self.alice, self.bob),
                                 (self.bob, self.alice)):
            self.block(blocker, blocked)
            for method, tail in (('get', ''), ('get', '/posts'),
                                 ('post', '/follow'), ('delete', '/follow')):
                response = self.call(method, self.url(collection, tail),
                                     self.bob)
                self.assertEqual(response.status_code, 404, (method, tail))
                self.assertEqual(response.get_json(), missing.get_json())
            self.unblock()
        self.assertEqual(
            self.call('get', self.url(collection), self.bob).status_code,
            200)

    def test_the_followed_collections_skip_an_owner_in_a_block(self):
        mine = self.make(self.alice, name='from alice', is_public=True)
        theirs = self.make(self.carol, name='from carol', is_public=True)
        for collection in (mine, theirs):
            service.follow_collection(self.bob, collection)

        def followed():
            data = self.call('get', '/api/collections/following',
                             self.bob).get_json()
            self.assertEqual(data['_meta']['total_items'], len(data['items']))
            return {item['id'] for item in data['items']}

        self.assertEqual(followed(), {mine.id, theirs.id})
        for blocker, blocked in ((self.alice, self.bob),
                                 (self.bob, self.alice)):
            self.block(blocker, blocked)
            self.assertEqual(followed(), {theirs.id})
            self.assertEqual(
                list(db.session.scalars(
                    service.followed_collections_query(self.bob))),
                [theirs])
            self.assertEqual(service.follower_count(mine), 1)
            self.unblock()
            self.assertEqual(followed(), {mine.id, theirs.id})


class QueryCountTests(CollectionCase):
    PAGES = (('/api/collections?per_page=100', 'alice'),
             ('/api/collections/following?per_page=100', 'bob'))

    def setUp(self):
        super().setUp()
        self.numbers = itertools.count()

    def populate(self, owner, count):
        post = self.add_post('shared')
        collections = [
            Collection(owner_id=owner.id, name='c%d' % number,
                       slug='%s-%d' % (owner.username, number),
                       is_public=True)
            for number in (next(self.numbers) for _ in range(count))]
        db.session.add_all(collections)
        db.session.commit()
        db.session.add_all(
            CollectionItem(collection_id=collection.id, post_id=post.id,
                           position=0) for collection in collections)
        for follower in (self.bob, self.carol):
            db.session.add_all(
                CollectionFollow(user_id=follower.id,
                                 collection_id=collection.id)
                for collection in collections)
        db.session.commit()

    def measure(self, url, user):
        db.session.expire_all()
        with QueryCounter() as queries:
            response = self.call('get', url, user)
        self.assertEqual(response.status_code, 200)
        return len(queries.statements), response.get_json()['items']

    def test_a_list_page_runs_the_same_queries_for_any_number_of_rows(self):
        self.populate(self.alice, 2)
        self.populate(self.dana, 1)
        small = {}
        for url, name in self.PAGES:
            user = getattr(self, name)
            self.measure(url, user)
            small[url] = self.measure(url, user)
        self.populate(self.alice, 40)
        self.populate(self.dana, 25)
        self.populate(self.root, 25)
        for url, name in self.PAGES:
            queries, items = self.measure(url, getattr(self, name))
            few_queries, few_items = small[url]
            self.assertGreater(len(items), len(few_items) + 20, url)
            self.assertEqual(queries, few_queries, url)
            for item in items:
                self.assertEqual(
                    (item['post_count'], item['follower_count']), (1, 2))
        following = self.measure(self.PAGES[1][0], self.bob)[1]
        self.assertTrue(all(item['following'] for item in following))
        self.assertEqual({item['owner'] for item in following},
                         {'alice', 'dana', 'root'})


class ReviewFixTests(CollectionCase):
    def positions_of(self, collection):
        return list(db.session.scalars(
            sa.select(CollectionItem.position).where(
                CollectionItem.collection_id == collection.id)
            .order_by(CollectionItem.position, CollectionItem.id)))

    def test_a_post_deleted_meanwhile_is_a_404_not_a_missing_item(self):
        collection = self.make()
        post = self.add_post()
        self.save(post)

        def fail(*args, **kwargs):
            raise IntegrityError('INSERT', {}, Exception('foreign key'))

        with mock.patch.object(db.session, 'flush', side_effect=fail):
            error = self.refused(404, service.add_post, collection,
                                 self.alice, post.id)
        with self.app.test_request_context():
            self.assertEqual(str(error.message),
                             'This post does not exist.')
        with mock.patch.object(db.session, 'flush', side_effect=fail):
            response = self.call('post', self.url(collection, '/posts'),
                                 self.alice, json={'post_id': post.id})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.count(CollectionItem), 0)
        item, created = service.add_post(collection, self.alice, post.id)
        self.assertTrue(created)

    def test_removing_a_post_takes_the_collection_lock_and_closes_the_gap(
            self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(5)]
        self.fill(collection, posts)
        order.set_order(collection, self.alice, [
            posts[3].id, posts[0].id, posts[4].id, posts[1].id, posts[2].id])
        with mock.patch.object(service, 'lock_row',
                               wraps=service.lock_row) as lock:
            service.remove_post(collection, self.alice, posts[4].id)
        lock.assert_called_once_with(Collection, collection.id)
        self.assertEqual(self.order_of(collection), [
            posts[3].id, posts[0].id, posts[1].id, posts[2].id])
        self.assertEqual(self.positions_of(collection), [0, 1, 2, 3])
        item, created = service.add_post(collection, self.alice, posts[4].id)
        self.assertEqual((created, item.position), (True, 4))
        with mock.patch.object(order, 'lock_row',
                               wraps=order.lock_row) as lock:
            order.set_order(collection, self.alice, self.order_of(collection))
        lock.assert_called_once_with(Collection, collection.id)

    def test_removing_a_post_renumbers_a_sparse_order(self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(3)]
        db.session.add_all(
            CollectionItem(collection_id=collection.id, post_id=post.id,
                           position=position)
            for post, position in zip(posts, (0, 5, 9)))
        db.session.commit()
        service.remove_post(collection, self.alice, posts[1].id)
        self.assertEqual(self.order_of(collection),
                         [posts[0].id, posts[2].id])
        self.assertEqual(self.positions_of(collection), [0, 1])
        service.remove_post(collection, self.alice, posts[0].id)
        self.assertEqual(self.positions_of(collection), [0])
        service.remove_post(collection, self.alice, posts[2].id)
        self.assertEqual(self.positions_of(collection), [])

    def test_a_missing_post_changes_no_positions(self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(2)]
        self.fill(collection, posts)
        outside = self.add_post('outside')
        self.refused(404, service.remove_post, collection, self.alice,
                     outside.id)
        self.assertEqual(self.positions_of(collection), [0, 1])

    def test_the_row_locks_are_for_no_key_update(self):
        collection = self.make()
        seen = []
        real = db.session.execute

        def spy(statement, *args, **kwargs):
            seen.append(statement)
            return real(statement, *args, **kwargs)

        with mock.patch.object(db.session, 'execute', side_effect=spy):
            service.lock_row(User, self.alice.id)
            service.lock_row(Collection, collection.id)
        self.assertEqual(len(seen), 2)
        for statement in seen:
            sql = str(statement.compile(dialect=postgresql.dialect()))
            self.assertTrue(sql.endswith('FOR NO KEY UPDATE'), sql)

    def test_a_refused_change_leaves_the_collection_untouched(self):
        collection = self.make(description='old')
        updated = collection.updated_at
        self.refused(400, service.update_collection, collection, self.alice,
                     name='New', is_public=True,
                     description='x' * (DESCRIPTION_MAX + 1))
        self.assertEqual((collection.name, collection.is_public),
                         ('Saved', False))
        self.assertFalse(db.session.dirty)
        self.assertFalse(db.session.is_modified(collection))
        db.session.commit()
        db.session.refresh(collection)
        self.assertEqual((collection.name, collection.description,
                          collection.is_public, collection.updated_at),
                         ('Saved', 'old', False, updated))

    def test_an_unknown_field_or_none_at_all_is_a_400(self):
        collection = self.make()
        updated = collection.updated_at
        error = self.refused(400, service.update_collection, collection,
                             self.alice, name='New', slug='mine')
        with self.app.test_request_context():
            self.assertIn('slug', str(error.message))
        self.refused(400, service.update_collection, collection, self.alice)
        self.refused(400, service.update_collection, collection, self.alice,
                     owner=self.bob, collection=1)
        self.assertEqual((collection.name, collection.updated_at),
                         ('Saved', updated))

    def test_the_api_names_an_unknown_field_and_refuses_an_empty_change(self):
        collection = self.make()
        updated = collection.updated_at
        for body, name in (({'slug': 'mine'}, 'slug'),
                           ({'name': 'New', 'owner_id': 5}, 'owner_id'),
                           ({'owner': 1}, 'owner'),
                           ({'collection': 1}, 'collection'),
                           ({'moderation_status': 'removed'},
                            'moderation_status')):
            for method in ('put', 'patch'):
                response = self.call(method, self.url(collection),
                                     self.alice, json=body)
                self.assertEqual(response.status_code, 400, (method, body))
                self.assertIn(name, response.get_json()['message'])
        for method in ('put', 'patch'):
            response = self.call(method, self.url(collection), self.alice,
                                 json={})
            self.assertEqual(response.status_code, 400, method)
        self.assertEqual((collection.name, collection.updated_at),
                         ('Saved', updated))
        self.assertEqual(
            self.call('patch', self.url(collection), self.bob,
                      json={'slug': 'x'}).status_code, 404)

    def test_the_post_count_is_what_the_viewer_may_read(self):
        collection = self.make(is_public=True)
        posts = [self.add_post('p%d' % number) for number in range(3)]
        by_carol = self.add_post('by carol', author=self.carol)
        self.fill(collection, posts + [by_carol])
        posts[1].hidden = True
        db.session.add(UserBlock(blocker_id=self.bob.id,
                                 blocked_id=self.carol.id))
        db.session.commit()
        service.follow_collection(self.bob, collection)
        service.follow_collection(self.root, collection)

        def count(viewer, url=None):
            return self.call('get', url or self.url(collection),
                             viewer).get_json()['post_count']

        self.assertEqual(count(self.alice), 4)
        self.assertEqual(count(self.bob), 2)
        self.assertEqual(count(self.root), 3)
        self.assertEqual(service.collection_dict(collection, None)
                         ['post_count'], 3)
        listed = self.call('get', '/api/collections/following',
                           self.bob).get_json()['items']
        self.assertEqual([item['post_count'] for item in listed], [2])
        mine = self.call('get', '/api/collections',
                         self.alice).get_json()['items']
        self.assertEqual([item['post_count'] for item in mine], [4])

    def test_an_order_with_odd_ids_is_a_400(self):
        collection = self.make()
        posts = [self.add_post('p%d' % number) for number in range(3)]
        self.fill(collection, posts)
        before = self.order_of(collection)
        ids = [post.id for post in posts]
        for bad in (ids[:2] + [True], ids[:2] + [1.5],
                    ids[:2] + [float(ids[2])], ids[:2] + [MAX_ID + 1],
                    ids[:2] + [2 ** 80], ids[:2] + [None], ids[:2] + ['1'],
                    ids[:2] + [[ids[2]]], ids[:2] + [-ids[2]],
                    list(range(1, ITEM_LIMIT + 2)),
                    ids * (ITEM_LIMIT // len(ids) + 1)):
            self.refused(400, order.set_order, collection, self.alice, bad)
            response = self.call('put', self.url(collection, '/order'),
                                 self.alice, json={'post_ids': bad})
            self.assertEqual(response.status_code, 400, bad[:5])
            self.assertEqual(self.order_of(collection), before)

    def test_odd_ids_to_add_are_refused(self):
        collection = self.make()
        for bad in (True, 1.5, 1.0, '1', None, [1], {'id': 1}):
            response = self.call('post', self.url(collection, '/posts'),
                                 self.alice, json={'post_id': bad})
            self.assertEqual(response.status_code, 400, repr(bad))
        for bad in (MAX_ID + 1, 2 ** 80, -1, 0):
            response = self.call('post', self.url(collection, '/posts'),
                                 self.alice, json={'post_id': bad})
            self.assertEqual(response.status_code, 404, repr(bad))
        self.assertEqual(self.count(CollectionItem), 0)

    def test_deleting_leaves_the_reports_for_the_reports_card(self):
        collection = self.make(is_public=True)
        db.session.add(ContentReport(
            reporter_id=self.bob.id, target_type='collection',
            target_id=collection.id, reason='spam'))
        db.session.commit()
        service.delete_collection(collection, self.alice)
        self.assertEqual(self.count(Collection), 0)
        self.assertEqual(self.count(ContentReport), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
