#!/usr/bin/env python
"""What GET /explore lists, pinned on one small dataset that has mutes, hidden
posts, subscriber-only posts and the companions of articles that are not
published: the posts, their order, the paging and the redirect past the last
page. A change to how the explore query is written, as feed_filter drops a
subquery or splits a condition, or to how the route pages it, has to leave all
of it as it is."""
from datetime import datetime, timedelta
import re
import unittest
from app import create_app, db
from app.feed.mutes import add_mute, mute_user
from app.feed.timelines import explore_query
from app.models import Article, Post, Subscription, Tier, User
from app.moderation import utcnow
from app.pagination import CountlessPage
from config import Config

NOW = datetime(2026, 12, 7, 12, 0, 0)
PER_PAGE = 4

# Newest first: a post is one hour older than the one before it.
POSTS = ('plain', 'word', 'tag', 'person', 'hidden', 'locked_word',
         'locked_tag', 'draft_link', 'draft_companion', 'live_link',
         'live_companion', 'old')

# What each viewer's explore page lists, by label, in order. bob mutes the
# word spoiler, the tag politics and carol; erin does the same except for
# carol, and holds a subscription to dana's tier; dana mutes the word
# spoiler; alice and the admin mute nothing. A muted word or tag never takes a
# subscriber-only post the viewer cannot read out of a listing, one they can
# read (erin's subscription, dana's own post) it does. The admin alone sees
# the hidden post, and nobody sees the posts of an article that is not
# published, whichever way the post and the article point at each other.
LISTED = {
    'bob': ('plain', 'locked_word', 'locked_tag', 'live_link',
            'live_companion', 'old'),
    'erin': ('plain', 'person', 'live_link', 'live_companion', 'old'),
    'dana': ('plain', 'tag', 'person', 'locked_tag', 'live_link',
             'live_companion', 'old'),
    'alice': ('plain', 'word', 'tag', 'person', 'locked_word', 'locked_tag',
              'live_link', 'live_companion', 'old'),
    'admin': ('plain', 'word', 'tag', 'person', 'hidden', 'locked_word',
              'locked_tag', 'live_link', 'live_companion', 'old'),
}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    POSTS_PER_PAGE = PER_PAGE


class ExploreCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.user_ids = {}
        self.post_ids = {}
        with self.app.app_context():
            db.create_all()
            self.seed()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def add_user(self, username, **fields):
        user = User(username=username, email=username + '@example.com',
                    **fields)
        user.set_password('cat')
        db.session.add(user)
        db.session.commit()
        self.user_ids[username] = user.id
        return user

    def add_post(self, label, author, body, **fields):
        hours_old = POSTS.index(label) + 1
        post = Post(body=body, user_id=author.id,
                    timestamp=NOW - timedelta(hours=hours_old), **fields)
        db.session.add(post)
        db.session.commit()
        self.post_ids[label] = post.id
        return post

    def add_article(self, slug, status):
        article = Article(author_id=self.user_ids['alice'], title=slug,
                          slug=slug, status=status)
        db.session.add(article)
        db.session.commit()
        return article

    def seed(self):
        alice = self.add_user('alice')
        bob = self.add_user('bob')
        carol = self.add_user('carol')
        dana = self.add_user('dana')
        erin = self.add_user('erin')
        self.add_user('admin', is_admin=True)
        tier = Tier(creator_id=dana.id, name='Gold', price_cents=500)
        db.session.add(tier)
        db.session.commit()
        now = utcnow()
        db.session.add(Subscription(
            subscriber_id=erin.id, creator_id=dana.id, tier_id=tier.id,
            price_cents=500, status='active',
            current_period_start=now - timedelta(days=10),
            current_period_end=now + timedelta(days=20)))
        draft = self.add_article('draft-a', 'draft')
        live = self.add_article('live-a', 'published')
        draft_b = self.add_article('draft-b', 'draft')
        live_b = self.add_article('live-b', 'published')

        self.add_post('plain', alice, 'plain post')
        self.add_post('word', alice, 'a spoiler for you')
        self.add_post('tag', alice, '#politics today')
        self.add_post('person', carol, 'from carol')
        self.add_post('hidden', alice, 'hidden post', hidden=True)
        self.add_post('locked_word', dana, 'locked spoiler',
                      required_tier_id=tier.id)
        self.add_post('locked_tag', dana, '#politics locked',
                      required_tier_id=tier.id)
        self.add_post('draft_link', alice, 'draft by post link',
                      article_id=draft.id)
        draft_companion = self.add_post('draft_companion', alice,
                                        'draft by companion link')
        self.add_post('live_link', alice, 'live by post link',
                      article_id=live.id)
        live_companion = self.add_post('live_companion', alice,
                                       'live by companion link')
        self.add_post('old', alice, 'old post')
        draft_b.companion_post_id = draft_companion.id
        live_b.companion_post_id = live_companion.id
        db.session.commit()

        for user in (bob, erin, dana):
            add_mute(user, 'word', 'spoiler')
        for user in (bob, erin):
            add_mute(user, 'tag', 'politics')
        mute_user(bob, carol)
        db.session.commit()

    def labels(self, post_ids):
        by_id = {post_id: label for label, post_id in self.post_ids.items()}
        return tuple(by_id[post_id] for post_id in post_ids)

    def viewer(self, username):
        return db.session.get(User, self.user_ids[username])

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client


