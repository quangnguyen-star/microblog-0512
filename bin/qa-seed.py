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
always prints the fu_* values the first-use fix scenarios start from (see seed_first_use). When
the app has the admin role and hidden posts (User.is_admin, Post.hidden) it also prints the ah_*
values the admin and hide scenarios start from (see seed_admin_hide). When the app has the
`flask import-legacy` command it also runs it on three CSV files and prints the li_* values the
legacy import scenarios start from (see seed_legacy_import). When the app has User.country and
Post.gif_url it also prints the co_* and gf_* values the country and GIF scenarios start from (see
seed_country and seed_gif); a tree without those columns just leaves them out. When the app has the
moderation workflow (User.is_moderator and app.moderation) it also prints the mo_* values the report,
moderation, appeal, notice, audit and sweep scenarios start from (see seed_moderation), every row of it
made by the app's own report, decision, appeal and sweep services. When the app has creator agents
(User.is_bot) it also prints the af_* values the AI feed and creators scenarios start from (see
build_ai_feed): tags and trending, the For-you feed, digests, articles, a content plan, agents, a
translation, content warnings, edits and practice rooms, made by the app's own services where the plan
froze their signature and by plain INSERTs into the tables it names otherwise.
Every body carries the tag `QA RUN <run id>` and a per-call nonce. Users made here have a
qa+* address and a password hash that no password can match; only the seed test user
(testuser / testpass123, or SEED_USERNAME / SEED_EMAIL / SEED_PASSWORD), the two admins of
seed_admin_hide and the API personas of seed_moderation, whose generated passwords are printed, can sign in.

