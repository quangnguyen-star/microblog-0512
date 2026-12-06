"""Collections of saved posts: create, change, delete, find, fill, read, follow
and export.

Every function that writes commits once and raises ListError. Nothing here
uses request, current_user or url_for, so it runs the same from a view, the
API or a test. Messages use lazy_gettext, because an eager gettext raises
outside a request. A collection that `viewer` may not see is a 404 whatever
the reason (private, removed, blocked, unknown), so the answer never says that
it exists, and so is every change or export that somebody other than the owner
tries.

A post is read through feed_filter and post_view: one that is hidden, removed
or not visible to the viewer is "Post unavailable" in place for the owner and
left out for anyone else, and never shows its text or GIF; a subscriber-only
post shows the locked placeholder.
"""
import csv
import io
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from sqlalchemy.exc import IntegrityError
from app import db, gifs
from app.creator import gating
from app.feed.serialize import iso_z, post_dicts
from app.feed.visibility import feed_filter, viewer_id_of
from app.lists import ListError
from app.lists.lists import (
    SLUG_PATTERN, SLUG_TRIES, is_blocked_either_way, is_id, make_slug)
from app.lists.text import has_override, is_plain
from app.models import (
    Bookmark, Collection, CollectionFollow, CollectionItem, Post, User,
    UserBlock)
from app.moderation import utcnow

COLLECTION_LIMIT = 50
ITEM_LIMIT = 1000
NAME_MAX = 60
DESCRIPTION_MAX = 200
POST_PATH = '/post/%d'
CHANGEABLE = ('name', 'description', 'cover_gif_url', 'is_public')

UNAVAILABLE = _l('Post unavailable')


def not_found():
    return ListError(404, _l('This collection does not exist.'))


def require_owner(collection, owner):
    """Somebody else's collection is a 404 for every change and export, so
    trying to change one says no more than looking at it does."""
    if collection.owner_id != owner.id:
        raise not_found()


def clean_name(value):
    if isinstance(value, str) and (
            not is_plain(value) or has_override(value)):
        raise ListError(400, _l(
            'A collection name cannot hold control characters, line breaks '
            'or text direction overrides.'))
    name = value.strip() if isinstance(value, str) else ''
    if not name:
        raise ListError(400, _l('Give the collection a name.'))
    if len(name) > NAME_MAX:
        raise ListError(400, _l(
            'A collection name is at most %(max)d characters.', max=NAME_MAX))
    return name


