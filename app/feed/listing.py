"""Filtering a page of posts that was ranked outside the database."""
import sqlalchemy as sa
from app import db
from app.creator import gating
from app.feed.visibility import feed_filter
from app.models import Post


def listed_for(viewer, posts):
    """The posts of `posts` that `viewer`'s listings may show, in the order
    they came in. The posts are the hits of one page of a search that
    Elasticsearch ranked and paged, so the filter (hidden posts, the viewer's
    mutes, the companion post of an unpublished article) runs here, in one
    SQL query over the page, after the ranking: a page can come back shorter
    than the page size."""
    posts = list(posts)
    if not posts:
        return posts
    shown = set(db.session.scalars(sa.select(Post.id).where(
        Post.id.in_([post.id for post in posts]),
        *feed_filter(viewer, strict=False))))
    return [post for post in posts if post.id in shown]


def unlocked_for(viewer, posts):
    """The posts of `posts` that `viewer` may read, in the order they came in:
    a subscriber-only post the viewer cannot read (creator.gating.locked_for)
    is left out. A listing that selects posts by their text, as a tag listing
    does, would otherwise show the lock text of a post and so tell which tag
    its body carries. A page can come back shorter than the page size."""
    return [post for post in posts if not gating.locked_for(post, viewer)]
