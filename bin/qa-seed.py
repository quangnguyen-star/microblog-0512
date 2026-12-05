"""Seed the rows a QA run starts from for the microblog and print their ids as one JSON object.

Migrates the database, then makes sure the QA login user and the documented seed test user
exist, and adds new rows on every call: a user the test user follows with one post on the
test user's home timeline, and a user nobody follows with one post and a private message to
the QA login user. Nothing is sent over HTTP: the rows are made with the app's own models.

Usage, from the app root with the app's env (bin/qa-seed feeds it to the running container):
    python - <qa-run-id> <qa-login-email> < bin/qa-seed.py

Prints test_username, test_password, test_user_id, test_feed_post, other_username, other_post
and message_body. When the app has the Bookmark model it also prints the ids the bookmark
scenarios start from (see seed_bookmarks); a tree without bookmarks just leaves them out. It
always prints the fu_* values the first-use fix scenarios start from (see seed_first_use).
Every body carries the tag `QA RUN <run id>` and a per-call nonce. Users made here have a
qa+* address and a password hash that no password can match; only the seed test user
(testuser / testpass123, or SEED_USERNAME / SEED_EMAIL / SEED_PASSWORD) can sign in.

Stdout is the JSON object and nothing else; everything else goes to stderr.
"""
import contextlib
import json
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from flask import current_app
from flask_migrate import upgrade
from sqlalchemy.exc import IntegrityError

import seed
from app import create_app, db
from app.models import Message, Post, User

try:
    from app.models import Bookmark
except ImportError:
    Bookmark = None

QA_EMAIL = re.compile(r'^qa\+[^@\s]+@[^@\s]+$', re.IGNORECASE)
UNUSABLE_PASSWORD_HASH = '!'
EMAIL_DOMAIN = 'example.com'
MAX_BODY_LENGTH = 140
DEFAULT_RESET_TOKEN_SECONDS = 3600
EXPIRED_RESET_TOKEN_SECONDS = -3600


def log(message):
    sys.stderr.write(f'qa-seed: {message}\n')


def fail(message):
    log(message)
    sys.exit(1)


def slug(text):
    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')[:32] or 'run'


def tagged_body(tag, what, nonce):
    body = f'{tag} {what} {nonce}'
    if len(body) > MAX_BODY_LENGTH:
        fail(f'QA_RUN_ID is too long: a body tagged with it passes '
             f'{MAX_BODY_LENGTH} characters')
    return body


def find_user_by_email(email):
    return db.session.scalar(
        sa.select(User).where(sa.func.lower(User.email) == email.lower()))


def ensure_login_user(email):
    """The user the signed-in scenarios run as, made the way bin/qa-mint.py makes it."""
    user = find_user_by_email(email)
    if user is not None:
        return user
    if len(email) > User.__table__.c.username.type.length:
        fail('the email is too long to be the QA username')
    db.session.add(User(username=email, email=email,
                        password_hash=UNUSABLE_PASSWORD_HASH))
    try:
        db.session.commit()
    except IntegrityError:
        # QA seeds in parallel: another call (or the mint) made the user first.
        db.session.rollback()
    user = find_user_by_email(email)
    if user is None:
        fail('could not create the QA login user')
    return user


def ensure_test_user():
    """The documented seed test user, with a password that works. seed.py makes it when missing."""
    username = os.environ.get('SEED_USERNAME') or 'testuser'
    email = os.environ.get('SEED_EMAIL') or 'testuser@example.com'
    password = os.environ.get('SEED_PASSWORD') or 'testpass123'
    try:
        seed.seed()
    except IntegrityError:
        # A parallel call made the users first; seed.seed() leaves existing users as they are.
        db.session.rollback()
        seed.seed()
    user = seed.find_user(username, email)
    if user is None:
        fail('seed.py did not leave the seed test user behind')
    if user.password_hash is None or not user.check_password(password):
        log('the seed test user does not accept the documented password: resetting it')
        user.set_password(password)
    return user, password


def new_user(role, run, nonce):
    return User(username=f'qa-{role}-{run}-{nonce}',
                email=f'qa+{run}-{role}-{nonce}@{EMAIL_DOMAIN}',
                password_hash=UNUSABLE_PASSWORD_HASH)


