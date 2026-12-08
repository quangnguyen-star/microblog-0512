#!/usr/bin/env python
from datetime import datetime, timezone, timedelta
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post, Bookmark
from config import Config


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


class UserModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def test_password_hashing(self):
        u = User(username='susan', email='susan@example.com')
        u.set_password('cat')
        self.assertFalse(u.check_password('dog'))
        self.assertTrue(u.check_password('cat'))

    def test_avatar(self):
        u = User(username='john', email='john@example.com')
        self.assertEqual(u.avatar(128), ('https://www.gravatar.com/avatar/'
                                         'd4c74594d841139328695756648b6bd6'
                                         '?d=identicon&s=128'))

    def test_follow(self):
        u1 = User(username='john', email='john@example.com')
        u2 = User(username='susan', email='susan@example.com')
        db.session.add(u1)
        db.session.add(u2)
        db.session.commit()
        following = db.session.scalars(u1.following.select()).all()
        followers = db.session.scalars(u2.followers.select()).all()
        self.assertEqual(following, [])
        self.assertEqual(followers, [])

        u1.follow(u2)
        db.session.commit()
        self.assertTrue(u1.is_following(u2))
        self.assertEqual(u1.following_count(), 1)
        self.assertEqual(u2.followers_count(), 1)
        u1_following = db.session.scalars(u1.following.select()).all()
        u2_followers = db.session.scalars(u2.followers.select()).all()
        self.assertEqual(u1_following[0].username, 'susan')
        self.assertEqual(u2_followers[0].username, 'john')

        u1.unfollow(u2)
        db.session.commit()
        self.assertFalse(u1.is_following(u2))
        self.assertEqual(u1.following_count(), 0)
        self.assertEqual(u2.followers_count(), 0)

    def test_follow_posts(self):
        # create four users
        u1 = User(username='john', email='john@example.com')
        u2 = User(username='susan', email='susan@example.com')
        u3 = User(username='mary', email='mary@example.com')
        u4 = User(username='david', email='david@example.com')
        db.session.add_all([u1, u2, u3, u4])

        # create four posts
        now = datetime.now(timezone.utc)
        p1 = Post(body="post from john", author=u1,
                  timestamp=now + timedelta(seconds=1))
        p2 = Post(body="post from susan", author=u2,
                  timestamp=now + timedelta(seconds=4))
        p3 = Post(body="post from mary", author=u3,
                  timestamp=now + timedelta(seconds=3))
        p4 = Post(body="post from david", author=u4,
                  timestamp=now + timedelta(seconds=2))
        db.session.add_all([p1, p2, p3, p4])
        db.session.commit()

        # setup the followers
        u1.follow(u2)  # john follows susan
        u1.follow(u4)  # john follows david
        u2.follow(u3)  # susan follows mary
        u3.follow(u4)  # mary follows david
        db.session.commit()

        # check the following posts of each user
        f1 = db.session.scalars(u1.following_posts()).all()
        f2 = db.session.scalars(u2.following_posts()).all()
        f3 = db.session.scalars(u3.following_posts()).all()
        f4 = db.session.scalars(u4.following_posts()).all()
        self.assertEqual(f1, [p2, p4, p1])
        self.assertEqual(f2, [p2, p3])
        self.assertEqual(f3, [p3, p4])
        self.assertEqual(f4, [p4])

    def test_bookmark_add_is_idempotent(self):
        u = User(username='john', email='john@example.com')
        p = Post(body="post from john", author=u)
        db.session.add_all([u, p])
        db.session.commit()
        self.assertIsNone(u.get_bookmark(p.id))

        b1 = u.add_bookmark(p)
        b2 = u.add_bookmark(p)
        self.assertIs(b1, b2)
        db.session.commit()
        b3 = u.add_bookmark(p)
        db.session.commit()
        self.assertIs(b1, b3)
        self.assertEqual(u.get_bookmark(p.id), b1)
        count = db.session.scalar(sa.select(sa.func.count()).select_from(
            Bookmark))
        self.assertEqual(count, 1)

    def test_bookmark_remove(self):
        u = User(username='john', email='john@example.com')
        p = Post(body="post from john", author=u)
        db.session.add_all([u, p])
        db.session.commit()
        self.assertFalse(u.remove_bookmark(p))

        u.add_bookmark(p)
        db.session.commit()
        self.assertTrue(u.remove_bookmark(p))
        db.session.commit()
        self.assertIsNone(u.get_bookmark(p.id))
        self.assertFalse(u.remove_bookmark(p))

    def test_bookmark_users_are_independent(self):
        u1 = User(username='john', email='john@example.com')
        u2 = User(username='susan', email='susan@example.com')
        p = Post(body="post from john", author=u1)
        db.session.add_all([u1, u2, p])
        db.session.commit()

        u1.add_bookmark(p)
        u2.add_bookmark(p)
        db.session.commit()
        self.assertIsNotNone(u1.get_bookmark(p.id))
        self.assertIsNotNone(u2.get_bookmark(p.id))

        self.assertTrue(u1.remove_bookmark(p))
        db.session.commit()
        self.assertIsNone(u1.get_bookmark(p.id))
        self.assertIsNotNone(u2.get_bookmark(p.id))
        self.assertEqual(db.session.scalars(u1.bookmarked_posts()).all(), [])
        self.assertEqual(db.session.scalars(u2.bookmarked_posts()).all(), [p])

    def test_bookmarked_posts_order(self):
        u1 = User(username='john', email='john@example.com')
        u2 = User(username='susan', email='susan@example.com')
        db.session.add_all([u1, u2])

        # post time order is p3, p2, p1
        now = datetime.now(timezone.utc)
        p1 = Post(body="post one", author=u1,
                  timestamp=now + timedelta(seconds=1))
        p2 = Post(body="post two", author=u1,
                  timestamp=now + timedelta(seconds=2))
        p3 = Post(body="post three", author=u1,
                  timestamp=now + timedelta(seconds=3))
        p4 = Post(body="post four", author=u1,
                  timestamp=now + timedelta(seconds=4))
        db.session.add_all([p1, p2, p3, p4])
        db.session.commit()

        # bookmark time order is p1, p3, p2
        u1.add_bookmark(p2).timestamp = now + timedelta(seconds=10)
        u1.add_bookmark(p3).timestamp = now + timedelta(seconds=20)
        u1.add_bookmark(p1).timestamp = now + timedelta(seconds=30)
        u2.add_bookmark(p4).timestamp = now + timedelta(seconds=40)
        db.session.commit()
        self.assertEqual(db.session.scalars(u1.bookmarked_posts()).all(),
                         [p1, p3, p2])
        self.assertEqual(db.session.scalars(u2.bookmarked_posts()).all(),
                         [p4])

        # bookmarks made at the same instant fall back to newest post first
        u2.add_bookmark(p2).timestamp = now + timedelta(seconds=40)
        db.session.commit()
        self.assertEqual(db.session.scalars(u2.bookmarked_posts()).all(),
                         [p4, p2])

    def test_bookmarked_post_ids(self):
        u1 = User(username='john', email='john@example.com')
        u2 = User(username='susan', email='susan@example.com')
        p1 = Post(body="post one", author=u1)
        p2 = Post(body="post two", author=u1)
        p3 = Post(body="post three", author=u1)
        db.session.add_all([u1, u2, p1, p2, p3])
        db.session.commit()
        u1.add_bookmark(p1)
        u2.add_bookmark(p2)
        u2.add_bookmark(p3)
        db.session.commit()
        db.session.refresh(u1)
        post_ids = [p1.id, p2.id, p3.id]

        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            ids = u1.bookmarked_post_ids(post_ids)
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', record)
        self.assertEqual(ids, {post_ids[0]})
        self.assertEqual(len(statements), 1)
        self.assertEqual(u2.bookmarked_post_ids(post_ids), {p2.id, p3.id})
        self.assertEqual(u1.bookmarked_post_ids([p2.id, p3.id]), set())
        self.assertEqual(u1.bookmarked_post_ids([]), set())

    def test_bookmark_to_dict(self):
        u = User(username='john', email='john@example.com')
        p = Post(body="post from john", author=u, language='en',
                 timestamp=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
        db.session.add_all([u, p])
        db.session.commit()
        b = u.add_bookmark(p)
        b.timestamp = datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
        db.session.commit()
        self.assertEqual(b.to_dict(), {
            'post_id': p.id,
            'bookmarked_at': '2026-02-03T04:05:06+00:00',
            'post': {
                'id': p.id,
                'body': 'post from john',
                'timestamp': '2026-01-02T03:04:05+00:00',
                'language': 'en',
                'gif_url': None,
                'user_id': u.id,
                'username': 'john',
                'sponsored_by': None
            }
        })

    def test_latest_notification_time(self):
        u = User(username='john', email='john@example.com')
        db.session.add(u)
        db.session.commit()
        self.assertEqual(u.latest_notification_time(), 0.0)
        u.add_notification('unread_message_count', 2)
        db.session.commit()
        first = u.latest_notification_time()
        self.assertGreater(first, 0.0)
        u.add_notification('unread_message_count', 3)
        db.session.commit()
        self.assertGreaterEqual(u.latest_notification_time(), first)


if __name__ == '__main__':
    unittest.main(verbosity=2)
