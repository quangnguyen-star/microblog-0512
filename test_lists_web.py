#!/usr/bin/env python
import html as html_lib
import io
import json
import re
import unittest
from unittest import mock
import sqlalchemy as sa
from flask import url_for
from app import create_app, db
from app.lists import collections as collection_service
from app.lists import csvio
from app.lists import lists as list_service
from app.lists import share
from app.lists.members import add_member
from app.main.collection_routes import has_valid_csrf_header, moved
from app.models import (
    Bookmark, Collection, CollectionFollow, CollectionItem, ListFollow,
    ListMember, Post, Tier, User, UserBlock, UserList)
from config import Config

NAMES = ('alice', 'bob', 'carol', 'dana')
GIF = 'https://media.giphy.com/media/abc123/giphy.gif'
HUGE_ID = 2 ** 70


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    POSTS_PER_PAGE = 2
    GEMINI_API_KEY = None


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


def has(html, testid):
    return 'data-testid="%s"' % testid in html


def cards(html, prefix):
    return re.findall(r'data-testid="%s-(\d+)"' % prefix, html)


def plain(response):
    """The text of a page with its character references resolved, so a
    message with an apostrophe can be compared as written."""
    return html_lib.unescape(response.get_data(as_text=True))


def opening_tag(html, testid):
    """The opening tag of the element with `testid`."""
    return re.search(r'<[^>]*data-testid="%s"[^>]*>' % testid, html).group(0)


def form_of_testid(html, testid):
    return re.search(r'<form[^>]*data-testid="%s".*?</form>' % testid, html,
                     re.S).group(0)


def token_of(html):
    return re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)


def form_of(html, action):
    return re.search(r'<form[^>]*action="%s".*?</form>' % action, html,
                     re.S).group(0)


def all_ids_of(html):
    """The post ids the order script is given."""
    return json.loads(html_lib.unescape(
        re.search(r"data-all-ids='([^']*)'", html).group(1)))


class ListsWebCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
        for name in NAMES:
            setattr(self, name, self.make_user(name))
            setattr(self, name + '_client', self.sign_in(name))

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
        data = {'username': username, 'password': 'cat'}
        if self.app.config['WTF_CSRF_ENABLED']:
            data['csrf_token'] = token_of(
                client.get('/auth/login').get_data(as_text=True))
        response = client.post('/auth/login', data=data)
        self.assertEqual(response.status_code, 302)
        return client

    def make_post(self, user_id, body, **fields):
        with self.app.app_context():
            post = Post(body=body, user_id=user_id, language='en', **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def hide_post(self, post_id):
        with self.app.app_context():
            db.session.get(Post, post_id).hidden = True
            db.session.commit()

    def save_post(self, user_id, post_id):
        with self.app.app_context():
            db.session.add(Bookmark(user_id=user_id, post_id=post_id))
            db.session.commit()

    def make_list(self, owner_id, name='Reading', public=False, members=()):
        with self.app.app_context():
            owner = db.session.get(User, owner_id)
            user_list = list_service.create_list(owner, name, None, public)
            for member_id in members:
                add_member(user_list, owner, member_id)
            return user_list.id, user_list.slug

    def follow_list(self, user_id, list_id):
        with self.app.app_context():
            share.follow_list(db.session.get(User, user_id),
                              db.session.get(UserList, list_id))

    def set_list(self, list_id, **fields):
        with self.app.app_context():
            user_list = db.session.get(UserList, list_id)
            for field, value in fields.items():
                setattr(user_list, field, value)
            db.session.commit()

    def make_collection(self, owner_id, name='Saved', public=False,
                        post_ids=()):
        with self.app.app_context():
            owner = db.session.get(User, owner_id)
            collection = collection_service.create_collection(
                owner, name, None, None, public)
            for post_id in post_ids:
                db.session.add(Bookmark(user_id=owner_id, post_id=post_id))
                db.session.commit()
                collection_service.add_post(collection, owner, post_id)
            return collection.id, collection.slug

    def set_collection(self, collection_id, **fields):
        with self.app.app_context():
            collection = db.session.get(Collection, collection_id)
            for field, value in fields.items():
                setattr(collection, field, value)
            db.session.commit()

    def follow_collection(self, user_id, collection_id):
        with self.app.app_context():
            collection_service.follow_collection(
                db.session.get(User, user_id),
                db.session.get(Collection, collection_id))

    def block(self, blocker_id, blocked_id):
        with self.app.app_context():
            db.session.add(UserBlock(blocker_id=blocker_id,
                                     blocked_id=blocked_id))
            db.session.commit()

    def count(self, model, **filters):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model)
                .filter_by(**filters))

    def member_ids(self, list_id):
        with self.app.app_context():
            return set(db.session.scalars(sa.select(ListMember.user_id).where(
                ListMember.list_id == list_id,
                ListMember.removed_at.is_(None))))

    def order_of(self, collection_id):
        with self.app.app_context():
            return list(db.session.scalars(
                sa.select(CollectionItem.post_id).where(
                    CollectionItem.collection_id == collection_id)
                .order_by(CollectionItem.position, CollectionItem.id)))

    def item_id(self, collection_id, post_id):
        with self.app.app_context():
            return db.session.scalar(sa.select(CollectionItem.id).where(
                CollectionItem.collection_id == collection_id,
                CollectionItem.post_id == post_id))

    def get_html(self, client, url, status=200):
        response = client.get(url)
        self.assertEqual(response.status_code, status)
        return response.get_data(as_text=True)


