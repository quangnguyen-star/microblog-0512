"""What a post shows to the person looking at it.

Every place that prints or serialises a post's text and GIF goes through
post_view or post_json, so a subscriber-only post can be hidden in one place.
The key set of post_json is the one the API always had plus `sponsored_by`,
the username of the brand behind a sponsored post and null for any other.
"""
from dataclasses import dataclass
from datetime import timezone
from typing import Any, Optional
from flask import before_render_template, g, has_request_context, request
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.analytics import hooks as analytics_hooks
from app.creator import gating
from app.models import Offer, Post, User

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


def sponsor_usernames(posts):
    """{offer id: brand username} for the sponsored posts among `posts`, in
    one query (none when there is none), so a page of posts costs one lookup,
    not one for each."""
    offer_ids = {post.sponsor_offer_id for post in posts
                 if post.sponsor_offer_id is not None}
    if not offer_ids:
        return {}
    return dict(db.session.execute(
        sa.select(Offer.id, User.username)
        .join(User, Offer.brand_id == User.id)
        .where(Offer.id.in_(list(offer_ids)))).tuples().all())


def request_sponsors():
    """The {offer id: brand username} this request has looked up so far, or
    None outside a request. It is kept on `g` beside the request it was read
    for, because a test client that runs inside an app context shares one `g`
    between its requests."""
    if not has_request_context():
        return None
    current = request._get_current_object()
    cached = g.get('sponsor_names')
    if cached is None or cached[0] is not current:
        cached = g.sponsor_names = (current, {})
    return cached[1]


def load_sponsors(posts):
    """Look up, in one query, the brands of the sponsored posts among `posts`
    that this request does not know yet and keep them for the request, so
    that `sponsor_username` costs nothing more for each of them. Outside a
    request there is nothing to keep them in."""
    known = request_sponsors()
    if known is not None:
        known.update(sponsor_usernames([
            post for post in posts
            if post.sponsor_offer_id not in known]))


def sponsor_username(post):
    """The username of the brand behind a sponsored post, None for any other
    post. Inside a request each offer is looked up once, or already was by
    `load_sponsors` for the page."""
    offer_id = post.sponsor_offer_id
    known = request_sponsors()
    if known is None:
        return sponsor_usernames([post]).get(offer_id)
    if offer_id is not None and offer_id not in known:
        load_sponsors([post])
    return known.get(offer_id)


@before_render_template.connect
def load_sponsors_of_listed_posts(sender, template, context, **extra):
    """Look up the brands of whichever page hands the template a list of
    posts in one query, so that drawing the label of each sponsored post
    costs no query of its own."""
    posts = context.get('posts')
    if isinstance(posts, (list, tuple)):
        load_sponsors([post for post in posts if isinstance(post, Post)])


def post_view(post, viewer, sponsors=None):
    """The text and GIF of `post` as `viewer` may read them. A page that
    shows many posts passes `sponsors`, the `sponsor_usernames` of all of
    them, so the brands are not looked up one post at a time."""
    locked = bool(gating.locked_for(post, viewer))
    return PostView(
        body=LOCKED_BODY if locked else post.body,
        gif_url=None if locked else post.gif_url,
        locked=locked,
        sponsored_by=(sponsor_username(post) if sponsors is None
                      else sponsors.get(post.sponsor_offer_id)))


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
        'username': post.author.username,
        'sponsored_by': view.sponsored_by
    }
