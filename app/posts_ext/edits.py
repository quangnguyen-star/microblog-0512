"""Editing a post within 30 minutes of posting, and the history of its versions.

edit_post commits once and raises PostExtError. Version 1 is the post as first
written; every edit stores the version it replaces in post_edit, so the history
is the stored rows followed by the post as it stands. Nothing here uses request
or current_user, and messages use lazy_gettext.

edit_post checks the author, then locks the post row and judges the fresh
row, not the instance it was handed: the previous version, the window and the
hidden check all depend on what is stored now, and store_translation takes the
same lock before it caches a translation. The lock is FOR NO KEY UPDATE, which
serialises the two and still lets the foreign key checks of the inserts into
post_tag, post_edit, likes and reports through.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from flask_babel import lazy_gettext as _l
from langdetect import detect, LangDetectException
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import ObjectDeletedError
from app import db
from app.feed.serialize import iso_z
from app.models import AuditLog, Post, PostEdit, PostTranslation
from app.moderation import utcnow
from app.posts_ext import PostExtError, refuse_nul, require_visible
from app.posts_ext.warnings import CONTENT_WARNING_MAX

EDIT_WINDOW = timedelta(minutes=30)
BODY_MAX = 140
KEEP_WARNING = object()


@dataclass
class PostVersion:
    """One version of a post. `timestamp` is when that version was written, a
    naive-UTC datetime; `current` marks the version the post shows now."""
    version: int
    body: str
    content_warning: Optional[str]
    timestamp: datetime
    current: bool

    def to_dict(self):
        return {
            'version': self.version,
            'body': self.body,
            'content_warning': self.content_warning,
            'timestamp': iso_z(self.timestamp),
            'current': self.current,
        }


def naive_utc(value):
    """A datetime as naive UTC, which is how the database hands them back."""
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def clean_body(body):
    """The trimmed body, or a 400. The length is checked before the text is
    scanned for characters the database or a reader cannot take, so a huge
    body is refused without reading all of it."""
    if not isinstance(body, str) or not body.strip():
        raise PostExtError(400, _l('A post cannot be empty.'))
    trimmed = body.strip()
    if len(trimmed) > BODY_MAX:
        raise PostExtError(400, _l(
            'A post can be at most %(max)s characters.', max=BODY_MAX))
    refuse_nul(body)
    return trimmed


def clean_content_warning(content_warning):
    """None or blank means no warning. The length is checked before the scan,
    as for the body."""
    if content_warning is None:
        return None
    if not isinstance(content_warning, str):
        raise PostExtError(400, _l('The content warning must be text.'))
    warning = content_warning.strip()
    if len(warning) > CONTENT_WARNING_MAX:
        raise PostExtError(400, _l(
            'A content warning can be at most %(max)s characters.',
            max=CONTENT_WARNING_MAX))
    refuse_nul(content_warning)
    if any(char in warning for char in '\n\r\t'):
        raise PostExtError(400, _l(
            'A content warning cannot contain line breaks or tabs.'))
    return warning or None


def detect_language(body):
    try:
        return detect(body)
    except LangDetectException:
        return ''


def last_version(post_id):
    """The highest version number stored for the post, 0 before any edit."""
    return db.session.scalar(
        sa.select(sa.func.max(PostEdit.version))
        .where(PostEdit.post_id == post_id)) or 0


def author_id_of(post):
    """The id of the post's author, read from the instance, so it can be
    checked before the row is locked: a post never changes hands. An expired
    instance whose row is gone is a 404."""
    try:
        return post.user_id
    except ObjectDeletedError:
        raise PostExtError(404, _l('Post not found.')) from None


def lock_post(post):
    """Reload the post from the database and hold its row lock until the
    commit or rollback, so two edits of one post run one after the other and
    each starts from what the other left. The lock is FOR NO KEY UPDATE, so
    it does not block the foreign key checks of other inserts. A post whose
    row is gone is a 404; a broken session is not hidden behind one."""
    locked = db.session.execute(
        sa.select(Post).where(Post.id == post.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)).scalar_one_or_none()
    if locked is None:
        raise PostExtError(404, _l('Post not found.'))


def admin_set_warning(post):
    """Whether the warning on the post is one an admin put there: the latest
    change an admin made to it was to add one. An admin who is the post's own
    author does not count, since that warning is the author's."""
    latest = db.session.execute(
        sa.select(AuditLog.action, AuditLog.actor_id)
        .where(AuditLog.post_id == post.id, AuditLog.action.in_(
            ('content_warning_added', 'content_warning_removed')))
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(1)).first()
    return (latest is not None and latest.action == 'content_warning_added'
            and latest.actor_id != post.user_id)


