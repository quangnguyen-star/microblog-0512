"""Editing a post within 30 minutes of posting, and the history of its versions.

edit_post commits once and raises PostExtError. Version 1 is the post as first
written; every edit stores the version it replaces in post_edit, so the history
is the stored rows followed by the post as it stands. Nothing here uses request
or current_user, and messages use lazy_gettext.

edit_post locks the post row first and judges the fresh row, not the instance
it was handed: the previous version, the window and the hidden check all
depend on what is stored now, and store_translation takes the same lock before
it caches a translation.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from flask_babel import lazy_gettext as _l
from langdetect import detect, LangDetectException
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.feed.serialize import iso_z
from app.models import AuditLog, PostEdit, PostTranslation
from app.moderation import utcnow
from app.posts_ext import PostExtError, refuse_nul, require_visible
from app.posts_ext.warnings import CONTENT_WARNING_MAX

EDIT_WINDOW = timedelta(minutes=30)
BODY_MAX = 140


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
    if not isinstance(body, str) or not body.strip():
        raise PostExtError(400, _l('A post cannot be empty.'))
    refuse_nul(body)
    body = body.strip()
    if len(body) > BODY_MAX:
        raise PostExtError(400, _l(
            'A post can be at most %(max)s characters.', max=BODY_MAX))
    return body


def clean_content_warning(content_warning):
    """None or blank means no warning."""
    if content_warning is None:
        return None
    if not isinstance(content_warning, str):
        raise PostExtError(400, _l('The content warning must be text.'))
    refuse_nul(content_warning)
    warning = content_warning.strip()
    if len(warning) > CONTENT_WARNING_MAX:
        raise PostExtError(400, _l(
            'A content warning can be at most %(max)s characters.',
            max=CONTENT_WARNING_MAX))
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


def lock_post(post):
    """Reload the post from the database and hold its row lock until the
    commit or rollback, so two edits of one post run one after the other and
    each starts from what the other left."""
    try:
        db.session.refresh(post, with_for_update=True)
    except sa.exc.InvalidRequestError:
        raise PostExtError(404, _l('Post not found.')) from None


def edit_post(user, post, body, content_warning, now=None):
    """Replace the post's body and content warning and return the post.

    Only the author may, else 403. A hidden or removed post, the companion
    post of an article (edit the article instead) or one posted more than 30
    minutes before `now` is 409. The body and warning are checked after that:
    400 for an empty, over-long or NUL-bearing body and for a warning past 60
    characters; a blank warning removes it. An edit that changes nothing is
    not stored. Otherwise the version it replaces goes to post_edit and
    edited_at is set. A new body also drops the cached translations and
    detects the language again, which depend on the body alone; the tag
    listener re-tags the post on the flush.

    The post row is locked from the first line, and a refusal leaves the lock
    to the caller's session end.
    """
    now = naive_utc(now) if now else utcnow()
    lock_post(post)
    if post.user_id != user.id:
        raise PostExtError(403, _l('You can only edit your own posts.'))
    if post.hidden or post.moderation_status == 'removed':
        raise PostExtError(409, _l('This post can no longer be edited.'))
    if post.article_id is not None:
        raise PostExtError(409, _l('Edit the article instead.'))
    if now > naive_utc(post.timestamp) + EDIT_WINDOW:
        raise PostExtError(
            409, _l('A post can only be edited within 30 minutes.'))
    body = clean_body(body)
    warning = clean_content_warning(content_warning)
    body_changed = body != post.body
    if not body_changed and warning == post.content_warning:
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


def post_history(post):
    """Every version of the post as PostVersion, oldest first, the version the
    post shows now last. A post hidden for everyone or announcing an
    unpublished article has no history to show: 404."""
    require_visible(post.id)
    rows = db.session.scalars(
        sa.select(PostEdit).where(PostEdit.post_id == post.id)
        .order_by(PostEdit.version)).all()
    versions = [
        PostVersion(row.version, row.body, row.content_warning,
                    naive_utc(row.created_at), False)
        for row in rows]
    current = rows[-1].version + 1 if rows else 1
    versions.append(PostVersion(
        current, post.body, post.content_warning,
        naive_utc(post.edited_at or post.timestamp), True))
    return versions
