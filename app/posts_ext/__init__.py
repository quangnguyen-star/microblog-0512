from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.creator import gating
from app.feed.visibility import feed_filter
from app.models import Post
from app.services import ServiceError


class PostExtError(ServiceError):
    """The error the post translation, warning and edit services raise."""


def require_visible(post_id, viewer):
    """The post as the database has it now, as a row of body, language,
    content_warning, edited_at and timestamp, or a 404 when the post is hidden
    for everyone (admins included, as in every new listing), is the companion
    of an article that is not published, is subscriber-only and locked for
    `viewer` (None for an anonymous one; there is no default, so a caller
    cannot forget to say who is asking), or is gone. Read it before
    spending anything on the post's behalf, and show what it returns rather
    than the instance: a stale instance cannot tell a post that was hidden or
    edited after it was loaded."""
    shown = db.session.execute(
        sa.select(Post.body, Post.language, Post.content_warning,
                  Post.edited_at, Post.timestamp)
        .where(Post.id == post_id, *feed_filter(None))).first()
    if shown is None:
        raise PostExtError(404, _l('Post not found.'))
    tier = db.session.execute(
        sa.select(Post.required_tier_id, Post.user_id)
        .where(Post.id == post_id)).one()
    if gating.locked_for(tier, viewer):
        raise PostExtError(404, _l('Post not found.'))
    return shown


def refuse_nul(text):
    """A NUL is a 400 rather than a 500 at the commit: PostgreSQL cannot store
    one in a text column, and the failed commit would leave the session
    unusable."""
    if '\x00' in text:
        raise PostExtError(
            400, _l('Text cannot contain a null character.'))