class HubTests(ListsWebCase):
    def test_the_hub_needs_a_signed_in_user(self):
        response = self.app.test_client().get('/lists')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_a_list_or_collection_page_needs_a_signed_in_user(self):
        _list_id, list_slug = self.make_list(self.alice, 'Open', True)
        _collection_id, collection_slug = self.make_collection(
            self.alice, 'Open', True)
        for url in ('/l/' + list_slug, '/c/' + collection_slug):
            response = self.app.test_client().get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn('/auth/login', response.headers['Location'], url)

    def test_the_lists_tab_is_the_current_one_on_the_lists_pages_only(self):
        for url in ('/lists', '/lists?view=mine', '/lists?view=following'):
            tab = opening_tag(self.get_html(self.alice_client, url),
                              'tab-lists')
            self.assertIn('class="nav-link active"', tab, url)
            self.assertIn('aria-current="page"', tab, url)
        html = self.get_html(self.alice_client, '/lists')
        self.assertNotIn('aria-current', opening_tag(html, 'tab-for-you'))
        home = self.get_html(self.alice_client, '/index')
        tab = opening_tag(home, 'tab-lists')
        self.assertNotIn('active', tab)
        self.assertNotIn('aria-current', tab)

    def test_the_card_buttons_name_the_list_or_collection_they_act_on(self):
        list_id, _slug = self.make_list(self.alice, 'Reading')
        collection_id, _slug = self.make_collection(self.alice, 'Favourites')
        html = html_lib.unescape(
            self.get_html(self.alice_client, '/lists?view=mine'))
        for testid, label in (
                ('list-members-link-%d' % list_id, 'Members of Reading'),
                ('list-edit-%d' % list_id, 'Edit Reading'),
                ('collection-edit-%d' % collection_id, 'Edit Favourites')):
            self.assertIn('aria-label="%s"' % label,
                          opening_tag(html, testid), testid)

        followed_list, _slug = self.make_list(self.bob, 'Friends', True)
        followed_collection, _slug = self.make_collection(
            self.bob, 'Shelf', True)
        self.follow_list(self.alice, followed_list)
        self.follow_collection(self.alice, followed_collection)
        html = html_lib.unescape(
            self.get_html(self.alice_client, '/lists?view=following'))
        for testid, label in (
                ('list-unfollow-%d' % followed_list, 'Unfollow Friends'),
                ('collection-unfollow-%d' % followed_collection,
                 'Unfollow Shelf')):
            self.assertIn('aria-label="%s"' % label,
                          opening_tag(html, testid), testid)

    def test_updates_are_the_default_and_say_what_to_do_when_empty(self):
        html = self.get_html(self.alice_client, '/lists')
        self.assertTrue(has(html, 'lists-updates-empty'))
        self.assertTrue(has(html, 'tab-lists'))
        for view in ('updates', 'mine', 'following'):
            self.assertTrue(has(html, 'lists-view-' + view))

    def test_updates_show_posts_of_followed_public_lists_only(self):
        self.make_post(self.carol, 'carol posted this')
        hidden = self.make_post(self.carol, 'carol hidden post')
        self.hide_post(hidden)
        self.make_post(self.dana, 'dana posted this')
        list_id, _slug = self.make_list(self.bob, 'Friends', True,
                                        [self.carol])
        self.make_list(self.bob, 'Unfollowed', True, [self.dana])
        self.follow_list(self.alice, list_id)

        html = self.get_html(self.alice_client, '/lists?view=updates')

        self.assertIn('carol posted this', html)
        self.assertNotIn('carol hidden post', html)
        self.assertNotIn('dana posted this', html)
        self.assertFalse(has(html, 'lists-updates-empty'))

    def test_a_list_made_private_leaves_the_updates(self):
        self.make_post(self.carol, 'carol posted this')
        list_id, _slug = self.make_list(self.bob, 'Friends', True,
                                        [self.carol])
        self.follow_list(self.alice, list_id)
        self.set_list(list_id, is_public=False)

        html = self.get_html(self.alice_client, '/lists')

        self.assertNotIn('carol posted this', html)
        self.assertTrue(has(html, 'lists-updates-empty'))

    def test_updates_name_the_followed_collections(self):
        collection_id, _slug = self.make_collection(self.bob, 'Best reads',
                                                    True)
        self.make_collection(self.bob, 'Not followed', True)
        self.follow_collection(self.alice, collection_id)

        html = self.get_html(self.alice_client, '/lists')

        self.assertTrue(has(html, 'updated-collections'))
        self.assertEqual(cards(html, 'collection-card'),
                         [str(collection_id)])

    def test_mine_lists_my_lists_and_my_collections(self):
        list_id, slug = self.make_list(self.alice, 'Reading', True)
        collection_id, collection_slug = self.make_collection(
            self.alice, 'Saved')
        self.make_list(self.bob, 'Bobs list', True)

        html = self.get_html(self.alice_client, '/lists?view=mine')

        self.assertEqual(cards(html, 'list-card'), [str(list_id)])
        self.assertEqual(cards(html, 'collection-card'),
                         [str(collection_id)])
        self.assertIn('/l/' + slug, html)
        self.assertIn('/c/' + collection_slug, html)
        self.assertIn('1 of 20 lists', html)
        self.assertIn('1 of 50 collections', html)
        self.assertTrue(has(html, 'new-list'))
        self.assertTrue(has(html, 'new-collection'))
        self.assertTrue(has(html, 'list-visibility-%d' % list_id))
        self.assertFalse(has(html, 'my-lists-empty'))

    def test_mine_says_what_a_list_and_a_collection_are_when_empty(self):
        html = self.get_html(self.alice_client, '/lists?view=mine')
        self.assertTrue(has(html, 'my-lists-empty'))
        self.assertTrue(has(html, 'my-collections-empty'))

    def test_following_pages_the_lists_and_the_collections_apart(self):
        list_ids = [self.make_list(self.bob, 'List %d' % number, True)[0]
                    for number in range(3)]
        collection_ids = [
            self.make_collection(self.bob, 'Set %d' % number, True)[0]
            for number in range(3)]
        for list_id in list_ids:
            self.follow_list(self.alice, list_id)
        for collection_id in collection_ids:
            self.follow_collection(self.alice, collection_id)

        first = self.get_html(self.alice_client, '/lists?view=following')
        self.assertEqual(len(cards(first, 'list-card')), 2)
        self.assertEqual(len(cards(first, 'collection-card')), 2)
        self.assertIn('lists_page=2', first)
        self.assertIn('collections_page=2', first)

        second = self.get_html(
            self.alice_client,
            '/lists?view=following&lists_page=2&collections_page=1')
        self.assertEqual(len(cards(second, 'list-card')), 1)
        self.assertEqual(len(cards(second, 'collection-card')), 2)
        self.assertIn('collections_page=2', second)

        beyond = self.get_html(
            self.alice_client, '/lists?view=following&lists_page=99')
        self.assertEqual(len(cards(beyond, 'list-card')), 1)

    def test_following_leaves_out_a_list_that_is_private_now(self):
        list_id, _slug = self.make_list(self.bob, 'Friends', True)
        self.follow_list(self.alice, list_id)
        html = self.get_html(self.alice_client, '/lists?view=following')
        self.assertEqual(cards(html, 'list-card'), [str(list_id)])
        self.assertTrue(has(html, 'list-unfollow-%d' % list_id))

        self.set_list(list_id, is_public=False)

        html = self.get_html(self.alice_client, '/lists?view=following')
        self.assertTrue(has(html, 'followed-lists-empty'))
        self.assertTrue(has(html, 'followed-collections-empty'))

    def test_an_unknown_view_is_the_updates(self):
        html = self.get_html(self.alice_client, '/lists?view=nonsense')
        self.assertTrue(has(html, 'lists-updates-empty'))


