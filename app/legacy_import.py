import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
import secrets
from typing import Optional
from flask import current_app
import sqlalchemy as sa
from app import db
from app.models import User, Post

COLUMNS = ('kind', 'username', 'email', 'about_me', 'author_username',
           'body', 'timestamp')
USERNAME_MAX = User.__table__.c.username.type.length
EMAIL_MAX = User.__table__.c.email.type.length
ABOUT_ME_MAX = User.__table__.c.about_me.type.length
BODY_MAX = Post.__table__.c.body.type.length
EMAIL_PATTERN = re.compile(r'[^@\s]+@[^@\s.]+(\.[^@\s.]+)+')


class ImportFileError(Exception):
    """The file is unreadable or lacks a required header column."""


class OutcomeCounts(dict):
    """Created, skipped and rejected tallies, read as keys or attributes."""

    def __init__(self):
        super().__init__(created=0, skipped=0, rejected=0)

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


@dataclass(frozen=True)
class RowResult:
    """The outcome of one CSV row.

    kind is 'user' or 'post'. A row of any other kind is rejected and carries
    its kind as written, or 'unknown' when the cell is blank.
    """

    line: int
    kind: str
    outcome: str
    reason: Optional[str] = None


@dataclass
class ImportReport:
    mode: str
    users: OutcomeCounts
    posts: OutcomeCounts
    rows: list


@dataclass
class _KnownUser:
    email_key: str
    id: Optional[int] = None
    line: Optional[int] = None


@dataclass
class _NewUser:
    username: str
    email: str
    about_me: Optional[str]


@dataclass
class _NewPost:
    author_key: str
    body: str
    timestamp: datetime


class _Directory:
    """The users an import can see: the database's, then the ones it adds.

    Usernames and emails are matched trimmed and case-insensitively, so every
    lookup goes through a key built by _key.
    """

    def __init__(self):
        self.by_name = {}
        self.name_by_email = {}
        self.name_by_id = {}
        self.accepted = set()
        self.rejected = set()
        query = sa.select(User.id, User.username, User.email).order_by(User.id)
        for user_id, username, email in db.session.execute(query):
            name_key, email_key = _key(username), _key(email)
            self.by_name.setdefault(name_key, _KnownUser(email_key, user_id))
            self.name_by_email.setdefault(email_key, name_key)
            self.name_by_id[user_id] = name_key


@dataclass
class _Plan:
    report: ImportReport
    directory: _Directory
    new_users: list = field(default_factory=list)
    new_posts: list = field(default_factory=list)

    def add(self, line, kind, outcome, reason=None):
        counts = self.report.users if kind == 'user' else self.report.posts
        counts[outcome] += 1
        self.report.rows.append(RowResult(line, kind, outcome, reason))


def _key(value):
    return value.strip().casefold()


def _header_index(cells):
    index = {}
    for position, name in enumerate(cells):
        index.setdefault(_key(name), position)
    missing = [name for name in COLUMNS if name not in index]
    if missing:
        raise ImportFileError('missing header column{}: {}'.format(
            's' if len(missing) > 1 else '', ', '.join(missing)))
    return {name: index[name] for name in COLUMNS}


def _read_records(path):
    """Return (line, row) pairs, where line is the physical CSV line."""
    header = None
    records = []
    last_line = 0
    try:
        with open(path, newline='', encoding='utf-8-sig') as handle:
            reader = csv.reader(handle)
            for cells in reader:
                line, last_line = last_line + 1, reader.line_num
                if not cells:
                    continue
                if header is None:
                    header = _header_index(cells)
                    continue
                records.append((line, {
                    name: cells[position].strip()
                    if position < len(cells) else ''
                    for name, position in header.items()}))
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ImportFileError(f'cannot read {path}: {exc}') from exc
    if header is None:
        raise ImportFileError(f'{path} is empty: a header row is required')
    return records


def _parse_timestamp(text):
    """Parse an ISO-8601 timestamp to naive UTC, or None if it is not one."""
    if text[-1:] in ('Z', 'z'):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.utcoffset() is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):
        return None
    return parsed


def _unusable_password_hash():
    """A value no password can match, so an imported user cannot sign in.

    The leading '!' keeps it from parsing as a method$salt$hash string, so
    check_password_hash rejects every password without hashing anything.
    """
    return '!' + secrets.token_urlsafe(32)


def _user_problem(row):
    username, email, about_me = row['username'], row['email'], row['about_me']
    if not username:
        return 'username is blank'
    if not email:
        return 'email is blank'
    if len(username) > USERNAME_MAX:
        return f'username is longer than {USERNAME_MAX} characters'
    if len(email) > EMAIL_MAX:
        return f'email is longer than {EMAIL_MAX} characters'
    if not EMAIL_PATTERN.fullmatch(email):
        return 'invalid email address'
    if len(about_me) > ABOUT_ME_MAX:
        return f'about_me is longer than {ABOUT_ME_MAX} characters'
    return None


