import re
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.creator import gating
from app.feed.visibility import feed_filter
from app.models import Post
from app.services import ServiceError


class PostExtError(ServiceError):
    """The error the post translation, warning and edit services raise."""


def require_public(post_id):
    """The post as the database has it now, as a row of body, language,
    content_warning, edited_at and timestamp, or a 404 when the post is hidden
    for everyone (admins included, as in every new listing), is the companion
    of an article that is not published, or is gone. It says nothing about a
    subscriber-only post: see require_visible."""
    shown = db.session.execute(
        sa.select(Post.body, Post.language, Post.content_warning,
                  Post.edited_at, Post.timestamp)
        .where(Post.id == post_id, *feed_filter(None))).first()
    if shown is None:
        raise PostExtError(404, _l('Post not found.'))
    return shown


def require_visible(post_id, viewer):
    """require_public, and also a 404 when the post is subscriber-only and
    locked for `viewer` (None for an anonymous one; there is no default, so a
    caller cannot forget to say who is asking). Read it before spending
    anything on the post's behalf, and show what it returns rather than the
    instance: a stale instance cannot tell a post that was hidden or edited
    after it was loaded."""
    shown = require_public(post_id)
    tier = db.session.execute(
        sa.select(Post.required_tier_id, Post.user_id)
        .where(Post.id == post_id)).one()
    if gating.locked_for(tier, viewer):
        raise PostExtError(404, _l('Post not found.'))
    return shown


CONTROL_CHARACTER = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]')


def refuse_nul(text):
    """A 400 rather than a 500 at the commit for text the database cannot
    store or a reader should not get: a NUL (PostgreSQL cannot store one in a
    text column), a lone surrogate (a JSON escape such as \\ud800 gives one,
    and it does not encode to UTF-8), and a control character other than a
    line break or a tab (the Unicode category Cc, which CONTROL_CHARACTER
    spells out so the scan runs in C, not once per character in Python). A
    failed commit would leave the session unusable. A carriage return is let
    through because it comes with the line breaks of some clients. Check the
    length first: this reads the whole text."""
    if '\x00' in text:
        raise PostExtError(
            400, _l('Text cannot contain a null character.'))
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        raise PostExtError(
            400, _l('Text must be valid Unicode.')) from None
    if CONTROL_CHARACTER.search(text):
        raise PostExtError(
            400, _l('Text cannot contain control characters.'))