class ListFormTests(ListsWebCase):
    def test_creating_a_list_makes_it_private_and_opens_it(self):
        html = self.get_html(self.alice_client, '/lists/new')
        self.assertIn('for="name"', html)
        self.assertIn('for="description"', html)
        self.assertIn('for="is_public"', html)
        self.assertIn('maxlength="40"', html)
        self.assertIn('maxlength="200"', html)

        response = self.alice_client.post('/lists/new', data={
            'name': '  Reading  ', 'description': 'what I read'})

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            user_list = db.session.scalar(sa.select(UserList))
            self.assertEqual(user_list.name, 'Reading')
            self.assertEqual(user_list.description, 'what I read')
            self.assertFalse(user_list.is_public)
            self.assertEqual(user_list.owner_id, self.alice)
            self.assertEqual(response.headers['Location'],
                             '/l/' + user_list.slug)

    def test_creating_a_public_list(self):
        self.alice_client.post('/lists/new', data={
            'name': 'Open', 'is_public': 'y'})
        with self.app.app_context():
            self.assertTrue(db.session.scalar(sa.select(UserList)).is_public)

    def test_a_list_made_on_the_form_is_among_my_lists(self):
        response = self.alice_client.post('/lists/new', data={
            'name': 'Open', 'is_public': 'y'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.alice_client.get(
            response.headers['Location']).status_code, 200)

        html = self.get_html(self.alice_client, '/lists?view=mine')

        self.assertEqual(len(cards(html, 'list-card')), 1)
        self.assertIn('Open', html)
        self.assertIn('1 of 20 lists', html)

    def test_a_refused_name_shows_the_form_again_with_the_message(self):
        for name in ('', '   ', 'x' * 41):
            response = self.alice_client.post('/lists/new', data={
                'name': name, 'description': 'kept text'})
            self.assertEqual(response.status_code, 400)
            html = response.get_data(as_text=True)
            self.assertTrue(has(html, 'list-form-error'))
            self.assertIn('kept text', html)
        self.assertEqual(self.count(UserList), 0)

    def test_a_too_long_description_is_refused(self):
        response = self.alice_client.post('/lists/new', data={
            'name': 'Fine', 'description': 'd' * 201})
        self.assertEqual(response.status_code, 400)
        self.assertIn('at most 200 characters',
                      response.get_data(as_text=True))
        self.assertEqual(self.count(UserList), 0)

    def test_the_twenty_first_list_is_refused(self):
        for number in range(list_service.LIST_LIMIT):
            self.make_list(self.alice, 'List %d' % number)
        response = self.alice_client.post('/lists/new', data={'name': 'One'})
        self.assertEqual(response.status_code, 409)
        self.assertIn('at most 20 lists', response.get_data(as_text=True))
        self.assertEqual(self.count(UserList), 20)

    def test_editing_a_list_changes_it_and_keeps_the_address(self):
        list_id, slug = self.make_list(self.alice, 'Reading')
        html = self.get_html(self.alice_client, '/lists/%d/edit' % list_id)
        self.assertIn('value="Reading"', html)
        self.assertTrue(has(html, 'list-delete-%d' % list_id))

        response = self.alice_client.post('/lists/%d/edit' % list_id, data={
            'name': 'Renamed', 'description': '', 'is_public': 'y'})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/l/' + slug)
        with self.app.app_context():
            user_list = db.session.get(UserList, list_id)
            self.assertEqual(user_list.name, 'Renamed')
            self.assertIsNone(user_list.description)
            self.assertTrue(user_list.is_public)
            self.assertEqual(user_list.slug, slug)

    def test_an_unchecked_box_makes_a_public_list_private(self):
        list_id, _slug = self.make_list(self.alice, 'Open', True)
        self.alice_client.post('/lists/%d/edit' % list_id,
                               data={'name': 'Open'})
        with self.app.app_context():
            self.assertFalse(db.session.get(UserList, list_id).is_public)

    def test_a_refused_edit_changes_nothing(self):
        list_id, _slug = self.make_list(self.alice, 'Reading')
        response = self.alice_client.post('/lists/%d/edit' % list_id,
                                          data={'name': ''})
        self.assertEqual(response.status_code, 400)
        with self.app.app_context():
            self.assertEqual(db.session.get(UserList, list_id).name,
                             'Reading')

    def test_somebody_elses_list_cannot_be_edited_or_deleted(self):
        list_id, _slug = self.make_list(self.bob, 'Open', True)
        self.assertEqual(self.alice_client.get(
            '/lists/%d/edit' % list_id).status_code, 404)
        self.assertEqual(self.alice_client.post(
            '/lists/%d/edit' % list_id, data={'name': 'Mine'}).status_code,
            404)
        self.assertEqual(self.alice_client.post(
            '/lists/%d/delete' % list_id).status_code, 404)
        with self.app.app_context():
            self.assertEqual(db.session.get(UserList, list_id).name, 'Open')

    def test_deleting_a_list_removes_it_with_its_members_and_follows(self):
        list_id, slug = self.make_list(self.alice, 'Open', True,
                                       [self.carol])
        self.follow_list(self.bob, list_id)

        response = self.alice_client.post('/lists/%d/delete' % list_id)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/lists?view=mine')
        self.assertEqual(self.count(UserList), 0)
        self.assertEqual(self.count(ListMember), 0)
        self.assertEqual(self.count(ListFollow), 0)
        self.get_html(self.alice_client, '/l/' + slug, 404)

    def test_oversize_ids_are_a_404(self):
        for method, tail in (('get', 'edit'), ('post', 'edit'),
                             ('post', 'delete'), ('get', 'members'),
                             ('post', 'follow'), ('post', 'unfollow'),
                             ('post', 'copy'), ('get', 'export'),
                             ('post', 'import'), ('post', 'suggestions'),
                             ('post', 'members/add'),
                             ('post', 'members/%d/remove' % HUGE_ID)):
            response = getattr(self.alice_client, method)(
                '/lists/%d/%s' % (HUGE_ID, tail))
            self.assertEqual(response.status_code, 404, (method, tail))

    def test_a_slug_that_cannot_exist_is_a_404(self):
        for slug in ('NOT-A-SLUG', 'a' * 65, 'under_score', 'unknown-1234'):
            self.get_html(self.alice_client, '/l/' + slug, 404)
            self.get_html(self.alice_client, '/c/' + slug, 404)


class ListPageTests(ListsWebCase):
    def test_a_public_list_page_for_another_user(self):
        self.make_post(self.carol, 'carol writes this')
        list_id, slug = self.make_list(self.bob, 'Friends', True,
                                       [self.carol])

        html = self.get_html(self.alice_client, '/l/' + slug)

        self.assertIn('Friends', html)
        self.assertIn('Public', html)
        self.assertIn('carol writes this', html)
        self.assertTrue(has(html, 'list-member-%d' % self.carol))
        self.assertIn('1 member', html)
        self.assertTrue(has(html, 'list-follow-%d' % list_id))
        self.assertTrue(has(html, 'list-copy-%d' % list_id))
        self.assertTrue(has(html, 'list-report-%d' % list_id))
        self.assertIn('/lists/%d/report' % list_id, html)
        self.assertFalse(has(html, 'list-edit-%d' % list_id))
        self.assertFalse(has(html, 'list-manage-members-%d' % list_id))

    def test_the_owner_sees_the_management_controls_and_no_follow(self):
        list_id, slug = self.make_list(self.alice, 'Mine')
        html = self.get_html(self.alice_client, '/l/' + slug)
        self.assertIn('Private', html)
        self.assertTrue(has(html, 'list-edit-%d' % list_id))
        self.assertTrue(has(html, 'list-manage-members-%d' % list_id))
        self.assertTrue(has(html, 'list-export-%d' % list_id))
        self.assertFalse(has(html, 'list-follow-%d' % list_id))
        self.assertFalse(has(html, 'list-report-%d' % list_id))
        self.assertTrue(has(html, 'list-members-empty'))
        self.assertTrue(has(html, 'list-timeline-empty'))

    def test_a_private_list_is_a_404_to_others_and_to_followers(self):
        list_id, slug = self.make_list(self.bob, 'Secret', True)
        self.follow_list(self.alice, list_id)
        self.get_html(self.alice_client, '/l/' + slug)

        self.set_list(list_id, is_public=False)

        self.get_html(self.alice_client, '/l/' + slug, 404)
        self.get_html(self.carol_client, '/l/' + slug, 404)
        self.get_html(self.bob_client, '/l/' + slug)
        self.assertEqual(self.count(ListFollow, list_id=list_id), 1)

    def test_a_removed_list_is_a_404_to_everyone(self):
        _list_id, slug = self.make_list(self.bob, 'Gone', True)
        self.set_list(_list_id, moderation_status='removed')
        self.get_html(self.bob_client, '/l/' + slug, 404)
        self.get_html(self.alice_client, '/l/' + slug, 404)

    def test_a_list_of_a_blocking_owner_is_a_404(self):
        _list_id, slug = self.make_list(self.bob, 'Open', True)
        self.block(self.bob, self.alice)
        self.get_html(self.alice_client, '/l/' + slug, 404)
        self.get_html(self.carol_client, '/l/' + slug)

    def test_the_timeline_is_paged(self):
        for number in range(3):
            self.make_post(self.carol, 'post number %d' % number)
        _list_id, slug = self.make_list(self.bob, 'Friends', True,
                                        [self.carol])
        first = self.get_html(self.alice_client, '/l/' + slug)
        self.assertIn('post number 2', first)
        self.assertNotIn('post number 0', first)
        self.assertIn('page=2', first)
        second = self.get_html(self.alice_client, '/l/%s?page=2' % slug)
        self.assertIn('post number 0', second)

    def test_following_and_unfollowing(self):
        list_id, slug = self.make_list(self.bob, 'Friends', True)

        response = self.alice_client.post('/lists/%d/follow' % list_id)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/l/' + slug)
        self.assertEqual(self.count(ListFollow, user_id=self.alice), 1)
        html = self.get_html(self.alice_client, '/l/' + slug)
        self.assertTrue(has(html, 'list-unfollow-%d' % list_id))
        self.assertIn('1 follower', html)

        self.alice_client.post('/lists/%d/follow' % list_id)
        self.assertEqual(self.count(ListFollow, user_id=self.alice), 1)

        response = self.alice_client.post('/lists/%d/unfollow' % list_id)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(ListFollow, user_id=self.alice), 0)
        html = self.get_html(self.alice_client, '/l/' + slug)
        self.assertTrue(has(html, 'list-follow-%d' % list_id))

    def test_following_your_own_list_says_so(self):
        list_id, _slug = self.make_list(self.alice, 'Mine', True)
        response = self.alice_client.post('/lists/%d/follow' % list_id,
                                          follow_redirects=True)
        self.assertIn('You cannot follow your own list.',
                      response.get_data(as_text=True))
        self.assertEqual(self.count(ListFollow), 0)

    def test_a_private_list_cannot_be_followed(self):
        list_id, _slug = self.make_list(self.bob, 'Secret')
        self.assertEqual(self.alice_client.post(
            '/lists/%d/follow' % list_id).status_code, 404)
        self.assertEqual(self.count(ListFollow), 0)

    def test_a_follow_can_be_dropped_when_the_list_is_private_now(self):
        list_id, _slug = self.make_list(self.bob, 'Friends', True)
        self.follow_list(self.alice, list_id)
        self.set_list(list_id, is_public=False)

        response = self.alice_client.post('/lists/%d/unfollow' % list_id)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'],
                         '/lists?view=following')
        self.assertEqual(self.count(ListFollow), 0)

    def test_unfollowing_goes_back_to_the_page_named_in_next(self):
        list_id, _slug = self.make_list(self.bob, 'Friends', True)
        self.follow_list(self.alice, list_id)
        response = self.alice_client.post(
            '/lists/%d/unfollow' % list_id,
            data={'next': '/lists?view=following'})
        self.assertEqual(response.headers['Location'],
                         '/lists?view=following')
        self.follow_list(self.alice, list_id)
        response = self.alice_client.post(
            '/lists/%d/unfollow' % list_id,
            data={'next': 'https://evil.example/'})
        with self.app.test_request_context():
            index_url = url_for('main.index')
        self.assertEqual(response.headers['Location'], index_url)

    def test_copying_a_public_list_makes_a_private_one(self):
        list_id, slug = self.make_list(self.bob, 'Friends', True,
                                       [self.carol, self.dana])

        response = self.alice_client.post('/lists/%d/copy' % list_id)

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            copy = db.session.scalar(sa.select(UserList).where(
                UserList.owner_id == self.alice))
            self.assertEqual(copy.name, 'Friends')
            self.assertFalse(copy.is_public)
            self.assertNotEqual(copy.slug, slug)
            self.assertEqual(response.headers['Location'], '/l/' + copy.slug)
            copy_id = copy.id
        self.assertEqual(self.member_ids(copy_id), {self.carol, self.dana})
        self.get_html(self.bob_client, response.headers['Location'], 404)

    def test_copying_a_private_list_is_a_404(self):
        list_id, _slug = self.make_list(self.bob, 'Secret')
        self.assertEqual(self.alice_client.post(
            '/lists/%d/copy' % list_id).status_code, 404)
        self.assertEqual(self.count(UserList, owner_id=self.alice), 0)

    def test_copying_with_all_lists_in_use_says_so(self):
        for number in range(list_service.LIST_LIMIT):
            self.make_list(self.alice, 'List %d' % number)
        list_id, _slug = self.make_list(self.bob, 'Friends', True)
        response = self.alice_client.post('/lists/%d/copy' % list_id,
                                          follow_redirects=True)
        self.assertIn('at most 20 lists', response.get_data(as_text=True))
        self.assertEqual(self.count(UserList, owner_id=self.alice), 20)


