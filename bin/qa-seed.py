"""Seed the rows a QA run starts from for the microblog and print their ids as one JSON object.

Migrates the database, then makes sure the QA login user and the documented seed test user
exist, and adds new rows on every call: a user the test user follows with one post on the
test user's home timeline, a user nobody follows with one post, and two users who follow the QA
login user and are followed back, one of whom has sent it a direct message. Nothing is sent over HTTP:
the rows are made with the app's own models and messaging service.

Usage, from the app root with the app's env (bin/qa-seed feeds it to the running container):
    python - <qa-run-id> <qa-login-email> < bin/qa-seed.py

Prints test_username, test_password, test_user_id, test_feed_post, other_username, other_post
and the message_* values the direct message scenarios start from (see seed_messages; its two-page
Messages list is made once for the QA run, the rest on every call). When the app has the Bookmark
model it also prints the ids the bookmark scenarios start from (see seed_bookmarks); a tree without
bookmarks just leaves them out. It
always prints the fu_* values the first-use fix scenarios start from (see seed_first_use). When
the app has the admin role and hidden posts (User.is_admin, Post.hidden) it also prints the ah_*
values the admin and hide scenarios start from (see seed_admin_hide). When the app has the
`flask import-legacy` command it also runs it on three CSV files and prints the li_* values the
legacy import scenarios start from (see seed_legacy_import). When the app has User.country and
Post.gif_url it also prints the co_* and gf_* values the country and GIF scenarios start from (see
seed_country and seed_gif); a tree without those columns just leaves them out. When the app has the
moderation workflow (User.is_moderator and app.moderation) it also prints the mo_* values the report,
moderation, appeal, notice, audit and sweep scenarios start from (see seed_moderation), every row of it
made by the app's own report, decision, appeal and sweep services. When the app also has the AI moderation
assistant (app.moderation.rubric and the ModerationScore model) it prints the ai_* values the rubric, queue,
calibration and re-score scenarios start from (see seed_ai_moderation): the score rows are written as the
scoring engine leaves them, because no suite can ask a model for them. When the app has direct messages
(app.messaging.service) it also prints the dm_* values the direct message scenarios start from (see
DirectMessageSeed): the role users dm* of bin/qa-mint.py each get one Messages page of their own, and the
API personas print a Basic credential (dm_<persona>_basic) made from the run, so it is the same on every call;
the conversations, messages, images, blocks and reports are made by the app's own services, and a
conversation a web scenario fills or starts is put back by a later seed of the same run. When the app has events
(app.events.service) it also prints the ev_* values the event scenarios start from (see seed_events),
every row of it made by the app's own event service and job. When the app has the creator economy
(app.creator, app.lists, app.rooms and app.sponsor) it also prints the ce_* values the creator economy
scenarios start from (see build_creator_economy): the JSON API personas print a Basic credential
(ce_<persona>_basic), and the tiers, subscriptions, tips, lists, live rooms, brands, campaigns and offers are
made by the app's own services (the profile, brands, market and offers services among them); ce_card_* is the
test card the payment provider accepts, read from its own table, and ce_web_* are the rows of their own that the
browser scenarios start from. A live room seeded here ends by itself 5 minutes after the seed, because the rooms
job ends a room nobody attends, so the scenarios that start from one run first.
When the app has creator agents
(User.is_bot) it also prints the af_* values the AI feed and creators scenarios start from (see
build_ai_feed): tags and trending, the For-you feed, digests, articles, a content plan, agents, a
translation, content warnings, edits and practice rooms, made by the app's own services where one
exists and by plain INSERTs, whose columns are the ones of app/models.py and migration a5c9e2b73d18,
into the tables the app has no service for (the rows a model would write, such as a summary, a digest
or a practice report).
It always prints the sc_* values the security scenarios start from (see seed_security): an API persona
with a generated password and one post for it to bookmark.
Every body carries the tag `QA RUN <run id>` and a per-call nonce (the dm_* ones a fixed key instead,
because a second call of the run finds them). A run id of any length is safe: the tag, the slug in the
users' names and the username of a role user (whose address is the one the runner signs the role in
with) are kept inside their columns (see qa_tag, slug and fit_username). Users made here have a
qa+* address and a password hash that no password can match; only the seed test user
(testuser / testpass123, or SEED_USERNAME / SEED_EMAIL / SEED_PASSWORD), the two admins of
seed_admin_hide and the API personas of seed_moderation, seed_ai_moderation, seed_events and seed_security,
whose generated passwords (seed_events prints them as ready Basic authorization values, seed_security as
sc_api_username and sc_api_password), are printed, can sign in.

The QA runner gives the whole call 60 seconds and runs up to four calls at once on one database, so a call
does as little as it can: the schema is migrated only when it is not current (and under a lock then), the
generated personas get a cheap password hash, the app's For-you job is never run (the seed rebuilds
the lists of its own viewers instead), a commit does not wait for the database to flush its log to disk
(see commit_without_waiting_for_disk), and the locks that make calls take turns on the rows of one run
hold back only the calls of that run, because the shards of an epic's QA run (`<run>-p1`, `<run>-p2`, ...)
make rows of their own and must not queue behind each other (see run_lock; the one lock that guards a
day shared by every run, the AI calibration day, stays database wide). The parts are made by up to four
worker processes at the same time, each part by one of them (see PART_NAMES and WORKER_GROUPS; the
environment variable QA_SEED_WORKERS=1 makes them one after the other in this process, as they were
made before), and a call that has not finished after SEED_BUDGET_SECONDS stops its workers and names the
parts that were still running, which the runner cannot do when it stops the call itself. The af_* and ce_*
parts must not leave a value out: when one fails, its traceback goes to stderr, the last line of stderr
names the part, and the call exits 1 with nothing on stdout. Stdout is otherwise the JSON object and
nothing else; everything else goes to stderr, with a `[part] n values in s seconds, n statements` line for
each part.
"""
import time

# The runner's 60 seconds run from the start of this process, and importing the app is a good part of them: the
# budget of SEED_BUDGET_SECONDS counts from here, before any of that.
PROCESS_STARTED = time.monotonic()

import base64
import contextlib
import csv
import hashlib
import importlib
import json
import os
import re
import secrets
import select
import signal
import sys
import tempfile
import traceback
import warnings
import zlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import sqlalchemy as sa
from flask import current_app
from flask_migrate import upgrade
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

import seed
from app import create_app, db
from app.messaging import service as messaging
from app.models import DirectMessage, Post, User
from app.moderation import utcnow

try:
    from app.models import Bookmark
except ImportError:
    Bookmark = None

HAS_HIDING = hasattr(User, 'is_admin') and hasattr(Post, 'hidden')
HAS_COUNTRY = hasattr(User, 'country')
HAS_GIF = hasattr(Post, 'gif_url')

MODERATION_LOCK_KEY = 5354
SCHEMA_LOCK_KEY = 5340
DIRECT_MESSAGE_LOCK_KEY = 5367
DIRECT_MESSAGE_IMAGE_SIZE = (3000, 2000)
DIRECT_MESSAGE_RATE_CONVERSATIONS = 10
DIRECT_MESSAGE_PAGE_MESSAGES = 51
OVERDUE_HOURS = 60
MID_HOURS = 30
FRESH_HOURS = 2
ESCALATED_HOURS = 100
OLD_REMOVAL_DAYS = 8

AI_PROMPT_VERSION = 'p1'
AI_EVIDENCE_END = 7
AI_FAILED_ATTEMPTS = 4
AI_DAY_FIRST = 200
AI_DAY_SPAN = 300
AI_CAP_DECISIONS = 22
AI_BATCH_LIMIT = 7
AI_BATCH_SKIPPED = 3
AI_PUBLISH_TRIES = 8
# What one scored answer holds and the suggestion the app's rule gives it: remove on any 3, warn on any 2,
# dismiss only when all four criteria are scored and at most 1, none when a criterion was dropped.
AI_SCORE_CASES = {
    'remove': {'scores': {'spam': 3, 'harassment': 0, 'false_information': 0, 'adult_content': 0},
               'suggestion': 'remove', 'max_score': 3},
    'warn': {'scores': {'spam': 0, 'harassment': 2, 'false_information': 0, 'adult_content': 0},
             'suggestion': 'warn', 'max_score': 2},
    'dismiss': {'scores': {'spam': 1, 'harassment': 1, 'false_information': 1, 'adult_content': 1},
                'suggestion': 'dismiss', 'max_score': 1},
    'quiet': {'scores': {'spam': 0, 'harassment': 0, 'false_information': 0, 'adult_content': 0},
              'suggestion': 'dismiss', 'max_score': 0},
    'dropped': {'scores': {'spam': 0, 'harassment': 0, 'false_information': 3, 'adult_content': 0},
                'dropped': ('false_information',), 'suggestion': None, 'max_score': 0},
}
# (the score each reported post had, what the moderator decided): the seven decisions of one calibration day.
# None is an item the engine gave up on.
AI_CALIBRATION_CASES = (('remove', 'remove'), ('remove', 'warn'), ('warn', 'warn'), ('dismiss', 'dismiss'),
                        ('quiet', 'remove'), (None, 'dismiss'), ('dropped', 'warn'))

COUNTRY_CODE = 'FR'

EVENT_TITLE_MAX = 120
EVENT_COUNTRY_HOME = 'NZ'
EVENT_COUNTRY_A = 'PT'
EVENT_COUNTRY_B = 'NO'
EVENT_COUNTRY_GOING = 'FI'
EVENT_COUNTRY_GOING_OTHER = 'EE'
EVENT_COUNTRY_CANCEL = 'LU'
EVENT_COUNTRY_STATES = 'SE'
EVENT_COUNTRY_ORDER = 'DK'
EVENT_NO_HOLIDAY_MONTH_DAY = (2, 12)
PLAIN_POST_MINUTES_AGO = 3
EVENT_COUNTRY_VIEW = 'IE'
EVENT_COUNTRY_DRAFTS = 'IS'
GIF_URL = 'https://media.giphy.com/media/qa-seed/giphy.gif'

QA_EMAIL = re.compile(r'^qa\+[^@\s]+@[^@\s]+$', re.IGNORECASE)
UNUSABLE_PASSWORD_HASH = '!'
EMAIL_DOMAIN = 'example.com'
MAX_BODY_LENGTH = 140
MESSAGE_LOCK_KEY = 5381
MESSAGE_COPIES = ('bm', 'ah')
MESSAGE_PAGER_MINUTES_AGO = 30
DEFAULT_RESET_TOKEN_SECONDS = 3600
EXPIRED_RESET_TOKEN_SECONDS = -3600

LEGACY_FIELDS = ['kind', 'username', 'email', 'about_me', 'author_username', 'body',
                 'timestamp']
LEGACY_OLD_POST_AT = datetime(2020, 3, 1, 9, 0, 0)
LEGACY_COUNTS = {label: re.compile(
    rf'^\s*{label}:\s*(\d+)\s+created,\s*(\d+)\s+skipped,\s*(\d+)\s+rejected', re.M)
    for label in ('users', 'posts')}
LEGACY_ROW = re.compile(
    r'^\s*line\s+(\d+)\s+(?:user|post)\s+(created|skipped|rejected)\b(.*)$', re.M)


def log(message):
    sys.stderr.write(f'qa-seed: {message}\n')


def fail(message):
    log(message)
    sys.exit(1)


SLUG_MAX = 32
TAG_RUN_ID_MAX = 40


def slug(text):
    """`text` as lower-case words joined by dashes, at most SLUG_MAX characters.

    A run id too long for that keeps its start and ends in a token of its own hash, so two long run ids
    that begin alike (the gate's `hook-gate-<hex>` and `hook-gate-<hex>-again`) never share the users
    and rows named after the slug.
    """
    words = re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')
    if len(words) <= SLUG_MAX:
        return words or 'run'
    return f'{words[:SLUG_MAX - 13].rstrip("-")}-{hashlib.sha256(text.encode()).hexdigest()[:12]}'


def qa_tag(run_id):
    """The tag `QA RUN <run id>` that every body carries, or `QA RUN <slug>` for a run id over TAG_RUN_ID_MAX.

    The tag is written into titles, descriptions and 140-character posts next to a label and a nonce, so
    it is kept short however long the run id is: a real run id is far shorter than the limit.
    """
    return f'QA RUN {run_id if len(run_id) <= TAG_RUN_ID_MAX else slug(run_id)}'


def fit_username(username, email):
    """`username`, or a short stable one made from `email` when the username column cannot hold it.

    A role user's address is the one the QA runner signs that role in with, `qa+<run id>-<role>@...`,
    and its username is that address, which a long run id carries past the column. The address is
    unique and the same on every call of the run, so a hash of it names the same user every time.
    """
    if len(username) <= User.__table__.c.username.type.length:
        return username
    return 'qa-' + hashlib.sha256(email.lower().encode()).hexdigest()[:24]


# A call makes a hundred or more users that sign in with a generated password, and has 60 seconds in all,
# four calls at once on the same machine. The app's own scrypt takes tens of milliseconds a hash, so these
# throwaway QA users get a PBKDF2 hash with few rounds: check_password_hash reads the method from the hash
# itself, so the app signs them in as it does any user. The passwords are random and the database is dropped
# after the run.
PASSWORD_HASH_METHOD = 'pbkdf2:sha256:1000'

# What the QA runner accepts of the ids a seed prints (coordinator/epic_qa_login.py parse_seed).
SEED_KEY = re.compile(r'[a-z][a-z0-9_]{0,39}')
SEED_NOT_ONE_LINE = re.compile(r'[\r\n\x00]+')
SEED_BYTES_MAX = 48 * 1024


class SeedFailed(Exception):
    """A part of the seed whose values the QA scenarios need failed: main() names it and exits 1."""

    def __init__(self, part, detail):
        super().__init__(part)
        self.part = part
        self.detail = detail


def set_persona_password(user, password):
    user.password_hash = generate_password_hash(password, method=PASSWORD_HASH_METHOD)


def log_part_failure(part):
    """Say on stderr, with the traceback, that a part that may fail without stopping the seed did."""
    log(f'[{part}] failed, its values are left out and the other parts still run: {traceback.format_exc()}')


def part_failed(part):
    """The SeedFailed of the exception being handled: its traceback goes to stderr, then it is raised."""
    return SeedFailed(part, traceback.format_exc())