def clean_description(value):
    """The stored description: None when it is missing or blank. A line feed
    and a tab are allowed in it."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ListError(400, _l('The description must be text.'))
    if not is_plain(value, allow='\n\t') or has_override(value):
        raise ListError(400, _l(
            'A collection description cannot hold control characters or '
            'text direction overrides.'))
    text = value.strip()
    if len(text) > DESCRIPTION_MAX:
        raise ListError(400, _l(
            'A collection description is at most %(max)d characters.',
            max=DESCRIPTION_MAX))
    return text or None


def clean_cover(value):
    """The stored cover: None when it is missing or blank, else a GIF from
    our picker (a Giphy URL)."""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if not isinstance(value, str) or not gifs.is_giphy_url(value.strip()):
        raise ListError(400, _l('The cover must be a GIF from our picker.'))
    return value.strip()


def clean_public(value):
    if not isinstance(value, bool):
        raise ListError(400, _l('is_public must be true or false.'))
    return value


def lock_row(model, row_id):
    """Take the row's lock, so two requests that change what hangs off it
    take turns on PostgreSQL (SQLite locks the whole database). The lock is
    FOR NO KEY UPDATE, so it does not block the foreign key checks of other
    inserts."""
    db.session.execute(sa.select(model.id).where(model.id == row_id)
                       .with_for_update(key_share=True))


def owned_count(owner):
    """How many collections `owner` has, not counting the removed ones."""
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(Collection).where(
            Collection.owner_id == owner.id,
            Collection.moderation_status != 'removed'))


def too_many_collections():
    return ListError(409, _l('You can have at most %(max)d collections.',
                             max=COLLECTION_LIMIT))


def not_in_collection():
    return ListError(404, _l('This post is not in the collection.'))


def too_many_posts():
    return ListError(409, _l('A collection holds at most %(max)d posts.',
                             max=ITEM_LIMIT))


def create_collection(owner, name, description=None, cover_gif_url=None,
                      is_public=False):
    """A new collection of `owner`'s, private unless `is_public`. An owner has
    at most COLLECTION_LIMIT collections.

    The owner's row is locked first, which makes two requests that create a
    collection for the same owner take turns. The count is taken again once
    the collection is in, as a second guard.
    """
    name = clean_name(name)
    description = clean_description(description)
    cover_gif_url = clean_cover(cover_gif_url)
    is_public = clean_public(is_public)
    lock_row(User, owner.id)
    if owned_count(owner) >= COLLECTION_LIMIT:
        raise too_many_collections()
    for _attempt in range(SLUG_TRIES):
        collection = Collection(
            owner_id=owner.id, name=name, description=description,
            cover_gif_url=cover_gif_url, is_public=is_public,
            slug=make_slug(name))
        try:
            with db.session.begin_nested():
                db.session.add(collection)
                db.session.flush()
        except IntegrityError:
            continue
        if owned_count(owner) > COLLECTION_LIMIT:
            db.session.rollback()
            raise too_many_collections()
        db.session.commit()
        return collection
    raise ListError(409, _l('Try again in a moment.'))


def owner_not_blocked(viewer_id):
    """The conditions that leave out the collections of an owner who is in a
    block with `viewer_id`, whoever made it."""
    return [
        Collection.owner_id.not_in(sa.select(UserBlock.blocked_id).where(
            UserBlock.blocker_id == viewer_id)),
        Collection.owner_id.not_in(sa.select(UserBlock.blocker_id).where(
            UserBlock.blocked_id == viewer_id)),
    ]


def is_shown(collection, viewer):
    """Whether `viewer` may see `collection`: the owner always, anyone else
    only while it is public and they are not in a block with the owner,
    whoever made the block; a removed collection is nobody's."""
    if collection.moderation_status == 'removed':
        return False
    viewer_id = viewer_id_of(viewer)
    if collection.owner_id == viewer_id:
        return True
    return collection.is_public and not (
        viewer_id is not None
        and is_blocked_either_way(collection.owner_id, viewer_id))


def get_collection(collection_id, viewer):
    """The collection with this id as `viewer` may see it, else a 404."""
    collection = (db.session.get(Collection, collection_id)
                  if is_id(collection_id) else None)
    if collection is None or not is_shown(collection, viewer):
        raise not_found()
    return collection


def get_collection_by_slug(slug, viewer):
    """The collection behind /c/<slug> as `viewer` may see it, else a 404. A
    slug that make_slug could not have made is a 404 without a query."""
    collection = None
    if isinstance(slug, str) and SLUG_PATTERN.fullmatch(slug):
        collection = db.session.scalar(
            sa.select(Collection).where(Collection.slug == slug))
    if collection is None or not is_shown(collection, viewer):
        raise not_found()
    return collection


def get_owned_collection(collection_id, owner):
    """The collection with this id when `owner` owns it, else a 404: the
    same one for a collection `owner` may not see and for somebody else's
    public one."""
    collection = get_collection(collection_id, owner)
    require_owner(collection, owner)
    return collection


def update_collection(collection, owner, /, **changes):
    """Change the name, description, cover or visibility of `owner`'s
    collection; only the fields given are touched. The slug stays. Every field
    is checked before any is assigned, so a refused change leaves the
    collection as it was. An unknown field, or none at all, is a 400. A
    collection made private is a 404 to its followers at once and keeps its
    follows, so it comes back to them when made public again."""
    require_owner(collection, owner)
    unknown = sorted(set(changes) - set(CHANGEABLE))
    if unknown:
        raise ListError(400, _l(
            'A collection has no field %(fields)s to change; you can change '
            'the name, description, cover_gif_url and is_public.',
            fields=', '.join(unknown)))
    if not changes:
        raise ListError(400, _l(
            'Send at least one of the name, description, cover_gif_url and '
            'is_public.'))
    cleaners = {'name': clean_name, 'description': clean_description,
                'cover_gif_url': clean_cover, 'is_public': clean_public}
    values = {field: cleaners[field](value)
              for field, value in changes.items()}
    for field, value in values.items():
        setattr(collection, field, value)
    collection.updated_at = utcnow()
    db.session.commit()
    return collection


