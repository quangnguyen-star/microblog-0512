"""The timeline of a list: the posts of its members, and the posts of every
public list a user follows.

A route pages the query with db.paginate or app.feed.serialize.post_page, and
the text and GIF of each post come from post_view there, so a subscriber-only
post is locked on a list as it is everywhere else.
"""
import sqlalchemy as sa
from app.feed.timelines import newest_first
from app.feed.visibility import feed_filter, viewer_id_of
from app.lists.lists import owner_not_blocked
from app.lists.members import member_ids
from app.models import ListFollow, ListMember, Post, UserList


def list_posts_query(user_list, viewer):
    """The posts of the accounts on the list, newest first, for `viewer`. A
    hidden post is left out for everyone, an admin included, and so is a post
    by someone who blocked the viewer or whom the viewer blocked. The
    viewer's muted words, tags and people do not apply: a list is what its
    owner chose to read."""
    return newest_first(sa.select(Post).where(
        Post.user_id.in_(member_ids(user_list)),
        *feed_filter(viewer, strict=True, mutes=False, blocks=True)))


def followed_posts_query(viewer):
    """The posts of the accounts on the public lists `viewer` follows, newest
    first: what the Lists tab shows. A list that is private or removed
    contributes nothing, and contributes again when it is public; so does a
    list whose owner is in a block with the viewer, until the block ends."""
    viewer_id = viewer_id_of(viewer)
    if viewer_id is None:
        return sa.select(Post).where(sa.false())
    lists = sa.select(ListFollow.list_id).join(
        UserList, UserList.id == ListFollow.list_id).where(
        ListFollow.user_id == viewer_id, UserList.is_public == True,
        UserList.moderation_status != 'removed', *owner_not_blocked(viewer_id))
    members = sa.select(ListMember.user_id).where(
        ListMember.list_id.in_(lists), ListMember.removed_at.is_(None))
    return newest_first(sa.select(Post).where(
        Post.user_id.in_(members),
        *feed_filter(viewer, strict=True, mutes=False, blocks=True)))