def seed_bookmarks(run_id, run, nonce, login_user, test_user):
    """Add the rows the bookmark scenarios start from and return the ids they read.

    Each scenario gets authors of its own with a single post: a profile with one post is the one
    page where the icon's name ("Bookmark post" or "Remove bookmark") picks out one button. The
    login user holds one bookmark to remove and one more than a page of them for the pagination
    scenario, all older than anything a scenario bookmarks itself. A fan bookmarks a post the
    login user has not. The seed test user, the one user who can get an API token, holds a bookmark
    that the fan holds too. The login user's own post is the newest post, so Home and Explore
    list it first.
    """
    tag = f'QA RUN {run_id}'
    now = datetime.now(timezone.utc)
    per_page = current_app.config['POSTS_PER_PAGE']

    def post(author, what, minutes_ago=5):
        return Post(body=tagged_body(tag, what, nonce), author=author,
                    timestamp=now - timedelta(minutes=minutes_ago))

    def bookmark(user, bookmarked, minutes_ago):
        db.session.add(Bookmark(user_id=user.id, post_id=bookmarked.id,
                                timestamp=now - timedelta(minutes=minutes_ago)))

    fan = new_user('fan', run, nonce)
    single_names = ('add', 'remove', 'first', 'second', 'priv')
    authors = {name: new_user(f'bm{name}', run, nonce)
               for name in single_names + ('page', 'api')}
    singles = {name: post(authors[name], f'bookmark {name} post')
               for name in single_names}
    page_posts = [post(authors['page'], f'bookmark page post {number}')
                  for number in range(per_page + 1)]
    api_names = ('a', 'b', 'c', 'held', 'free')
    api_posts = {name: post(authors['api'], f'bookmark api {name} post')
                 for name in api_names}
    login_post = Post(body=tagged_body(tag, 'bookmark login post', nonce),
                      author=login_user, timestamp=now)
    db.session.add_all([fan, *authors.values(), *singles.values(), *page_posts,
                        *api_posts.values(), login_post])
    db.session.flush()

    bookmark(login_user, singles['remove'], 60)
    for number, page_post in enumerate(page_posts):
        bookmark(login_user, page_post, 120 + number)
    bookmark(fan, singles['priv'], 30)
    bookmark(fan, api_posts['held'], 30)
    bookmark(test_user, api_posts['held'], 20)

    ids = {
        'bm_login_post_id': login_post.id,
        'bm_newest_post_id': page_posts[0].id,
        'bm_oldest_post_id': page_posts[-1].id,
        'bm_fan_user_id': fan.id,
    }
    for name in single_names:
        ids[f'bm_{name}_username'] = authors[name].username
        ids[f'bm_{name}_post_id'] = singles[name].id
    for name in api_names:
        ids[f'bm_api_{name}_post_id'] = api_posts[name].id
    return ids


