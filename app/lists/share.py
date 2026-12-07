"""Sharing, copying and following lists, and the data of a list's page.

Every function that writes commits once and raises ListError. A list is
followed only while it is public: made private it is a 404 to its followers
at once, and they keep their follow, so it comes back when it is public again.
The same goes for the lists of an owner who is in a block with the follower.
Dropping a follow never needs the list to be shown, see get_list_to_unfollow.
"""
from dataclasses import dataclass
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.lists import ListError
from app.lists.lists import (
    blocked_with, find_list, follower_count, get_list, get_list_by_slug,
    is_followed_by, member_count, owner_not_blocked, stage_list)
from app.models import ListFollow, ListMember, User, UserList
from app.moderation import utcnow


@dataclass
class ListPage:
    """What /l/<slug> shows. `following` is whether the viewer follows the
    list; the members and the timeline are paged with members_query and
    list_posts_query."""
    user_list: UserList
    owner: User
    is_owner: bool
    following: bool
    member_count: int
    follower_count: int


def list_page(slug, viewer):
    """The data of the page of the list with this slug as `viewer` may see
    it, else a 404."""
    user_list = get_list_by_slug(slug, viewer)
    return ListPage(
        user_list=user_list,
        owner=db.session.get(User, user_list.owner_id),
        is_owner=getattr(viewer, 'id', None) == user_list.owner_id,
        following=is_followed_by(user_list, viewer),
        member_count=member_count(user_list),
        follower_count=follower_count(user_list))


def follow_list(user, user_list):
    """Follow a list `user` can see. True when a follow was made, False when
    there was one already. Following your own list is a 400."""
    if user_list.owner_id == user.id:
        raise ListError(400, _l('You cannot follow your own list.'))
    if db.session.get(ListFollow, (user.id, user_list.id)) is not None:
        return False
    try:
        # the savepoint takes only the insert with it when it fails
        with db.session.begin_nested():
            db.session.add(ListFollow(user_id=user.id, list_id=user_list.id))
            db.session.flush()
    except IntegrityError:
        # a concurrent request followed the same list between our lookup and
        # our insert: answer as if the follow already existed
        return False
    db.session.commit()
    return True


def get_list_to_unfollow(list_id, user):
    """The list with this id as `user` may see it, else a 404; a list that
    `user` follows comes back however it is shown (private now, removed or in
    a block with its owner), so a follow can always be dropped. Without a
    follow the answer is the same 404 as for any list `user` may not see."""
    user_list = find_list(list_id)
    if user_list is not None and is_followed_by(user_list, user):
        return user_list
    return get_list(list_id, user)


def unfollow_list(user, user_list):
    """Stop following a list. True when a follow was removed."""
    removed = db.session.execute(sa.delete(ListFollow).where(
        ListFollow.user_id == user.id,
        ListFollow.list_id == user_list.id)).rowcount
    db.session.commit()
    return removed > 0


def followed_lists_query(user):
    """The public lists `user` follows, the latest follow first. A list whose
    owner is in a block with `user` is left out, and comes back when the
    block ends."""
    return (sa.select(UserList)
            .join(ListFollow, ListFollow.list_id == UserList.id)
            .where(ListFollow.user_id == user.id,
                   UserList.is_public == True,
                   UserList.moderation_status != 'removed',
                   *owner_not_blocked(user.id))
            .order_by(ListFollow.created_at.desc(), UserList.id.desc()))


def copy_list(user, source):
    """A new private list of `user`'s with the name, description and accounts
    of `source`, a list `user` can see. The accounts in a block with `user`,
    whoever made it, are left out, as they could not be added, and nobody is
    told. The list counts toward the limit of lists like any other."""
    copy = stage_list(user, source.name, source.description, False)
    blocked = blocked_with(user.id)
    now = utcnow()
    # read to the end before adding rows, so no flush happens mid-iteration
    member_ids = db.session.scalars(
        sa.select(ListMember.user_id).where(
            ListMember.list_id == source.id,
            ListMember.removed_at.is_(None))).all()
    for member_id in member_ids:
        if member_id not in blocked:
            db.session.add(ListMember(list_id=copy.id, user_id=member_id,
                                      added_at=now))
    db.session.commit()
    return copy