class ExploreQueryPinTests(ExploreCase):
    def test_each_viewer_is_listed_the_same_posts_newest_first(self):
        with self.app.app_context():
            for username, expected in LISTED.items():
                posts = db.session.scalars(
                    explore_query(self.viewer(username))).all()
                self.assertEqual(
                    self.labels(post.id for post in posts), expected,
                    username)

    def test_the_page_the_route_reads_is_the_page_db_paginate_would_give(self):
        with self.app.app_context(), self.app.test_request_context():
            for username, expected in LISTED.items():
                query = explore_query(self.viewer(username))
                for page in (1, 2, 3, 4):
                    counted = db.paginate(query, page=page,
                                          per_page=PER_PAGE, error_out=False)
                    seen = CountlessPage(query, page, PER_PAGE)
                    with self.subTest(viewer=username, page=page):
                        self.assertEqual(
                            self.labels(post.id for post in seen.items),
                            expected[(page - 1) * PER_PAGE:page * PER_PAGE])
                        self.assertEqual(
                            [post.id for post in seen.items],
                            [post.id for post in counted.items])
                        self.assertEqual(seen.has_next, counted.has_next)
                        self.assertEqual(seen.has_prev, counted.has_prev)
                        self.assertEqual(seen.next_num, counted.next_num)
                        self.assertEqual(seen.prev_num, counted.prev_num)
                        self.assertEqual(seen.total, counted.total)
                        self.assertEqual(seen.total, len(expected))
                        self.assertEqual(seen.past_the_end,
                                         page > max(counted.pages, 1))


class ExplorePageTests(ExploreCase):
    def listed_on(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        return self.labels(
            int(post_id)
            for post_id in re.findall(r'<span id="post(\d+)"', html))

    def test_the_pages_list_the_posts_in_order(self):
        client = self.sign_in('bob')
        expected = LISTED['bob']
        self.assertEqual(self.listed_on(client, '/explore'),
                         expected[:PER_PAGE])
        self.assertEqual(self.listed_on(client, '/explore?page=2'),
                         expected[PER_PAGE:])

    def test_an_admin_page_has_the_hidden_post_and_a_muted_one_has_not(self):
        admin = self.sign_in('admin')
        self.assertEqual(self.listed_on(admin, '/explore?page=2'),
                         LISTED['admin'][PER_PAGE:2 * PER_PAGE])
        self.assertIn('hidden', LISTED['admin'][PER_PAGE:2 * PER_PAGE])
        erin = self.sign_in('erin')
        self.assertEqual(self.listed_on(erin, '/explore'),
                         LISTED['erin'][:PER_PAGE])
        self.assertEqual(self.listed_on(erin, '/explore?page=2'),
                         LISTED['erin'][PER_PAGE:2 * PER_PAGE])

    def test_a_page_past_the_last_redirects_to_the_last_page(self):
        client = self.sign_in('bob')
        response = client.get('/explore?page=99')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/explore?page=2', response.location)

    def test_a_page_with_next_and_previous_links_keeps_them(self):
        client = self.sign_in('bob')
        first = client.get('/explore').get_data(as_text=True)
        self.assertIn('/explore?page=2', first)
        second = client.get('/explore?page=2').get_data(as_text=True)
        self.assertIn('/explore?page=1', second)


if __name__ == '__main__':
    unittest.main(verbosity=2)
