"""The manual order of a collection: the owner sends every post of the
collection once, in the order they want, and it is stored in
collection_item.position."""
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from app import db
from app.lists import ListError
from app.lists.collections import ITEM_LIMIT, lock_row, require_owner
from app.lists.lists import is_id
from app.models import Collection, CollectionItem
from app.moderation import utcnow


def bad_order():
    return ListError(400, _l(
        'Send every post of the collection once, as a list of post ids.'))


def set_order(collection, owner, post_ids):
    """Store `post_ids` as the order of `owner`'s collection, first to last.
    The list must name every post of the collection once and nothing else,
    so a post added while the owner was dragging posts around is a 400 and
    nothing changes."""
    require_owner(collection, owner)
    if (not isinstance(post_ids, list) or len(post_ids) > ITEM_LIMIT
            or not all(is_id(post_id) for post_id in post_ids)
            or len(set(post_ids)) != len(post_ids)):
        raise bad_order()
    lock_row(Collection, collection.id)
    item_ids = dict(db.session.execute(
        sa.select(CollectionItem.post_id, CollectionItem.id).where(
            CollectionItem.collection_id == collection.id)).all())
    if set(post_ids) != set(item_ids):
        raise bad_order()
    if post_ids:
        db.session.execute(sa.update(CollectionItem), [
            {'id': item_ids[post_id], 'position': position}
            for position, post_id in enumerate(post_ids)])
    collection.updated_at = utcnow()
    db.session.commit()
