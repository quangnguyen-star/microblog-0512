"""Who is on a list: add, remove, leave, and the notice an added user gets.

Every function that writes commits once and raises ListError. A row of
list_member stays after its member is removed or leaves, as a tombstone:
`removed_at` says the account is off the list now, `left_by_self_at` that it
left by its own choice and cannot be added again, and `notified_at` that it
was told about the list once and is not told again, also when it is removed and
added back.
"""
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.lists import ListError
from app.lists.lists import (
    MEMBER_LIMIT, find_list, get_list, is_blocked_either_way, is_id,
    member_count, not_found)
from app.lists.text import exceeds_raw_limit, is_plain
from app.models import ListMember, Notice, User, UserList
from app.moderation import utcnow

# The length of the username column
USERNAME_MAX = User.__table__.c.username.type.length
# One answer for a block, so the owner cannot tell which of the two made it.
NOT_ADDABLE = _l("This account can't be added to your list.")


def account_not_found():
    return ListError(404, _l('This account does not exist.'))


def not_a_member():
    return ListError(404, _l('This account is not on the list.'))


def list_is_full():
    return ListError(409, _l('A list holds at most %(max)d accounts.',
                             max=MEMBER_LIMIT))


def bad_username():
    return ListError(400, _l(
        'A username cannot hold control characters or line breaks.'))


def username_too_long():
    return ListError(400, _l('A username is at most %(max)d characters.',
                             max=USERNAME_MAX))


def resolve_account(target):
    """`target` as a User: it may already be one, an id, or a username with
    or without the @. A username far past the column's length, or with a
    control character or a surrogate, is a 400; an account that is not there
    is a 404."""
    if isinstance(target, User):
        return target
    account = None
    if is_id(target):
        account = db.session.get(User, target)
    elif isinstance(target, str):
        if exceeds_raw_limit(target, USERNAME_MAX):
            raise username_too_long()
        if not is_plain(target):
            raise bad_username()
        name = target.strip().removeprefix('@')
        if name:
            account = db.session.scalar(
                sa.select(User).where(User.username == name))
    if account is None:
        raise account_not_found()
    return account


def lock_list(user_list):
    """Take the list row for the rest of the transaction, which makes two
    requests that change its members take turns on PostgreSQL (SQLite locks
    the whole database)."""
    locked = db.session.scalar(
        sa.select(UserList).where(UserList.id == user_list.id)
        .with_for_update().execution_options(populate_existing=True))
    if locked is None:
        raise not_found()
    return locked


def find_member(user_list, account):
    """The list_member row of `account`, a tombstone included."""
    return db.session.get(ListMember, (user_list.id, account.id))


def is_member(user_list, account):
    row = find_member(user_list, account)
    return row is not None and row.removed_at is None


def refusal_of(user_list, account, row, blocked=None):
    """Why `account` cannot be added: 'blocked' when it and the owner are in a
    block, whoever made it, 'left' when it left the list by itself, else None.
    `blocked` is the set of ids in a block with the owner when the caller has
    it already."""
    if blocked is None:
        is_blocked = is_blocked_either_way(user_list.owner_id, account.id)
    else:
        is_blocked = account.id in blocked
    if is_blocked:
        return 'blocked'
    if row is not None and row.left_by_self_at is not None:
        return 'left'
    return None


def refusal_error(reason):
    if reason == 'left':
        return ListError(409, _l(
            'This account left the list and cannot be added again.'))
    return ListError(409, NOT_ADDABLE)


def added_notice_text(user_list):
    """The line of the notice an added account gets. It is stored, so it is
    made here as plain text rather than from a lazy message."""
    owner = db.session.get(User, user_list.owner_id)
    return '%s added you to the list %s.' % (owner.username, user_list.name)


def place(user_list, account, row, now):
    """Put `account` on the list, as a new row or by clearing the removal of
    its tombstone, and tell it once when the list is public. Stages the work;
    the caller commits."""
    if row is None:
        row = ListMember(list_id=user_list.id, user_id=account.id,
                         added_at=now)
        db.session.add(row)
    else:
        row.removed_at = None
        row.added_at = now
    if (user_list.is_public and row.notified_at is None
            and account.id != user_list.owner_id):
        Notice.send(account, 'list_added',
                    text=added_notice_text(user_list),
                    url='/l/%s' % user_list.slug, list_id=user_list.id)
        row.notified_at = now
    return row


def add_member(user_list, owner, target):
    """Add an account to `owner`'s list. Answers (ListMember, created):
    adding an account that is on the list already changes nothing.

    The list holds at most MEMBER_LIMIT accounts. An account in a block with
    the owner, whoever made it, or that left the list by itself, is a 409. A
    public list tells the added account once; being removed and added again
    does not tell it again.
    """
    if user_list.owner_id != owner.id:
        raise not_found()
    account = resolve_account(target)
    user_list = lock_list(user_list)
    row = find_member(user_list, account)
    if row is not None and row.removed_at is None:
        return row, False
    reason = refusal_of(user_list, account, row)
    if reason is not None:
        raise refusal_error(reason)
    if member_count(user_list) >= MEMBER_LIMIT:
        raise list_is_full()
    row = place(user_list, account, row, utcnow())
    try:
        db.session.commit()
    except IntegrityError:
        # a concurrent request added the same account between our lookup and
        # our insert: answer as if it was on the list already
        db.session.rollback()
        row = find_member(user_list, account)
        if row is None or row.removed_at is not None:
            raise
        return row, False
    return row, True


def take_off(user_list, account, left_by_self):
    """Mark `account` as off the list. 404 when it is not on it."""
    user_list = lock_list(user_list)
    row = find_member(user_list, account)
    if row is None or row.removed_at is not None:
        raise not_a_member()
    now = utcnow()
    row.removed_at = now
    if left_by_self:
        row.left_by_self_at = now
    db.session.commit()


def remove_member(user_list, owner, target):
    """Take an account off `owner`'s list. It can be added again."""
    if user_list.owner_id != owner.id:
        raise not_found()
    take_off(user_list, resolve_account(target), left_by_self=False)


def get_list_to_leave(list_id, account):
    """The list with this id as `account` may see it, else a 404; a list that
    `account` is on comes back however it is shown (private now, removed or
    in a block with its owner), so a member can always leave. Without a
    place on it the answer is the same 404 as for any list `account` may not
    see."""
    user_list = find_list(list_id)
    if user_list is not None and is_member(user_list, account):
        return user_list
    return get_list(list_id, account)


def leave_list(user_list, account):
    """`account` takes itself off a list. It cannot be added again by the
    owner. The owner leaving their own list is a plain removal."""
    take_off(user_list, account,
             left_by_self=account.id != user_list.owner_id)


def members_query(user_list):
    """The accounts on the list, the one added last first."""
    return (sa.select(User)
            .join(ListMember, ListMember.user_id == User.id)
            .where(ListMember.list_id == user_list.id,
                   ListMember.removed_at.is_(None))
            .order_by(ListMember.added_at.desc(), User.id.desc()))


def member_ids(user_list):
    """A subquery of the ids of the accounts on the list."""
    return sa.select(ListMember.user_id).where(
        ListMember.list_id == user_list.id, ListMember.removed_at.is_(None))

