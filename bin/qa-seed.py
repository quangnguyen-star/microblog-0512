"""Seed the rows a QA run starts from for the microblog and print their ids as one JSON object.

Migrates the database, then makes sure the QA login user and the documented seed test user
exist, and adds new rows on every call: a user the test user follows with one post on the
test user's home timeline, and a user nobody follows with one post and a private message to
the QA login user. Nothing is sent over HTTP: the rows are made with the app's own models.

Usage, from the app root with the app's env (bin/qa-seed feeds it to the running container):
    python - <qa-run-id> <qa-login-email> < bin/qa-seed.py

Prints test_username, test_password, test_feed_post, other_username, other_post and
message_body. Every body carries the tag `QA RUN <run id>` and a per-call nonce. Users made
here have a qa+* address and a password hash that no password can match; only the seed test
user (testuser / testpass123, or SEED_USERNAME / SEED_EMAIL / SEED_PASSWORD) can sign in.

Stdout is the JSON object and nothing else; everything else goes to stderr.
"""
import contextlib
import json
import os
import re
import secrets
import sys

import sqlalchemy as sa
from flask_migrate import upgrade
from sqlalchemy.exc import IntegrityError

import seed
from app import create_app, db
from app.models import Message, Post, User

QA_EMAIL = re.compile(r'^qa\+[^@\s]+@[^@\s]+$', re.IGNORECASE)
UNUSABLE_PASSWORD_HASH = '!'
EMAIL_DOMAIN = 'example.com'
MAX_BODY_LENGTH = 140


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
    # What the app's own send_message route leaves behind, so the unread badge shows.
    login_user.add_notification('unread_message_count',
                                login_user.unread_message_count())
    db.session.commit()
    log(f'seeded {feed_username} and {other_username} for {tag}')
    return {
        'test_username': test_username,
        'test_password': password,
        'test_feed_post': feed_post,
        'other_username': other_username,
        'other_post': other_post,
        'message_body': message_body,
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