def seed_ids(out):
    """`out` as the one-line strings the QA runner reads, or SeedFailed naming what it would refuse.

    A number stays a number, a datetime or other object is written as text, and a missing value (None) or
    a key that is not 1 to 40 of a-z, 0-9 and _ is a bug of the seed, never silently dropped.
    """
    ids, problems = {}, []
    for key, value in out.items():
        key = str(key)
        if not SEED_KEY.fullmatch(key):
            problems.append(f'{key!r} is not a key of 1 to 40 of a-z, 0-9 and _, starting with a letter')
            continue
        if value is None:
            problems.append(f'{key} has no value')
            continue
        if isinstance(value, bool):
            value = 'true' if value else 'false'
        elif hasattr(value, 'isoformat'):
            value = value.isoformat()
        elif not isinstance(value, (str, int, float)):
            value = str(value)
        if isinstance(value, str) and SEED_NOT_ONE_LINE.search(value):
            log(f'{key} holds a line break: written on one line')
            value = SEED_NOT_ONE_LINE.sub(' ', value)
        ids[key] = value
    sizes = {key: len(f'QA_SEED_{key}={value}\n'.encode()) for key, value in ids.items()}
    total = sum(sizes.values())
    if total > SEED_BYTES_MAX:
        largest = ', '.join(f'{key} ({size} bytes)' for key, size in
                            sorted(sizes.items(), key=lambda item: -item[1])[:5])
        problems.append(f'the ids are {total} bytes and the runner takes {SEED_BYTES_MAX}: the largest are {largest}')
    if problems:
        raise SeedFailed('output', '\n'.join(problems))
    log(f'{len(ids)} ids, {total} of {SEED_BYTES_MAX} bytes')
    return ids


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
    db.session.add(User(username=fit_username(email, email), email=email,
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


def put_login_username_back(user):
    """Give the QA login user the username ensure_login_user made it with, its email, when it holds another.

    The edit-profile scenarios change the capitalisation of that username and restore it, so a user seeded
    again can hold a different one. The `rows` part puts it back, and the `events` part names the user by it
    to make it a co-host: make_parts_in_workers puts it back before any worker starts, so that no part reads
    the username while another one rewrites it.
    """
    username = fit_username(user.email, user.email)
    if user.username != username:
        user.username = username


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


def user_identity(role, run, nonce):
    return f'qa-{role}-{run}-{nonce}', f'qa+{run}-{role}-{nonce}@{EMAIL_DOMAIN}'


def new_user(role, run, nonce):
    username, email = user_identity(role, run, nonce)
    return User(username=username, email=email,
                password_hash=UNUSABLE_PASSWORD_HASH)


def seed_country(run, nonce):
    """Add the user whose profile shows a country and return the values the scenarios read.

    The country is stored the way the edit-profile page stores it, so the profile and the JSON API
    read it back without the countries service being reachable.
    """
    holder = new_user('country', run, nonce)
    holder.country = COUNTRY_CODE
    db.session.add(holder)
    db.session.flush()
    return {
        'co_username': holder.username,
        'co_user_id': holder.id,
        'co_code': COUNTRY_CODE,
    }


def seed_gif(run_id, run, nonce, test_user):
    """Add an author with one post that carries a GIF and return the values the scenarios read.

    The post is older than anything else the seed adds, so it never changes what Home and Explore
    list first. The seed test user, the one user who can get an API token, bookmarks it, so the
    JSON API shows the post's gif_url.
    """
    tag = qa_tag(run_id)
    now = datetime.now(timezone.utc)
    author = new_user('gif', run, nonce)
    gif_post = Post(body=tagged_body(tag, 'gif post', nonce), author=author, gif_url=GIF_URL,
                    timestamp=now - timedelta(hours=4))
    db.session.add_all([author, gif_post])
    db.session.flush()
    if Bookmark is not None:
        db.session.add(Bookmark(user_id=test_user.id, post_id=gif_post.id,
                                timestamp=now - timedelta(hours=4)))
    return {
        'gf_username': author.username,
        'gf_post_id': gif_post.id,
        'gf_url': GIF_URL,
    }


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
    tag = qa_tag(run_id)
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
    than a page holds from the same author; the posts are older than everything else the login user
    has. The login user also has a post in Spanish, which is what makes
    the app offer Translate when a translator key is set. An empty author has no post, a taken user
    holds the username the edit-profile scenarios try to save, and a reset user has a fresh and an
    expired password-reset token, made the way the emailed link makes them, and a signed-in reset user
    has a fresh token of its own for the scenario that opens the link while signed in, so that it does
    not depend on the reset another scenario performs. The login user's
    username is put back to its email (the edit-profile scenarios change its capitalisation and
    restore it), and its email in capitals is printed for them to type.
    """
    tag = qa_tag(run_id)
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
    spanish_post = Post(body=tagged_body(tag, 'esta es una publicacion de prueba', nonce),
                        author=login_user, language='es',
                        timestamp=now - timedelta(minutes=2))
    put_login_username_back(login_user)
    db.session.add_all([pager, empty, taken, resetter, signed_in_resetter, *page_posts,
                        spanish_post])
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


def seed_security(run_id, run, nonce):
    """Add the rows the security scenarios (M0N-217) start from and return the ids they read.

    An API persona with a generated password, which a scenario turns into a Basic sign-in for its own token
    (the persona's address is printed too, for the scenario that checks the avatar link built from it), and
    one post by another user for the persona to bookmark through the JSON API. The persona is the only user of
    these scenarios whose token is not shared: the seed test user's token is revoked by another scenario.
    The post is older than anything else the seed adds, so it never changes what Home and Explore list first.
    """
    api_user = new_user('scapi', run, nonce)
    author = new_user('scauth', run, nonce)
    password = secrets.token_urlsafe(12)
    set_persona_password(api_user, password)
    post = Post(body=tagged_body(qa_tag(run_id), 'security post', nonce), author=author,
                timestamp=datetime.now(timezone.utc) - timedelta(hours=6))
    db.session.add_all([api_user, author, post])
    db.session.flush()
    return {
        'sc_api_user_id': api_user.id,
        'sc_api_username': api_user.username,
        'sc_api_password': password,
        'sc_api_email': api_user.email,
        'sc_post_id': post.id,
    }


def ensure_peer(label, run):
    """A user of this QA run that the message rows are made for, found again by a later call of the run."""
    username = f'qa-msg-{run}-{label}'
    email = f'qa+{run}-msg-{label}@{EMAIL_DOMAIN}'
    user = find_user_by_email(email)
    if user is None:
        db.session.add(User(username=username, email=email,
                            password_hash=UNUSABLE_PASSWORD_HASH))
        try:
            db.session.commit()
        except IntegrityError:
            # QA seeds in parallel: another call made the user first.
            db.session.rollback()
        user = find_user_by_email(email)
        if user is None:
            raise RuntimeError(f'could not create {email}')
    return user


def follow_each_other(first, second):
    """The app lets two users message each other only while each follows the other."""
    first.follow(second)
    second.follow(first)
    db.session.flush()


def seed_received_message(run_id, run, nonce, login_user, copy=''):
    """A user who sent the login user a message, and a user it has not talked to yet.

    Both follow the login user and are followed back, so the Message button shows on their profiles.
    The sender starts the conversation and sends one message through the messaging service, which leaves
    it unread and stores the login user's unread-message notification. Made new on every call: the
    scenarios open that conversation (which marks it read) and start one with the target.

    The scenario that opens the message is carried by several suites, and the scenarios of one call
    share the login user, so the first to open the conversation would leave the others nothing unread.
    A `copy` ('bm', 'ah') makes a sender and a message of its own for one of those suites and returns
    only the sender's ids, as <copy>_message_*; the target is shared and has no copy.
    """
    tag = qa_tag(run_id)
    prefix = f'{copy}_' if copy else ''
    sender = new_user(f'{copy}msgfrom', run, nonce)
    new_users = [sender]
    if not copy:
        target = new_user('msgto', run, nonce)
        new_users.append(target)
    db.session.add_all(new_users)
    db.session.flush()
    for user in new_users:
        follow_each_other(login_user, user)
    conversation = messaging.start_conversation(sender, login_user)[0]
    body = tagged_body(tag, f'{copy} message'.strip(), nonce)
    message = messaging.send_message(sender, conversation, body)
    out = {
        f'{prefix}message_body': body,
        f'{prefix}message_id': message.id,
        f'{prefix}message_conversation_id': conversation.id,
        f'{prefix}message_sender_username': sender.username,
    }
    if not copy:
        out['message_target_username'] = target.username
    return out


def seed_message_pager(run_id, run, login_user):
    """One more conversation than a page holds, so Messages has exactly two pages.

    Each conversation is started by a user of its own (a user may start only a few a day), who follows
    the login user and is followed back and sends one message that the login user has already read. The
    messages are older than anything a later call adds, so the conversations of seed_received_message
    list first. Made once for the QA run and found again by every later call, under a lock, so the page
    count does not grow with the calls. Prints the id of the oldest conversation, which is on page 2.
    """
    per_page = current_app.config['POSTS_PER_PAGE']
    base = utcnow() - timedelta(minutes=MESSAGE_PAGER_MINUTES_AGO)
    oldest = None
    with run_lock(MESSAGE_LOCK_KEY, run_id):
        for number in range(per_page + 1):
            peer = ensure_peer(f'page{number}', run)
            follow_each_other(login_user, peer)
            conversation = messaging.start_conversation(peer, login_user)[0]
            oldest = conversation.id
            started = db.session.scalar(sa.select(DirectMessage.id).where(
                DirectMessage.conversation_id == conversation.id).limit(1))
            if started is not None:
                continue
            message = messaging.send_message(
                peer, conversation, f'{qa_tag(run_id)} paging message {number}')
            messaging.mark_seen(login_user, conversation)
            sent_at = base - timedelta(minutes=number)
            message.created_at = sent_at
            conversation.last_message_at = sent_at
            db.session.commit()
    return {'message_oldest_conversation_id': oldest}


def message_part(name, part):
    """The values of `part`, or {} when the messaging service refuses a row: that costs only the
    scenarios that read them."""
    try:
        values = part()
        db.session.commit()
        return values
    except (Exception, SystemExit):
        db.session.rollback()
        log_part_failure(f'messages: {name}')
        return {}


def seed_messages(run_id, run, nonce, login_user):
    """Add the direct messages the Messages scenarios start from and return the ids they read.

    Everything goes through the app's messaging service, between users who follow each other:
    message_body, message_id, message_conversation_id and message_sender_username name a message the
    login user has received and not read, message_target_username a user it can message and has not,
    and message_oldest_conversation_id the last conversation of a Messages list that has two pages.
    The suites of the bookmark and admin cards carry their own copy of the unread message scenario and
    read bm_message_* and ah_message_*: the same four values for a message of their own.
    """
    out = message_part('the message pager', lambda: seed_message_pager(run_id, run, login_user))
    out.update(message_part('the received message',
                            lambda: seed_received_message(run_id, run, nonce, login_user)))
    for copy in MESSAGE_COPIES:
        out.update(message_part(
            f'the received message of {copy}',
            lambda copy=copy: seed_received_message(run_id, run, nonce, login_user, copy)))
    return out


def seed_admin_hide(run_id, run, nonce, login_user, test_user):
    """Add the rows the admin and hidden-post scenarios start from and return the ids they read.

    Each profile scenario gets an author of its own with a single post, so the Hide, Unhide and
    Hidden controls on that profile are the only ones on it. The QA login user stays a normal user:
    it has one visible and one hidden post of its own, the newest posts, so Home and Explore list them
    first, and bookmarks on one visible and one hidden post, newer than every other bookmark it holds.
    A normal author has one visible and one hidden post. The pager author has one more visible post
    than a page holds and a hidden post newer than all of them: a normal user sees two pages, and an
    admin sees the hidden post on page 1, which moves the visible post at index per_page to page 2.
    The seed test user, a normal user with a password, bookmarks one visible and one hidden post.
    Two admins have a generated password, printed: one stands for the first admin and one for a user
    another admin promoted. Users are inserted directly, so nothing here calls User.claim_first_admin.
    """
    tag = qa_tag(run_id)
    now = datetime.now(timezone.utc)
    older = now - timedelta(hours=3)
    per_page = current_app.config['POSTS_PER_PAGE']

    def post(author, what, hidden=False, at=older):
        return Post(body=tagged_body(tag, what, nonce), author=author, hidden=hidden,
                    timestamp=at)

    def bookmark(user, bookmarked, minutes_ago):
        db.session.add(Bookmark(user_id=user.id, post_id=bookmarked.id,
                                timestamp=now - timedelta(minutes=minutes_ago)))

    def admin_with_password(role):
        user = new_user(role, run, nonce)
        user.is_admin = True
        password = secrets.token_urlsafe(12)
        set_persona_password(user, password)
        return user, password

    roles = ('ahhide', 'ahunhide', 'ahhome', 'ahbmh', 'aha', 'ahpager', 'ahpromo', 'ahnopromo',
             'ahbk', 'ahapi')
    users = {role: new_user(role, run, nonce) for role in roles}
    admin, admin_password = admin_with_password('ahadmin')
    promoted, promoted_password = admin_with_password('ahpromoted')

    api_names = ('reg', 'hide', 'promo', 'norm', 'open', 'bkv', 'bkh')
    api_posts = {name: post(users['ahapi'], f'ah api {name} post', hidden=name == 'bkh')
                 for name in api_names}
    hide_post = post(users['ahhide'], 'ah hide post')
    unhide_post = post(users['ahunhide'], 'ah unhide post', hidden=True)
    home_post = post(users['ahhome'], 'ah home post', hidden=True)
    bmh_post = post(users['ahbmh'], 'ah bookmark hidden post', hidden=True)
    own_visible = post(login_user, 'ah own visible post', at=now)
    own_hidden = post(login_user, 'ah own hidden post', hidden=True, at=now)
    a_visible = post(users['aha'], 'ah author visible post')
    a_hidden = post(users['aha'], 'ah author hidden post', hidden=True)
    bk_visible = post(users['ahbk'], 'ah bookmarked visible post')
    bk_hidden = post(users['ahbk'], 'ah bookmarked hidden post', hidden=True)
    pager_posts = [post(users['ahpager'], f'ah pager post {number}', hidden=number == 0,
                        at=older - timedelta(minutes=number))
                   for number in range(per_page + 2)]
    db.session.add_all([*users.values(), admin, promoted, *api_posts.values(), hide_post,
                        unhide_post, home_post, bmh_post, own_visible, own_hidden,
                        a_visible, a_hidden, bk_visible, bk_hidden, *pager_posts])
    db.session.flush()

    bookmark(login_user, bk_visible, 2)
    bookmark(login_user, bk_hidden, 3)
    bookmark(test_user, api_posts['bkv'], 2)
    bookmark(test_user, api_posts['bkh'], 3)

    ids = {
        'ah_hide_username': users['ahhide'].username,
        'ah_hide_post_id': hide_post.id,
        'ah_unhide_username': users['ahunhide'].username,
        'ah_unhide_post_id': unhide_post.id,
        'ah_own_visible_body': own_visible.body,
        'ah_own_hidden_body': own_hidden.body,
        'ah_a_username': users['aha'].username,
        'ah_a_visible_body': a_visible.body,
        'ah_a_hidden_body': a_hidden.body,
        'ah_bk_visible_id': bk_visible.id,
        'ah_bk_hidden_body': bk_hidden.body,
        'ah_pager_username': users['ahpager'].username,
        'ah_pager_newest_body': pager_posts[1].body,
        'ah_pager_hidden_body': pager_posts[0].body,
        'ah_pager_edge_body': pager_posts[per_page].body,
        'ah_pager_oldest_body': pager_posts[per_page + 1].body,
        'ah_home_username': users['ahhome'].username,
        'ah_home_post_body': home_post.body,
        'ah_bmh_username': users['ahbmh'].username,
        'ah_bmh_post_id': bmh_post.id,
        'ah_bmh_post_body': bmh_post.body,
        'ah_promo_username': users['ahpromo'].username,
        'ah_nopromo_username': users['ahnopromo'].username,
        'ah_admin_username': admin.username,
        'ah_admin_password': admin_password,
        'ah_promoted_username': promoted.username,
        'ah_promoted_password': promoted_password,
    }
    for name in api_names:
        ids[f'ah_api_{name}_post_id'] = api_posts[name].id
    return ids


def summarize_import_report(exit_code, output):
    """What the report of `flask import-legacy` says, as the three strings the suites compare.

    report is the mode and the created/skipped/rejected counts of users and posts, rows the line
    and outcome of every skipped or rejected row it lists, and blank how many of those rows came
    with no reason. A run that failed or printed no counts says so in report.
    """
    if exit_code != 0:
        return {'report': f'failed exit={exit_code}', 'rows': '', 'blank': -1}
    first = (output.strip().splitlines() or [''])[0].lower()
    mode = 'dry-run' if 'dry run' in first else 'applied' if 'applied' in first else 'unknown'
    counts = []
    for label, pattern in LEGACY_COUNTS.items():
        found = pattern.search(output)
        counts.append(f"{label}={'/'.join(found.groups()) if found else 'missing'}")
    listed = [(int(m.group(1)), m.group(2), m.group(3).strip())
              for m in LEGACY_ROW.finditer(output) if m.group(2) != 'created']
    return {'report': ' '.join([mode, *counts]),
            'rows': ' '.join(f'{line}:{outcome}' for line, outcome, _ in sorted(listed)),
            'blank': sum(1 for _, _, reason in listed if not reason)}


def run_legacy_import(path, dry_run):
    """Run the app's `flask import-legacy` on a file, as its operator would, and summarize its report."""
    # Release the seed's own transaction first: the command commits on a session of its own.
    db.session.commit()
    args = ['import-legacy', path] + (['--dry-run'] if dry_run else [])
    result = current_app.test_cli_runner().invoke(args=args)
    if result.exit_code != 0:
        log(f'import-legacy {"--dry-run " if dry_run else ""}exited {result.exit_code}: '
            f'{result.exception!r}')
    return summarize_import_report(result.exit_code, result.output)


def seed_legacy_set(name, with_rejects, runs, folder, run_id, run, nonce):
    """Make one legacy CSV, run the import on it as `runs` says, and return the values it leaves.

    An existing user holds one old post, which the file repeats, so that user's row and that post's
    row are skipped. Two new users and one post each are created. With rejects the file also holds
    a row of the existing user's username under another email, a post by a user nobody has, a post
    over 140 characters and a new post of the existing user: its report is users 2/1/1 and posts
    3/1/2 (created/skipped/rejected) and its skipped and rejected rows are lines 4, 5, 9, 10 and 11
    (line 1 is the header). Without them every row is created or skipped, so a second real run
    reports users 0/3/0 and posts 0/3/0.
    """
    tag = qa_tag(run_id)
    role = f'li{name}'
    existing = new_user(f'{role}e', run, nonce)
    old_post = Post(body=tagged_body(tag, f'legacy {name} old post', nonce), author=existing,
                    timestamp=LEGACY_OLD_POST_AT)
    db.session.add_all([existing, old_post])
    db.session.commit()
    first_name, first_email = user_identity(f'{role}a', run, nonce)
    second_name, second_email = user_identity(f'{role}b', run, nonce)
    ghost_name = user_identity(f'{role}x', run, nonce)[0]
    clash_email = user_identity(f'{role}c', run, nonce)[1]
    first_body = tagged_body(tag, f'legacy {name} first post', nonce)
    second_body = tagged_body(tag, f'legacy {name} second post', nonce)
    new_body = tagged_body(tag, f'legacy {name} new post', nonce)
    long_marker = f'{tag} legacy {name} long post {nonce}'
    stamp = '2020-03-01T{}:00'

    def user_row(username, email, about_me=''):
        return dict.fromkeys(LEGACY_FIELDS, '') | {
            'kind': 'user', 'username': username, 'email': email, 'about_me': about_me}

    def post_row(author, body, at):
        return dict.fromkeys(LEGACY_FIELDS, '') | {
            'kind': 'post', 'author_username': author, 'body': body, 'timestamp': stamp.format(at)}

    rows = [user_row(first_name, first_email, 'a legacy author'),
            user_row(second_name, second_email),
            user_row(existing.username, existing.email)]
    if with_rejects:
        rows.append(user_row(existing.username, clash_email))
    rows += [post_row(first_name, first_body, '10:00'), post_row(second_name, second_body, '10:05')]
    if with_rejects:
        rows.append(post_row(existing.username, new_body, '11:00'))
    rows.append(post_row(existing.username, old_post.body, '09:00'))
    if with_rejects:
        rows += [post_row(ghost_name, tagged_body(tag, f'legacy {name} ghost post', nonce), '12:00'),
                 post_row(first_name, long_marker + ' ' + 'x' * 141, '12:05')]

    path = os.path.join(folder, f'legacy-{name}.csv')
    with open(path, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=LEGACY_FIELDS, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)

    out = {f'li_{name}_u1': first_name, f'li_{name}_u2': second_name, f'li_{name}_e': existing.username,
           f'li_{name}_ghost': ghost_name, f'li_{name}_u1_post': first_body,
           f'li_{name}_e_old_post': old_post.body, f'li_{name}_e_id': existing.id}
    if with_rejects:
        out[f'li_{name}_e_new_post'] = new_body
        out[f'li_{name}_long_marker'] = long_marker
    for suffix, dry_run in runs:
        summary = run_legacy_import(path, dry_run)
        out[f'li_{name}_{suffix}_report'] = summary['report']
        out[f'li_{name}_{suffix}_rows'] = summary['rows']
        out[f'li_{name}_{suffix}_blank'] = summary['blank']
    first_id = db.session.scalar(sa.select(User.id).where(User.username == first_name))
    if first_id is not None:
        out[f'li_{name}_u1_id'] = first_id
    return out


def seed_legacy_import(run_id):
    """Run the legacy import on the three CSV files the legacy import scenarios start from.

    Nothing can run the command from a screen or the API, so this is where it is run, the way its
    operator would: `preview` is only dry-run, so nothing of it may exist afterwards; `applied` is
    dry-run, then the real run; `rerun` is the real run twice. Each file has users and posts of its
    own, named for this call. The values printed are what each report said (see seed_legacy_set)
    and the names and ids to look the result up by. When the app has no such command, or the
    import fails, nothing is printed for it: the other scenarios still start.
    """
    if 'import-legacy' not in current_app.cli.commands:
        log('the app has no import-legacy command: no legacy import rows')
        return {}
    run = slug(run_id)
    nonce = secrets.token_hex(4)
    out = {}
    try:
        with tempfile.TemporaryDirectory() as folder:
            for name, with_rejects, runs in (
                    ('preview', True, (('dry', True),)),
                    ('applied', True, (('dry', True), ('real', False))),
                    ('rerun', False, (('first', False), ('second', False)))):
                out.update(seed_legacy_set(name, with_rejects, runs, folder, run_id, run, nonce))
    except Exception:
        # A broken importer must not stop the other scenarios from starting.
        db.session.rollback()
        log_part_failure('legacy import')
        return {}
    log(f'ran the legacy import on {len(out)} values for QA RUN {run_id}')
    return out


def naive_utc(moment=None):
    """A moment as the moderation models store it: naive UTC."""
    return (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)


def moderation_services():
    """The app's report, decision, appeal and sweep services, or None when the app has none."""
    try:
        from app.moderation.appeals import decide_appeal, file_appeal
        from app.moderation.decisions import decide_reports
        from app.moderation.reports import report_post
        from app.moderation.sweep import run_sweep
        from app.models import Appeal, AuditLog, Notice
    except ImportError:
        return None
    if not hasattr(User, 'is_moderator'):
        return None
    return SimpleNamespace(decide_appeal=decide_appeal, file_appeal=file_appeal,
                           decide_reports=decide_reports, report_post=report_post,
                           run_sweep=run_sweep, Appeal=Appeal, AuditLog=AuditLog, Notice=Notice)


@contextlib.contextmanager
def run_lock(key=MODERATION_LOCK_KEY, run_id=None):
    """Make parallel seed calls take turns on the rows only one scenario reads.

    A Postgres advisory lock, held on a connection of its own for as long as the block runs: the
    services commit, so a lock tied to the seed's own transaction would not last. SQLite needs none.

    With a `run_id` the lock is the pair (key, hash of the run id): it holds back only the other calls
    of that run. The parallel shards of an epic's QA run have run ids of their own and make every row
    of such a block for themselves, so they must not queue behind each other: the runner gives the whole
    call 60 seconds. Without a `run_id` the lock is database wide, for the rows every call shares.
    """
    if db.engine.dialect.name != 'postgresql':
        yield
        return
    if run_id is None:
        lock, unlock, values = 'pg_advisory_lock(:key)', 'pg_advisory_unlock(:key)', {'key': key}
    else:
        lock, unlock = 'pg_advisory_lock(:key, :run)', 'pg_advisory_unlock(:key, :run)'
        values = {'key': key, 'run': zlib.crc32(run_id.encode()) - 2 ** 31}
    with db.engine.connect() as connection:
        connection.execute(sa.text(f'SELECT {lock}'), values)
        try:
            yield
        finally:
            connection.execute(sa.text(f'SELECT {unlock}'), values)
            connection.commit()


def seed_moderation(run_id, login_email):
    """The mo_* values of build_moderation, or {} when the app has no moderation workflow or it fails.

    The rows are made by code that follows the app's frozen contract, so a mismatch must cost only
    the moderation scenarios their data, never the seed of every other suite.
    """
    svc = moderation_services()
    if svc is None:
        log('the app has no moderation workflow: no moderation rows')
        return {}
    try:
        return build_moderation(svc, run_id, login_email)
    except (Exception, SystemExit):
        # tagged_body() and the helpers above end a run with SystemExit: here that costs only these rows.
        db.session.rollback()
        log_part_failure('moderation')
        return {}


def build_moderation(svc, run_id, login_email):
    """Add the rows the moderation scenarios start from and return the ids they read (mo_*).

    Everything another user did is done here through the app's own services, so the notices, the
    audit rows, the automatic hiding at three reports and the posting block are the app's own:
    report_post, decide_reports, file_appeal, decide_appeal and run_sweep. Only the age of a report
    or of a removal is set back by hand, because nothing else can make time pass.

    The users that signed-in scenarios run as are the QA login role users (qa+<run>-<role>@...,
    the address the QA run gives each role, which bin/qa-mint.py signs in): moderator removes and
    warns, mod2 reviews appeals, reporter reports. The roles authrev, authrem, authout, blocked and
    notified each own the profile or inbox of exactly one scenario, so their rows are made once for the
    whole QA run, under a lock, from text with no per-call part. Everything else is per call: authors,
    reporters and moderators of their own, and the API personas, whose generated passwords are
    printed (apirep, apiqm, apidm, apiau, apinorm, apiall, apirn, apiadm).
    Each part is made on its own, so one that fails leaves only its scenarios without rows.
    """
    tag = qa_tag(run_id)
    run = slug(run_id)
    nonce = secrets.token_hex(4)
    now = naive_utc()
    local, domain = login_email.split('@', 1)

    def ensure_user(username, email, **flags):
        user = find_user_by_email(email)
        if user is None:
            db.session.add(User(username=fit_username(username, email), email=email,
                                password_hash=UNUSABLE_PASSWORD_HASH, **flags))
            try:
                db.session.commit()
            except IntegrityError:
                # QA seeds in parallel: another call (or the mint) made the user first.
                db.session.rollback()
            user = find_user_by_email(email)
            if user is None:
                raise RuntimeError(f'could not create {email}')
        if any(getattr(user, name) != value for name, value in flags.items()):
            for name, value in flags.items():
                setattr(user, name, value)
            db.session.commit()
        return user

    def role_user(role, **flags):
        email = f'{local}-{role}@{domain}'
        return ensure_user(email, email, **flags)

    def make_user(label, **flags):
        user = new_user(label, run, nonce)
        for name, value in flags.items():
            setattr(user, name, value)
        db.session.add(user)
        db.session.flush()
        return user

    def api_user(label, **flags):
        user = make_user(label, **flags)
        password = secrets.token_urlsafe(12)
        set_persona_password(user, password)
        return user, password

    def make_post(author, what, minutes_ago=10, shared=False):
        post = Post(body=tagged_body(tag, what, 'shared' if shared else nonce), author=author,
                    timestamp=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
        db.session.add(post)
        db.session.flush()
        return post

    def report(reporter, post, reason='spam', hours_ago=None, note=None):
        row = svc.report_post(reporter, post, reason, note=note)
        if hours_ago is not None:
            row.created_at = now - timedelta(hours=hours_ago)
            db.session.commit()
        return row

    def decide(moderator, post, action, reason=None, note=None, days_ago=None):
        decision = svc.decide_reports(moderator, post, action, reason=reason, note=note)
        if days_ago is not None:
            decision.created_at = now - timedelta(days=days_ago)
            db.session.commit()
        return decision

    def removed_post(author, what, remover, reporter, note, days_ago=None, shared=False):
        """A post a moderator removed on one report, with the note the author is shown."""
        post = make_post(author, what, shared=shared)
        db.session.commit()
        report(reporter, post, 'harassment')
        decide(remover, post, 'remove', reason='harassment', note=note, days_ago=days_ago)
        return post

    def run_part(name, part):
        try:
            values = part()
            db.session.commit()
            return values
        except (Exception, SystemExit):
            db.session.rollback()
            log_part_failure(f'moderation: {name}')
            return {}

    moderator = role_user('moderator', is_moderator=True)
    role_user('mod2', is_moderator=True)
    crowd = [make_user(f'crowd{number}') for number in range(3)]
    helper = make_user('mthree', is_moderator=True)
    db.session.commit()

    def settle(post, status):
        """Put a persona's post back in the moderation state its scenario starts from."""
        hidden = status in ('hidden_pending', 'removed')
        if post.moderation_status != status or post.hidden != hidden:
            post.moderation_status = status
            post.hidden = hidden

    def forget_appeal(post):
        """Delete the appeal a scenario filed on a persona's post, so a second seed of the same run id
        leaves the appeal form there again. The audit rows stay: the audit log is append-only."""
        db.session.execute(sa.delete(svc.Appeal).where(svc.Appeal.post_id == post.id))

    def shared_personas():
        """One profile or inbox per scenario: made by the first seed call of the run, found by the rest.

        A later call, such as a re-seed after a flaky first try of the same run, also puts back what a
        scenario changes: the appeal one files, the notices another reads, the status of a post.
        """
        out = {}
        reporters = [ensure_user(f'qa-mrv-{run}-{number}',
                                 f'qa+{run}-mrv-{number}@{EMAIL_DOMAIN}') for number in range(3)]

        def existing(author, what):
            body = tagged_body(tag, what, 'shared')
            post = db.session.scalar(sa.select(Post).where(Post.user_id == author.id,
                                                           Post.body == body))
            return post, body

        authrev = role_user('authrev')
        post, body = existing(authrev, 'w2 post under review')
        if post is None:
            post = make_post(authrev, 'w2 post under review', shared=True)
            db.session.commit()
            for reporter in reporters:
                report(reporter, post, 'spam')
        settle(post, 'hidden_pending')
        out.update(mo_w2_post_id=post.id, mo_w2_post_body=body, mo_w2_rep_prefix=f'qa-mrv-{run}-')

        authrem = role_user('authrem')
        note = tagged_body(tag, 'w9 removal note', 'shared')
        post, body = existing(authrem, 'w9 removed post')
        if post is None:
            removed_post(authrem, 'w9 removed post', moderator, reporters[0], note, shared=True)
            post, body = existing(authrem, 'w9 removed post')
        forget_appeal(post)
        settle(post, 'removed')
        out.update(mo_w9_post_id=post.id, mo_w9_post_body=body, mo_w9_note=note)

        authout = role_user('authout')
        post, body = existing(authout, 'w14 upheld post')
        if post is None:
            post = removed_post(authout, 'w14 upheld post', moderator, reporters[0],
                                tagged_body(tag, 'w14 removal note', 'shared'), shared=True)
            appeal = svc.file_appeal(authout, post, tagged_body(tag, 'w14 appeal note', 'shared'))
            svc.decide_appeal(helper, appeal, 'uphold')
        settle(post, 'removed')
        out.update(mo_w14_post_body=body)

        blocked = role_user('blocked')
        post, body = existing(blocked, 'w10 warned post 0')
        if post is None:
            for number in range(3):
                warned = make_post(blocked, f'w10 warned post {number}', shared=True)
                db.session.commit()
                report(reporters[number], warned, 'other')
                decide(moderator, warned, 'warn')
        out.update(mo_w10_ready='1')

        notified = role_user('notified')
        post, body = existing(notified, 'w15 removed post')
        if post is None:
            removed_post(notified, 'w15 removed post', moderator, reporters[0],
                         tagged_body(tag, 'w15 removal note', 'shared'), shared=True)
            warned = make_post(notified, 'w15 warned post', shared=True)
            db.session.commit()
            report(reporters[1], warned, 'spam')
            decide(moderator, warned, 'warn')
        db.session.execute(sa.update(svc.Notice).where(svc.Notice.user_id == notified.id)
                           .values(read_at=None))
        out.update(mo_w15_unread=notified.unread_notice_count())
        return out

    def w1_reporter():
        """The reporter follows an author whose post has two reports: the third is the reporter's."""
        reporter = role_user('reporter')
        author = make_user('wone')
        post = make_post(author, 'w1 post to report', minutes_ago=5)
        db.session.commit()
        reporter.follow(author)
        db.session.commit()
        report(crowd[0], post, 'spam')
        report(crowd[1], post, 'harassment')
        return {'mo_w1_author': author.username, 'mo_w1_post_id': post.id,
                'mo_w1_post_body': post.body}

    def w3_roles():
        """Two users the admin changes on the user list: it is paged by username, 25 to a page, and its
        buttons are keyed by user id. A leading '00-' sorts them onto page 1 among the few of their kind."""
        grant = make_user('wgrant', username=f'00-qa-wgrant-{run}-{nonce}')
        revoke = make_user('wrevoke', username=f'00-qa-wrevoke-{run}-{nonce}', is_moderator=True)
        return {'mo_w3_grant_username': grant.username, 'mo_w3_grant_id': grant.id,
                'mo_w3_revoke_username': revoke.username, 'mo_w3_revoke_id': revoke.id}

    def queue_rows():
        """Three reported posts of three authors: two reports 60 hours old, one 30 hours, one 2 hours."""
        out = {}
        queue_mod, password = api_user('apiqm', is_moderator=True)
        for name, hours, reports in (('old', OVERDUE_HOURS, (('spam', 0), ('harassment', 1))),
                                     ('mid', MID_HOURS, (('other', 0),)),
                                     ('new', FRESH_HOURS, (('false_information', 0),))):
            author = make_user(f'q{name}')
            post = make_post(author, f'queue {name} post', minutes_ago=hours * 60 + 30)
            db.session.commit()
            for number, (reason, extra) in enumerate(reports):
                report(crowd[number], post, reason, hours_ago=hours - extra)
            out.update({f'mo_q_{name}_id': post.id, f'mo_q_{name}_author': author.username})
        out.update(mo_q_username=queue_mod.username, mo_q_password=password)
        return out

    def decision_rows():
        decider, password = api_user('apidm', is_moderator=True)
        hidden = make_post(make_user('dhid'), 'api hidden post')
        clean = make_post(make_user('dclean'), 'api clean post')
        own = make_post(decider, 'api moderator own post')
        db.session.commit()
        for reporter in crowd:
            report(reporter, hidden, 'spam')
        report(crowd[0], own, 'other')
        return {'mo_d_username': decider.username, 'mo_d_password': password,
                'mo_d_hidden_id': hidden.id, 'mo_d_clean_id': clean.id, 'mo_d_own_id': own.id}

    def reporter_api():
        reporter, password = api_user('apirep')
        post = make_post(make_user('aone'), 'api post to report')
        own = make_post(reporter, 'api reporter own post')
        db.session.commit()
        return {'mo_a1_username': reporter.username, 'mo_a1_password': password,
                'mo_a1_post_id': post.id, 'mo_a1_own_post_id': own.id}

    def appeal_rows():
        author, password = api_user('apiau')
        db.session.commit()
        fresh = removed_post(author, 'api removed post', moderator, crowd[0], 'QA appeal fresh')
        second = removed_post(author, 'api second removed post', moderator, crowd[2], 'QA appeal second')
        old = removed_post(author, 'api old removed post', moderator, crowd[1], 'QA appeal old',
                           days_ago=OLD_REMOVAL_DAYS)
        visible = make_post(author, 'api visible post')
        return {'mo_a5_username': author.username, 'mo_a5_password': password,
                'mo_a5_removed_id': fresh.id, 'mo_a5_removed2_id': second.id,
                'mo_a5_old_id': old.id, 'mo_a5_visible_id': visible.id}

    def normal_user_rows():
        user, password = api_user('apinorm')
        author = make_user('nauth')
        reported = make_post(author, 'api normal reported post')
        db.session.commit()
        report(crowd[0], reported, 'other')
        removed = removed_post(author, 'api normal removed post', moderator, crowd[1], 'QA normal')
        return {'mo_a3_username': user.username, 'mo_a3_password': password,
                'mo_a3_reported_id': reported.id, 'mo_a3_removed_id': removed.id}

    def notice_rows():
        """Three warnings (the third blocks), the block's end, then a restored and an upheld removal."""
        author, password = api_user('apiall')
        posts = [make_post(author, f'api all post {number}') for number in range(5)]
        db.session.commit()
        for post in posts[:3]:
            report(crowd[0], post, 'other')
            decide(moderator, post, 'warn')
        author.posting_blocked_until = now - timedelta(hours=1)
        db.session.commit()
        svc.run_sweep()
        for post, outcome in zip(posts[3:], ('restore', 'uphold')):
            report(crowd[1], post, 'spam')
            decide(moderator, post, 'remove', reason='spam', note=f'QA notice {outcome}')
            appeal = svc.file_appeal(author, post, f'QA {outcome} appeal')
            svc.decide_appeal(helper, appeal, outcome)
        return {'mo_a7_username': author.username, 'mo_a7_password': password}

    def reporter_notice_rows():
        reporter, password = api_user('apirn')
        author = make_user('rnauth')
        actioned = make_post(author, 'api reporter actioned post')
        dismissed = make_post(author, 'api reporter dismissed post')
        db.session.commit()
        note = tagged_body(tag, 'removal note for the reporter', nonce)
        report(reporter, actioned, 'harassment')
        decide(moderator, actioned, 'remove', reason='harassment', note=note)
        report(reporter, dismissed, 'other')
        decide(moderator, dismissed, 'dismiss')
        return {'mo_a8_username': reporter.username, 'mo_a8_password': password,
                'mo_a8_actioned_id': actioned.id, 'mo_a8_dismissed_id': dismissed.id,
                'mo_a8_note': note, 'mo_a8_moderator': moderator.username}

    def sweep_rows():
        """Reports 60 and 100 hours old, and the sweep run twice by the app's own code."""
        admin, password = api_user('apiadm', is_admin=True)
        overdue = make_post(make_user('sover'), 'sweep overdue post', minutes_ago=OVERDUE_HOURS * 60 + 30)
        escalated = make_post(make_user('sesc'), 'sweep escalated post',
                              minutes_ago=ESCALATED_HOURS * 60 + 30)
        fresh = make_post(make_user('sfresh'), 'sweep fresh post')
        db.session.commit()
        report(crowd[0], overdue, 'spam', hours_ago=OVERDUE_HOURS)
        escalated_report = report(crowd[0], escalated, 'spam', hours_ago=ESCALATED_HOURS)
        report(crowd[0], fresh, 'spam', hours_ago=FRESH_HOURS)
        svc.run_sweep()
        svc.run_sweep()
        return {'mo_s_username': admin.username, 'mo_s_password': password,
                'mo_s_overdue_id': overdue.id, 'mo_s_escalated_id': escalated.id,
                'mo_s_escalated_report_id': escalated_report.id, 'mo_s_fresh_id': fresh.id}

    def decision_scenarios():
        """One reported post per moderator scenario: three reports (hidden), one, one, and appeals."""
        out = {}
        for name, reports in (('w6', 3), ('w7', 1), ('w8', 1)):
            author = make_user(name)
            post = make_post(author, f'{name} reported post')
            db.session.commit()
            for reporter in crowd[:reports]:
                report(reporter, post, 'spam')
            out.update({f'mo_{name}_author': author.username, f'mo_{name}_post_id': post.id,
                        f'mo_{name}_post_body': post.body})
        return out

    def appeal_scenarios():
        out = {}
        for name in ('w11', 'w12', 'w13'):
            author = make_user(name)
            post = removed_post(author, f'{name} removed post', moderator, crowd[0],
                                tagged_body(tag, f'{name} removal note', nonce))
            appeal = svc.file_appeal(author, post, tagged_body(tag, f'{name} appeal note', nonce))
            out.update({f'mo_{name}_author': author.username, f'mo_{name}_post_id': post.id,
                        f'mo_{name}_post_body': post.body, f'mo_{name}_appeal_id': appeal.id})
        return out

    def audit_rows():
        """A reporter, two moderators and an author who each did something, so each has audit rows."""
        reporter = make_user('aurep')
        author = make_user('auauth')
        first, second = make_user('aumod', is_moderator=True), make_user('aumod2', is_moderator=True)
        removed = make_post(author, 'audit removed post')
        warned = make_post(author, 'audit warned post')
        dismissed = make_post(author, 'audit dismissed post')
        db.session.commit()
        for post in (removed, warned, dismissed):
            report(reporter, post, 'spam')
        decide(first, removed, 'remove', reason='spam', note=tagged_body(tag, 'audit note', nonce))
        decide(first, warned, 'warn')
        decide(second, dismissed, 'dismiss')
        appeal = svc.file_appeal(author, removed, tagged_body(tag, 'audit appeal', nonce))
        svc.decide_appeal(helper, appeal, 'uphold')

        def actions(user):
            return db.session.scalars(sa.select(svc.AuditLog.action).where(
                svc.AuditLog.actor_id == user.id).order_by(svc.AuditLog.id)).all()

        return {'mo_au_reporter': reporter.username, 'mo_au_author': author.username,
                'mo_au_post_body': removed.body, 'mo_au_mod': first.username,
                'mo_au_mod2': second.username, 'mo_au_decision_action': actions(first)[0],
                'mo_au_report_action': actions(reporter)[0]}

    out = {}
    with run_lock(run_id=run_id):
        out.update(run_part('the shared personas', shared_personas))
    for name, part in (('the report scenario', w1_reporter), ('the user list', w3_roles),
                       ('the queue', queue_rows), ('the API decisions', decision_rows),
                       ('the API report', reporter_api), ('the API appeal', appeal_rows),
                       ('the refused API calls', normal_user_rows),
                       ('the author notices', notice_rows),
                       ('the reporter notices', reporter_notice_rows),
                       ('the overdue sweep', sweep_rows),
                       ('the moderator decisions', decision_scenarios),
                       ('the appeal reviews', appeal_scenarios), ('the audit log', audit_rows)):
        out.update(run_part(name, part))
    log(f'seeded {len(out)} moderation values for {tag}')
    return out


def ai_moderation_models():
    """The app's rubric, score and re-score models and the publish helper, or None when the app has none."""
    try:
        from app.models import Decision, ModerationScore, RescoreBatch, Report
        from app.moderation import ModerationError
        from app.moderation.rubric import publish_rubric
    except ImportError:
        return None
    return SimpleNamespace(Decision=Decision, ModerationScore=ModerationScore, RescoreBatch=RescoreBatch,
                           Report=Report, ModerationError=ModerationError, publish_rubric=publish_rubric)


def seed_ai_moderation(run_id):
    """The ai_* values of build_ai_moderation, or {} when the app has no AI moderation or it fails.

    Like seed_moderation, the rows follow the app's frozen contract, so a mismatch costs only the AI
    scenarios their data and never the seed of every other suite.
    """
    svc = moderation_services()
    ai = ai_moderation_models()
    if svc is None or ai is None:
        log('the app has no AI moderation: no AI rows')
        return {}
    try:
        return build_ai_moderation(svc, ai, run_id)
    except (Exception, SystemExit):
        db.session.rollback()
        log_part_failure('AI moderation')
        return {}


def build_ai_moderation(svc, ai, run_id):
    """Add the rows the AI moderation scenarios start from and return the ids they read (ai_*).

    Reports and decisions are made by the app's own services. The score rows are written the way the
    scoring engine leaves them (scored, with a dropped criterion, or given up on), because a suite cannot
    ask a model for them; only the age of a report and the time of a decision are set by hand.

    Each call makes its own API personas (an admin and a moderator, whose generated passwords are printed)
    and publishes three rubric versions through the app's publish_rubric, the last one current. Every
    stored score is at an older version, so no post ever has a row at the current version and a re-score
    of the last decision always queues one row. The rubric and the report are global to the app and shared
    by every shard that seeds at the same time: a seed publishes only the false_information description,
    which no scenario edits, and it takes the calibration days from 200 to 499 days back, one with no
    decision at all, under the run lock, so the report's counts for a day are this call's.
    The queue posts have a stored score each and reports 74 to 90 hours old, so they stay on the first
    page of a queue that every shard fills; the calibration day holds seven decisions on score rows of
    one version, a second version has re-score rows on the same posts (a finished batch), and a second
    day holds more disagreements than the report lists. A re-score batch that an earlier call or try left
    running or paused is closed, because only one may be active.
    """
    tag = qa_tag(run_id)
    run = slug(run_id)
    nonce = secrets.token_hex(4)
    now = naive_utc()

    def make_user(label, **flags):
        user = new_user(label, run, nonce)
        for name, value in flags.items():
            setattr(user, name, value)
        db.session.add(user)
        db.session.flush()
        return user

    def api_user(label, **flags):
        user = make_user(label, **flags)
        password = secrets.token_urlsafe(12)
        set_persona_password(user, password)
        return user, password

    def make_post(author, what, written):
        post = Post(body=tagged_body(tag, what, nonce), author=author, timestamp=written)
        db.session.add(post)
        db.session.flush()
        return post

    def reported_post(label, hours_ago=1, author=None, written=None):
        """A post with one open report from the shared reporter, the report back-dated; the post is
        written ten minutes before the report unless `written` says when."""
        written = written or datetime.now(timezone.utc) - timedelta(hours=hours_ago, minutes=10)
        post = make_post(author or make_user(label), f'ai {label} post', written)
        db.session.commit()
        row = svc.report_post(reporter, post, 'spam')
        row.created_at = now - timedelta(hours=hours_ago)
        db.session.commit()
        return post

    def decide(post, action, moment):
        """Decide through the service, then put the decision at `moment` and its reports two hours before it,
        so the time to a decision the transparency page reads is never negative."""
        decision = svc.decide_reports(moderator, post, action,
                                      reason='spam' if action == 'remove' else None)
        decision.created_at = moment
        db.session.execute(sa.update(ai.Report).where(ai.Report.decision_id == decision.id).values(
            created_at=moment - timedelta(hours=2), decided_at=moment))
        db.session.commit()
        return decision

    def criteria_of(case):
        dropped = case.get('dropped', ())
        out = {}
        for name, score in case['scores'].items():
            if name in dropped:
                out[name] = {'score': None, 'rationale': None, 'evidence': [], 'dropped': 'bad_evidence'}
            else:
                out[name] = {'score': score, 'rationale': f'QA rationale {name} {score}',
                             'evidence': [{'start': 0, 'end': AI_EVIDENCE_END}] if score >= 2 else [],
                             'dropped': None}
        return out

    def score_row(post, version, case, source='live', batch=None):
        """The row the engine leaves: scored from `case`, or given up on when `case` is None."""
        row = ai.ModerationScore(post_id=post.id, rubric_version_id=version, source=source,
                                 prompt_version=AI_PROMPT_VERSION, created_at=now,
                                 batch_id=batch.id if batch else None)
        if case is None:
            row.status = 'not_scored'
            row.attempts = AI_FAILED_ATTEMPTS
        else:
            row.status = 'scored'
            row.suggestion = case['suggestion']
            row.max_score = case['max_score']
            row.dropped_count = len(case.get('dropped', ()))
            row.criteria_json = json.dumps(criteria_of(case))
            row.scored_at = now
        db.session.add(row)
        db.session.flush()
        return row

    def free_day():
        """A day 200 to 499 days back with no decision at all, as its midnight. The draw starts at a day taken
        from the nonce and moves on past a day that already holds a decision."""
        first = int(nonce, 16) % AI_DAY_SPAN
        for step in range(AI_DAY_SPAN):
            days_ago = AI_DAY_FIRST + (first + step) % AI_DAY_SPAN
            start = datetime(*(now - timedelta(days=days_ago)).timetuple()[:3])
            busy = db.session.scalar(
                sa.select(sa.func.count()).select_from(ai.Decision).where(
                    ai.Decision.created_at >= start, ai.Decision.created_at < start + timedelta(days=1)))
            if not busy:
                return start
        raise RuntimeError('every day 200 to 499 days back already holds a decision')

    def publish(what):
        """Publish the next rubric version. Seeds of parallel shards publish at the same moment and a version
        number is taken by whoever commits first: the app answers 409 and writes nothing, so ask again."""
        for _ in range(AI_PUBLISH_TRIES):
            try:
                version, created = ai.publish_rubric(
                    admin, {'false_information': tagged_body(tag, what, nonce)})
            except ai.ModerationError as error:
                if error.status != 409:
                    raise
                continue
            if not created:
                raise RuntimeError(f'the {what} rubric changed nothing')
            return version.id
        raise RuntimeError(f'the {what} rubric lost the version number {AI_PUBLISH_TRIES} times')

    def run_part(name, part):
        try:
            values = part()
            db.session.commit()
            return values
        except (Exception, SystemExit):
            db.session.rollback()
            log_part_failure(f'AI moderation: {name}')
            return {}

    admin, admin_password = api_user('aiadm', is_admin=True)
    moderator, moderator_password = api_user('aimod', is_moderator=True)
    reporter = make_user('aicrowd')
    db.session.commit()

    def close_stale_batches():
        for batch in db.session.scalars(sa.select(ai.RescoreBatch).where(
                ai.RescoreBatch.status.in_(('running', 'paused')))).all():
            db.session.execute(sa.delete(ai.ModerationScore).where(
                ai.ModerationScore.batch_id == batch.id,
                ai.ModerationScore.status.in_(('queued', 'scoring'))))
            batch.status = 'done'
            batch.updated_at = now
        return {}

    run_part('the stale re-score batches', close_stale_batches)
    ver_cmp = publish('comparison rubric')
    ver_cal = publish('calibration rubric')
    ver_last = publish('current rubric')

    def queue_rows():
        """Five reported posts with a stored score each, except the oldest, which has no row at all; the
        reports are 74 to 90 hours old, so the oldest report belongs to the post with no row and the newest
        to the highest score. If the app showed a stored score, the order by score would differ from the order
        by age."""
        out = {}
        for name, case, hours in (('none', None, 90), ('ok', 'dismiss', 86), ('drop', 'dropped', 82),
                                  ('warn', 'warn', 78), ('hi', 'remove', 74)):
            post = reported_post(f'q{name}', hours)
            if name != 'none':
                score_row(post, ver_cal, AI_SCORE_CASES[case])
            out[f'ai_q_{name}_id'] = post.id
        return out

    def decision_posts():
        """A post with a stored score of 3 and one the engine gave up on, each for a moderator to decide in a
        scenario; the first has an old report so that it is on the first page of the shared queue."""
        out = {}
        post = reported_post('dec', 72)
        score_row(post, ver_cal, AI_SCORE_CASES['remove'])
        out['ai_dec_post_id'] = post.id
        post = reported_post('un')
        score_row(post, ver_cal, None)
        out['ai_un_post_id'] = post.id
        return out

    cal_posts = []

    def written_before(moment):
        return moment.replace(tzinfo=timezone.utc) - timedelta(hours=3)

    def calibration_rows():
        """The seven decisions of AI_CALIBRATION_CASES on one free day, at minutes 1 to 7 past noon."""
        day = free_day()
        decisions = []
        for number, (case, action) in enumerate(AI_CALIBRATION_CASES, start=1):
            moment = day + timedelta(hours=12, minutes=number)
            post = reported_post(f'cal{number}', written=written_before(moment))
            score_row(post, ver_cal, AI_SCORE_CASES[case] if case else None)
            decisions.append(decide(post, action, moment))
            cal_posts.append(post)
        return {'ai_cal_day': day.date().isoformat(), 'ai_cal_d1_id': decisions[0].id,
                'ai_cal_d2_id': decisions[1].id, 'ai_cal_d2_post': cal_posts[1].id,
                'ai_cal_d5_id': decisions[4].id, 'ai_cal_d5_post': cal_posts[4].id}

    def rescore_rows():
        """A finished batch of four re-score rows at the comparison version, on posts of the calibration day."""
        batch = ai.RescoreBatch(rubric_version_id=ver_cmp, requested_limit=AI_BATCH_LIMIT, total=4,
                                skipped=AI_BATCH_SKIPPED, status='done', created_by_id=admin.id,
                                created_at=now, updated_at=now)
        db.session.add(batch)
        db.session.flush()
        for post, case in ((cal_posts[0], 'dismiss'), (cal_posts[1], 'warn'), (cal_posts[6], 'dropped'),
                           (cal_posts[2], None)):
            score_row(post, ver_cmp, AI_SCORE_CASES[case] if case else None, source='rescore', batch=batch)
        return {'ai_batch_id': batch.id}

    def cap_rows():
        """More disagreements than the report lists: each post scored remove and dismissed, one per minute.
        These are the last decisions the call makes, and their rows are at an older version than the current."""
        day = free_day()
        author = make_user('aibigau')
        decisions = []
        for number in range(AI_CAP_DECISIONS):
            moment = day + timedelta(hours=13, minutes=number)
            post = reported_post(f'cap{number}', author=author, written=written_before(moment))
            score_row(post, ver_cal, AI_SCORE_CASES['remove'])
            decisions.append(decide(post, 'dismiss', moment))
        return {'ai_big_day': day.date().isoformat(), 'ai_big_newest_id': decisions[-1].id,
                'ai_big_oldest_id': decisions[0].id}

    out = {'ai_admin_username': admin.username, 'ai_admin_password': admin_password,
           'ai_mod_username': moderator.username, 'ai_mod_password': moderator_password,
           'ai_nonce': nonce, 'ai_ver_cal': ver_cal, 'ai_ver_cmp': ver_cmp, 'ai_ver_last': ver_last}
    out.update(run_part('the queue', queue_rows))
    out.update(run_part('the decision posts', decision_posts))
    with run_lock():
        out.update(run_part('the calibration day', calibration_rows))
        out.update(run_part('the finished batch', rescore_rows))
        out.update(run_part('the disagreement cap', cap_rows))
    log(f'seeded {len(out)} AI moderation values for {tag}')
    return out


try:
    from app import models as app_models
except ImportError:
    app_models = None

HAS_DM = app_models is not None and hasattr(app_models, 'DirectMessage')


def messaging_services():
    """The app's direct message modules, or None when the app has none."""
    if not HAS_DM:
        return None
    try:
        from app.messaging import blocks, reports, service
    except ImportError:
        return None
    return SimpleNamespace(blocks=blocks, reports=reports, service=service)


def direct_message_image():
    """A PNG larger than the 1600 px limit, run through the app's own upload processing."""
    from io import BytesIO

    from PIL import Image
    from werkzeug.datastructures import FileStorage

    from app.messaging.images import process_upload

    buffer = BytesIO()
    Image.new('RGB', DIRECT_MESSAGE_IMAGE_SIZE, (30, 120, 200)).save(buffer, 'PNG')
    buffer.seek(0)
    return process_upload(FileStorage(stream=buffer, filename='qa-direct-message.png',
                                      content_type='image/png'))


class DirectMessageSeed:
    """Makes the users, conversations and messages the direct message scenarios start from.

    Everything another user did goes through the app's own code: start_conversation, send_message,
    mark_seen, unsend_message and clear_conversation of the messaging service, block_user and
    unblock_user of the block module, report_message of the report module, and process_upload for the
    image. The only things written to the models directly are the ones no service can do: how old a
    message is (nothing else can make time pass), the unread state a scenario put back, and the
    conversations a scenario started or filled, which a later seed of the same run deletes again.

    Every row is keyed by the QA run and never by the call, so a second call of the run (the other
    group of scenarios, or a retry) finds the same users, conversations and messages and prints the
    same ids. Each signed-in scenario has a role user of its own (the dm* roles of bin/qa-mint.py), and
    the API scenarios have a persona whose password is made from the run, so it does not change between
    calls. Users made here follow only each other: no existing user's follows or posts are touched.
    Each part is made on its own, so one that fails leaves only its scenarios without rows.
    """

    def __init__(self, svc, run_id, login_email):
        self.svc = svc
        self.models = app_models
        self.run_id = run_id
        self.tag = qa_tag(run_id)
        self.run = slug(run_id)
        self.local, self.domain = login_email.split('@', 1)
        self.secret = str(current_app.config.get('SECRET_KEY') or '')
        self.out = {}

    def account(self, username, email):
        user = find_user_by_email(email)
        if user is None:
            db.session.add(User(username=fit_username(username, email), email=email,
                                password_hash=UNUSABLE_PASSWORD_HASH))
            try:
                db.session.commit()
            except IntegrityError:
                # QA seeds in parallel: another call (or the mint) made the user first.
                db.session.rollback()
            user = find_user_by_email(email)
            if user is None:
                raise RuntimeError(f'could not create {email}')
        return user

    def role_user(self, role):
        email = f'{self.local}-{role}@{self.domain}'
        return self.account(email, email)

    def peer(self, label):
        return self.account(f'qa-dm-{self.run}-{label}', f'qa+{self.run}-dm-{label}@{EMAIL_DOMAIN}')

    def persona(self, label):
        """A user the API scenarios sign in as: its Basic credential is printed, base64 encoded."""
        user = self.peer(label)
        password = hashlib.sha256(
            f'{self.secret}|{self.run_id}|{label}'.encode()).hexdigest()[:24]
        if user.password_hash is None or not user.check_password(password):
            set_persona_password(user, password)
            db.session.commit()
        credentials = f'{user.username}:{password}'.encode()
        self.out[f'dm_{label}_basic'] = base64.b64encode(credentials).decode()
        return user

    def follow_both(self, first, second):
        first.follow(second)
        second.follow(first)
        db.session.commit()

    def conversation(self, creator, other):
        conversation, _ = self.svc.service.start_conversation(creator, other)
        db.session.commit()
        return conversation

    def find_message(self, conversation_id, key):
        message = self.models.DirectMessage
        return db.session.scalar(
            sa.select(message.id).where(message.conversation_id == conversation_id,
                                        message.body == f'{key} {self.tag}').order_by(message.id))

    def message(self, conversation, sender, key, minutes_ago=0, **attachment):
        """Send the message once; the key is the short text a scenario looks for, before the tag."""
        found = self.find_message(conversation.id, key)
        if found is not None:
            return found
        self.svc.service.send_message(sender, conversation, f'{key} {self.tag}', **attachment)
        db.session.commit()
        found = self.find_message(conversation.id, key)
        if found is None:
            raise RuntimeError(f'the message {key} was not stored')
        if minutes_ago:
            self.age(found, created_at=naive_utc() - timedelta(minutes=minutes_ago))
        return found

    def age(self, message_id, **columns):
        """Move a message back in time, and the last_message_at of its conversation with it."""
        message = db.session.get(self.models.DirectMessage, message_id)
        for name, value in columns.items():
            setattr(message, name, value)
        db.session.flush()
        conversation = db.session.get(self.models.Conversation, message.conversation_id)
        conversation.last_message_at = db.session.scalar(
            sa.select(sa.func.max(self.models.DirectMessage.created_at)).where(
                self.models.DirectMessage.conversation_id == conversation.id))
        db.session.commit()

    def unsent(self, sender, message_id):
        """Unsend the message, as its sender would inside the ten minute window."""
        message = db.session.get(self.models.DirectMessage, message_id)
        if message.deleted_at is None:
            self.svc.service.unsend_message(sender, message)
            db.session.commit()

    def make_unread(self, conversation_id, viewer):
        """Put back the unread state of a conversation a scenario opened, and the badge with it."""
        message = self.models.DirectMessage
        db.session.execute(
            sa.update(message).where(message.conversation_id == conversation_id,
                                     message.sender_id != viewer.id,
                                     message.deleted_at.is_(None)).values(seen_at=None))
        db.session.commit()
        viewer = db.session.get(User, viewer.id)
        viewer.add_notification('unread_message_count', viewer.unread_message_count())
        db.session.commit()

    def block(self, blocker, blocked, present):
        if present:
            self.svc.blocks.block_user(blocker, blocked)
        else:
            self.svc.blocks.unblock_user(blocker, blocked)

    def conversation_between(self, first, second):
        low, high = self.models.Conversation.pair_ids(first.id, second.id)
        conversation = self.models.Conversation
        return db.session.scalar(sa.select(conversation).where(
            conversation.user_low_id == low, conversation.user_high_id == high))

    def drop_conversation(self, first, second):
        """Delete the conversation of two users with everything in it, so a scenario can start it again."""
        conversation = self.conversation_between(first, second)
        if conversation is None:
            return
        models = self.models
        ids = sa.select(models.DirectMessage.id).where(
            models.DirectMessage.conversation_id == conversation.id)
        db.session.execute(sa.delete(models.DirectMessageImage).where(
            models.DirectMessageImage.message_id.in_(ids)))
        db.session.execute(sa.delete(models.DirectMessage).where(
            models.DirectMessage.conversation_id == conversation.id))
        db.session.execute(sa.delete(models.ConversationParticipant).where(
            models.ConversationParticipant.conversation_id == conversation.id))
        db.session.execute(sa.delete(models.Conversation).where(
            models.Conversation.id == conversation.id))
        db.session.commit()

    def reset_extra(self, conversation_id, keep):
        """Delete the messages a scenario sent in a conversation, keeping the seeded ones."""
        message = self.models.DirectMessage
        db.session.execute(sa.delete(message).where(message.conversation_id == conversation_id,
                                                    message.id.not_in(list(keep) or [0])))
        conversation = db.session.get(self.models.Conversation, conversation_id)
        conversation.last_message_at = db.session.scalar(
            sa.select(sa.func.max(message.created_at)).where(
                message.conversation_id == conversation_id))
        db.session.commit()

    def uncleared(self, conversation_id, user):
        """Put back the whole history of a conversation a scenario deleted for its user."""
        participant = self.models.ConversationParticipant
        db.session.execute(sa.update(participant).where(
            participant.conversation_id == conversation_id,
            participant.user_id == user.id).values(cleared_at=None))
        db.session.commit()

    def report(self, reporter, message_id, reason):
        """File the report through the report module, once per reporter and message."""
        report = self.models.MessageReport
        found = db.session.scalar(sa.select(report.id).where(
            report.reporter_id == reporter.id, report.message_id == message_id))
        if found is None:
            self.svc.reports.report_message(
                reporter, db.session.get(self.models.DirectMessage, message_id), reason)
            db.session.commit()

    def forget_report(self, reporter, message_id):
        report = self.models.MessageReport
        db.session.execute(sa.delete(report).where(report.reporter_id == reporter.id,
                                                   report.message_id == message_id))
        db.session.commit()

    def reopen(self, message_id):
        """Put a reported message back as the admins found it: its reports open, the message not deleted."""
        models = self.models
        db.session.execute(sa.update(models.MessageReport).where(
            models.MessageReport.message_id == message_id).values(
                status='open', decided_at=None, decision_id=None))
        db.session.execute(sa.update(models.DirectMessage).where(
            models.DirectMessage.id == message_id).values(deleted_at=None, deleted_by_id=None))
        db.session.commit()

    def reported(self, label, reason):
        """A message one user sent to another, which the other reported: the admins' reports start here."""
        sender, reporter = self.peer(f'{label}s'), self.peer(f'{label}r')
        self.follow_both(sender, reporter)
        conversation = self.conversation(sender, reporter)
        message_id = self.message(conversation, sender, f'dm-{label}-1', minutes_ago=10)
        self.report(reporter, message_id, reason)
        self.reopen(message_id)
        return conversation.id, message_id

    def part_start(self):
        user, peer = self.role_user('dmstart'), self.peer('startpeer')
        self.follow_both(user, peer)
        self.drop_conversation(user, peer)
        self.out['dm_start_peer'] = peer.username

    def part_long(self):
        user, peer = self.role_user('dmlen'), self.peer('lenwpeer')
        self.follow_both(user, peer)
        conversation = self.conversation(peer, user)
        first = self.message(conversation, peer, 'dm-lenw-1', minutes_ago=10)
        self.reset_extra(conversation.id, [first])
        self.out['dm_len_cid'] = conversation.id

    def part_list(self):
        user = self.role_user('dmlist')
        old_peer, new_peer = self.peer('listold'), self.peer('listnew')
        for peer in (old_peer, new_peer):
            self.follow_both(user, peer)
        old = self.conversation(old_peer, user)
        self.message(old, old_peer, 'dm-listold-1', minutes_ago=180)
        new = self.conversation(new_peer, user)
        self.message(new, new_peer, 'dm-listnew-1', minutes_ago=30)
        self.message(new, new_peer, 'dm-listnew-2', minutes_ago=5)
        for conversation in (old, new):
            self.make_unread(conversation.id, user)
        self.out.update(dm_list_old_peer=old_peer.username, dm_list_new_peer=new_peer.username,
                        dm_list_old_cid=old.id, dm_list_new_cid=new.id)

    def part_read(self):
        user = self.role_user('dmread')
        peer_a, peer_b = self.peer('reada'), self.peer('readb')
        for peer in (peer_a, peer_b):
            self.follow_both(user, peer)
        first = self.conversation(peer_a, user)
        self.message(first, peer_a, 'dm-reada-1', minutes_ago=40)
        last_a = self.message(first, peer_a, 'dm-reada-2', minutes_ago=30)
        second = self.conversation(peer_b, user)
        self.message(second, peer_b, 'dm-readb-1', minutes_ago=20)
        for conversation in (first, second):
            self.make_unread(conversation.id, user)
        self.out.update(dm_read_a_cid=first.id, dm_read_a_peer=peer_a.username,
                        dm_read_a_mid=last_a, dm_read_b_cid=second.id)

    def part_seen(self):
        user = self.role_user('dmseen')
        opened_by, left_closed = self.peer('seenopen'), self.peer('seenclosed')
        for peer in (opened_by, left_closed):
            self.follow_both(user, peer)
        opened = self.conversation(user, opened_by)
        opened_mid = self.message(opened, user, 'dm-seenopen-1', minutes_ago=30)
        self.svc.service.mark_seen(opened_by, opened)
        db.session.commit()
        closed = self.conversation(user, left_closed)
        closed_mid = self.message(closed, user, 'dm-seenclosed-1', minutes_ago=30)
        self.out.update(dm_seen_open_cid=opened.id, dm_seen_open_mid=opened_mid,
                        dm_seen_open_peer=opened_by.username, dm_seen_closed_cid=closed.id,
                        dm_seen_closed_mid=closed_mid, dm_seen_closed_peer=left_closed.username)

    def part_deleted(self):
        user, peer, empty_peer = self.role_user('dmdel'), self.peer('delpeer'), self.peer('delbpeer')
        for other in (peer, empty_peer):
            self.follow_both(user, other)
        conversation = self.conversation(peer, user)
        live = self.message(conversation, peer, 'dm-dellive-1', minutes_ago=30)
        theirs = self.message(conversation, peer, 'dm-delgone-1')
        self.unsent(peer, theirs)
        self.age(theirs, created_at=naive_utc() - timedelta(minutes=20))
        empty = self.conversation(empty_peer, user)
        self.reset_extra(empty.id, [])
        self.out.update(dm_del_cid=conversation.id, dm_del_live_mid=live, dm_del_gone_mid=theirs,
                        dm_del_b_cid=empty.id)

    def part_block(self):
        user, peer = self.role_user('dmblock'), self.peer('blockpeer')
        self.block(user, peer, False)
        self.block(peer, user, False)
        self.follow_both(user, peer)
        conversation = self.conversation(peer, user)
        first = self.message(conversation, peer, 'dm-block-1', minutes_ago=10)
        self.reset_extra(conversation.id, [first])
        self.out.update(dm_block_peer=peer.username, dm_block_cid=conversation.id)

    def part_unblock(self):
        user, peer = self.role_user('dmunblock'), self.peer('unblockpeer')
        self.block(user, peer, False)
        self.follow_both(user, peer)
        conversation = self.conversation(peer, user)
        self.message(conversation, peer, 'dm-unblock-1', minutes_ago=10)
        self.block(user, peer, True)
        self.out.update(dm_unblock_peer=peer.username, dm_unblock_cid=conversation.id)

    def part_rate_web(self):
        user = self.role_user('dmrate')
        for number in range(DIRECT_MESSAGE_RATE_CONVERSATIONS):
            other = self.peer(f'wr{number}')
            self.follow_both(user, other)
            self.conversation(user, other)
        last = self.peer(f'wr{DIRECT_MESSAGE_RATE_CONVERSATIONS}')
        self.follow_both(user, last)
        self.out['dm_rate_peer'] = last.username

    def part_privacy(self):
        user = self.role_user('dmpriv')
        user.message_privacy = 'follow_back'
        db.session.commit()

    def part_clear(self):
        user, peer = self.role_user('dmclear'), self.peer('clearpeer')
        self.follow_both(user, peer)
        conversation = self.conversation(peer, user)
        first = self.message(conversation, peer, 'dm-clear-1', minutes_ago=15)
        last = self.message(conversation, peer, 'dm-clear-2', minutes_ago=10)
        self.uncleared(conversation.id, user)
        self.reset_extra(conversation.id, [first, last])
        self.out.update(dm_clear_cid=conversation.id, dm_clear_mid=last,
                        dm_clear_peer=peer.username)

    def part_report(self):
        user, peer = self.role_user('dmreport'), self.peer('reportpeer')
        self.follow_both(user, peer)
        conversation = self.conversation(peer, user)
        message_id = self.message(conversation, peer, 'dm-report-1', minutes_ago=10)
        self.forget_report(user, message_id)
        self.out.update(dm_report_cid=conversation.id, dm_report_mid=message_id)

    def part_admin_reports(self):
        cid, mid = self.reported('repl', 'harassment')
        self.out.update(dm_rep_cid=cid, dm_rep_mid=mid, dm_rep_key='dm-repl-1')
        for name, label, reason in (('dis', 'decdis', 'spam'), ('rem', 'decrem', 'harassment'),
                                    ('warn', 'decwarn', 'other')):
            _, mid = self.reported(label, reason)
            self.out[f'dm_{name}_mid'] = mid

    def part_image(self):
        user, peer = self.role_user('dmimg'), self.peer('imgpeer')
        self.follow_both(user, peer)
        conversation = self.conversation(peer, user)
        image_id = self.message(conversation, peer, 'dm-img-1', minutes_ago=10,
                                image=direct_message_image())
        gif_id = self.message(conversation, peer, 'dm-gif-1', minutes_ago=5, gif_url=GIF_URL)
        stored = db.session.get(self.models.DirectMessageImage, image_id)
        self.out.update(dm_img_cid=conversation.id, dm_img_mid=image_id, dm_gif_mid=gif_id,
                        dm_img_peer=peer.username, dm_img_longest=max(stored.width, stored.height))

    def part_api_start(self):
        persona = self.persona('apistart')
        mutual, nobody = self.peer('startmut'), self.peer('startnob')
        follows_only = self.peer('startnon')
        self.follow_both(persona, mutual)
        self.follow_both(persona, nobody)
        persona.follow(follows_only)
        nobody.message_privacy = 'nobody'
        db.session.commit()
        self.out.update(dm_start_target=mutual.username, dm_nonfollow_target=follows_only.username,
                        dm_nobody_target=nobody.username)

    def part_api_list(self):
        persona = self.persona('apilist')
        old_peer, new_peer = self.peer('lstold'), self.peer('lstnew')
        for peer in (old_peer, new_peer):
            self.follow_both(persona, peer)
        old = self.conversation(old_peer, persona)
        self.message(old, old_peer, 'dm-lstold-1', minutes_ago=240)
        new = self.conversation(new_peer, persona)
        self.message(new, new_peer, 'dm-lstnew-1', minutes_ago=30)
        self.message(new, new_peer, 'dm-lstnew-2', minutes_ago=5)
        for conversation in (old, new):
            self.make_unread(conversation.id, persona)
        self.out.update(dm_apilist_old_peer=old_peer.username, dm_apilist_new_peer=new_peer.username)

    def part_api_page(self):
        persona, peer = self.persona('apipage'), self.peer('pagepeer')
        self.follow_both(persona, peer)
        conversation = self.conversation(peer, persona)
        for number in range(DIRECT_MESSAGE_PAGE_MESSAGES):
            sender = peer if number % 2 == 0 else persona
            self.message(conversation, sender, f'dm-page-{number}', minutes_ago=200 - number)
        self.out['dm_apipage_cid'] = conversation.id

    def part_api_length(self):
        persona, peer = self.persona('apilen'), self.peer('lenpeer')
        self.follow_both(persona, peer)
        conversation = self.conversation(peer, persona)
        self.message(conversation, peer, 'dm-len-1', minutes_ago=10)
        self.out['dm_apilen_cid'] = conversation.id

    def part_api_unsend(self):
        persona, peer = self.persona('apiunsend'), self.peer('unspeer')
        self.follow_both(persona, peer)
        conversation = self.conversation(peer, persona)
        old = self.message(conversation, persona, 'dm-unsend-old', minutes_ago=120)
        self.out.update(dm_apiunsend_cid=conversation.id, dm_apiunsend_old_mid=old)

    def part_api_blocker(self):
        persona, peer = self.persona('apiblocker'), self.peer('blkrpeer')
        self.block(persona, peer, False)
        self.follow_both(persona, peer)
        conversation = self.conversation(peer, persona)
        self.message(conversation, peer, 'dm-blocker-1', minutes_ago=10)
        self.out.update(dm_apiblocker_peer=peer.username, dm_apiblocker_cid=conversation.id)

    def part_api_blocked(self):
        persona, blocker = self.persona('apiblocked'), self.peer('blockedby')
        self.block(blocker, persona, False)
        self.follow_both(persona, blocker)
        conversation = self.conversation(blocker, persona)
        self.message(conversation, blocker, 'dm-blocked-1', minutes_ago=10)
        self.block(blocker, persona, True)
        self.out['dm_apiblocked_cid'] = conversation.id

    def part_api_rate(self):
        persona = self.persona('apirate')
        first = None
        for number in range(DIRECT_MESSAGE_RATE_CONVERSATIONS):
            other = self.peer(f'rate{number}')
            self.follow_both(persona, other)
            self.conversation(persona, other)
            first = first or other
        last = self.peer(f'rate{DIRECT_MESSAGE_RATE_CONVERSATIONS}')
        self.follow_both(persona, last)
        self.out.update(dm_apirate_target=last.username, dm_apirate_existing=first.username)

    def part_api_msgrate(self):
        persona, peer = self.persona('apimsgrate'), self.peer('msgratepeer')
        self.follow_both(persona, peer)
        conversation = self.conversation(peer, persona)
        # The messages a scenario sent inside the last minute would count against the limit again.
        self.reset_extra(conversation.id, [])
        self.out['dm_apimsgrate_cid'] = conversation.id

    def part_api_stranger(self):
        self.persona('apistrg')
        first, second = self.peer('strga'), self.peer('strgb')
        self.follow_both(first, second)
        conversation = self.conversation(first, second)
        self.message(conversation, first, 'dm-strg-1', minutes_ago=10)
        self.out['dm_apistrg_cid'] = conversation.id

    def part_api_cleared(self):
        persona, peer = self.persona('apiclrd'), self.peer('clrpeer')
        self.follow_both(persona, peer)
        conversation = self.conversation(peer, persona)
        self.message(conversation, peer, 'dm-clrd-1', minutes_ago=20)
        self.message(conversation, persona, 'dm-clrd-2', minutes_ago=10)
        self.svc.service.clear_conversation(peer, conversation)
        db.session.commit()
        self.out['dm_apiclrd_cid'] = conversation.id

    def make_all(self):
        """Run every part and return the values they printed.

        A part that fails prints dm_failed_<part> with its error class instead, so the QA report's list
        of printed ids names it: the seed's stderr does not reach that report.
        """
        parts = [(name[len('part_'):], getattr(self, name)) for name in dir(self)
                 if name.startswith('part_')]
        for name, part in parts:
            try:
                part()
                db.session.commit()
            except (Exception, SystemExit) as error:
                db.session.rollback()
                log_part_failure(f'direct messages: {name}')
                self.out[f'dm_failed_{name}'] = type(error).__name__
        return self.out


def seed_direct_messages(run_id, login_email):
    """The dm_* values of DirectMessageSeed, or {} when the app has no direct messages.

    The rows are made by code that follows the app's frozen contract, so a mismatch must cost only
    the direct message scenarios their data, never the seed of every other suite. A failure prints
    dm_failed_seed (or dm_failed_<part>, see DirectMessageSeed.make_all) with the error class.
    """
    svc = messaging_services()
    if svc is None:
        log('the app has no direct messages: no direct message rows')
        return {}
    try:
        with run_lock(DIRECT_MESSAGE_LOCK_KEY, run_id):
            out = DirectMessageSeed(svc, run_id, login_email).make_all()
    except (Exception, SystemExit) as error:
        db.session.rollback()
        log_part_failure('direct messages')
        return {'dm_failed_seed': type(error).__name__}
    log(f'seeded {len(out)} direct message values for QA RUN {run_id}')
    return out


def events_services():
    """The app's event service, models and job, or None when the app has no events."""
    try:
        from app.events import service
        from app.models import Event, EventRsvp, Notice
    except ImportError:
        return None
    try:
        from app.events.jobs import run_events_job
    except ImportError:
        run_events_job = None
    return SimpleNamespace(service=service, Event=Event, EventRsvp=EventRsvp, Notice=Notice,
                           run_events_job=run_events_job)


def seed_events(run_id, login_email):
    """The ev_* values of build_events, or {} when the app has no events or it fails.

    The rows are made by code that follows the app's frozen contract, so a mismatch must cost only
    the event scenarios their data, never the seed of every other suite.
    """
    svc = events_services()
    if svc is None:
        log('the app has no events: no event rows')
        return {}
    try:
        return build_events(svc, run_id, login_email)
    except (Exception, SystemExit):
        db.session.rollback()
        log_part_failure('events')
        return {}


def run_events_job_twice(svc):
    """Run the events job twice in a row, the way its timer would, so a scenario reads what both passes left."""
    db.session.commit()
    for _ in range(2):
        if svc.run_events_job is not None:
            counts = svc.run_events_job()
        else:
            result = current_app.test_cli_runner().invoke(args=['events-job'])
            if result.exit_code != 0:
                raise RuntimeError(f'events-job exited {result.exit_code}: {result.exception!r}')
            counts = ' '.join(result.output.split())
        log(f'events job: {counts}')
        db.session.expire_all()


def build_events(svc, run_id, login_email):
    """Add the rows the event scenarios start from and return the ids and texts they read (ev_*).

    Everything another user did is done here through the app's own event service, so the
    waitlist order, the promotion, the notices of a cancel or an edit and the reminders are the app's
    own: create_event, set_rsvp, cancel_event, update_event and the events job (run twice, as its timer
    would). Only the time of an event that must already be over or under way is set back by hand,
    because the service refuses a start in the past and nothing else can make time pass.

    The signed-in scenarios run as the QA login user, who hosts or answers the events they act on. Every
    other user is made per call. The API personas (api, pg, pm, pn, pw, pw1, pw2, rem, remm) get a generated
    password, printed as the ready `Authorization` value of a Basic sign-in (ev_<persona>_basic).
    Each part is made on its own, so one that fails leaves only its scenarios without rows.
    """
    service = svc.service
    tag = qa_tag(run_id)
    run = slug(run_id)
    nonce = secrets.token_hex(4)
    now = naive_utc()
    login_user = ensure_login_user(login_email)
    db.session.commit()
    counter = []

    def make_user(label):
        user = new_user(label, run, nonce)
        db.session.add(user)
        db.session.flush()
        return user

    def filler():
        counter.append(1)
        return make_user(f'f{len(counter)}')

    def api_user(label):
        user = make_user(label)
        password = secrets.token_urlsafe(12)
        set_persona_password(user, password)
        db.session.flush()
        credentials = f'{user.username}:{password}'.encode()
        return user, 'Basic ' + base64.b64encode(credentials).decode()

    def named(what):
        text = f'{tag} {what} {nonce}'
        if len(text) > EVENT_TITLE_MAX:
            raise RuntimeError(f'QA_RUN_ID is too long: a title tagged with it passes {EVENT_TITLE_MAX}')
        return text

    def day(days, hour=10):
        return (now + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)

    def when_text(start, end=None):
        text = f'{start:%Y-%m-%d %H:%M} UTC'
        return text + (f' to {end:%H:%M} UTC' if end is not None else '')

    def make_event(host, what, start, end=None, country=EVENT_COUNTRY_HOME, capacity=None,
                   cohosts=(), publish=True):
        fields = {'title': named(what), 'description': f'{tag} {what} description {nonce}',
                  'place': f'{tag} {what} hall {nonce}', 'country': country,
                  'date': f'{start:%Y-%m-%d}', 'start_time': f'{start:%H:%M}'}
        if end is not None:
            fields['end_time'] = f'{end:%H:%M}'
        if capacity is not None:
            fields['capacity'] = capacity
        if cohosts:
            fields['cohosts'] = list(cohosts)
        return service.create_event(host, fields, publish=publish)

    def answer(user, event, status, expected=None):
        row = service.set_rsvp(user, event, status)
        if expected is not None and row.status != expected:
            raise RuntimeError(f'{status} was recorded as {row.status}, not {expected}')
        return row

    def set_back(event, starts_at, ends_at=None):
        row = db.session.get(svc.Event, event.id)
        row.starts_at = starts_at
        row.ends_at = ends_at if ends_at is not None else starts_at + timedelta(hours=3)
        row.end_explicit = ends_at is not None
        db.session.commit()

    def rsvp_status(user, event):
        row = db.session.scalar(sa.select(svc.EventRsvp).where(
            svc.EventRsvp.event_id == event.id, svc.EventRsvp.user_id == user.id))
        return row.status if row is not None else None

    def notice_ids(user, kind, event):
        rows = db.session.scalars(sa.select(svc.Notice).where(
            svc.Notice.user_id == user.id, svc.Notice.kind == kind).order_by(svc.Notice.id)).all()
        found = []
        for row in rows:
            try:
                data = json.loads(row.data_json)
            except ValueError:
                continue
            if isinstance(data, dict) and data.get('event_id') == event.id:
                found.append(row.id)
        return found

    host = make_user('host')
    db.session.commit()

    def part_api():
        _, basic = api_user('api')
        return {'ev_api_basic': basic}

    def part_view():
        start, end = day(9), day(9, 12)
        view = make_event(host, 'view', start, end=end, country=EVENT_COUNTRY_VIEW)
        published = make_event(host, 'host published', day(8), country=EVENT_COUNTRY_DRAFTS)
        draft = make_event(host, 'host draft', day(8), country=EVENT_COUNTRY_DRAFTS, publish=False)
        own_draft = make_event(login_user, 'own draft', day(8), country=EVENT_COUNTRY_DRAFTS, publish=False)
        return {'ev_view_cty': EVENT_COUNTRY_VIEW, 'ev_drafts_cty': EVENT_COUNTRY_DRAFTS,
                'ev_view_id': view.id, 'ev_view_title': view.title,
                'ev_view_desc': view.description, 'ev_view_place': view.place,
                'ev_view_when': when_text(start, end), 'ev_hostpub_id': published.id,
                'ev_hostpub_title': published.title, 'ev_hostdraft_id': draft.id,
                'ev_draft_id': own_draft.id}

    def part_endcheck():
        start, end = day(6), day(6, 12)
        event = make_event(login_user, 'end check', start, end=end)
        return {'ev_endcheck_id': event.id, 'ev_endcheck_when': when_text(start, end),
                'ev_endcheck_end': f'{end:%H:%M}'}

    def part_country():
        in_a = make_event(host, 'country a', day(6), country=EVENT_COUNTRY_A)
        in_b = make_event(host, 'country b', day(6), country=EVENT_COUNTRY_B)
        return {'ev_cty_a': EVENT_COUNTRY_A, 'ev_cty_b': EVENT_COUNTRY_B,
                'ev_cty_a_id': in_a.id, 'ev_cty_b_id': in_b.id}

    def part_going():
        going = make_event(host, 'going', day(6), country=EVENT_COUNTRY_GOING)
        maybe = make_event(host, 'maybe', day(6), country=EVENT_COUNTRY_GOING)
        not_going = make_event(host, 'not going', day(6), country=EVENT_COUNTRY_GOING_OTHER)
        full = make_event(host, 'full', day(6), country=EVENT_COUNTRY_GOING_OTHER, capacity=1)
        answer(login_user, going, 'going', 'going')
        answer(login_user, maybe, 'maybe', 'maybe')
        answer(login_user, not_going, 'not_going', 'not_going')
        answer(filler(), full, 'going', 'going')
        answer(login_user, full, 'going', 'waitlist')
        return {'ev_go_cty': EVENT_COUNTRY_GOING, 'ev_go_other_cty': EVENT_COUNTRY_GOING_OTHER,
                'ev_go_id': going.id, 'ev_maybe_id': maybe.id, 'ev_ng_id': not_going.id,
                'ev_wl_id': full.id}

    def part_rsvp():
        event = make_event(host, 'rsvp', day(7), end=day(7, 12))
        goer = filler()
        answer(goer, event, 'going', 'going')
        answer(filler(), event, 'maybe', 'maybe')
        return {'ev_rsvp_id': event.id, 'ev_rsvp_goer_uid': goer.id}

    def part_full():
        event = make_event(host, 'full house', day(7), capacity=1)
        goer = filler()
        answer(goer, event, 'going', 'going')
        return {'ev_full_id': event.id, 'ev_full_goer_uid': goer.id}

    def part_promoted_screen():
        event = make_event(host, 'promoted screen', day(7), capacity=1)
        leaver, second = filler(), filler()
        answer(leaver, event, 'going', 'going')
        answer(login_user, event, 'going', 'waitlist')
        answer(second, event, 'going', 'waitlist')
        answer(leaver, event, 'not_going', 'not_going')
        run_events_job_twice(svc)
        if rsvp_status(login_user, event) != 'going' or rsvp_status(second, event) != 'waitlist':
            raise RuntimeError('the waitlist did not move up by one place')
        notices = notice_ids(login_user, 'event_waitlist_promoted', event)
        if len(notices) != 1:
            raise RuntimeError(f'{len(notices)} promotion notices, not one')
        return {'ev_promo_ui_id': event.id, 'ev_promo_ui_second_uid': second.id,
                'ev_promo_ui_notice_id': notices[0]}

    def part_promoted_api():
        event = make_event(host, 'promoted api', day(7), capacity=1)
        leaver = filler()
        first, first_basic = api_user('pw1')
        second, second_basic = api_user('pw2')
        answer(leaver, event, 'going', 'going')
        answer(first, event, 'going', 'waitlist')
        answer(second, event, 'going', 'waitlist')
        answer(leaver, event, 'not_going', 'not_going')
        run_events_job_twice(svc)
        if rsvp_status(first, event) != 'going' or rsvp_status(second, event) != 'waitlist':
            raise RuntimeError('the waitlist did not move up by one place')
        return {'ev_promo_id': event.id, 'ev_pw1_basic': first_basic, 'ev_pw2_basic': second_basic}

    def part_cancel_screen():
        event = make_event(login_user, 'cancel screen', day(5), country=EVENT_COUNTRY_CANCEL)
        sibling = make_event(host, 'cancel sibling', day(5), country=EVENT_COUNTRY_CANCEL)
        answer(filler(), event, 'going', 'going')
        answer(filler(), event, 'maybe', 'maybe')
        return {'ev_cancel_ui_id': event.id, 'ev_cancel_cty': EVENT_COUNTRY_CANCEL,
                'ev_cancel_sibling_id': sibling.id}

    def part_responders():
        going, going_basic = api_user('pg')
        maybe, maybe_basic = api_user('pm')
        not_going, not_going_basic = api_user('pn')
        waiting, waiting_basic = api_user('pw')
        cancelled = make_event(host, 'cancelled by host', day(6), capacity=1)
        edited = make_event(host, 'edited by host', day(6), capacity=1)
        for event in (cancelled, edited):
            answer(going, event, 'going', 'going')
            answer(waiting, event, 'going', 'waitlist')
            answer(maybe, event, 'maybe', 'maybe')
            answer(not_going, event, 'not_going', 'not_going')
        service.cancel_event(host, cancelled)
        service.update_event(host, edited, {'title': named('edited by host, new title')})
        return {'ev_cn_id': cancelled.id, 'ev_up_id': edited.id, 'ev_pg_basic': going_basic,
                'ev_pm_basic': maybe_basic, 'ev_pn_basic': not_going_basic,
                'ev_pw_basic': waiting_basic}

    def part_edit_screen():
        event = make_event(login_user, 'edit screen', day(6))
        answer(filler(), event, 'going', 'going')
        return {'ev_edit_ui_id': event.id}

    def part_cohost():
        event = make_event(host, 'cohost', day(6), cohosts=[login_user.username])
        return {'ev_cohost_id': event.id}

    def part_states():
        ended = make_event(host, 'ended', day(2), country=EVENT_COUNTRY_STATES)
        set_back(ended, now - timedelta(hours=5))
        with_end = make_event(host, 'ended by its end', day(2), country=EVENT_COUNTRY_STATES)
        set_back(with_end, now - timedelta(hours=1), now - timedelta(minutes=30))
        live = make_event(host, 'live', day(2), country=EVENT_COUNTRY_STATES)
        set_back(live, now - timedelta(hours=1))
        cancelled = make_event(host, 'cancelled', day(3))
        service.cancel_event(host, cancelled)
        run_events_job_twice(svc)
        return {'ev_st_cty': EVENT_COUNTRY_STATES, 'ev_ended_id': ended.id, 'ev_ended_title': ended.title,
                'ev_endexp_id': with_end.id,
                'ev_live_id': live.id, 'ev_cancelled_id': cancelled.id}

    def part_order():
        soon = make_event(host, 'order soon', day(2), country=EVENT_COUNTRY_ORDER)
        later = make_event(host, 'order later', day(5), country=EVENT_COUNTRY_ORDER)
        over = make_event(host, 'order over', day(2), country=EVENT_COUNTRY_ORDER)
        set_back(over, now - timedelta(hours=5))
        answer(filler(), soon, 'going', 'going')
        answer(filler(), soon, 'going', 'going')
        answer(filler(), soon, 'maybe', 'maybe')
        answer(filler(), soon, 'not_going', 'not_going')
        return {'ev_ord_cty': EVENT_COUNTRY_ORDER, 'ev_ord_soon_id': soon.id,
                'ev_ord_later_id': later.id, 'ev_ord_over_id': over.id}

    def part_api_full():
        event = make_event(host, 'api full', day(6), capacity=1)
        answer(filler(), event, 'going', 'going')
        return {'ev_apifull_id': event.id}

    def part_reminders():
        going, going_basic = api_user('rem')
        maybe, maybe_basic = api_user('remm')
        within = make_event(host, 'reminder soon', (now + timedelta(hours=3)).replace(second=0, microsecond=0))
        beyond = make_event(host, 'reminder far', day(2))
        answer(going, within, 'going', 'going')
        answer(maybe, within, 'maybe', 'maybe')
        answer(going, beyond, 'going', 'going')
        run_events_job_twice(svc)
        if len(notice_ids(going, 'event_reminder', within)) != 1:
            raise RuntimeError('the going user did not get exactly one reminder')
        return {'ev_rem24_id': within.id, 'ev_rem48_id': beyond.id, 'ev_rem_basic': going_basic,
                'ev_remm_basic': maybe_basic}

    def part_calendar():
        month, day_of_month = EVENT_NO_HOLIDAY_MONTH_DAY
        year = now.year if (now.month, now.day) < EVENT_NO_HOLIDAY_MONTH_DAY else now.year + 1
        start = datetime(year, month, day_of_month, 10, 0)
        event = make_event(host, 'calendar', start)
        return {'ev_ics_id': event.id, 'ev_ics_when': when_text(start)}

    def part_post_event():
        start = day(4)
        event = make_event(login_user, 'post event', start)
        return {'ev_post_id': event.id, 'ev_post_title': event.title, 'ev_post_place': event.place,
                'ev_post_when': when_text(start)}

    def part_plain_post():
        # Older than the login user's bookmark and Spanish posts (the seeds of other suites list those first
        # on Explore and on the profile) and newer than their paging posts, so it stays on page 1 of the profile.
        body = tagged_body(tag, 'plain post', nonce)
        post = Post(body=body, author=login_user, timestamp=now - timedelta(minutes=PLAIN_POST_MINUTES_AGO))
        db.session.add(post)
        db.session.flush()
        return {'ev_plain_post_id': post.id, 'ev_plain_post_body': body}

    out = {'ev_login_user_id': login_user.id}
    for part in (part_api, part_view, part_endcheck, part_country, part_going, part_rsvp, part_full,
                 part_promoted_screen, part_promoted_api, part_cancel_screen, part_responders,
                 part_edit_screen, part_cohost, part_states, part_order, part_api_full,
                 part_reminders, part_calendar, part_post_event, part_plain_post):
        try:
            out.update(part())
            db.session.commit()
        except (Exception, SystemExit) as error:
            db.session.rollback()
            log(f'{part.__name__} did not make its rows: {error!r}')
    return out


def creator_economy_services():
    """The creator economy services the seed drives, or None when the tree does not have them."""
    try:
        from app.creator import profile, subscriptions, tiers, tips
        from app.lists import lists as list_service
        from app.lists import members as list_members
        from app.payments import cards, provider
        from app.rooms import service as rooms
        from app.sponsor import brands, budget, campaigns, market, offers
    except ImportError:
        return None
    return SimpleNamespace(profile=profile, subscriptions=subscriptions, tiers=tiers, tips=tips,
                           list_service=list_service, list_members=list_members, cards=cards,
                           provider=provider, rooms=rooms, brands=brands, budget=budget, campaigns=campaigns,
                           market=market, offers=offers)


def seed_creator_economy(run_id):
    """The ce_* values of build_creator_economy, or {} when the app has no creator economy.

    A part of it that fails stops the seed (SeedFailed, see build_creator_economy): the creator economy
    scenarios read most of its values, and a seed that leaves some out only fails them one by one.
    """
    svc = creator_economy_services()
    if svc is None:
        log('the app has no creator economy: no creator economy rows')
        return {}
    return build_creator_economy(svc, run_id)


def build_creator_economy(svc, run_id):
    """Add the rows the creator economy scenarios start from and return their ids (ce_*).

    Everything another user did is done here through the app's own services: the tiers, the
    subscription, the tip, the lists and their members, the live rooms, the brand's balance. Every
    scenario signs in to the JSON API as a persona of its own, so no two scenarios share a user's
    limits; each persona prints a ready `Authorization` value of a Basic sign-in (ce_<persona>_basic).
    A part that fails stops the seed: SeedFailed names it and carries the traceback.
    """
    tag = qa_tag(run_id)
    run = slug(run_id)
    nonce = secrets.token_hex(4)
    out = {}
    # The test card the app's payment provider accepts, and the expiry and code a form needs with it.
    card_number = next(number for number, behaviour in svc.provider.CARDS.items() if behaviour == 'ok')
    card_month, card_year, card_cvc = 12, 2099, '123'
    out.update(ce_card_number=card_number, ce_card_month=str(card_month), ce_card_year=str(card_year),
               ce_card_cvc=card_cvc)

    def make_user(label):
        user = new_user(label, run, nonce)
        db.session.add(user)
        db.session.flush()
        return user

    def make_creator(label):
        user = make_user(label)
        svc.profile.update_profile(user, is_creator=True, accept_terms=True)
        return user

    def grant_admin(user):
        # The app has no service that makes an admin: the first user claims the role and the admin page
        # promotes the rest by setting this flag, as seed_admin_hide does.
        user.is_admin = True
        db.session.flush()
        return user

    def sign_in_with(user, label):
        password = secrets.token_urlsafe(12)
        set_persona_password(user, password)
        db.session.flush()
        credentials = f'{user.username}:{password}'.encode()
        out[f'ce_{label}_basic'] = 'Basic ' + base64.b64encode(credentials).decode()
        out[f'ce_{label}_id'] = user.id
        out[f'ce_{label}_username'] = user.username

    def persona(label):
        user = make_user(label)
        sign_in_with(user, label)
        return user

    def card_of(user):
        card = svc.cards.add_card(user, card_number, card_month, card_year, card_cvc)
        db.session.flush()
        return card

    def post_of(author, what):
        post = Post(body=tagged_body(tag, what, nonce), author=author)
        db.session.add(post)
        db.session.flush()
        return post

    def tipped_creator(label, key):
        """A creator with a post and a 10 dollar tip a giver made, so the ledger holds their earnings."""
        creator = make_creator(label)
        post = post_of(creator, f'{label} post')
        giver = make_user(f'{label}giver')
        svc.tips.tip_post(giver, post, 10, card_token=card_of(giver).token, key=f'qa-seed-{nonce}-{key}')
        return creator

    def approved_brand(label, approver, login=True):
        """A brand an admin approved through the app's own application and approval."""
        brand = persona(label) if login else make_user(label)
        svc.brands.apply(brand, f'QA Brand {nonce}')
        svc.brands.approve(approver, brand.id)
        db.session.flush()
        return brand

    def funded_brand(label, approver, login=True):
        brand = approved_brand(label, approver, login)
        svc.budget.topup(brand, 10000, card_of(brand).token, f'qa-seed-{nonce}-{label}')
        return brand

    def launched_campaign(brand, name):
        today = utcnow().date()
        campaign = svc.campaigns.create(brand, {
            'name': f'{name} {nonce}', 'brief': f'{tag} brief', 'topics': ['technology'],
            'budget_cents': 10000, 'daily_cap_cents': 2000, 'starts_on': today.isoformat(),
            'ends_on': (today + timedelta(days=7)).isoformat()})
        svc.campaigns.launch_campaign(brand, campaign.id)
        return campaign

    def opted_in(creator, rate_cents):
        svc.market.save_profile(creator, {'enabled': True, 'rate_cents': rate_cents, 'topics': ['technology']})

    def part(name, build):
        try:
            build()
            db.session.commit()
        except (Exception, SystemExit):
            db.session.rollback()
            raise part_failed(f'creator economy: {name}') from None

    def creator_mode():
        persona('cmode')
        sign_in_with(make_creator('tiercr'), 'tiercr')

    def subscriptions():
        creator = make_creator('subcr')
        tier = svc.tiers.create_tier(creator, f'Supporter {nonce}', 5, description=f'{tag} tier',
                                     perks=['badge'])
        out['ce_sub_creator_id'] = creator.id
        out['ce_sub_creator_username'] = creator.username
        out['ce_sub_tier_id'] = tier.id
        out['ce_sub_tier_name'] = tier.name
        persona('subber')
        persona('decl')
        twice = persona('twice')
        svc.subscriptions.subscribe(twice, creator.id, tier.id, card_of(twice).token)
        web_creator = make_creator('wsubcr')
        web_tier = svc.tiers.create_tier(web_creator, f'Web {nonce}', 7, description=f'{tag} web tier')
        out['ce_web_sub_creator_id'] = web_creator.id
        out['ce_web_sub_creator_username'] = web_creator.username
        out['ce_web_sub_tier_id'] = web_tier.id
        out['ce_web_sub_tier_name'] = web_tier.name

    def tips():
        creator = make_creator('tipcr')
        out['ce_tip_post_id'] = post_of(creator, 'tip post').id
        persona('tipper')
        sign_in_with(tipped_creator('earncr', 'earned'), 'earncr')

    def analytics():
        sign_in_with(tipped_creator('anacr', 'analytics'), 'anacr')

    def gated():
        # A creator's subscriber-only post on a public list, read by one persona without a subscription
        # and by one whose subscription is live.
        creator = make_creator('gatecr')
        tier = svc.tiers.create_tier(creator, f'Gate {nonce}', 5, description=f'{tag} gate tier')
        body = tagged_body(tag, 'subscriber post', nonce)
        db.session.add(Post(body=body, author=creator, required_tier_id=tier.id))
        owner = make_user('gateowner')
        shelf = svc.list_service.create_list(owner, f'QA gate list {nonce}', f'{tag} gate list', True)
        svc.list_members.add_member(shelf, owner, creator.username)
        subscriber = persona('gatesub')
        svc.subscriptions.subscribe(subscriber, creator.id, tier.id, card_of(subscriber).token)
        persona('gateout')
        out['ce_gate_list_id'] = shelf.id
        out['ce_gate_post_body'] = body

    def lists():
        persona('lister')
        member = make_user('lmember')
        out['ce_member_username'] = member.username
        out['ce_member_id'] = member.id
        out['ce_member_post_id'] = post_of(member, 'member post').id
        owner = make_user('lowner')
        shared = svc.list_service.create_list(owner, f'QA list {nonce}', f'{tag} shared list', True)
        svc.list_members.add_member(shared, owner, member.username)
        hidden = svc.list_service.create_list(owner, f'QA hidden {nonce}', f'{tag} private list', False)
        out['ce_pub_list_id'] = shared.id
        out['ce_pub_list_name'] = shared.name
        out['ce_priv_list_id'] = hidden.id
        for label in ('lfollower', 'lcopier', 'lreporter', 'lpeeker', 'lnamer', 'limp'):
            persona(label)
        out['ce_imp_member_username'] = make_user('impmember').username
        web_list = svc.list_service.create_list(make_user('wlowner'), f'QA web list {nonce}',
                                                f'{tag} list to follow on the web', True)
        out['ce_web_list_id'] = web_list.id
        out['ce_web_list_slug'] = web_list.slug
        out['ce_web_list_name'] = web_list.name

    def collections():
        out['ce_coll_post_id'] = post_of(make_user('cauthor'), 'saved post').id
        persona('collector')

    def rooms():
        persona('rhost')
        persona('rend')
        persona('rchat')
        host = make_user('rlive')
        out['ce_live_room_id'] = svc.rooms.start_room_now(host, f'QA {run} live {nonce}', ['qa']).id
        persona('rjoin')
        web_room = svc.rooms.start_room_now(make_user('whost'), f'QA {run} web {nonce}', ['qa'])
        out['ce_web_room_id'] = web_room.id
        out['ce_web_room_title'] = web_room.title

    def brands():
        persona('applicant')
        admin = grant_admin(persona('bdmin'))
        waiting = make_user('pending')
        svc.brands.apply(waiting, f'QA Brand {nonce}')
        out['ce_pending_brand_id'] = waiting.id
        approved_brand('brandtop', admin)
        funded_brand('brandfund', admin)
        running = funded_brand('brandstat', admin)
        out['ce_running_campaign_id'] = launched_campaign(running, 'QA campaign').id

    def offers():
        approver = grant_admin(make_user('offadmin'))
        creator = make_creator('offcr')
        opted_in(creator, 2500)
        brand = funded_brand('offbrand', approver)
        out['ce_offer_campaign_id'] = launched_campaign(brand, 'QA offer campaign').id
        out['ce_offer_creator_id'] = creator.id
        out['ce_offer_creator_username'] = creator.username
        out['ce_offer_rate_cents'] = 2500
        taker = make_creator('offtaker')
        opted_in(taker, 2500)
        sign_in_with(taker, 'offtaker')
        sender = funded_brand('offsender', approver, login=False)
        sent = svc.offers.send(sender, launched_campaign(sender, 'QA sent offer campaign').id, taker.id)
        out['ce_accept_offer_id'] = sent.id

    def link():
        out['ce_link_url'] = f'https://example.com/qa-{nonce}'
        body = f'{tag} read {out["ce_link_url"]}'
        post = Post(body=body, author=make_user('linker'))
        db.session.add(post)
        db.session.flush()
        out['ce_link_post_id'] = post.id

    for name, build in (('creator mode', creator_mode), ('subscriptions', subscriptions), ('tips', tips),
                        ('analytics', analytics), ('gated posts', gated), ('lists', lists),
                        ('collections', collections), ('rooms', rooms), ('brands', brands),
                        ('offers', offers), ('links', link)):
        part(name, build)
    log(f'seeded the creator economy rows for {tag}')
    return out


def seed_rows(run_id, login_email):
    nonce = secrets.token_hex(4)
    tag = qa_tag(run_id)
    run = slug(run_id)
    feed_post = tagged_body(tag, 'feed post', nonce)
    other_post = tagged_body(tag, 'other post', nonce)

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
    ])
    db.session.flush()
    test_user.follow(feed_author)
    first_use_ids = seed_first_use(run_id, run, nonce, login_user)
    db.session.commit()
    message_ids = seed_messages(run_id, run, nonce, login_user)
    # What the messaging service leaves behind for a recipient, so the unread badge shows.
    login_user.add_notification('unread_message_count',
                                login_user.unread_message_count())
    bookmark_ids = {}
    if Bookmark is not None:
        bookmark_ids = seed_bookmarks(run_id, run, nonce, login_user, test_user)
    hiding_ids = {}
    if HAS_HIDING and Bookmark is not None:
        hiding_ids = seed_admin_hide(run_id, run, nonce, login_user, test_user)
    country_ids = seed_country(run, nonce) if HAS_COUNTRY else {}
    gif_ids = seed_gif(run_id, run, nonce, test_user) if HAS_GIF else {}
    security_ids = seed_security(run_id, run, nonce)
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
        **message_ids,
        **bookmark_ids,
        **first_use_ids,
        **hiding_ids,
        **country_ids,
        **gif_ids,
        **security_ids,
    }


AF_JOB_WAIT_SECONDS = 10.0


def run_job_until(job, ready, seconds=AF_JOB_WAIT_SECONDS):
    """Run one of the app's scheduler jobs until `ready()` says its result holds the rows just seeded.

    run_job answers None while another runner holds the lease, and parallel seed calls do take it, so a
    call asks again for at most `seconds` in all (the whole seed has 60). `ready()` is asked after every
    try, because a run of another call lists these rows too. A job that is still not ready then is said
    on stderr and left to the scenario that reads it, which fails on its own rows, not the whole seed.
    Only a job that raises stops the seed.
    """
    jobs = importlib.import_module('app.jobs')
    deadline = time.monotonic() + seconds
    while True:
        jobs.run_job(job)
        db.session.rollback()
        if ready():
            return True
        if time.monotonic() >= deadline:
            log(f'the {job} job did not list the QA rows in {seconds:g} s')
            return False
        time.sleep(0.25)


# The parts of build_ai_feed in the order they were always made, and the two halves of them that the seed
# makes at the same time.
AI_FEED_HALVES = (
    ('the tags', 'trending', 'the tag summary', 'the For-you feed', 'the digest'),
    ('the articles', 'the content plan', 'the agents', 'translation, warnings and edits',
     'the practice rooms'),
)
AI_FEED_PARTS = tuple(name for half in AI_FEED_HALVES for name in half)


def seed_ai_feed(run_id, login_email, only=None):
    """The af_* values of build_ai_feed (of its `only` parts), or {} when the app has none of the AI feed and
    creators schema.

    A part of it that fails stops the seed (SeedFailed, see build_ai_feed): a seed that leaves af_* values
    out only fails the scenarios that read them one by one, on an unknown secret and not on the cause.
    """
    if not hasattr(User, 'is_bot'):
        log('the app has no creator agents: no AI feed rows')
        return {}
    return build_ai_feed(run_id, login_email, only)


def build_ai_feed(run_id, login_email, only=None):
    """Add the rows the hashtag, For-you, digest, article, agent, translation and practice scenarios start from.

    A service of the app makes a row wherever it has one (users' mutes and likes, articles and their
    slugs, a content plan's kept idea, reports, digest tracking, usage counters, the For-you lists of the
    viewers). The rest are plain INSERTs into tables the app only fills from a job or a model's answer
    (a tag summary, a digest, a content plan, an agent and its drafts, a translation, practice rooms,
    turns and reports): every column of them is one of app/models.py and of migration a5c9e2b73d18, and
    every NOT NULL column is given or has a server default. Each part is made on its own transaction and
    named in the `[part] n values` line; the first one that fails stops the seed (SeedFailed), because
    the scenarios cannot start from a half-made set.
    Everything is per call (a nonce in every name), except the role users, who are one per QA run and whose
    rows carry the nonce too. Personas that call the JSON API (aXXX) have a generated password, printed.
    The values the model would write (a tag summary, a translation, a report) are written here the way
    the app stores them, because QA cannot depend on a model's answer.
    `only` is the names of the parts to make, all of them without it. The parts share nothing but the three
    authors, which each call makes for itself, so AI_FEED_HALVES are made by two calls at the same time.
    """
    tag = qa_tag(run_id)
    run = slug(run_id)
    nonce = secrets.token_hex(4)
    now = datetime.now(timezone.utc)
    stamp = naive_utc(now)
    local, domain = login_email.split('@', 1)
    out = {}
    bag = {}

    def sql(statement, **params):
        return db.session.execute(sa.text(statement), params)

    def scalar(statement, **params):
        return db.session.scalar(sa.text(statement), params)

    def ensure_user(username, email, **flags):
        user = find_user_by_email(email)
        if user is None:
            db.session.add(User(username=fit_username(username, email), email=email,
                                password_hash=UNUSABLE_PASSWORD_HASH, **flags))
            try:
                db.session.commit()
            except IntegrityError:
                # QA seeds in parallel: another call (or the mint) made the user first.
                db.session.rollback()
            user = find_user_by_email(email)
            if user is None:
                raise RuntimeError(f'could not create {email}')
        if any(getattr(user, name) != value for name, value in flags.items()):
            for name, value in flags.items():
                setattr(user, name, value)
            db.session.commit()
        return user

    def role_user(role, **flags):
        email = f'{local}-{role}@{domain}'
        return ensure_user(email, email, **flags)

    def make_user(label, **flags):
        user = new_user(label, run, nonce)
        for name, value in flags.items():
            setattr(user, name, value)
        db.session.add(user)
        db.session.flush()
        return user

    def persona(label, **flags):
        """A user that signs in to the API: its username and generated password are printed as af_<label>_*."""
        user = make_user(label, **flags)
        password = secrets.token_urlsafe(12)
        set_persona_password(user, password)
        bag[f'af_{label}_username'] = user.username
        bag[f'af_{label}_password'] = password
        bag[f'af_{label}_id'] = user.id
        return user

    def make_post(author, what, minutes_ago=10, **fields):
        body = tagged_body(tag, what, nonce)
        post = Post(body=body, author=author,
                    timestamp=now - timedelta(minutes=minutes_ago), **fields)
        db.session.add(post)
        db.session.flush()
        importlib.import_module('app.feed.tags').sync_post_tags(post)
        return post

    def tag_id(name):
        return scalar('SELECT id FROM tag WHERE name = :n', n=name)

    def part(name, build):
        bag.clear()
        began = time.monotonic()
        try:
            values = build()
            db.session.commit()
        except (Exception, SystemExit):
            db.session.rollback()
            raise part_failed(f'AI feed: {name}') from None
        out.update(bag)
        out.update(values or {})
        log(f'[AI feed: {name}] {len(bag) + len(values or {})} values in {time.monotonic() - began:.1f}s')

    authors = []

    def tags_part():
        mutes = importlib.import_module('app.feed.mutes')
        values = {}

        new_tag = f'qaf{nonce}new'
        values.update(af_new_tag=new_tag, af_new_tag_typed=f'Qaf{nonce.upper()}New')

        page_tag = f'qaf{nonce}pg'
        base = 2 * 24 * 60
        posts = [make_post(authors[number % 3], f'page post {number:02d} #{page_tag}',
                           minutes_ago=base - number) for number in range(26)]
        hidden = make_post(authors[0], f'page hidden post #{page_tag}', minutes_ago=base - 60,
                           hidden=True)
        values.update(af_pg_tag=page_tag, af_pg_tag_upper=page_tag.upper(),
                      af_pg_newest_id=posts[-1].id, af_pg_newest_body=posts[-1].body,
                      af_pg_oldest_id=posts[0].id, af_pg_oldest_body=posts[0].body,
                      af_pg_hidden_body=hidden.body, af_pg_total=len(posts))

        follow_tag = f'qaf{nonce}fl'
        followed = make_post(authors[1], f'follow post #{follow_tag}')
        values.update(af_fl_tag=follow_tag, af_fl_body=followed.body)

        mute_viewer = role_user('afmute')
        poster = authors[2]
        mute_tag, mute_word, muted_tag = f'qaf{nonce}mt', f'qafword{nonce}', f'qaf{nonce}mx'
        mute_viewer.follow(poster)
        plain = make_post(poster, f'plain mute post #{mute_tag}')
        word = make_post(poster, f'{mute_word} mute post #{mute_tag}')
        tagged = make_post(poster, f'muted tag mute post #{muted_tag} #{mute_tag}')
        db.session.commit()
        mutes.add_mute(mute_viewer, 'word', mute_word)
        mutes.add_mute(mute_viewer, 'tag', muted_tag)
        values.update(af_mt_tag=mute_tag, af_mt_word=mute_word, af_mt_mtag=muted_tag,
                      af_mt_plain_body=plain.body, af_mt_word_body=word.body,
                      af_mt_tagged_body=tagged.body)

        api_tag, api_word = f'qaf{nonce}ap', f'qafapi{nonce}'
        api_plain = make_post(authors[0], f'api plain post #{api_tag}')
        api_muted = make_post(authors[1], f'{api_word} api muted post #{api_tag}')
        db.session.commit()
        mutes.add_mute(persona('apm'), 'word', api_word)
        values.update(af_ap_tag=api_tag, af_ap_plain_id=api_plain.id, af_ap_word_id=api_muted.id)
        persona('apt')
        return values

    def trending_part():
        hot, hidden, blocked = f'qaf{nonce}hot', f'qaf{nonce}hid', f'qaf{nonce}blk'
        for number in range(20):
            make_post(authors[number % 3], f'hot post {number:02d} #{hot}', minutes_ago=5 + number * 3)
        for number in range(25):
            make_post(authors[number % 3], f'hidden hot post {number:02d} #{hidden}',
                      minutes_ago=4 + number * 2, hidden=True)
        for number in range(8):
            make_post(authors[number % 3], f'block post {number:02d} #{blocked}',
                      minutes_ago=6 + number * 3)
        persona('apr')
        db.session.commit()
        run_job_until('trending', lambda: scalar(
            'SELECT COUNT(*) FROM trending_entry e JOIN tag t ON t.id = e.tag_id WHERE t.name = :n',
            n=hot))
        return {'af_hot_tag': hot, 'af_hid_tag': hidden, 'af_blk_tag': blocked}

    def summary_part():
        summary_tag = f'qaf{nonce}sm'
        for number in range(3):
            make_post(authors[number], f'summary post {number} #{summary_tag}')
        text = f'{tag} summary {nonce}'
        sql('INSERT INTO tag_summary (tag_id, text, generated_at) VALUES (:t, :x, :g)',
            t=tag_id(summary_tag), x=text, g=stamp)
        return {'af_sm_tag': summary_tag, 'af_sm_text': text}

    def for_you_part():
        from app.models import UserBlock
        for_you = importlib.import_module('app.feed.for_you')
        likes = importlib.import_module('app.feed.likes')
        mutes = importlib.import_module('app.feed.mutes')
        top, mid, none, hidden, muted, blocked = (make_user(f'fy{number}') for number in range(6))
        likers = [make_user(f'fk{number}') for number in range(9)]
        viewers = [role_user('afy'), persona('apfy')]
        db.session.commit()
        wanted = {'top': (top, 8), 'mid': (mid, 3), 'none': (none, 0), 'hidden': (hidden, 9),
                  'muted': (muted, 9), 'blocked': (blocked, 9)}
        made = {}
        for name, (author, count) in wanted.items():
            made[name] = make_post(author, f'for you {name} post', minutes_ago=120)
            db.session.commit()
            for liker in likers[:count]:
                likes.like_post(liker, made[name])
        made['hidden'].hidden = True
        for viewer in viewers:
            viewer.last_seen = stamp
            mutes.mute_user(viewer, muted)
            db.session.merge(UserBlock(blocker_id=viewer.id, blocked_id=blocked.id))
        db.session.commit()
        # The app's For-you job rebuilds the list of every user seen in the last week, hundreds of them in a
        # database the parallel calls share, and takes a lease the other calls wait for: so the lists of
        # the two viewers are rebuilt with the same function the job runs for each user.
        week_likes = importlib.import_module('app.feed.ranking').WeekLikes(stamp)
        for viewer in viewers:
            for_you.refresh_user(viewer, stamp, week_likes)
        return {'af_fy_top_id': made['top'].id, 'af_fy_top_body': made['top'].body,
                'af_fy_hidden_id': made['hidden'].id, 'af_fy_hidden_body': made['hidden'].body,
                'af_fy_muted_id': made['muted'].id, 'af_fy_muted_body': made['muted'].body,
                'af_fy_blocked_body': made['blocked'].body}

    def digest_part():
        tracking = importlib.import_module('app.digest.tracking')
        base_url = current_app.config.get('PUBLIC_BASE_URL') or 'http://localhost:5000'
        week = f'{3000 + int(nonce[:4], 16) % 6000}-W{int(nonce[4:6], 16) % 52 + 1:02d}'

        def digest(user, week_key, status='sent', summary_status='ok', links=()):
            token = secrets.token_urlsafe(16)
            sql('INSERT INTO digest (user_id, week_key, token, status, summary_status, created_at, sent_at) '
                'VALUES (:u, :w, :t, :s, :m, :c, :a)', u=user.id, w=week_key, t=token, s=status,
                m=summary_status, c=stamp, a=stamp if status == 'sent' else None)
            digest_id = scalar('SELECT id FROM digest WHERE token = :t', t=token)
            for number, linked in enumerate(links, 1):
                sql('INSERT INTO digest_link (digest_id, n, url, post_id) VALUES (:d, :n, :u, :p)',
                    d=digest_id, n=number, u=f'{base_url}/post/{linked.id}', p=linked.id)
            return token

        linked = [make_post(authors[number], f'digest link post {number}') for number in range(3)]
        persona('apdg')
        tracked = persona('aptrk', digest_enabled=True)
        db.session.commit()
        tracked_week = f'{week[:5]}W{(int(week[-2:]) + 6) % 52 + 1:02d}'
        values = {'af_dg_token': digest(tracked, tracked_week, links=linked)}

        role_user('afdg', digest_enabled=False, digest_day=1, timezone='UTC')
        users = [make_user(f'dg{number}') for number in range(5)]
        db.session.commit()
        tokens = [digest(users[0], week, links=linked), digest(users[1], week, links=linked),
                  digest(users[2], week), digest(users[3], week, summary_status='dropped'),
                  digest(users[4], week, status='failed', summary_status='none')]
        db.session.commit()
        tracking.record_open(tokens[0])
        tracking.record_open(tokens[0])
        tracking.record_open(tokens[1])
        tracking.record_click(tokens[0], 1)
        tracking.record_click(tokens[0], 1)
        tracking.record_click(tokens[1], 2)
        tracking.unsubscribe(tokens[2])
        persona('apadm', is_admin=True)
        values['af_dg_week'] = week
        return values

    def articles_part():
        service = importlib.import_module('app.articles.service')
        author = make_user('arta')
        stats_author = persona('apst')
        revision_author = persona('apar2')
        persona('apart')
        db.session.commit()
        values = {}
        allowed = f'qa-allowed-{nonce}.example.com'
        sql('INSERT INTO cta_domain (domain, added_by_id) VALUES (:d, :u)', d=allowed, u=author.id)
        values.update(af_cta_domain=allowed, af_cta_url=f'https://{allowed}/offer')
        values['af_art_tag'] = f'qaf{nonce}art'

        def article(who, label, publish=False):
            title = f'{tag} {label} {nonce}'
            made = service.create_article(who, title=title, body_md=f'## QA {nonce}\n\nBody of {label}.',
                                          tags=(values['af_art_tag'],))
            db.session.commit()
            if publish:
                service.publish_article(who, made)
                db.session.commit()
            return made

        published = article(author, 'published', publish=True)
        renamed = article(author, 'renamed', publish=True)
        old_slug, new_slug = renamed.slug, f'qa-renamed-{nonce}'
        service.set_slug(author, renamed, new_slug)
        draft = article(author, 'draft')
        scheduled = article(author, 'scheduled')
        service.schedule_article(author, scheduled, naive_utc(now + timedelta(days=30)))
        unpublished = article(author, 'unpublished', publish=True)
        service.unpublish_article(author, unpublished)
        removed = article(author, 'removed later', publish=True)
        db.session.commit()
        companion = db.session.get(Post, removed.companion_post_id)
        reporter = make_user('arrep')
        db.session.commit()
        moderation_services().report_post(reporter, companion, 'spam')
        values.update(
            af_art_author=author.username, af_art_pub_slug=published.slug, af_art_pub_title=published.title,
            af_art_old_slug=old_slug, af_art_new_slug=new_slug, af_art_renamed_title=renamed.title,
            af_art_draft_slug=draft.slug, af_art_sched_slug=scheduled.slug,
            af_art_unpub_slug=unpublished.slug, af_art_draft_title=draft.title,
            af_mod_post_id=companion.id, af_mod_slug=removed.slug, af_mod_title=removed.title)

        revised = article(revision_author, 'revisions', publish=True)
        values['af_ar2_id'] = revised.id
        stats = article(stats_author, 'stats', publish=True)
        today = stamp.date()
        for number in range(2):
            sql('INSERT INTO article_view (article_id, day, visitor_hash) VALUES (:a, :d, :h)',
                a=stats.id, d=today, h=f'qa-seed-{nonce}-{number}')
        sql('INSERT INTO article_read (article_id, day, visitor_hash) VALUES (:a, :d, :h)',
            a=stats.id, d=today, h=f'qa-seed-{nonce}-0')
        sql('INSERT INTO article_cta_click (article_id, at) VALUES (:a, :t)', a=stats.id, t=stamp)
        values.update(af_st_id=stats.id, af_st_slug=stats.slug, af_st_title=stats.title)
        return values

    def plan_part():
        from app.models import ContentPlan
        planner = importlib.import_module('app.articles.planner')
        outlines = [f'QA {nonce} outline {word}' for word in ('one', 'two', 'three')]

        def content_plan(owner, label):
            ideas = [{'n': number, 'state': 'open', 'article_id': None,
                      'title': f'{tag} {label} idea {number} {nonce}'[:120], 'angle': 'a practical angle',
                      'target_keyword': 'qa keyword', 'outline': outlines, 'suggested_tags': ['qa']}
                     for number in range(1, 5)]
            brief = f'{tag} {label} brief {nonce}'
            sql('INSERT INTO content_plan (user_id, brief, status, ideas_json, prompt_version, created_at) '
                "VALUES (:u, :b, 'ready', :i, 'qa', :c)", u=owner.id, b=brief, i=json.dumps(ideas), c=stamp)
            return scalar('SELECT id FROM content_plan WHERE user_id = :u AND brief = :b',
                          u=owner.id, b=brief), ideas

        values = {}
        plan_id, _ = content_plan(persona('apcp'), 'api')
        values.update(af_cp_id=plan_id, af_cp_outline=outlines[0])

        keeper = role_user('afcp')
        plan_id, ideas = content_plan(keeper, 'keep')
        values.update(af_wcp_id=plan_id, af_wcp_title1=ideas[0]['title'])
        plan_id, ideas = content_plan(keeper, 'edit')
        values.update(af_wce_id=plan_id, af_wce_title3=ideas[2]['title'])

        scheduler = role_user('afsc')
        sql('DELETE FROM author_cadence WHERE user_id = :u', u=scheduler.id)
        plan_id, _ = content_plan(scheduler, 'schedule')
        db.session.commit()
        plan = db.session.get(ContentPlan, plan_id)
        draft_article = planner.keep_idea(scheduler, plan, 1)
        values.update(af_wsc_plan_id=plan_id, af_wsc_article_id=draft_article.id)
        return values

    def agents_part():
        def agent(owner, label, status='active', mode='human', cleared=False, approved=0):
            bot = make_user(f'bot{label}', is_bot=True, owner_id=owner.id, avatar_gif_url=GIF_URL)
            db.session.commit()
            sql('INSERT INTO agent (owner_id, user_id, name, persona, avoid_json, hashtags_json, schedule_json, '
                'mode, status, paused_reason, cleared_at, approved_count, created_at) '
                'VALUES (:o, :u, :n, :p, :a, :h, :s, :m, :st, :r, :c, :ap, :cr)',
                o=owner.id, u=bot.id, n=f'QA agent {label} {nonce}', p=f'{tag} persona', a='[]',
                h=json.dumps([f'qaf{nonce}ag']), s=json.dumps({'times': ['09:00']}), m=mode, st=status,
                r='reports' if status == 'paused_auto' else None, c=stamp if cleared else None,
                ap=approved, cr=stamp)
            return bot, scalar('SELECT id FROM agent WHERE user_id = :u', u=bot.id)

        def draft(agent_id, label, status='pending', post=None, edited=False, minutes_ago=30):
            decided = None if status in ('pending', 'drafting') else stamp
            sql('INSERT INTO agent_draft (agent_id, slot_key, text, tags_json, based_on_json, mode_at_draft, '
                'status, edited, post_id, failures_json, created_at, expires_at, decided_at) '
                'VALUES (:a, :k, :x, :t, :b, :m, :s, :e, :p, :f, :c, :x2, :d)',
                a=agent_id, k=f'qa-{nonce}-{label}', x=f'{tag} draft {label} {nonce}', t='[]', b='[]',
                m='auto' if status == 'auto_posted' else 'human', s=status, e=edited,
                p=post.id if post else None, f='[]', c=stamp - timedelta(minutes=minutes_ago),
                x2=stamp + timedelta(hours=6), d=decided)
            return scalar('SELECT id FROM agent_draft WHERE agent_id = :a AND slot_key = :k',
                          a=agent_id, k=f'qa-{nonce}-{label}')

        values = {}
        owner = persona('apag1')
        _, a1 = agent(owner, '1')
        values.update(af_ag1_id=a1, af_ag1_approve=draft(a1, 'approve'), af_ag1_extra=draft(a1, 'extra'))

        owner = persona('apag1b')
        bot, a1b = agent(owner, '1b')
        approved_post = make_post(bot, 'agent approved post', minutes_ago=20)
        values.update(af_ag1b_id=a1b, af_ag1b_reject=draft(a1b, 'reject'))
        draft(a1b, 'approved', status='approved', post=approved_post)
        draft(a1b, 'expired', status='expired')
        draft(a1b, 'skipped1', status='skipped')
        draft(a1b, 'skipped2', status='skipped')

        owner = persona('apag2')
        _, a2 = agent(owner, '2')
        _, a5 = agent(owner, '5', status='paused_auto', cleared=True)
        values.update(af_ag2_id=a2, af_ag5_id=a5)

        owner = persona('apag3')
        _, a3 = agent(owner, '3', status='paused_auto')
        bot4, a4 = agent(owner, '4', mode='auto', approved=10)
        auto_post = make_post(bot4, 'agent auto post', minutes_ago=5)
        values.update(af_ag3_id=a3, af_ag4_id=a4, af_ag4_post_id=auto_post.id,
                      af_ag4_draft=draft(a4, 'auto', status='auto_posted', post=auto_post, minutes_ago=5))

        shown_owner = ensure_user(f'qa-agent-owner-{run}-{nonce}', f'qa+{run}-agowner-{nonce}@{EMAIL_DOMAIN}')
        shown_bot, _ = agent(shown_owner, 'shown')
        shown_post = make_post(shown_bot, 'agent shown post', minutes_ago=15)
        target = make_user('botfol')
        target_post = make_post(target, 'bot follow target post')
        role_user('afbot', is_bot=True)
        values.update(af_ag_bot=shown_bot.username, af_ag_owner=shown_owner.username,
                      af_ag_post_id=shown_post.id, af_ag_post_body=shown_post.body,
                      af_bot_target=target.username, af_bot_target_post_id=target_post.id)

        web_owner = role_user('afag')
        web_bot, web_agent = agent(web_owner, 'webinbox')
        approve_draft_id, reject_draft_id = draft(web_agent, 'webapprove'), draft(web_agent, 'webreject')
        _, mode_agent = agent(web_owner, 'webmode')
        values.update(
            af_wag_bot=web_bot.username, af_wag_id=web_agent, af_wag_approve=approve_draft_id,
            af_wag_reject=reject_draft_id, af_wag_mode_id=mode_agent,
            af_wag_approve_text=scalar('SELECT text FROM agent_draft WHERE id = :i', i=approve_draft_id),
            af_wag_reject_text=scalar('SELECT text FROM agent_draft WHERE id = :i', i=reject_draft_id))
        return values

    def post_ext_part():
        usage = importlib.import_module('app.usage')
        values = {}
        author = make_user('pxa')
        role_user('afcw')
        values['af_cw_tag'] = f'qaf{nonce}cw'

        warned_tag = f'qaf{nonce}cw2'
        warning = f'QA warning {nonce}'
        warned = make_post(author, f'warned body #{warned_tag}', content_warning=warning, gif_url=GIF_URL)
        values.update(af_cw2_tag=warned_tag, af_cw2_post_id=warned.id, af_cw2_warning=warning,
                      af_cw2_body=warned.body)

        translated = make_post(author, 'bonjour a tous, ceci est un message', language='fr')
        translation = f'{tag} translated {nonce}'
        sql('INSERT INTO post_translation (post_id, lang, text, created_at) VALUES (:p, :l, :t, :c)',
            p=translated.id, l='en', t=translation, c=stamp)
        role_user('aftr', preferred_language='en')
        values.update(af_tr_post_id=translated.id, af_tr_body=translated.body, af_tr_text=translation)
        reader = persona('aptr2', preferred_language='en')
        own = make_post(reader, 'translate my own post')
        values['af_tr_own_post_id'] = own.id
        limited = persona('aprate', preferred_language='en')
        for _ in range(30):
            usage.reserve('translate', limited.id, 30, 'hour')
        # The counter is the UTC clock hour: fill the next hour's too, in case the hour turns before the test.
        sql('INSERT INTO usage_counter (scope, subject_id, bucket, count) VALUES (:s, :u, :b, 30)',
            s='translate', u=limited.id, b=(now + timedelta(hours=1)).strftime(usage.BUCKETS['hour']))

        editor = persona('aped')
        values['af_ed_post_id'] = make_post(editor, 'editable post', minutes_ago=1).id
        values['af_ed_old_post_id'] = make_post(editor, 'too old to edit post', minutes_ago=35).id
        values['af_acw_post_id'] = make_post(author, 'admin warns this post').id
        values['af_acw_body'] = db.session.get(Post, values['af_acw_post_id']).body
        role_user('aflang')
        return values

    def practice_part():
        values = {}
        skills = list(importlib.import_module('app.practice').SKILLS)[:3]
        values['af_skills'] = json.dumps(skills)

        def room(user, role, status='completed', report=None, turns=()):
            sql('INSERT INTO practice_room (user_id, role, level, skills_json, language, length, status, plan_json, '
                'plan_version, prompt_version, source, created_at, last_activity_at, completed_at) '
                "VALUES (:u, :r, 'mid', :s, 'en', '5', :st, '[]', 'qa', 'qa', 'bank', :c, :c, :d)",
                u=user.id, r=role, s=json.dumps(skills), st=status, c=stamp,
                d=stamp if status == 'completed' else None)
            room_id = scalar('SELECT MAX(id) FROM practice_room WHERE user_id = :u AND role = :r',
                             u=user.id, r=role)
            for number, (speaker, text, skill) in enumerate(turns, 1):
                sql('INSERT INTO practice_turn (room_id, number, speaker, text, skill, question_index, follow_up, '
                    'quick, asked_at) VALUES (:r, :n, :s, :t, :k, 1, false, false, :a)',
                    r=room_id, n=number, s=speaker, t=text, k=skill, a=stamp)
            if report:
                sql('INSERT INTO practice_report (room_id, status, attempts, overall, skills_json, strengths_json, '
                    "improvements_json, prompt_version, plan_version) VALUES (:r, 'ok', 1, :o, :s, :g, :i, 'qa', 'qa')",
                    r=room_id, **report)
            return room_id

        def report_for():
            return dict(
                o=35,
                s=json.dumps([{'skill': skill, 'score': 3 + (number % 2), 'rationale': f'{tag} rationale',
                               'evidence': [2]} for number, skill in enumerate(skills)]),
                g=json.dumps([{'text': f'{tag} strength {number}', 'turns': [2]} for number in range(3)]),
                i=json.dumps([{'text': f'{tag} improvement {number}', 'turns': [2]} for number in range(3)]))

        quota = persona('aprq')
        for number in range(3):
            room(quota, f'QA Role quota {number} {nonce}', report=report_for())

        flow = persona('aprm')
        values['af_rm_abandoned_id'] = room(flow, f'QA Role abandoned {nonce}', status='abandoned')

        shared = persona('aprp')
        role = f'QA Role shared {nonce}'
        answer = f'{tag} private answer {nonce}'
        values.update(af_rp_role=role, af_rp_answer=answer, af_rp_room_id=room(
            shared, role, report=report_for(),
            turns=[('interviewer', 'Tell me about a project.', skills[0]), ('user', answer, skills[0])]))

        persona('aprqt')
        persona('apradm', is_admin=True)

        viewer = role_user('afpr')
        page_role = f'QA Role page {nonce}'
        values.update(af_pr_role=page_role, af_pr_room_id=room(viewer, page_role,
                                                              report=report_for()))

        sharer = role_user('afsh')
        values['af_sh_room_id'] = room(sharer, f'QA Role share {nonce}', report=report_for())
        return values

    # The three authors every part writes posts with: made first, so one failed part never takes them along.
    authors.extend(make_user(f'tg{number}') for number in range(3))
    db.session.commit()
    builds = {'the tags': tags_part, 'trending': trending_part, 'the tag summary': summary_part,
              'the For-you feed': for_you_part, 'the digest': digest_part, 'the articles': articles_part,
              'the content plan': plan_part, 'the agents': agents_part,
              'translation, warnings and edits': post_ext_part, 'the practice rooms': practice_part}
    for name in only or AI_FEED_PARTS:
        part(name, builds[name])
    log(f'seeded {len(out)} AI feed values for {tag}')
    return out


def schema_is_current():
    """Whether the database is at the head of the app's migrations, so that upgrade() has nothing to do."""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    config = current_app.extensions['migrate'].migrate.get_config(None)
    heads = set(ScriptDirectory.from_config(config).get_heads())
    with db.engine.connect() as connection:
        current = set(MigrationContext.configure(connection).get_current_heads())
    return bool(heads) and current == heads


def ensure_schema():
    """Migrate the database when it is not current: the app has done it before it listens, so usually not at all.

    Alembic is not made to run four times at once, and four calls start together, so a migration that is
    still due runs under a lock, and the second call finds it done. Any trouble reading the revisions
    falls back to upgrade(), as the seed always did.
    """
    try:
        if schema_is_current():
            log('the schema is current: nothing to migrate')
            return
    except Exception:
        log(f'could not read the schema revision, migrating: {traceback.format_exc()}')
    with run_lock(SCHEMA_LOCK_KEY):
        try:
            if schema_is_current():
                log('the schema was migrated by another call')
                return
        except Exception:
            log('could not read the schema revision under the lock, migrating')
        upgrade()


def commit_without_waiting_for_disk():
    """Make this process's Postgres sessions return from a COMMIT before its WAL is flushed to disk.

    A call commits thousands of times, one for each row or service call, and four calls share the disk.
    The QA database is dropped after the run, so what a crash of the database server could lose does
    not matter. SQLite has no such setting.
    """
    if db.engine.dialect.name != 'postgresql':
        return

    def set_session(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute('SET synchronous_commit TO off')
        cursor.close()
        dbapi_connection.commit()

    sa.event.listen(db.engine, 'connect', set_session)


DB_USE = {'statements': 0, 'seconds': 0.0}


def count_statements():
    """Count the statements this process sends and the time it waits for them, for the line each part logs.

    The parts are slow for one of two reasons, the statements they send or the time each one takes, and
    the QA report keeps nothing of stderr when a call is stopped: these two numbers tell them apart.
    """
    def before(connection, _cursor, _statement, _parameters, _context, _executemany):
        connection.info['qa_seed_started'] = time.monotonic()

    def after(connection, _cursor, _statement, _parameters, _context, _executemany):
        DB_USE['statements'] += 1
        DB_USE['seconds'] += time.monotonic() - connection.info.pop('qa_seed_started', time.monotonic())

    sa.event.listen(db.engine, 'before_cursor_execute', before)
    sa.event.listen(db.engine, 'after_cursor_execute', after)


# The order the values of the parts are merged in: a key that two parts print is the later one's.
PART_NAMES = ('rows', 'legacy import', 'moderation', 'AI moderation', 'direct messages', 'events',
              'AI feed 1', 'AI feed 2', 'creator economy')

# The parts one worker process makes, in the order it makes them. The groups are started in this order, the
# longest first. Every part but one has a process of its own: the moderation sweep flags every report older
# than OVERDUE_HOURS in the database, and the reports of the AI moderation part are older, so the sweep must
# run before they exist. That is the order the parts were always made in, and it is kept here.
WORKER_GROUPS = (
    ('moderation', 'AI moderation'),
    ('AI feed 1',),
    ('AI feed 2',),
    ('direct messages',),
    ('events',),
    ('creator economy',),
    ('rows',),
    ('legacy import',),
)
WORKERS_DEFAULT = 4
# The runner stops a call at 60 seconds and keeps nothing of its stderr then. A call that is not done after
# this long, counted from PROCESS_STARTED (the start of the process, imports included), says which parts are
# still running and stops them itself.
SEED_BUDGET_SECONDS = 52


def part_builds(run_id, login_email):
    """The function that makes each part of the seed, by the name in PART_NAMES."""
    return {
        'rows': lambda: seed_rows(run_id, login_email),
        'legacy import': lambda: seed_legacy_import(run_id),
        'moderation': lambda: seed_moderation(run_id, login_email),
        'AI moderation': lambda: seed_ai_moderation(run_id),
        'direct messages': lambda: seed_direct_messages(run_id, login_email),
        'events': lambda: seed_events(run_id, login_email),
        'AI feed 1': lambda: seed_ai_feed(run_id, login_email, AI_FEED_HALVES[0]),
        'AI feed 2': lambda: seed_ai_feed(run_id, login_email, AI_FEED_HALVES[1]),
        'creator economy': lambda: seed_creator_economy(run_id),
    }


def make_part(name, build, began):
    """The values of one part, timed on stderr.

    The af_* and ce_* parts raise SeedFailed themselves. The older parts keep their own rule, that a part
    that fails leaves only its own values out (the traceback is on stderr): an exception that gets
    through here is a failure of the seed itself, and is named after the part it came from.
    """
    started = time.monotonic()
    before = dict(DB_USE)
    log(f'[{name}] start at {started - began:.1f}s')
    try:
        values = build()
    except SeedFailed:
        raise
    except (Exception, SystemExit):
        db.session.rollback()
        raise part_failed(name) from None
    log(f'[{name}] {len(values)} values in {time.monotonic() - started:.1f}s, '
        f'{DB_USE["statements"] - before["statements"]} statements, '
        f'{DB_USE["seconds"] - before["seconds"]:.1f}s of it in the database')
    return values


def seed_workers():
    """How many worker processes make the parts: QA_SEED_WORKERS, else WORKERS_DEFAULT. 1 makes every part in
    this process, in PART_NAMES order. Only Postgres lets the workers write at once."""
    if db.engine.dialect.name != 'postgresql':
        return 1
    try:
        return max(1, int(os.environ.get('QA_SEED_WORKERS') or WORKERS_DEFAULT))
    except ValueError:
        return WORKERS_DEFAULT


def portable(value):
    """`value` as JSON can carry it from a worker to the call: what seed_ids would make of it."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return str(value)


def worker_outcome(group, builds, began):
    """What a worker sends back: {'made': {part: {key: value}}}, or {'failed': {'part': ..., 'detail': ...}}."""
    try:
        return {'made': {name: {str(key): portable(value)
                                for key, value in make_part(name, builds[name], began).items()}
                         for name in group}}
    except SeedFailed as error:
        return {'failed': {'part': error.part, 'detail': error.detail}}
    except BaseException:
        return {'failed': {'part': group[0], 'detail': traceback.format_exc()}}


def start_worker(group, builds, began):
    """Fork a process that makes the parts of `group` and sends its outcome as JSON on a pipe.

    The call has no database connection open when it forks (make_parts_in_workers closes them), and the
    worker still drops the pool it inherited before its first query, without closing a socket: those belong to
    the call, and a connection the call opened must never be reused by a worker forked later.
    """
    read_fd, write_fd = os.pipe()
    sys.stdout.flush()
    sys.stderr.flush()
    with warnings.catch_warnings():
        # create_app() has started the app's scheduler threads, which only wait for their first interval
        # (60 seconds at the least): python warns about every fork of a process that has threads.
        warnings.simplefilter('ignore', DeprecationWarning)
        pid = os.fork()
    if pid:
        os.close(write_fd)
        return SimpleNamespace(group=group, pid=pid, fd=read_fd, output=[])
    status = 1
    try:
        os.close(read_fd)
        db.engine.dispose(close=False)
        with os.fdopen(write_fd, 'w') as pipe:
            json.dump(worker_outcome(group, builds, began), pipe)
        status = 0
    except BaseException:
        sys.stderr.write(traceback.format_exc())
    finally:
        sys.stderr.flush()
        os._exit(status)


def stop_worker(worker):
    """Kill a worker that is still running and wait for it, so that no process outlives the call."""
    try:
        os.kill(worker.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        os.close(worker.fd)
        os.waitpid(worker.pid, 0)
    except OSError:
        pass


def finish_worker(worker):
    """The parts a worker made, {part: values}, once its pipe is at its end; SeedFailed when it failed."""
    os.close(worker.fd)
    _, status = os.waitpid(worker.pid, 0)
    try:
        outcome = json.loads(b''.join(worker.output))
    except ValueError:
        raise SeedFailed(worker.group[0], f'the worker of {", ".join(worker.group)} ended with exit status '
                                          f'{os.waitstatus_to_exitcode(status)} and sent no result') from None
    if 'failed' in outcome:
        raise SeedFailed(outcome['failed']['part'], outcome['failed']['detail'])
    return outcome['made']


def make_parts_in_workers(builds, workers, began, login_email):
    """The values of every part, {part: values}, made by up to `workers` processes at the same time.

    The parts were made one after the other in one process, and they spend most of that time waiting for
    the database, so the call ran for the sum of them. They already make rows of their own for a run
    (several calls of one run run side by side, see run_lock), so the groups of WORKER_GROUPS run side by
    side as well. The QA login user is made first, with its username put back (see
    put_login_username_back), so that no two workers race to make it or to rewrite it.
    """
    put_login_username_back(ensure_login_user(login_email))
    db.session.commit()
    db.session.remove()
    db.engine.dispose()
    pending, running, made = list(WORKER_GROUPS), {}, {}
    try:
        while pending or running:
            while pending and len(running) < workers:
                worker = start_worker(pending.pop(0), builds, began)
                running[worker.fd] = worker
            left = SEED_BUDGET_SECONDS - (time.monotonic() - began)
            if left <= 0:
                unfinished = [name for worker in running.values() for name in worker.group]
                raise SeedFailed(', '.join(unfinished), (
                    f'the call used its {SEED_BUDGET_SECONDS} seconds, and the parts that were not done were '
                    f'stopped: {", ".join(unfinished)}'))
            ready, _, _ = select.select(list(running), [], [], min(left, 1.0))
            for fd in ready:
                chunk = os.read(fd, 1 << 16)
                if chunk:
                    running[fd].output.append(chunk)
                else:
                    made.update(finish_worker(running.pop(fd)))
    finally:
        for worker in running.values():
            stop_worker(worker)
    return made


def make_ids(run_id, login_email, began):
    """Every part of the seed in order: their values as one dict, each part timed on stderr."""
    builds = part_builds(run_id, login_email)
    workers = seed_workers()
    if workers == 1:
        made = {name: make_part(name, builds[name], began) for name in PART_NAMES}
    else:
        made = make_parts_in_workers(builds, workers, began, login_email)
    out = {}
    for name in PART_NAMES:
        values = made[name]
        repeated = sorted(set(values) & set(out))
        if repeated:
            log(f'[{name}] prints {len(repeated)} keys an earlier part printed, the later value wins: '
                f'{", ".join(repeated[:5])}')
        out.update(values)
    return out


def main(args):
    began = PROCESS_STARTED
    run_id = args[0].strip() if args else ''
    login_email = args[1] if len(args) > 1 else ''
    if not run_id or not run_id.isprintable():
        fail('the QA run id must be one printable line')
    if not QA_EMAIL.match(login_email):
        fail('the login email must be a qa+* address')

    try:
        app = create_app()
        # Whatever the app or its libraries print must not reach the JSON on stdout.
        with app.app_context(), contextlib.redirect_stdout(sys.stderr):
            commit_without_waiting_for_disk()
            count_statements()
            ensure_schema()
            ids = seed_ids(make_ids(run_id, login_email, began))
    except SeedFailed as error:
        sys.stderr.write(error.detail.rstrip('\n') + '\n')
        fail(f'FAILED in [{error.part}] after {time.monotonic() - began:.1f}s: '
             f'{error.detail.strip().splitlines()[-1][:300]}')
    except Exception as error:
        sys.stderr.write(traceback.format_exc())
        fail(f'FAILED after {time.monotonic() - began:.1f}s: {error!r:.300}')
    log(f'seeded {len(ids)} ids in {time.monotonic() - began:.1f}s')
    sys.stdout.write(json.dumps(ids) + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])
