"""The home, explore and tag timelines: the query behind each, for one
viewer. A route pages the query with db.paginate or app.feed.serialize
.post_page."""
import sqlalchemy as sa
import sqlalchemy.orm as so
from app.creator.gating import readable_by
from app.feed.tags import tag_name_of
from app.feed.visibility import feed_filter, viewer_id_of
from app.models import Post, PostTag, Tag, TagFollow, followers


def newest_first(query):
    return query.order_by(Post.timestamp.desc(), Post.id.desc())


def with_authors(query):
    """`query`, a select of Post, with the authors of the posts it lists
    loaded in one query for the page, not one each as a card asks for them."""
    return query.options(so.selectinload(Post.author))


def home_query(viewer):
    """The posts the home timeline lists for `viewer`: their own, those of
    the people they follow and those that carry a tag they follow (not the
    subscriber-only ones they cannot read), newest first. As on the other
    existing listings an admin also sees the hidden posts (Post.visible_to),
    and the viewer's mutes leave posts out."""
    viewer_id = viewer_id_of(viewer)
    if viewer_id is None:
        return sa.select(Post).where(sa.false())
    followed_people = sa.select(followers.c.followed_id).where(
        followers.c.follower_id == viewer_id)
    followed_tags = sa.select(PostTag.post_id).join(
        TagFollow, TagFollow.tag_id == PostTag.tag_id).where(
        TagFollow.user_id == viewer_id)
    return newest_first(sa.select(Post).where(
        sa.or_(Post.user_id == viewer_id,
               Post.user_id.in_(followed_people),
               sa.and_(Post.id.in_(followed_tags), readable_by(viewer))),
        *feed_filter(viewer, strict=False)))


def explore_query(viewer):
    """Every post the explore page lists for `viewer`, newest first: what
    it listed before, less the viewer's mutes."""
    return newest_first(sa.select(Post).where(
        *feed_filter(viewer, strict=False)))


def tag_posts_query(viewer, tag):
    """The posts that carry `tag`, a Tag or its name, newest first. A hidden
    post is left out for everyone, an admin included, and so are the
    viewer's mutes. A subscriber-only post the viewer cannot read is left out,
    so a tag page does not tell what such a post says. An unknown name
    selects nothing."""
    if isinstance(tag, Tag):
        tag_id = tag.id
    else:
        tag_id = sa.select(Tag.id).where(
            Tag.name == (tag_name_of(tag) or '')).scalar_subquery()
    tagged = sa.select(PostTag.post_id).where(PostTag.tag_id == tag_id)
    return newest_first(sa.select(Post).where(
        Post.id.in_(tagged), readable_by(viewer),
        *feed_filter(viewer, strict=True)))