def delete_collection(collection, owner):
    """Delete `owner`'s collection with its posts and follows. The reports
    made against it (content_report, target_type 'collection') are left as
    they are: the reports card owns that table."""
    require_owner(collection, owner)
    for table in (CollectionItem, CollectionFollow):
        db.session.execute(sa.delete(table).where(
            table.collection_id == collection.id))
    db.session.delete(collection)
    db.session.commit()


def collections_query(owner):
    """The collections `owner` made, newest first."""
    return sa.select(Collection).where(
        Collection.owner_id == owner.id,
        Collection.moderation_status != 'removed').order_by(
        Collection.created_at.desc(), Collection.id.desc())


def item_count(collection):
    """How many posts are in the collection, unavailable ones included."""
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(CollectionItem).where(
            CollectionItem.collection_id == collection.id))


def follower_count(collection):
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(CollectionFollow).where(
            CollectionFollow.collection_id == collection.id))


def grouped_counts(column, ids):
    """{collection id: rows} for the collections in `ids`, counted by `column`
    (CollectionItem.collection_id or CollectionFollow.collection_id) in one
    query."""
    if not ids:
        return {}
    return dict(db.session.execute(
        sa.select(column, sa.func.count()).where(column.in_(ids))
        .group_by(column)).all())


def post_counts(collections, viewer):
    """{collection id: posts} as `viewer` counts them, in at most two
    queries: the owner counts every row, since they see a placeholder for each
    unavailable post; anyone else counts the posts they may read."""
    viewer_id = viewer_id_of(viewer)
    owned = [c.id for c in collections if c.owner_id == viewer_id]
    others = [c.id for c in collections if c.owner_id != viewer_id]
    counts = grouped_counts(CollectionItem.collection_id, owned)
    if others:
        counts.update(dict(db.session.execute(
            sa.select(CollectionItem.collection_id, sa.func.count())
            .join(Post, Post.id == CollectionItem.post_id)
            .where(CollectionItem.collection_id.in_(others),
                   *readable(viewer))
            .group_by(CollectionItem.collection_id)).all()))
    return counts


def collection_dicts(collections, viewer):
    """The JSON of each of `collections` for `viewer`, in order, with a fixed
    number of queries however many there are. `following` is whether `viewer`
    follows it. `post_count` is every post for the owner and the posts they may
    read for anyone else."""
    collections = list(collections)
    if not collections:
        return []
    ids = [collection.id for collection in collections]
    viewer_id = viewer_id_of(viewer)
    counts = post_counts(collections, viewer)
    followers = grouped_counts(CollectionFollow.collection_id, ids)
    followed = set() if viewer_id is None else set(db.session.scalars(
        sa.select(CollectionFollow.collection_id).where(
            CollectionFollow.user_id == viewer_id,
            CollectionFollow.collection_id.in_(ids))))
    owners = dict(db.session.execute(sa.select(User.id, User.username).where(
        User.id.in_({collection.owner_id for collection in collections})
    )).all())
    return [{
        'id': collection.id,
        'slug': collection.slug,
        'name': collection.name,
        'description': collection.description,
        'cover_gif_url': collection.cover_gif_url,
        'is_public': collection.is_public,
        'owner_id': collection.owner_id,
        'owner': owners[collection.owner_id],
        'post_count': counts.get(collection.id, 0),
        'follower_count': followers.get(collection.id, 0),
        'following': collection.id in followed,
        'created_at': iso_z(collection.created_at),
        'updated_at': iso_z(collection.updated_at),
    } for collection in collections]


def collection_dict(collection, viewer):
    """The JSON of one collection for `viewer`."""
    return collection_dicts([collection], viewer)[0]


