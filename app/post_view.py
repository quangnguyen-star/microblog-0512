"""What a post shows to the person looking at it.

Every place that prints or serialises a post's text and GIF goes through
post_view or post_json, so a subscriber-only post can be hidden in one place.
The key set of post_json is the one the API always had.
"""
from dataclasses import dataclass
from datetime import timezone
from typing import Any, Optional
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.analytics import hooks as analytics_hooks
from app.creator import gating
from app.models import Offer, User

LOCKED_BODY = _l('Subscribe to see this post')


@dataclass(frozen=True)
class PostView:
    """`body` is the post's text, or the lazy LOCKED_BODY when `locked`, so
    str() it only inside a request. `gif_url` is None when locked.
    `sponsored_by` is the username of the brand that sponsors the post."""
    body: Any
    gif_url: Optional[str]
    locked: bool
    sponsored_by: Optional[str]


def sponsor_username(post):
    """The username of the brand behind a sponsored post, None for any other
    post."""
    if post.sponsor_offer_id is None:
        return None
    return db.session.scalar(
        sa.select(User.username).join(Offer, Offer.brand_id == User.id)
        .where(Offer.id == post.sponsor_offer_id))


def post_view(post, viewer):
    """The text and GIF of `post` as `viewer` may read them."""
    locked = bool(gating.locked_for(post, viewer))
    return PostView(
        body=LOCKED_BODY if locked else post.body,
        gif_url=None if locked else post.gif_url,
        locked=locked,
        sponsored_by=sponsor_username(post))


def render_post_view(post, viewer):
    """post_view for a post a page is about to show, which also tells the
    analytics that the post was viewed (queued, not stored: a locked post and
    the author's own view are not views)."""
    view = post_view(post, viewer)
    analytics_hooks.post_rendered(post, viewer, view.locked)
    return view


def post_json(post, viewer):
    """The JSON of `post` as `viewer` may read it. A locked post has no
    language either: it would say what the text is written in."""
    view = post_view(post, viewer)
    return {
        'id': post.id,
        'body': str(view.body),
        'timestamp': post.timestamp.replace(tzinfo=timezone.utc).isoformat(),
        'language': None if view.locked else post.language,
        'gif_url': view.gif_url,
        'user_id': post.user_id,
        'username': post.author.username
    }
