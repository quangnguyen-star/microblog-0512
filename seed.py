"""Seed a test user, a second user to follow, and a few posts.

Run as `python seed.py` from the application root, after `flask db upgrade`.
Safe to run on every boot: a user that already exists is left untouched, and
posts and the follow are only added together with the user they belong to.

Environment:
    SEED_USERNAME  name of the test user (default: testuser)
    SEED_EMAIL     email of the test user (default: testuser@example.com)
    SEED_PASSWORD  password for both seeded users (default: testpass123, a
                   documented public test credential)

Refuses to run, and writes nothing, when APP_ENV is production: the seeded
users have public passwords.
"""
from datetime import datetime, timedelta, timezone
import logging
import os
import sys
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from app import create_app, db
from app.models import User, Post
from config import ProductionConfig, config_for_env

logger = logging.getLogger('seed')

FRIEND_USERNAME = 'friend'
FRIEND_EMAIL = 'friend@example.com'

FRIEND_POSTS = [
    'Hello from friend, this is the first post on the timeline.',
    'Second post: following someone fills your home page with their updates.',
    'Third post: say hi to testuser if you see this one.',
]
USER_POST = 'Just getting started with microblog.'


def find_user(username, email):
    query = sa.select(User).where(sa.or_(User.username == username,
                                         User.email == email))
    return db.session.scalar(query)


def create_user(username, email, password):
    user = User(username=username, email=email)
    user.set_password(password)
    db.session.add(user)
    return user


def add_posts(author, bodies, now):
    for offset, body in enumerate(reversed(bodies)):
        db.session.add(Post(body=body, author=author,
                            timestamp=now - timedelta(minutes=offset)))


def seed():
    username = os.environ.get('SEED_USERNAME') or 'testuser'
    email = os.environ.get('SEED_EMAIL') or 'testuser@example.com'
    password = os.environ.get('SEED_PASSWORD') or 'testpass123'
    now = datetime.now(timezone.utc)

    friend = find_user(FRIEND_USERNAME, FRIEND_EMAIL)
    if friend is None:
        friend = create_user(FRIEND_USERNAME, FRIEND_EMAIL, password)
        add_posts(friend, FRIEND_POSTS, now)
        logger.info('Creating user %s with %d posts', FRIEND_USERNAME,
                    len(FRIEND_POSTS))
    else:
        logger.info('User %s already exists, leaving it as is',
                    FRIEND_USERNAME)

    if find_user(username, email) is None:
        user = create_user(username, email, password)
        add_posts(user, [USER_POST], now)
        db.session.flush()
        user.follow(friend)
        logger.info('Creating user %s with 1 post, following %s', username,
                    FRIEND_USERNAME)
    else:
        logger.info('User %s already exists, leaving it as is', username)

    db.session.commit()


def main():
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s: %(message)s')
    if config_for_env() is ProductionConfig:
        logger.error('Refusing to seed: APP_ENV is production, and the '
                     'seeded users have public passwords')
        return 1
    app = create_app()
    with app.app_context():
        try:
            seed()
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception('Seeding failed')
            return 1
    logger.info('Seeding done')
    return 0


if __name__ == '__main__':
    sys.exit(main())