class MembersTests(ListsWebCase):
    def test_only_the_owner_manages_the_members(self):
        list_id, _slug = self.make_list(self.alice, 'Mine', True)
        url = '/lists/%d/members' % list_id
        self.get_html(self.bob_client, url, 404)
        self.assertEqual(self.bob_client.post(
            url + '/add', data={'username': 'carol'}).status_code, 404)
        html = self.get_html(self.alice_client, url)
        self.assertTrue(has(html, 'members-empty'))
        self.assertIn('for="username"', html)

    def test_adding_by_handle(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        for handle in ('bob', '@carol', '  dana  '):
            response = self.alice_client.post(
                '/lists/%d/members/add' % list_id, data={'username': handle})
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.member_ids(list_id),
                         {self.bob, self.carol, self.dana})
        html = self.get_html(self.alice_client,
                             '/lists/%d/members' % list_id)
        self.assertEqual(len(cards(html, 'member')), 2)
        self.assertEqual(len(cards(html, 'member-remove')), 2)
        self.assertIn('3 of 500 accounts', html)

    def test_adding_says_what_happened(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        url = '/lists/%d/members/add' % list_id
        added = self.alice_client.post(url, data={'username': 'bob'},
                                       follow_redirects=True)
        self.assertIn('bob was added to the list.',
                      added.get_data(as_text=True))
        again = self.alice_client.post(url, data={'username': 'bob'},
                                       follow_redirects=True)
        self.assertIn('bob is on the list already.',
                      again.get_data(as_text=True))
        unknown = self.alice_client.post(url, data={'username': 'nobody'},
                                         follow_redirects=True)
        self.assertIn('This account does not exist.',
                      unknown.get_data(as_text=True))
        blank = self.alice_client.post(url, data={'username': ''},
                                       follow_redirects=True)
        self.assertIn('This account does not exist.',
                      blank.get_data(as_text=True))
        self.assertEqual(self.member_ids(list_id), {self.bob})

    def test_an_account_in_a_block_cannot_be_added(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        self.block(self.carol, self.alice)
        response = self.alice_client.post(
            '/lists/%d/members/add' % list_id, data={'username': 'carol'},
            follow_redirects=True)
        self.assertIn("This account can't be added to your list.",
                      plain(response))
        self.assertEqual(self.member_ids(list_id), set())

    def test_removing_a_member(self):
        list_id, _slug = self.make_list(self.alice, 'Mine', False,
                                        [self.bob, self.carol])
        response = self.alice_client.post(
            '/lists/%d/members/%d/remove' % (list_id, self.bob))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.member_ids(list_id), {self.carol})
        again = self.alice_client.post(
            '/lists/%d/members/%d/remove' % (list_id, self.bob),
            follow_redirects=True)
        self.assertIn('This account is not on the list.',
                      again.get_data(as_text=True))

    def test_the_members_are_paged(self):
        list_id, _slug = self.make_list(self.alice, 'Mine', False,
                                        [self.bob, self.carol, self.dana])
        first = self.get_html(self.alice_client,
                              '/lists/%d/members' % list_id)
        self.assertEqual(len(cards(first, 'member')), 2)
        self.assertIn('page=2', first)
        second = self.get_html(self.alice_client,
                               '/lists/%d/members?page=2' % list_id)
        self.assertEqual(len(cards(second, 'member')), 1)

    def test_without_a_key_the_suggestions_are_popular_with_members(self):
        with self.app.app_context():
            carol = db.session.get(User, self.carol)
            carol.follow(db.session.get(User, self.dana))
            db.session.commit()
        list_id, _slug = self.make_list(self.alice, 'Mine', False,
                                        [self.carol])
        url = '/lists/%d/members' % list_id

        html = self.get_html(self.alice_client, url)

        self.assertIn('Popular with members', html)
        self.assertTrue(has(html, 'suggestion-%d' % self.dana))
        self.assertTrue(has(html, 'suggestion-add-%d' % self.dana))
        self.assertTrue(has(html, 'suggestions-unavailable'))
        self.assertTrue(has(html, 'suggest-accounts'))

        response = self.alice_client.post('/lists/%d/suggestions' % list_id)

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('Popular with members', html)
        self.assertIn('Suggestions from the assistant are unavailable',
                      html)
        self.assertTrue(has(html, 'suggestion-%d' % self.dana))
        self.assertEqual(self.member_ids(list_id), {self.carol})

    def test_a_suggestion_is_added_by_hand(self):
        with self.app.app_context():
            carol = db.session.get(User, self.carol)
            carol.follow(db.session.get(User, self.dana))
            db.session.commit()
        list_id, _slug = self.make_list(self.alice, 'Mine', False,
                                        [self.carol])
        self.alice_client.post('/lists/%d/members/add' % list_id,
                               data={'username': 'dana'})
        self.assertEqual(self.member_ids(list_id), {self.carol, self.dana})
        html = self.get_html(self.alice_client,
                             '/lists/%d/members' % list_id)
        self.assertFalse(has(html, 'suggestion-%d' % self.dana))
        self.assertTrue(has(html, 'suggestions-empty'))

    def test_suggestions_are_for_the_owner(self):
        list_id, _slug = self.make_list(self.alice, 'Mine', True)
        self.assertEqual(self.bob_client.post(
            '/lists/%d/suggestions' % list_id).status_code, 404)


class ImportExportTests(ListsWebCase):
    def test_a_pasted_import_adds_and_lists_the_rejects_by_line(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        self.block(self.carol, self.alice)

        response = self.alice_client.post(
            '/lists/%d/import' % list_id,
            data={'csv': 'bob\nnobody\n\n@carol\nbob\n'})

        self.assertEqual(response.status_code, 200)
        html = plain(response)
        self.assertEqual(self.member_ids(list_id), {self.bob})
        self.assertTrue(has(html, 'import-summary'))
        self.assertIn('Added 1, already on the list 1, not added 2.', html)
        self.assertTrue(has(html, 'import-rejects'))
        self.assertTrue(has(html, 'import-reject-2'))
        self.assertTrue(has(html, 'import-reject-4'))
        self.assertIn('No account has this handle.', html)
        self.assertIn("This account can't be added to your list.", html)
        self.assertFalse(has(html, 'import-reject-1'))

    def test_an_uploaded_file_is_imported(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        response = self.alice_client.post(
            '/lists/%d/import' % list_id,
            data={'file': (io.BytesIO(b'bob\ncarol\n'), 'handles.csv')},
            content_type='multipart/form-data')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.member_ids(list_id), {self.bob, self.carol})
        self.assertNotIn('import-rejects', response.get_data(as_text=True))

    def test_an_empty_import_asks_for_a_file_or_handles(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        response = self.alice_client.post(
            '/lists/%d/import' % list_id, data={'csv': '  \n '},
            follow_redirects=True)
        self.assertIn('Choose a CSV file or paste the handles to import.',
                      response.get_data(as_text=True))
        self.assertEqual(self.member_ids(list_id), set())

    def test_too_many_handles_add_nothing(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        response = self.alice_client.post(
            '/lists/%d/import' % list_id,
            data={'csv': 'bob\n' * 501}, follow_redirects=True)
        self.assertIn('at most 500 handles',
                      response.get_data(as_text=True))
        self.assertEqual(self.member_ids(list_id), set())

    def test_a_control_character_is_refused(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        response = self.alice_client.post(
            '/lists/%d/import' % list_id, data={'csv': 'bob\x07\n'},
            follow_redirects=True)
        self.assertIn('control character', response.get_data(as_text=True))
        self.assertEqual(self.member_ids(list_id), set())

    def test_a_request_over_the_size_limit_says_so_on_the_members_page(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        response = self.alice_client.post(
            '/lists/%d/import' % list_id,
            data={'file': (io.BytesIO(b'bob\n' * 1024), 'handles.csv')},
            content_type='multipart/form-data')
        self.assertGreater(response.request.content_length, 2048)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/lists/%d/members' % list_id))
        page = self.alice_client.get(response.headers['Location'])
        self.assertEqual(page.status_code, 200)
        self.assertIn('That file is too large.', plain(page))
        self.assertTrue(has(plain(page), 'import-form'))
        self.assertEqual(self.member_ids(list_id), set())

    def test_a_file_over_the_character_limit_is_refused_by_the_import(self):
        list_id, _slug = self.make_list(self.alice, 'Mine')
        data = b'a' * (csvio.CSV_MAX_CHARS + 1)
        self.assertLess(len(data), self.app.config['MAX_CONTENT_LENGTH'])
        response = self.alice_client.post(
            '/lists/%d/import' % list_id,
            data={'file': (io.BytesIO(data), 'handles.csv')},
            content_type='multipart/form-data', follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('That file is too large.', plain(response))
        self.assertEqual(self.member_ids(list_id), set())

    def test_only_the_owner_imports_and_exports(self):
        list_id, _slug = self.make_list(self.alice, 'Mine', True, [self.bob])
        self.assertEqual(self.carol_client.post(
            '/lists/%d/import' % list_id, data={'csv': 'dana'}).status_code,
            404)
        self.assertEqual(self.carol_client.get(
            '/lists/%d/export' % list_id).status_code, 404)
        self.assertEqual(self.member_ids(list_id), {self.bob})

    def test_the_export_is_a_csv_attachment_of_the_handles(self):
        list_id, slug = self.make_list(self.alice, 'Mine', False,
                                       [self.bob, self.carol])
        response = self.alice_client.get('/lists/%d/export' % list_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertIn('attachment; filename="%s.csv"' % slug,
                      response.headers['Content-Disposition'])
        self.assertEqual(response.get_data(as_text=True), 'bob\ncarol\n')


class CollectionFormTests(ListsWebCase):
    def test_creating_a_collection_with_a_cover_gif(self):
        html = self.get_html(self.alice_client, '/collections/new')
        self.assertIn('for="name"', html)
        self.assertIn('for="is_public"', html)
        self.assertIn('id="gif_url"', html)
        self.assertTrue(has(html, 'gif-picker'))
        self.assertIn('maxlength="60"', html)

        response = self.alice_client.post('/collections/new', data={
            'name': 'Best reads', 'description': 'a few', 'gif_url': GIF,
            'is_public': 'y'})

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            collection = db.session.scalar(sa.select(Collection))
            self.assertEqual(collection.cover_gif_url, GIF)
            self.assertTrue(collection.is_public)
            self.assertEqual(collection.owner_id, self.alice)
            self.assertEqual(response.headers['Location'],
                             '/c/' + collection.slug)

    def test_a_collection_without_a_cover_is_private(self):
        self.alice_client.post('/collections/new', data={
            'name': 'Plain', 'gif_url': ''})
        with self.app.app_context():
            collection = db.session.scalar(sa.select(Collection))
            self.assertIsNone(collection.cover_gif_url)
            self.assertFalse(collection.is_public)

    def test_a_cover_that_is_not_from_the_picker_is_refused(self):
        response = self.alice_client.post('/collections/new', data={
            'name': 'Bad', 'gif_url': 'https://example.com/x.gif'})
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertTrue(has(html, 'collection-form-error'))
        self.assertIn('must be a GIF from our picker', html)
        self.assertEqual(self.count(Collection), 0)

    def test_a_refused_cover_is_not_shown_again_as_the_chosen_gif(self):
        bad = 'https://example.com/x.gif'
        response = self.alice_client.post('/collections/new', data={
            'name': 'Bad', 'gif_url': bad})
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertNotIn(bad, html)
        self.assertIn('id="gif_url"', html)
        collection_id, _slug = self.make_collection(self.alice, 'Saved')
        response = self.alice_client.post(
            '/collections/%d/edit' % collection_id,
            data={'name': 'Renamed', 'gif_url': bad})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(bad, response.get_data(as_text=True))

    def test_a_refused_name_keeps_the_cover_the_picker_chose(self):
        response = self.alice_client.post('/collections/new', data={
            'name': '', 'gif_url': GIF})
        self.assertEqual(response.status_code, 400)
        self.assertIn(GIF, response.get_data(as_text=True))

    def test_a_refused_name(self):
        for name in ('', 'x' * 61):
            response = self.alice_client.post('/collections/new',
                                              data={'name': name})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.count(Collection), 0)

    def test_the_fifty_first_collection_is_refused(self):
        for number in range(collection_service.COLLECTION_LIMIT):
            self.make_collection(self.alice, 'Set %d' % number)
        response = self.alice_client.post('/collections/new',
                                          data={'name': 'One'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.count(Collection), 50)

    def test_editing_shows_and_clears_the_cover(self):
        collection_id, slug = self.make_collection(self.alice, 'Saved')
        self.set_collection(collection_id, cover_gif_url=GIF)
        html = self.get_html(self.alice_client,
                             '/collections/%d/edit' % collection_id)
        self.assertIn('value="%s"' % GIF, html)

        response = self.alice_client.post(
            '/collections/%d/edit' % collection_id,
            data={'name': 'Renamed', 'gif_url': '', 'is_public': 'y'})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/c/' + slug)
        with self.app.app_context():
            collection = db.session.get(Collection, collection_id)
            self.assertEqual(collection.name, 'Renamed')
            self.assertIsNone(collection.cover_gif_url)
            self.assertTrue(collection.is_public)

    def test_somebody_elses_collection_cannot_be_edited_or_deleted(self):
        collection_id, _slug = self.make_collection(self.bob, 'Open', True)
        self.assertEqual(self.alice_client.get(
            '/collections/%d/edit' % collection_id).status_code, 404)
        self.assertEqual(self.alice_client.post(
            '/collections/%d/edit' % collection_id,
            data={'name': 'Mine'}).status_code, 404)
        self.assertEqual(self.alice_client.post(
            '/collections/%d/delete' % collection_id).status_code, 404)
        self.assertEqual(self.count(Collection), 1)

    def test_deleting_a_collection(self):
        post_id = self.make_post(self.dana, 'kept post')
        collection_id, slug = self.make_collection(
            self.alice, 'Saved', True, [post_id])
        self.follow_collection(self.bob, collection_id)

        response = self.alice_client.post(
            '/collections/%d/delete' % collection_id)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(Collection), 0)
        self.assertEqual(self.count(CollectionItem), 0)
        self.assertEqual(self.count(CollectionFollow), 0)
        self.assertEqual(self.count(Post), 1)
        self.get_html(self.alice_client, '/c/' + slug, 404)

    def test_oversize_ids_are_a_404(self):
        for method, tail in (('get', 'edit'), ('post', 'edit'),
                             ('post', 'delete'), ('post', 'follow'),
                             ('post', 'unfollow'), ('get', 'export'),
                             ('post', 'posts/add'),
                             ('post', 'posts/%d/remove' % HUGE_ID),
                             ('post', 'posts/%d/move' % HUGE_ID)):
            response = getattr(self.alice_client, method)(
                '/collections/%d/%s' % (HUGE_ID, tail))
            self.assertEqual(response.status_code, 404, (method, tail))
        response = self.alice_client.put(
            '/collections/%d/order' % HUGE_ID, json={'post_ids': []})
        self.assertEqual(response.status_code, 404)


class CollectionPageTests(ListsWebCase):
    def test_a_public_collection_for_another_user(self):
        post_id = self.make_post(self.dana, 'dana wrote this')
        collection_id, slug = self.make_collection(
            self.bob, 'Best reads', True, [post_id])

        html = self.get_html(self.alice_client, '/c/' + slug)

        self.assertIn('Best reads', html)
        self.assertIn('dana wrote this', html)
        self.assertIn('1 post', html)
        self.assertTrue(has(html, 'collection-follow-%d' % collection_id))
        self.assertTrue(has(html, 'collection-report-%d' % collection_id))
        self.assertIn('/collections/%d/report' % collection_id, html)
        self.assertFalse(has(html, 'collection-edit-%d' % collection_id))
        self.assertNotIn('Move up', html)
        self.assertNotIn('collection_order.js', html)

    def test_a_private_collection_is_a_404_to_others_and_followers(self):
        collection_id, slug = self.make_collection(self.bob, 'Secret', True)
        self.follow_collection(self.alice, collection_id)
        self.get_html(self.alice_client, '/c/' + slug)

        self.set_collection(collection_id, is_public=False)

        self.get_html(self.alice_client, '/c/' + slug, 404)
        self.get_html(self.carol_client, '/c/' + slug, 404)
        self.get_html(self.bob_client, '/c/' + slug)

    def test_a_removed_collection_is_a_404_to_everyone(self):
        collection_id, slug = self.make_collection(self.bob, 'Gone', True)
        self.set_collection(collection_id, moderation_status='removed')
        self.get_html(self.bob_client, '/c/' + slug, 404)
        self.get_html(self.alice_client, '/c/' + slug, 404)

    def test_a_hidden_post_is_post_unavailable_and_never_its_text(self):
        shown = self.make_post(self.dana, 'visible text')
        hidden = self.make_post(self.dana, 'secret text')
        collection_id, slug = self.make_collection(
            self.bob, 'Mixed', True, [shown, hidden])
        self.hide_post(hidden)
        hidden_item = self.item_id(collection_id, hidden)

        html = self.get_html(self.alice_client, '/c/' + slug)

        self.assertIn('visible text', html)
        self.assertIn('Post unavailable', html)
        self.assertNotIn('secret text', html)
        self.assertTrue(has(html, 'collection-unavailable-%d' % hidden_item))
        self.assertNotIn('/post/%d' % hidden, html)
        self.assertNotIn('post%d"' % hidden, html)

        owner_html = self.get_html(self.bob_client, '/c/' + slug)
        self.assertIn('Post unavailable', owner_html)
        self.assertNotIn('secret text', owner_html)
        self.assertTrue(has(owner_html, 'collection-remove-%d' % hidden_item))

    def test_a_post_of_a_blocked_author_is_post_unavailable(self):
        post_id = self.make_post(self.dana, 'blocked text')
        _collection_id, slug = self.make_collection(
            self.bob, 'Mixed', True, [post_id])
        self.block(self.alice, self.dana)
        html = self.get_html(self.alice_client, '/c/' + slug)
        self.assertIn('Post unavailable', html)
        self.assertNotIn('blocked text', html)

    def test_following_and_unfollowing(self):
        collection_id, slug = self.make_collection(self.bob, 'Open', True)

        response = self.alice_client.post(
            '/collections/%d/follow' % collection_id)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/c/' + slug)
        self.assertEqual(self.count(CollectionFollow), 1)
        html = self.get_html(self.alice_client, '/c/' + slug)
        self.assertTrue(has(html, 'collection-unfollow-%d' % collection_id))
        self.assertIn('1 follower', html)

        self.alice_client.post('/collections/%d/unfollow' % collection_id)
        self.assertEqual(self.count(CollectionFollow), 0)

    def test_following_your_own_or_a_private_collection(self):
        own_id, _slug = self.make_collection(self.alice, 'Mine', True)
        response = self.alice_client.post(
            '/collections/%d/follow' % own_id, follow_redirects=True)
        self.assertIn('You cannot follow your own collection.',
                      response.get_data(as_text=True))
        private_id, _slug = self.make_collection(self.bob, 'Secret')
        self.assertEqual(self.alice_client.post(
            '/collections/%d/follow' % private_id).status_code, 404)
        self.assertEqual(self.count(CollectionFollow), 0)

    def test_the_owner_sees_the_controls_keyed_to_each_row(self):
        first = self.make_post(self.dana, 'first text')
        second = self.make_post(self.dana, 'second text')
        collection_id, slug = self.make_collection(
            self.alice, 'Saved', False, [first, second])
        first_item = self.item_id(collection_id, first)
        second_item = self.item_id(collection_id, second)

        html = self.get_html(self.alice_client, '/c/' + slug)

        self.assertEqual(cards(html, 'collection-item'),
                         [str(first_item), str(second_item)])
        self.assertTrue(has(html, 'collection-move-down-%d' % first_item))
        self.assertTrue(has(html, 'collection-remove-%d' % second_item))
        up_first = re.search(
            r'<button[^>]*data-testid="collection-move-up-%d"[^>]*>'
            % first_item, html).group(0)
        down_second = re.search(
            r'<button[^>]*data-testid="collection-move-down-%d"[^>]*>'
            % second_item, html).group(0)
        up_second = re.search(
            r'<button[^>]*data-testid="collection-move-up-%d"[^>]*>'
            % second_item, html).group(0)
        self.assertIn('disabled', up_first)
        self.assertIn('disabled', down_second)
        self.assertNotIn('disabled', up_second)
        self.assertIn('data-order-url="/collections/%d/order"'
                      % collection_id, html)
        self.assertEqual(all_ids_of(html), [first, second])
        self.assertIn('collection_order.js', html)
        self.assertIn('data-post-id="%d"' % first, html)
        self.assertFalse(has(html, 'collection-follow-%d' % collection_id))
        self.assertFalse(has(html, 'collection-report-%d' % collection_id))

    def test_the_empty_collection_says_what_to_do(self):
        _collection_id, slug = self.make_collection(self.alice, 'Saved')
        html = self.get_html(self.alice_client, '/c/' + slug)
        self.assertTrue(has(html, 'collection-empty'))
        self.assertTrue(has(html, 'collection-add-post-empty'))

    def test_the_posts_are_paged_in_the_manual_order(self):
        post_ids = [self.make_post(self.dana, 'row text %d' % number)
                    for number in range(3)]
        collection_id, slug = self.make_collection(
            self.alice, 'Saved', False, post_ids)
        first = self.get_html(self.alice_client, '/c/' + slug)
        self.assertIn('row text 0', first)
        self.assertIn('row text 1', first)
        self.assertNotIn('row text 2', first)
        second = self.get_html(self.alice_client, '/c/%s?page=2' % slug)
        self.assertIn('row text 2', second)
        self.assertIn('data-offset="2"', second)
        self.assertEqual(all_ids_of(second), post_ids)
        self.assertEqual(self.order_of(collection_id), post_ids)

    def test_adding_a_saved_post(self):
        post_id = self.make_post(self.dana, 'saved text')
        collection_id, slug = self.make_collection(self.alice, 'Saved')
        self.save_post(self.alice, post_id)

        html = self.get_html(self.alice_client, '/c/' + slug)
        self.assertTrue(has(html, 'collection-add-post-select'))
        self.assertIn('value="%d"' % post_id, html)
        self.assertIn('dana: saved text', html)

        response = self.alice_client.post(
            '/collections/%d/posts/add' % collection_id,
            data={'post_id': str(post_id)})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.order_of(collection_id), [post_id])
        html = self.get_html(self.alice_client, '/c/' + slug)
        self.assertIn('saved text', html)
        self.assertFalse(has(html, 'collection-add-post-select'))

    def test_the_owner_buttons_name_the_post_they_act_on(self):
        first = self.make_post(self.dana, 'row text 0')
        second = self.make_post(self.bob, 'row text 1')
        collection_id, slug = self.make_collection(
            self.alice, 'Saved', False, [first, second])

        html = self.get_html(self.alice_client, '/c/' + slug)

        item = self.item_id(collection_id, first)
        for action, label in (
                ('move-up', 'Move up: post %d by dana'),
                ('move-down', 'Move down: post %d by dana'),
                ('remove', 'Take out of collection: post %d by dana')):
            self.assertIn(
                'aria-label="%s"' % (label % first),
                opening_tag(html, 'collection-%s-%d' % (action, item)),
                action)

        self.hide_post(second)
        html = self.get_html(self.alice_client, '/c/' + slug)
        item = self.item_id(collection_id, second)
        tag = opening_tag(html, 'collection-remove-%d' % item)
        self.assertIn('aria-label="Take out of collection: post %d"' % second,
                      tag)

    def count_statements(self, url):
        statements = []

        def record(conn, cursor, statement, parameters, context, many):
            statements.append(statement)

        with self.app.app_context():
            engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            self.assertEqual(self.alice_client.get(url).status_code, 200)
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        return len(statements)

    def test_the_saved_posts_to_add_cost_the_same_whoever_wrote_them(self):
        _collection_id, slug = self.make_collection(self.alice, 'Saved')
        self.save_post(self.alice, self.make_post(self.bob, 'one'))
        url = '/c/' + slug
        self.get_html(self.alice_client, url)
        with_one = self.count_statements(url)
        for author in (self.carol, self.dana, self.alice):
            self.save_post(self.alice, self.make_post(author, 'another'))

        html = self.get_html(self.alice_client, url)

        select = re.search(
            r'<select[^>]*data-testid="collection-add-post-select".*?'
            r'</select>', html, re.S).group(0)
        self.assertEqual(select.count('<option'), 4)
        self.assertEqual(self.count_statements(url), with_one)

    def test_a_post_that_is_not_saved_cannot_be_added(self):
        post_id = self.make_post(self.dana, 'not saved')
        collection_id, _slug = self.make_collection(self.alice, 'Saved')
        response = self.alice_client.post(
            '/collections/%d/posts/add' % collection_id,
            data={'post_id': str(post_id)}, follow_redirects=True)
        self.assertIn('Save the post first.', response.get_data(as_text=True))
        self.assertEqual(self.order_of(collection_id), [])

    def test_a_bad_post_choice_is_said(self):
        collection_id, _slug = self.make_collection(self.alice, 'Saved')
        said = (('', 'Choose one of your saved posts.'),
                ('abc', 'Choose one of your saved posts.'),
                (str(HUGE_ID), 'This post does not exist.'),
                ('0', 'This post does not exist.'))
        for value, message in said:
            response = self.alice_client.post(
                '/collections/%d/posts/add' % collection_id,
                data={'post_id': value}, follow_redirects=True)
            self.assertEqual(response.status_code, 200, value)
            self.assertIn(message, plain(response), value)
        self.assertEqual(self.order_of(collection_id), [])

    def lock_post(self, post_id, creator_id):
        """Limit the post to a tier of `creator_id` that nobody holds."""
        with self.app.app_context():
            tier = Tier(creator_id=creator_id, name='Gold', price_cents=500)
            db.session.add(tier)
            db.session.flush()
            db.session.get(Post, post_id).required_tier_id = tier.id
            db.session.commit()

    def test_a_cancelled_drag_puts_the_order_back_instead_of_saving_it(self):
        script = self.alice_client.get(
            '/static/collection_order.js').get_data(as_text=True)
        dragend = re.search(
            r"addEventListener\('dragend'.*?\n  \}\);", script, re.S).group(0)
        self.assertIn("event.dataTransfer.dropEffect === 'none'", dragend)
        self.assertLess(dragend.index('restore()'), dragend.index('save()'))

    def test_a_locked_row_says_to_subscribe_without_its_text(self):
        locked = self.make_post(self.dana, 'secret words')
        open_post = self.make_post(self.dana, 'open words')
        collection_id, slug = self.make_collection(
            self.alice, 'Saved', False, [locked, open_post])
        self.lock_post(locked, self.dana)

        html = self.get_html(self.alice_client, '/c/' + slug)

        self.assertTrue(has(html, 'collection-item-%d'
                            % self.item_id(collection_id, locked)))
        self.assertEqual(html.count('Subscribe to see this post'), 1)
        self.assertNotIn('secret words', html)
        self.assertIn('open words', html)

    def test_locked_saved_posts_do_not_use_up_the_choices(self):
        readable = self.make_post(self.bob, 'readable words')
        self.save_post(self.alice, readable)
        for number in range(3):
            locked = self.make_post(self.dana, 'locked %d' % number)
            self.save_post(self.alice, locked)
            self.lock_post(locked, self.dana)
        _collection_id, slug = self.make_collection(self.alice, 'Saved')

        with mock.patch('app.main.collection_routes.SAVED_CHOICES', 2):
            html = self.get_html(self.alice_client, '/c/' + slug)

        select = re.search(
            r'<select[^>]*data-testid="collection-add-post-select".*?'
            r'</select>', html, re.S).group(0)
        self.assertEqual(select.count('<option'), 1)
        self.assertIn('value="%d"' % readable, select)

    def test_only_the_owner_adds_removes_and_moves(self):
        post_id = self.make_post(self.dana, 'some text')
        collection_id, _slug = self.make_collection(
            self.bob, 'Open', True, [post_id])
        base = '/collections/%d/posts' % collection_id
        self.assertEqual(self.alice_client.post(
            base + '/add', data={'post_id': str(post_id)}).status_code, 404)
        self.assertEqual(self.alice_client.post(
            '%s/%d/remove' % (base, post_id)).status_code, 404)
        self.assertEqual(self.alice_client.post(
            '%s/%d/move' % (base, post_id),
            data={'direction': 'down'}).status_code, 404)
        self.assertEqual(self.order_of(collection_id), [post_id])

    def test_taking_a_post_out_closes_the_gap(self):
        posts = [self.make_post(self.dana, 'text %d' % number)
                 for number in range(3)]
        collection_id, _slug = self.make_collection(
            self.alice, 'Saved', False, posts)

        response = self.alice_client.post(
            '/collections/%d/posts/%d/remove' % (collection_id, posts[1]),
            data={'next': '/c/somewhere'})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/c/somewhere')
        self.assertEqual(self.order_of(collection_id), [posts[0], posts[2]])
        again = self.alice_client.post(
            '/collections/%d/posts/%d/remove' % (collection_id, posts[1]),
            follow_redirects=True)
        self.assertIn('This post is not in the collection.',
                      again.get_data(as_text=True))

    def test_an_unavailable_post_can_still_be_taken_out(self):
        post_id = self.make_post(self.dana, 'soon hidden')
        collection_id, _slug = self.make_collection(
            self.alice, 'Saved', False, [post_id])
        self.hide_post(post_id)
        self.alice_client.post(
            '/collections/%d/posts/%d/remove' % (collection_id, post_id))
        self.assertEqual(self.order_of(collection_id), [])

    def test_the_move_buttons_swap_neighbours(self):
        posts = [self.make_post(self.dana, 'text %d' % number)
                 for number in range(3)]
        collection_id, _slug = self.make_collection(
            self.alice, 'Saved', False, posts)
        base = '/collections/%d/posts/' % collection_id

        response = self.alice_client.post(
            '%s%d/move' % (base, posts[0]), data={'direction': 'down'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.order_of(collection_id),
                         [posts[1], posts[0], posts[2]])

        self.alice_client.post('%s%d/move' % (base, posts[2]),
                               data={'direction': 'up'})
        self.assertEqual(self.order_of(collection_id),
                         [posts[1], posts[2], posts[0]])

        self.alice_client.post('%s%d/move' % (base, posts[1]),
                               data={'direction': 'up'})
        self.alice_client.post('%s%d/move' % (base, posts[0]),
                               data={'direction': 'down'})
        self.assertEqual(self.order_of(collection_id),
                         [posts[1], posts[2], posts[0]])

    def test_a_move_with_no_direction_or_an_unknown_post_is_refused(self):
        post_id = self.make_post(self.dana, 'text')
        other = self.make_post(self.dana, 'other')
        collection_id, _slug = self.make_collection(
            self.alice, 'Saved', False, [post_id])
        base = '/collections/%d/posts/' % collection_id
        self.assertEqual(self.alice_client.post(
            '%s%d/move' % (base, post_id),
            data={'direction': 'sideways'}).status_code, 400)
        self.assertEqual(self.alice_client.post(
            '%s%d/move' % (base, post_id)).status_code, 400)
        self.assertEqual(self.alice_client.post(
            '%s%d/move' % (base, other),
            data={'direction': 'up'}).status_code, 404)

    def test_the_export_is_the_post_links_in_order(self):
        posts = [self.make_post(self.dana, 'text %d' % number)
                 for number in range(2)]
        collection_id, slug = self.make_collection(
            self.alice, 'Saved', False, posts)
        self.alice_client.post(
            '/collections/%d/posts/%d/move' % (collection_id, posts[0]),
            data={'direction': 'down'})
        response = self.alice_client.get(
            '/collections/%d/export' % collection_id)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertIn('attachment; filename="%s.csv"' % slug,
                      response.headers['Content-Disposition'])
        self.assertEqual(response.get_data(as_text=True),
                         '/post/%d\n/post/%d\n' % (posts[1], posts[0]))
        self.assertEqual(self.bob_client.get(
            '/collections/%d/export' % collection_id).status_code, 404)

    def test_the_hub_shows_the_cover_of_a_collection(self):
        collection_id, _slug = self.make_collection(self.alice, 'Saved')
        self.set_collection(collection_id, cover_gif_url=GIF)
        html = self.get_html(self.alice_client, '/lists?view=mine')
        self.assertTrue(has(html, 'collection-cover-%d' % collection_id))
        self.assertIn(GIF, html)


class CsrfTests(ListsWebCase):
    config = CsrfConfig
    EXPIRED = 'The form has expired. Reload the page and try again.'

    def setUp(self):
        super().setUp()
        self.open_list, self.open_slug = self.make_list(
            self.bob, 'Open', True)
        self.open_collection, self.open_collection_slug = \
            self.make_collection(self.bob, 'Shelf', True)
        self.my_list, self.my_slug = self.make_list(
            self.alice, 'Mine', False, [self.bob])
        self.posts = [self.make_post(self.dana, 'text %d' % number)
                      for number in range(2)]
        self.my_collection, self.my_collection_slug = self.make_collection(
            self.alice, 'Saved', False, self.posts)

    def submit(self, page_url, action, **data):
        """Post to `action` with the token of its form on `page_url`."""
        html = self.get_html(self.alice_client, page_url)
        data['csrf_token'] = token_of(form_of(html, action))
        return self.alice_client.post(action, data=data)

    def test_a_post_without_the_token_is_refused_and_changes_nothing(self):
        my_list, my_collection = self.my_list, self.my_collection
        first = self.posts[0]
        cases = (
            ('follow a list', '/lists/%d/follow' % self.open_list, {}),
            ('follow a collection',
             '/collections/%d/follow' % self.open_collection, {}),
            ('delete a list', '/lists/%d/delete' % my_list, {}),
            ('delete a collection', '/collections/%d/delete' % my_collection,
             {}),
            ('remove a member',
             '/lists/%d/members/%d/remove' % (my_list, self.bob), {}),
            ('take a post out',
             '/collections/%d/posts/%d/remove' % (my_collection, first), {}),
            ('import', '/lists/%d/import' % my_list, {'csv': 'carol'}),
            ('move a post',
             '/collections/%d/posts/%d/move' % (my_collection, first),
             {'direction': 'down'}))
        for name, url, data in cases:
            with self.subTest(name):
                response = self.alice_client.post(url, data=data)
                self.assertEqual(response.status_code, 400)
                self.assertIn(self.EXPIRED, plain(response))
                self.assertTrue(has(plain(response), 'csrf-error'))
        self.assertEqual(self.count(ListFollow, list_id=self.open_list), 0)
        self.assertEqual(self.count(
            CollectionFollow, collection_id=self.open_collection), 0)
        self.assertEqual(self.count(UserList, id=my_list), 1)
        self.assertEqual(self.count(Collection, id=my_collection), 1)
        self.assertEqual(self.member_ids(my_list), {self.bob})
        self.assertEqual(self.order_of(my_collection), self.posts)

    def test_the_token_a_page_carries_is_accepted(self):
        response = self.submit('/l/' + self.open_slug,
                               '/lists/%d/follow' % self.open_list)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(ListFollow, list_id=self.open_list), 1)

        response = self.submit(
            '/c/' + self.open_collection_slug,
            '/collections/%d/follow' % self.open_collection)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(
            CollectionFollow, collection_id=self.open_collection), 1)

        response = self.submit(
            '/lists/%d/members' % self.my_list,
            '/lists/%d/import' % self.my_list, csv='carol')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.member_ids(self.my_list),
                         {self.bob, self.carol})

        response = self.submit(
            '/lists/%d/members' % self.my_list,
            '/lists/%d/members/%d/remove' % (self.my_list, self.bob))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.member_ids(self.my_list), {self.carol})

        first, second = self.posts
        response = self.submit(
            '/c/' + self.my_collection_slug,
            '/collections/%d/posts/%d/move' % (self.my_collection, first),
            direction='down')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.order_of(self.my_collection), [second, first])

        response = self.submit(
            '/collections/%d/edit' % self.my_collection,
            '/collections/%d/delete' % self.my_collection)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(Collection, id=self.my_collection), 0)

        response = self.submit(
            '/lists/%d/edit' % self.my_list,
            '/lists/%d/delete' % self.my_list)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(UserList, id=self.my_list), 0)

    def test_a_form_whose_token_was_refused_says_the_form_expired(self):
        for url, kind in (
                ('/lists/new', 'list'),
                ('/lists/%d/edit' % self.my_list, 'list'),
                ('/collections/new', 'collection'),
                ('/collections/%d/edit' % self.my_collection, 'collection')):
            with self.subTest(url):
                response = self.alice_client.post(
                    url, data={'name': 'Changed'})
                self.assertEqual(response.status_code, 400)
                html = plain(response)
                self.assertIn(self.EXPIRED, html)
                self.assertTrue(has(html, 'csrf-error'))
                page = self.get_html(self.alice_client, url)
                self.assertTrue(has(page, kind + '-form'))
        self.assertEqual(self.count(UserList, name='Changed'), 0)
        self.assertEqual(self.count(Collection, name='Changed'), 0)
        self.assertEqual(self.count(UserList, owner_id=self.alice), 1)

    def test_a_form_with_its_token_does_not_say_the_form_expired(self):
        html = self.get_html(self.alice_client, '/lists/new')
        response = self.alice_client.post('/lists/new', data={
            'name': 'Fresh', 'csrf_token': token_of(html)},
            follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.EXPIRED, plain(response))
        self.assertIn('Your list was created.', plain(response))

    def test_an_import_over_the_size_limit_says_so_with_the_check_on(self):
        self.app.config['MAX_CONTENT_LENGTH'] = 2048
        response = self.alice_client.post(
            '/lists/%d/import' % self.my_list,
            data={'file': (io.BytesIO(b'bob\n' * 1024), 'handles.csv')},
            content_type='multipart/form-data')
        self.assertGreater(response.request.content_length, 2048)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(
            '/lists/%d/members' % self.my_list))
        page = self.alice_client.get(response.headers['Location'])
        self.assertEqual(page.status_code, 200)
        self.assertIn('That file is too large.', plain(page))
        self.assertEqual(self.member_ids(self.my_list), {self.bob})

    def test_the_members_page_has_one_element_with_the_token_id(self):
        html = self.get_html(self.alice_client,
                             '/lists/%d/members' % self.my_list)
        ids = re.findall(r'\bid="([^"]*)"', html)
        self.assertEqual(ids.count('csrf_token'), 1)
        for form in ('add-member-form', 'import-form'):
            self.assertIn('name="csrf_token"', form_of_testid(html, form))

    def order_token_of(self, html):
        """The token the order script reads: the first csrf_token input in
        #collection-order."""
        return re.search(
            r'id="collection-order".*?<input[^>]*name="csrf_token"'
            r'[^>]*value="([^"]+)"', html, re.S).group(1)

    def test_the_order_is_saved_with_the_token_the_page_carries(self):
        html = self.get_html(self.alice_client,
                             '/c/' + self.my_collection_slug)
        token = self.order_token_of(html)
        script = self.alice_client.get('/static/collection_order.js')
        self.assertIn('input[name="csrf_token"]',
                      script.get_data(as_text=True))
        self.assertIn("headers['X-CSRFToken']",
                      script.get_data(as_text=True))
        url = '/collections/%d/order' % self.my_collection
        wanted = list(reversed(self.posts))

        for headers in ({}, {'X-CSRFToken': 'forged'}):
            response = self.alice_client.put(
                url, json={'post_ids': wanted}, headers=headers)
            self.assertEqual(response.status_code, 400, headers)
            self.assertIn('error', response.get_json())
            self.assertEqual(self.order_of(self.my_collection), self.posts)

        response = self.alice_client.put(
            url, json={'post_ids': wanted}, headers={'X-CSRFToken': token})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'post_ids': wanted})
        self.assertEqual(self.order_of(self.my_collection), wanted)


