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
seed_country and seed_gif); a tree without those columns just leaves them out.
Every body carries the tag `QA RUN <run id>` and a per-call nonce. Users made here have a
qa+* address and a password hash that no password can match; only the seed test user
(testuser / testpass123, or SEED_USERNAME / SEED_EMAIL / SEED_PASSWORD) and the two admins of
seed_admin_hide, whose generated passwords are printed, can sign in.

Stdout is the JSON object and nothing else; everything else goes to stderr.
"""
import contextlib
import csv
import json
import os
import re
import secrets
import sys
import tempfile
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

HAS_HIDING = hasattr(User, 'is_admin') and hasattr(Post, 'hidden')
HAS_COUNTRY = hasattr(User, 'country')
HAS_GIF = hasattr(Post, 'gif_url')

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
    sys.stdout.write(json.dumps(out) + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])