def readable(viewer):
    """The conditions a post must meet to be read in a collection by
    `viewer`: not hidden or removed (an admin's view included), not by anyone
    who blocked the viewer or whom the viewer blocked. The viewer's mutes do
    not apply: a collection is what its owner chose to keep."""
    return feed_filter(viewer, strict=True, mutes=False, blocks=True)


def is_saved(owner, post_id):
    """Whether `owner` has the post among their bookmarks."""
    return db.session.get(Bookmark, (owner.id, post_id)) is not None


def renumber(collection):
    """Number the posts of the collection 0 to n-1 in their current order,
    closing the gap a removed post leaves. Call it with the collection's row
    lock held."""
    rows = db.session.execute(
        sa.select(CollectionItem.id, CollectionItem.position).where(
            CollectionItem.collection_id == collection.id).order_by(
            CollectionItem.position, CollectionItem.id)).all()
    changes = [{'id': item_id, 'position': number}
               for number, (item_id, position) in enumerate(rows)
               if position != number]
    if changes:
        db.session.execute(sa.update(CollectionItem), changes)


def add_post(collection, owner, post_id):
    """Put a post `owner` has saved at the end of their collection. Returns
    (item, created); a post that is in already changes nothing. The
    ITEM_LIMIT + 1st post is a 409, and so is a post that is not among
    `owner`'s bookmarks: a collection holds saved posts. A post `owner` cannot
    read (hidden, removed, blocked, subscriber-only for them) is a 404,
    saved or not. Taking a post out of the bookmarks later leaves it in the
    collection."""
    require_owner(collection, owner)
    if not isinstance(post_id, int) or isinstance(post_id, bool):
        raise ListError(400, _l('post_id must be a whole number.'))
    post = (db.session.scalar(sa.select(Post).where(
        Post.id == post_id, *readable(owner))) if is_id(post_id) else None)
    if post is None or gating.locked_for(post, owner):
        raise ListError(404, _l('This post does not exist.'))
    if not is_saved(owner, post_id):
        raise ListError(409, _l('Save the post first.'))
    lock_row(Collection, collection.id)
    item = db.session.scalar(sa.select(CollectionItem).where(
        CollectionItem.collection_id == collection.id,
        CollectionItem.post_id == post_id))
    if item is not None:
        return item, False
    count, last = db.session.execute(
        sa.select(sa.func.count(), sa.func.max(CollectionItem.position))
        .where(CollectionItem.collection_id == collection.id)).one()
    if count >= ITEM_LIMIT:
        raise too_many_posts()
    item = CollectionItem(collection_id=collection.id, post_id=post_id,
                          position=0 if last is None else last + 1)
    try:
        # the savepoint takes only the insert with it when it fails
        with db.session.begin_nested():
            db.session.add(item)
            db.session.flush()
    except IntegrityError:
        # either a concurrent request added the same post between our lookup
        # and our insert, so answer as if it was in already, or the post or
        # the collection was deleted meanwhile and a foreign key failed
        item = db.session.scalar(sa.select(CollectionItem).where(
            CollectionItem.collection_id == collection.id,
            CollectionItem.post_id == post_id))
        if item is None:
            db.session.rollback()
            raise ListError(404, _l('This post does not exist.')) from None
        return item, False
    if item_count(collection) > ITEM_LIMIT:
        db.session.rollback()
        raise too_many_posts()
    collection.updated_at = utcnow()
    db.session.commit()
    return item, True


def remove_post(collection, owner, post_id):
    """Take a post out of `owner`'s collection, whether or not it can still be
    read, and close the gap in the order. A post that is not in it is a 404.
    Takes the collection's row lock, like set_order, so the two take turns."""
    require_owner(collection, owner)
    if not is_id(post_id):
        raise not_in_collection()
    lock_row(Collection, collection.id)
    removed = db.session.execute(
        sa.delete(CollectionItem).where(
            CollectionItem.collection_id == collection.id,
            CollectionItem.post_id == post_id)).rowcount
    if not removed:
        raise not_in_collection()
    renumber(collection)
    collection.updated_at = utcnow()
    db.session.commit()