def _classify_user(line, row, plan):
    directory = plan.directory
    name_key, email_key = _key(row['username']), _key(row['email'])
    known = directory.by_name.get(name_key)
    problem = _user_problem(row)
    if problem:
        outcome, reason = 'rejected', problem
    elif known is not None and known.email_key == email_key:
        outcome = 'skipped'
        reason = ('user already exists' if known.line is None
                  else f'same user as line {known.line}')
    elif known is not None:
        outcome = 'rejected'
        reason = 'username already used by another email'
    elif email_key in directory.name_by_email:
        outcome = 'rejected'
        reason = 'email already used by another username'
    else:
        outcome, reason = 'created', None
        directory.by_name[name_key] = _KnownUser(email_key, line=line)
        directory.name_by_email[email_key] = name_key
        plan.new_users.append(_NewUser(
            row['username'], row['email'], row['about_me'] or None))
    if name_key:
        (directory.rejected if outcome == 'rejected'
         else directory.accepted).add(name_key)
    plan.add(line, 'user', outcome, reason)


def _post_problem(row, timestamp, directory):
    author, body = row['author_username'], row['body']
    author_key = _key(author)
    if not author:
        return 'author_username is blank'
    if author_key in directory.rejected \
            and author_key not in directory.accepted:
        return f"author '{author}' was rejected"
    if author_key not in directory.by_name:
        return f"unknown author '{author}'"
    if not body:
        return 'body is blank'
    if len(body) > BODY_MAX:
        return f'body is longer than {BODY_MAX} characters'
    if not row['timestamp']:
        return 'timestamp is missing'
    if timestamp is None:
        return 'timestamp is not ISO-8601'
    return None


def _existing_posts(directory, first, last):
    query = sa.select(Post.user_id, Post.body, Post.timestamp).where(
        Post.timestamp.between(first, last))
    return {(directory.name_by_id.get(user_id), body, timestamp)
            for user_id, body, timestamp in db.session.execute(query)}


def _classify_posts(post_rows, plan):
    directory = plan.directory
    pending = []
    for line, row in post_rows:
        timestamp = _parse_timestamp(row['timestamp'])
        problem = _post_problem(row, timestamp, directory)
        if problem:
            plan.add(line, 'post', 'rejected', problem)
        else:
            pending.append((line, _key(row['author_username']), row['body'],
                            timestamp))
    if not pending:
        return
    timestamps = [timestamp for _, _, _, timestamp in pending]
    seen = dict.fromkeys(
        _existing_posts(directory, min(timestamps), max(timestamps)))
    for line, author_key, body, timestamp in pending:
        fingerprint = (author_key, body, timestamp)
        if fingerprint in seen:
            first_line = seen[fingerprint]
            plan.add(line, 'post', 'skipped',
                     'post already exists' if first_line is None
                     else f'same post as line {first_line}')
            continue
        seen[fingerprint] = line
        plan.new_posts.append(_NewPost(author_key, body, timestamp))
        plan.add(line, 'post', 'created')


def _classify(records, mode):
    plan = _Plan(ImportReport(mode, OutcomeCounts(), OutcomeCounts(), []),
                 _Directory())
    user_rows, post_rows = [], []
    for line, row in records:
        kind = row['kind'].casefold()
        if kind == 'user':
            user_rows.append((line, row))
        elif kind == 'post':
            post_rows.append((line, row))
        else:
            reason = (f"unknown kind '{row['kind']}'" if row['kind']
                      else 'kind is blank')
            plan.report.rows.append(RowResult(
                line, row['kind'] or 'unknown', 'rejected', reason))
    for line, row in user_rows:
        _classify_user(line, row, plan)
    _classify_posts(post_rows, plan)
    plan.report.rows.sort(key=lambda result: result.line)
    return plan


def _apply(plan):
    existing = plan.directory.by_name
    created = {}
    try:
        for new in plan.new_users:
            user = User(username=new.username, email=new.email,
                        about_me=new.about_me, is_admin=False,
                        password_hash=_unusable_password_hash())
            db.session.add(user)
            created[_key(new.username)] = user
        for new in plan.new_posts:
            post = Post(body=new.body, timestamp=new.timestamp,
                        language=None, hidden=False)
            if new.author_key in created:
                post.author = created[new.author_key]
            else:
                post.user_id = existing[new.author_key].id
            db.session.add(post)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


def run_import(path, dry_run):
    """Import users and posts from the CSV at path.

    A dry run classifies every row and writes nothing. A real run classifies
    the same way, then adds the created users and posts in one transaction,
    rolling back and re-raising on a database error. Imported users are never
    admins and keep no password from the file.
    """
    records = _read_records(path)
    plan = _classify(records, 'dry-run' if dry_run else 'applied')
    if not dry_run:
        _apply(plan)
    report = plan.report
    current_app.logger.info('legacy import %s: users %s, posts %s',
                            report.mode, dict(report.users),
                            dict(report.posts))
    return report