class OrderHelperTests(ListsWebCase):
    def put(self, client, collection_id, body=None, **kwargs):
        return client.put('/collections/%d/order' % collection_id,
                          json=body, **kwargs)

    def test_the_order_is_stored(self):
        posts = [self.make_post(self.dana, 'text %d' % number)
                 for number in range(3)]
        collection_id, _slug = self.make_collection(
            self.alice, 'Saved', False, posts)
        wanted = [posts[2], posts[0], posts[1]]

        response = self.put(self.alice_client, collection_id,
                            {'post_ids': wanted})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'post_ids': wanted})
        self.assertEqual(self.order_of(collection_id), wanted)

    def test_an_order_that_misses_a_post_changes_nothing(self):
        posts = [self.make_post(self.dana, 'text %d' % number)
                 for number in range(2)]
        collection_id, _slug = self.make_collection(
            self.alice, 'Saved', False, posts)
        for body in ({'post_ids': [posts[1]]},
                     {'post_ids': [posts[1], posts[1]]},
                     {'post_ids': [posts[1], posts[0], 999]},
                     {'post_ids': 'nope'}, {'post_ids': [True, False]},
                     {}):
            response = self.put(self.alice_client, collection_id, body)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn('error', response.get_json())
        self.assertEqual(self.order_of(collection_id), posts)

    def test_a_body_that_is_not_a_json_object_is_a_400(self):
        collection_id, _slug = self.make_collection(self.alice, 'Saved')
        self.assertEqual(self.put(self.alice_client, collection_id,
                                  [1, 2]).status_code, 400)
        response = self.alice_client.put(
            '/collections/%d/order' % collection_id, data='not json',
            content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_only_the_owner_orders(self):
        post_id = self.make_post(self.dana, 'text')
        collection_id, _slug = self.make_collection(
            self.bob, 'Open', True, [post_id])
        response = self.put(self.alice_client, collection_id,
                            {'post_ids': [post_id]})
        self.assertEqual(response.status_code, 404)
        self.assertIn('error', response.get_json())

    def test_a_signed_out_request_goes_to_the_login_page(self):
        collection_id, _slug = self.make_collection(self.alice, 'Saved')
        response = self.put(self.app.test_client(), collection_id,
                            {'post_ids': []})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_the_token_header_is_checked_when_csrf_is_on(self):
        with self.app.test_request_context('/', method='PUT'):
            self.assertTrue(has_valid_csrf_header())
            self.app.config['WTF_CSRF_ENABLED'] = True
            self.assertFalse(has_valid_csrf_header())
        with self.app.test_request_context(
                '/', method='PUT', headers={'X-CSRFToken': 'forged'}):
            self.assertFalse(has_valid_csrf_header())

    def test_moved_swaps_one_place_or_gives_none(self):
        self.assertEqual(moved([1, 2, 3], 2, -1), [2, 1, 3])
        self.assertEqual(moved([1, 2, 3], 2, 1), [1, 3, 2])
        self.assertIsNone(moved([1, 2, 3], 1, -1))
        self.assertIsNone(moved([1, 2, 3], 3, 1))
        self.assertIsNone(moved([1, 2, 3], 9, 1))


if __name__ == '__main__':
    unittest.main(verbosity=2)