def items_query(collection, viewer):
    """The rows of the collection that `viewer` is shown, in its manual order,
    the posts that were added last at the end. The owner is shown every row;
    anyone else only those of posts they may read, so a page and its total
    leave the unavailable ones out."""
    query = sa.select(CollectionItem).where(
        CollectionItem.collection_id == collection.id)
    if viewer_id_of(viewer) != collection.owner_id:
        query = query.join(Post, Post.id == CollectionItem.post_id).where(
            *readable(viewer))
    return query.order_by(CollectionItem.position, CollectionItem.id)


def item_dicts(collection, items, viewer):
    """The JSON of each of `items` as `viewer` reads them, in order.

    A post that `viewer` may not read (hidden, removed, by a blocked author)
    is left out for anyone but the owner. The owner gets the row with
    `available` False, no `post` and the lazy UNAVAILABLE as `message`, and
    the `post_id`, which they need to take the post out; its text, GIF and
    author are never in the answer. A readable post is `post` as the API
    shows it, so a subscriber-only one shows the lock text. Str() `message`
    only inside a request.
    """
    items = list(items)
    if not items:
        return []
    posts = db.session.scalars(sa.select(Post).where(
        Post.id.in_([item.post_id for item in items]), *readable(viewer)))
    shown = {data['id']: data for data in post_dicts(posts, viewer)}
    is_owner = viewer_id_of(viewer) == collection.owner_id
    return [{
        'post_id': item.post_id,
        'position': item.position,
        'added_at': iso_z(item.added_at),
        'available': item.post_id in shown,
        'message': None if item.post_id in shown else UNAVAILABLE,
        'url': POST_PATH % item.post_id if item.post_id in shown else None,
        'post': shown.get(item.post_id),
    } for item in items if is_owner or item.post_id in shown]


def follow_collection(user, collection):
    """Follow a collection `user` can see. True when a follow was made, False
    when there was one already. Following your own collection is a 400. A
    collection `user` may not see (private, removed, or its owner and `user`
    are in a block) is a 404."""
    if not is_shown(collection, user):
        raise not_found()
    if collection.owner_id == user.id:
        raise ListError(400, _l('You cannot follow your own collection.'))
    if db.session.get(CollectionFollow, (user.id, collection.id)) is not None:
        return False
    try:
        with db.session.begin_nested():
            db.session.add(CollectionFollow(user_id=user.id,
                                            collection_id=collection.id))
            db.session.flush()
    except IntegrityError:
        # a concurrent request followed the same collection between our
        # lookup and our insert: answer as if the follow already existed
        return False
    db.session.commit()
    return True


def unfollow_collection(user, collection):
    """Stop following a collection `user` can see. True when a follow was
    removed."""
    removed = db.session.execute(sa.delete(CollectionFollow).where(
        CollectionFollow.user_id == user.id,
        CollectionFollow.collection_id == collection.id)).rowcount
    db.session.commit()
    return removed > 0


def followed_collections_query(user):
    """The public collections `user` follows, the latest follow first. A
    collection that is private or removed, or whose owner is in a block with
    `user`, is left out, and is back when it is public again or the block
    ends."""
    return (sa.select(Collection)
            .join(CollectionFollow,
                  CollectionFollow.collection_id == Collection.id)
            .where(CollectionFollow.user_id == user.id,
                   Collection.is_public == True,
                   Collection.moderation_status != 'removed',
                   *owner_not_blocked(user.id))
            .order_by(CollectionFollow.created_at.desc(), Collection.id.desc()))


def export_csv(collection, owner):
    """The CSV of `owner`'s collection: the link of each post they can read
    (/post/<id>), one per line and no header, in the manual order. A post
    that is unavailable is left out."""
    require_owner(collection, owner)
    ids = db.session.scalars(
        sa.select(CollectionItem.post_id)
        .join(Post, Post.id == CollectionItem.post_id)
        .where(CollectionItem.collection_id == collection.id,
               *readable(owner))
        .order_by(CollectionItem.position, CollectionItem.id))
    out = io.StringIO()
    writer = csv.writer(out, lineterminator='\n')
    for post_id in ids:
        writer.writerow([POST_PATH % post_id])
    return out.getvalue()
