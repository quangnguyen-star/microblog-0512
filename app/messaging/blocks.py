"""Blocking and unblocking a user.

A block is private to the blocker: it never notifies the blocked user, never
touches a follow and writes no audit row. What a block does to messaging is
decided where messages are read and sent, in app.messaging.service. Both
writes commit once and raise MessagingError.
"""
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.messaging import MessagingError
from app.models import UserBlock


def is_blocking(a, b):
    """Whether `a` blocks `b`."""
    return db.session.get(UserBlock, (a.id, b.id)) is not None


def block_user(blocker, target):
    """Block `target`. True when a block was created, False when there
    already was one. Blocking yourself is a 400; an unknown target is the
    caller's 404."""
    if blocker.id == target.id:
        raise MessagingError(400, _l('You cannot block yourself.'))
    if is_blocking(blocker, target):
        return False
    db.session.add(UserBlock(blocker_id=blocker.id, blocked_id=target.id))
    try:
        db.session.commit()
    except IntegrityError:
        # A second request blocked the same user a moment ago.
        db.session.rollback()
        if is_blocking(blocker, target):
            return False
        raise
    return True


def unblock_user(blocker, target):
    """Remove the block on `target`. True when a block was removed, False
    when there was none."""
    removed = db.session.execute(sa.delete(UserBlock).where(
        UserBlock.blocker_id == blocker.id,
        UserBlock.blocked_id == target.id)).rowcount
    db.session.commit()
    return removed == 1