def seed_first_use(run_id, run, nonce, login_user):
    """Add the rows the first-use fix scenarios start from and return the ids they read.

    A pager author with one more post than a page holds, so a profile has exactly two pages. The
    login user follows that author, so Home has a second page, and receives one more message
    than a page holds from the same author, so Messages has one too; the posts and messages are
    older than everything else the login user has, and the login user's read time is set so the
    unread count stays what it was. The login user also has a post in Spanish, which is what makes
    the app offer Translate when a translator key is set. An empty author has no post, a taken user
    holds the username the edit-profile scenarios try to save, and a reset user has a fresh and an
    expired password-reset token, made the way the emailed link makes them, and a signed-in reset user
    has a fresh token of its own for the scenario that opens the link while signed in, so that it does
    not depend on the reset another scenario performs. The login user's
    username is put back to its email (the edit-profile scenarios change its capitalisation and
    restore it), and its email in capitals is printed for them to type.
    """
    tag = f'QA RUN {run_id}'
    now = datetime.now(timezone.utc)
    per_page = current_app.config['POSTS_PER_PAGE']
    reset_seconds = current_app.config.get('RESET_PASSWORD_TOKEN_EXPIRES',
                                           DEFAULT_RESET_TOKEN_SECONDS)

    pager = new_user('fupage', run, nonce)
    empty = new_user('fuempty', run, nonce)
    taken = new_user('futaken', run, nonce)
    resetter = new_user('fureset', run, nonce)
    signed_in_resetter = new_user('fureset2', run, nonce)
    page_posts = [Post(body=tagged_body(tag, f'paging post {number}', nonce),
                       author=pager,
                       timestamp=now - timedelta(minutes=10 + number))
                  for number in range(per_page + 1)]
    page_messages = [Message(author=pager, recipient=login_user,
                             body=tagged_body(tag, f'paging message {number}', nonce),
                             timestamp=now - timedelta(minutes=30 + number))
                     for number in range(per_page + 1)]
    spanish_post = Post(body=tagged_body(tag, 'esta es una publicacion de prueba', nonce),
                        author=login_user, language='es',
                        timestamp=now - timedelta(minutes=2))
    login_user.last_message_read_time = now - timedelta(minutes=10)
    login_user.username = login_user.email
    db.session.add_all([pager, empty, taken, resetter, signed_in_resetter, *page_posts,
                        *page_messages, spanish_post])
    db.session.flush()
    login_user.follow(pager)

    def reset_token(seconds, user=resetter):
        token = user.get_reset_password_token(expires_in=seconds)
        return token.decode() if isinstance(token, bytes) else token

    return {
        'fu_page_username': pager.username,
        'fu_page_newest_post_id': page_posts[0].id,
        'fu_page_oldest_post_id': page_posts[-1].id,
        'fu_es_post_id': spanish_post.id,
        'fu_empty_username': empty.username,
        'fu_taken_username': taken.username,
        'fu_taken_upper': taken.username.upper(),
        'fu_login_upper': login_user.email.upper(),
        'fu_reset_username': resetter.username,
        'fu_reset_token': reset_token(reset_seconds),
        'fu_signed_in_token': reset_token(reset_seconds, signed_in_resetter),
        'fu_expired_token': reset_token(EXPIRED_RESET_TOKEN_SECONDS),
    }


def seed_rows(run_id, login_email):
    nonce = secrets.token_hex(4)
    tag = f'QA RUN {run_id}'
    run = slug(run_id)
    feed_post = tagged_body(tag, 'feed post', nonce)
    other_post = tagged_body(tag, 'other post', nonce)
    message_body = tagged_body(tag, 'message', nonce)

    login_user = ensure_login_user(login_email)
    test_user, password = ensure_test_user()
    test_username = test_user.username

    feed_author = new_user('feed', run, nonce)
    other = new_user('other', run, nonce)
    feed_username = feed_author.username
    other_username = other.username
    db.session.add_all([
        feed_author,
        other,
        Post(body=feed_post, author=feed_author),
        Post(body=other_post, author=other),
        Message(author=other, recipient=login_user, body=message_body),
    ])
    db.session.flush()
    test_user.follow(feed_author)
    first_use_ids = seed_first_use(run_id, run, nonce, login_user)
    # What the app's own send_message route leaves behind, so the unread badge shows.
    login_user.add_notification('unread_message_count',
                                login_user.unread_message_count())
    bookmark_ids = {}
    if Bookmark is not None:
        bookmark_ids = seed_bookmarks(run_id, run, nonce, login_user, test_user)
    test_user_id = test_user.id
    db.session.commit()
    log(f'seeded {feed_username} and {other_username} for {tag}')
    return {
        'test_username': test_username,
        'test_password': password,
        'test_user_id': test_user_id,
        'test_feed_post': feed_post,
        'other_username': other_username,
        'other_post': other_post,
        'message_body': message_body,
        **bookmark_ids,
        **first_use_ids,
    }


def main(args):
    run_id = args[0].strip() if args else ''
    login_email = args[1] if len(args) > 1 else ''
    if not run_id or not run_id.isprintable():
        fail('the QA run id must be one printable line')
    if not QA_EMAIL.match(login_email):
        fail('the login email must be a qa+* address')

    app = create_app()
    # Whatever the app or its libraries print must not reach the JSON on stdout.
    with app.app_context(), contextlib.redirect_stdout(sys.stderr):
        # A fresh QA database has no schema yet; this is a no-op when the app has already migrated it.
        upgrade()
        out = seed_rows(run_id, login_email)
    sys.stdout.write(json.dumps(out) + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])