Stdout is the JSON object and nothing else; everything else goes to stderr.
"""
import contextlib
import csv
import importlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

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

HAS_HIDING = hasattr(User, 'is_admin') and hasattr(Post, 'hidden')
HAS_COUNTRY = hasattr(User, 'country')
HAS_GIF = hasattr(Post, 'gif_url')

MODERATION_LOCK_KEY = 5354
OVERDUE_HOURS = 60
MID_HOURS = 30
FRESH_HOURS = 2
ESCALATED_HOURS = 100
OLD_REMOVAL_DAYS = 8

COUNTRY_CODE = 'FR'
GIF_URL = 'https://media.giphy.com/media/qa-seed/giphy.gif'

QA_EMAIL = re.compile(r'^qa\+[^@\s]+@[^@\s]+$', re.IGNORECASE)
UNUSABLE_PASSWORD_HASH = '!'
EMAIL_DOMAIN = 'example.com'
MAX_BODY_LENGTH = 140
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
    tag = f'QA RUN {run_id}'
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
    tag = f'QA RUN {run_id}'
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
        user.set_password(password)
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
    tag = f'QA RUN {run_id}'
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
    except Exception as error:
        # A broken importer must not stop the other scenarios from starting.
        db.session.rollback()
        log(f'the legacy import rows were not made: {error!r}')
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
def run_lock():
    """Make parallel seed calls of one QA run take turns on the rows only one scenario reads.

    A Postgres advisory lock, held on a connection of its own for as long as the block runs: the
    services commit, so a lock tied to the seed's own transaction would not last. SQLite needs none.
    """
    if db.engine.dialect.name != 'postgresql':
        yield
        return
    with db.engine.connect() as connection:
        connection.execute(sa.text('SELECT pg_advisory_lock(:key)'), {'key': MODERATION_LOCK_KEY})
        try:
            yield
        finally:
            connection.execute(sa.text('SELECT pg_advisory_unlock(:key)'),
                               {'key': MODERATION_LOCK_KEY})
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
    except (Exception, SystemExit) as error:
        # tagged_body() and the helpers above end a run with SystemExit: here that costs only these rows.
        db.session.rollback()
        log(f'the moderation rows were not made: {error!r}')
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
    tag = f'QA RUN {run_id}'
    run = slug(run_id)
    nonce = secrets.token_hex(4)
    now = naive_utc()
    local, domain = login_email.split('@', 1)
    username_length = User.__table__.c.username.type.length

    def ensure_user(username, email, **flags):
        user = find_user_by_email(email)
        if user is None:
            if len(username) > username_length:
                raise RuntimeError(f'{username} is too long to be a username')
            db.session.add(User(username=username, email=email,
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
        user.set_password(password)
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
        except (Exception, SystemExit) as error:
            db.session.rollback()
            log(f'the moderation rows of {name} were not made: {error!r}')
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
    with run_lock():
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
    hiding_ids = {}
    if HAS_HIDING and Bookmark is not None:
        hiding_ids = seed_admin_hide(run_id, run, nonce, login_user, test_user)
    country_ids = seed_country(run, nonce) if HAS_COUNTRY else {}
    gif_ids = seed_gif(run_id, run, nonce, test_user) if HAS_GIF else {}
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
        **hiding_ids,
        **country_ids,
        **gif_ids,
    }


def af_wait_for(job, ready, attempts=10):
    """Run one of the app's scheduler jobs until `ready()` says its result holds the rows just seeded.

    run_job answers None while another runner holds the lease, and parallel seed calls of one QA run
    do take it, so a call retries: the job that ran first may have read the posts before they were committed.
    """
    jobs = importlib.import_module('app.jobs')
    for _ in range(attempts):
        result = jobs.run_job(job)
        db.session.rollback()
        if result is not None and ready():
            return True
        time.sleep(1)
    log(f'the {job} job did not list the QA rows')
    return False


def seed_ai_feed(run_id, login_email):
    """The af_* values of build_ai_feed, or {} when the app has none of the AI feed and creators schema."""
    if not hasattr(User, 'is_bot'):
        log('the app has no creator agents: no AI feed rows')
        return {}
    try:
        return build_ai_feed(run_id, login_email)
    except (Exception, SystemExit) as error:
        db.session.rollback()
        log(f'the AI feed rows were not made: {error!r}')
        return {}


def build_ai_feed(run_id, login_email):
    """Add the rows the hashtag, For-you, digest, article, agent, translation and practice scenarios start from.

    Written against the frozen contract of the plan "AI feed and creators" (epic M0N-93) before its code was
    on main: a service is called only where the contract froze its signature, every other row is a plain
    INSERT into a table the contract names, with the columns it lists. Each part is made on its own, so a
    contract mismatch costs only the scenarios of that part their af_* keys, never the seed of other suites.
    Everything is per call (a nonce in every name), except the role users, who are one per QA run and whose
    rows carry the nonce too. Personas that call the JSON API (aXXX) have a generated password, printed.
    The values the model would write (a tag summary, a translation, a report) are written here the way
    the app stores them, because QA cannot depend on a model's answer.
    """
    tag = f'QA RUN {run_id}'
    run = slug(run_id)
    nonce = secrets.token_hex(4)
    now = datetime.now(timezone.utc)
    stamp = naive_utc(now)
    local, domain = login_email.split('@', 1)
    username_length = User.__table__.c.username.type.length
    out = {}
    bag = {}

    def sql(statement, **params):
        return db.session.execute(sa.text(statement), params)

    def scalar(statement, **params):
        return db.session.scalar(sa.text(statement), params)

    def ensure_user(username, email, **flags):
        user = find_user_by_email(email)
        if user is None:
            if len(username) > username_length:
                raise RuntimeError(f'{username} is too long to be a username')
            db.session.add(User(username=username, email=email,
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
        user.set_password(password)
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
        try:
            values = build()
            db.session.commit()
            out.update(bag)
            out.update(values or {})
        except (Exception, SystemExit) as error:
            db.session.rollback()
            log(f'the AI feed rows of {name} were not made: {error!r}')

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
        af_wait_for('trending', lambda: scalar(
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
        af_wait_for('for_you', lambda: all(scalar(
            'SELECT COUNT(*) FROM for_you_entry WHERE user_id = :u', u=viewer.id)
            for viewer in viewers))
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
        planner = persona('apcp')
        outlines = [f'QA {nonce} outline {word}' for word in ('one', 'two', 'three')]
        ideas = [{'title': f'{tag} idea {number} {nonce}'[:120], 'angle': 'a practical angle',
                  'target_keyword': 'qa keyword', 'outline': outlines, 'suggested_tags': ['qa']}
                 for number in range(4)]
        sql('INSERT INTO content_plan (user_id, brief, status, ideas_json, prompt_version, created_at) '
            "VALUES (:u, :b, 'ready', :i, 'qa', :c)", u=planner.id, b=f'{tag} brief', i=json.dumps(ideas), c=stamp)
        return {'af_cp_id': scalar('SELECT MAX(id) FROM content_plan WHERE user_id = :u', u=planner.id),
                'af_cp_outline': outlines[0]}

    def agents_part():
        def agent(owner, label, status='active', mode='human', cleared=False, approved=0):
            bot = make_user(f'bot{label}', is_bot=True, owner_id=owner.id, avatar_gif_url=GIF_URL)
            db.session.commit()
            sql('INSERT INTO agent (owner_id, user_id, name, persona, avoid_json, hashtags_json, schedule_json, '
                'mode, status, paused_reason, cleared_at, approved_count, created_at) '
                'VALUES (:o, :u, :n, :p, :a, :h, :s, :m, :st, :r, :c, :ap, :cr)',
                o=owner.id, u=bot.id, n=f'QA agent {label} {nonce}', p=f'{tag} persona', a='[]',
                h=json.dumps([f'qaf{nonce}ag']), s='[]', m=mode, st=status,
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
        return values

    def post_ext_part():
        usage = importlib.import_module('app.usage')
        values = {}
        author = make_user('pxa')
        role_user('afcw')
        values['af_cw_tag'] = f'qaf{nonce}cw'

        warned_tag = f'qaf{nonce}cw2'
        warning = f'{tag} warning {nonce}'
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

        editor = persona('aped')
        values['af_ed_post_id'] = make_post(editor, 'editable post', minutes_ago=2).id
        values['af_ed_old_post_id'] = make_post(editor, 'too old to edit post', minutes_ago=35).id
        values['af_acw_post_id'] = make_post(author, 'admin warns this post').id
        values['af_acw_body'] = db.session.get(Post, values['af_acw_post_id']).body
        role_user('aflang')
        return values

    def practice_part():
        values = {}
        bank = importlib.import_module('app.practice.bank')
        found = None
        for name in ('SKILLS', 'SKILL_LIST', 'ALL_SKILLS'):
            found = getattr(bank, name, None) or found
        skills = [item if isinstance(item, str) else str(getattr(item, 'name', item))
                  for item in (list(found) if found else ['python', 'sql', 'system design'])][:3]
        values['af_skills'] = json.dumps(skills)

        def room(user, role, status='completed', report=None, turns=()):
            sql('INSERT INTO practice_room (user_id, role, level, skills_json, language, length, status, plan_json, '
                'plan_version, prompt_version, source, created_at, last_activity_at, completed_at) '
                "VALUES (:u, :r, 'mid', :s, 'en', 5, :st, '[]', 'qa', 'qa', 'bank', :c, :c, :d)",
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
                o=3.5,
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

        viewer = role_user('afpr')
        page_role = f'QA Role page {nonce}'
        values.update(af_pr_role=page_role, af_pr_room_id=room(viewer, page_role,
                                                              report=report_for()))
        return values

    # The three authors every part writes posts with: made first, so one failed part never takes them along.
    authors.extend(make_user(f'tg{number}') for number in range(3))
    db.session.commit()
    for name, build in (('the tags', tags_part), ('trending', trending_part),
                        ('the tag summary', summary_part), ('the For-you feed', for_you_part),
                        ('the digest', digest_part), ('the articles', articles_part),
                        ('the content plan', plan_part), ('the agents', agents_part),
                        ('translation, warnings and edits', post_ext_part),
                        ('the practice rooms', practice_part)):
        part(name, build)
    log(f'seeded {len(out)} AI feed values for {tag}')
    return out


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
        out.update(seed_legacy_import(run_id))
        out.update(seed_moderation(run_id, login_email))
        out.update(seed_ai_feed(run_id, login_email))
    sys.stdout.write(json.dumps(out) + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])