def edit_post(user, post, body, content_warning, now=None):
    """Replace the post's body and content warning and return the post.

    Only the author may, else 403. A hidden or removed post, the companion
    post of an article (edit the article instead), a sponsored post (the
    brand approved and paid for the text it saw) or one posted more than 30
    minutes before `now` is 409. The body and warning are checked after that:
    400 for an empty, over-long or NUL-bearing body and for a warning past 60
    characters; a blank warning removes it. An edit that changes nothing is
    not stored. Otherwise the version it replaces goes to post_edit and
    edited_at is set. A new body also drops the cached translations and
    detects the language again, which depend on the body alone; the tag
    listener re-tags the post on the flush.

    The warning an admin put on the post (set_content_warning; see
    admin_set_warning) is not the author's to change: whatever content_warning
    says, blank, new text or None, it stays as it is, nothing is checked or
    audited for it, and the rest of the edit goes through. Only an admin
    removes it, and the warning the author writes afterwards is theirs.
    KEEP_WARNING, which an API client's missing key stands for, leaves any
    warning as it is, the author's own included. For a warning the author
    wrote, None or a blank string removes it. A warning is one line: a line
    break or tab inside it is 400. A warning equal to the stored one is not an
    edit and is not checked again, so a legacy warning that would fail the
    checks does not block every edit of the post.

    Whenever the edit changes the warning it also writes a
    content_warning_removed (blank) or content_warning_added (new text) audit
    row with the author as actor, the way set_content_warning does for an
    admin.

    The author is checked on the instance before anything is locked, so only
    the author ever holds the post row's lock (FOR NO KEY UPDATE). Every
    refusal rolls the session back, which releases it, and so does an edit
    that changes nothing, which commits.
    """
    now = naive_utc(now) if now else utcnow()
    try:
        if author_id_of(post) != user.id:
            raise PostExtError(403, _l('You can only edit your own posts.'))
        lock_post(post)
        if post.hidden or post.moderation_status == 'removed':
            raise PostExtError(409, _l('This post can no longer be edited.'))
        if post.article_id is not None:
            raise PostExtError(409, _l('Edit the article instead.'))
        if post.sponsor_offer_id is not None:
            raise PostExtError(409, _l('A sponsored post cannot be edited.'))
        if now > naive_utc(post.timestamp) + EDIT_WINDOW:
            raise PostExtError(
                409, _l('A post can only be edited within 30 minutes.'))
        body = clean_body(body)
        if content_warning is KEEP_WARNING \
                or content_warning == post.content_warning \
                or (post.content_warning and admin_set_warning(post)):
            warning = post.content_warning
        else:
            warning = clean_content_warning(content_warning)
    except PostExtError:
        db.session.rollback()
        raise
    body_changed = body != post.body
    if not body_changed and warning == post.content_warning:
        db.session.commit()
        return post
    version = last_version(post.id) + 1
    language = detect_language(body) if body_changed else None
    try:
        db.session.add(PostEdit(
            post_id=post.id, version=version, body=post.body,
            content_warning=post.content_warning,
            created_at=naive_utc(post.edited_at or post.timestamp)))
        if body_changed:
            db.session.execute(sa.delete(PostTranslation).where(
                PostTranslation.post_id == post.id))
        AuditLog.record(user, 'post_edited', post=post, version=version)
        if warning != post.content_warning:
            if warning is None:
                AuditLog.record(user, 'content_warning_removed', post=post,
                                text=post.content_warning)
            else:
                AuditLog.record(user, 'content_warning_added', post=post,
                                text=warning)
        # Set last: a flush between this and the commit would take the post
        # out of session.dirty and the search hook would not re-index the new
        # body.
        if body_changed:
            post.body = body
            post.language = language
        post.content_warning = warning
        post.edited_at = now
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise PostExtError(409, _l(
            'This post was just edited. Reload it and try again.')) from None
    return post


def post_history(post, viewer):
    """Every version of the post as PostVersion, oldest first, the version the
    post shows now last. A post hidden for everyone, announcing an
    unpublished article or subscriber-only and locked for `viewer` (None for an
    anonymous one) has no history to show: 404. The current version is
    read from the database, not from `post`, so a stale instance cannot show
    the previous version twice and leave the newest out."""
    shown = require_visible(post.id, viewer)
    rows = db.session.scalars(
        sa.select(PostEdit).where(PostEdit.post_id == post.id)
        .order_by(PostEdit.version)).all()
    versions = [
        PostVersion(row.version, row.body, row.content_warning,
                    naive_utc(row.created_at), False)
        for row in rows]
    current = rows[-1].version + 1 if rows else 1
    versions.append(PostVersion(
        current, shown.body, shown.content_warning,
        naive_utc(shown.edited_at or shown.timestamp), True))
    return versions
