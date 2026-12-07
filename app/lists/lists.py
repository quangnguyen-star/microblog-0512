"""Lists of accounts: create, change, delete, find and show.

Every function that writes commits once and raises ListError. Nothing here
uses request, current_user or url_for, so it runs the same from a view, the
API or a test. Messages use lazy_gettext, because an eager gettext raises
outside a request. A list that `viewer` may not see is a 404 whatever the
reason (private, removed, blocked, unknown), so the answer never says that it
exists. So is somebody else's public list when it is changed: only its owner
gets past get_owned_list.
"""
import re
import secrets
import unicodedata
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from sqlalchemy.exc import IntegrityError
from app import db
from app.feed.serialize import iso_z
from app.feed.visibility import viewer_id_of
from app.lists import ListError
from app.lists.text import exceeds_raw_limit, has_override, is_plain
from app.models import ListFollow, ListMember, User, UserBlock, UserList
from app.moderation import utcnow

LIST_LIMIT = 20
NAME_MAX = 40
DESCRIPTION_MAX = 200
MEMBER_LIMIT = 500
SLUG_BASE_MAX = 40
SLUG_TRIES = 5
FALLBACK_SLUG = 'list'
# What make_slug builds: ASCII words, hyphens and hex digits
SLUG_PATTERN = re.compile(r'[a-z0-9-]{1,64}')
# Ids beyond the database integer range cannot match a row, and sqlite raises
# on them instead of answering with no rows.
MAX_ID = 2 ** 63 - 1


def not_found():
    return ListError(404, _l('This list does not exist.'))


def is_id(value):
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 < value <= MAX_ID)


def name_too_long():
    return ListError(400, _l('A list name is at most %(max)d characters.',
                             max=NAME_MAX))


def description_too_long():
    return ListError(400, _l(
        'A list description is at most %(max)d characters.',
        max=DESCRIPTION_MAX))


def clean_name(value):
    if not isinstance(value, str):
        raise ListError(400, _l('Give the list a name.'))
    if exceeds_raw_limit(value, NAME_MAX):
        raise name_too_long()
    if not is_plain(value) or has_override(value):
        raise ListError(400, _l(
            'A list name cannot hold control characters, line breaks or '
            'text direction overrides.'))
    name = value.strip()
    if not name:
        raise ListError(400, _l('Give the list a name.'))
    if len(name) > NAME_MAX:
        raise name_too_long()
    return name


def clean_description(value):
    """The stored description: None when it is missing or blank."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ListError(400, _l('The description must be text.'))
    if exceeds_raw_limit(value, DESCRIPTION_MAX):
        raise description_too_long()
    if not is_plain(value, allow='\n\t'):
        raise ListError(400, _l(
            'A list description cannot hold control characters other than '
            'line breaks and tabs.'))
    text = value.strip()
    if len(text) > DESCRIPTION_MAX:
        raise description_too_long()
    return text or None


def clean_public(value):
    if not isinstance(value, bool):
        raise ListError(400, _l('is_public must be true or false.'))
    return value


def slug_base(name):
    """`name` as lowercase ASCII words joined by single hyphens."""
    ascii_text = unicodedata.normalize('NFKD', name).encode(
        'ascii', 'ignore').decode('ascii')
    words = re.sub(r'[^a-z0-9]+', '-', ascii_text.lower()).strip('-')
    return words[:SLUG_BASE_MAX].strip('-') or FALLBACK_SLUG


def make_slug(name):
    """A slug for a new list: the name's words and a random suffix. The
    suffix keeps two lists of one name apart and keeps a private list's
    address from being guessed."""
    return '%s-%s' % (slug_base(name), secrets.token_hex(4))


def owned_count(owner):
    """How many lists `owner` has, not counting the removed ones."""
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(UserList).where(
            UserList.owner_id == owner.id,
            UserList.moderation_status != 'removed'))


def too_many_lists():
    return ListError(409, _l('You can have at most %(max)d lists.',
                             max=LIST_LIMIT))


def stage_list(owner, name, description, is_public):
    """Add a new list of `owner`'s to the session and flush it, leaving the
    commit to the caller. An owner has at most LIST_LIMIT lists.

    The owner's row is locked first, which makes two requests that create a
    list for the same owner take turns on PostgreSQL (SQLite locks the whole
    database). The count is taken again once the list is in, as a second
    guard.
    """
    name = clean_name(name)
    description = clean_description(description)
    is_public = clean_public(is_public)
    db.session.execute(sa.select(User.id).where(User.id == owner.id)
                       .with_for_update())
    if owned_count(owner) >= LIST_LIMIT:
        raise too_many_lists()
    for _attempt in range(SLUG_TRIES):
        user_list = UserList(owner_id=owner.id, name=name,
                             description=description, is_public=is_public,
                             slug=make_slug(name))
        try:
            with db.session.begin_nested():
                db.session.add(user_list)
                db.session.flush()
        except IntegrityError:
            continue
        if owned_count(owner) > LIST_LIMIT:
            db.session.rollback()
            raise too_many_lists()
        return user_list
    raise ListError(409, _l('Try again in a moment.'))


def create_list(owner, name, description=None, is_public=False):
    """A new list of `owner`'s, private unless `is_public`."""
    user_list = stage_list(owner, name, description, is_public)
    db.session.commit()
    return user_list


def is_blocked_either_way(user_id, other_id):
    """Whether either of the two accounts blocks the other."""
    return db.session.scalar(sa.select(UserBlock.blocker_id).where(sa.or_(
        sa.and_(UserBlock.blocker_id == user_id,
                UserBlock.blocked_id == other_id),
        sa.and_(UserBlock.blocker_id == other_id,
                UserBlock.blocked_id == user_id))).limit(1)) is not None


def blocked_with(user_id, ids=None):
    """The ids of the accounts in a block with `user_id`, whoever made it,
    only those among `ids` when it is given."""
    blocking = sa.select(UserBlock.blocker_id).where(
        UserBlock.blocked_id == user_id)
    blocked = sa.select(UserBlock.blocked_id).where(
        UserBlock.blocker_id == user_id)
    if ids is not None:
        blocking = blocking.where(UserBlock.blocker_id.in_(ids))
        blocked = blocked.where(UserBlock.blocked_id.in_(ids))
    return set(db.session.scalars(blocking)) | set(db.session.scalars(blocked))


def owner_not_blocked(viewer_id):
    """The conditions that leave out the lists of an owner who is in a block
    with the viewer, whoever made it."""
    return [
        UserList.owner_id.not_in(sa.select(UserBlock.blocked_id).where(
            UserBlock.blocker_id == viewer_id)),
        UserList.owner_id.not_in(sa.select(UserBlock.blocker_id).where(
            UserBlock.blocked_id == viewer_id)),
    ]


def is_shown(user_list, viewer):
    """Whether `viewer` may see `user_list`: the owner always, anyone else
    only while it is public and they are not in a block with the owner,
    whoever made it; a removed list is nobody's."""
    if user_list.moderation_status == 'removed':
        return False
    viewer_id = viewer_id_of(viewer)
    if user_list.owner_id == viewer_id:
        return True
    if not user_list.is_public:
        return False
    return (viewer_id is None
            or not is_blocked_either_way(user_list.owner_id, viewer_id))


def find_list(list_id):
    """The list with this id whoever may see it, None when there is none."""
    return db.session.get(UserList, list_id) if is_id(list_id) else None


def get_list(list_id, viewer):
    """The list with this id as `viewer` may see it, else a 404."""
    user_list = find_list(list_id)
    if user_list is None or not is_shown(user_list, viewer):
        raise not_found()
    return user_list


def get_list_by_slug(slug, viewer):
    """The list behind /l/<slug> as `viewer` may see it, else a 404."""
    user_list = None
    if isinstance(slug, str) and SLUG_PATTERN.fullmatch(slug):
        user_list = db.session.scalar(
            sa.select(UserList).where(UserList.slug == slug))
    if user_list is None or not is_shown(user_list, viewer):
        raise not_found()
    return user_list


def get_owned_list(list_id, owner):
    """The list with this id when `owner` owns it, else a 404: the same answer
    for a list they may not see and for a public one that is somebody else's,
    so trying to change a list never says more than looking at it does."""
    user_list = get_list(list_id, owner)
    if user_list.owner_id != owner.id:
        raise not_found()
    return user_list


def update_list(user_list, owner, **changes):
    """Change the name, description or visibility of `owner`'s list; only the
    fields given are touched. The slug stays. A list made private is a 404 to
    its followers at once and keeps its follows, so it comes back to them when
    made public again."""
    if user_list.owner_id != owner.id:
        raise not_found()
    unknown = set(changes) - {'name', 'description', 'is_public'}
    if unknown:
        raise ListError(400, _l('You can change the name, description and '
                                'visibility of a list.'))
    if 'name' in changes:
        user_list.name = clean_name(changes['name'])
    if 'description' in changes:
        user_list.description = clean_description(changes['description'])
    if 'is_public' in changes:
        user_list.is_public = clean_public(changes['is_public'])
    user_list.updated_at = utcnow()
    db.session.commit()
    return user_list


def delete_list(user_list, owner):
    """Delete `owner`'s list with its members and follows."""
    if user_list.owner_id != owner.id:
        raise not_found()
    for table in (ListMember, ListFollow):
        db.session.execute(sa.delete(table).where(
            table.list_id == user_list.id))
    db.session.delete(user_list)
    db.session.commit()


def lists_query(owner):
    """The lists `owner` made, newest first."""
    return sa.select(UserList).where(
        UserList.owner_id == owner.id,
        UserList.moderation_status != 'removed').order_by(
        UserList.created_at.desc(), UserList.id.desc())


def member_count(user_list):
    """How many accounts are on the list now."""
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(ListMember).where(
            ListMember.list_id == user_list.id,
            ListMember.removed_at.is_(None)))


def follower_count(user_list):
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(ListFollow).where(
            ListFollow.list_id == user_list.id))


def is_followed_by(user_list, viewer):
    viewer_id = viewer_id_of(viewer)
    if viewer_id is None:
        return False
    return db.session.get(ListFollow, (viewer_id, user_list.id)) is not None


def counts_by_list(model, list_ids, *conditions):
    """{list id: rows of `model`} for each of `list_ids`, in one query."""
    rows = db.session.execute(
        sa.select(model.list_id, sa.func.count())
        .where(model.list_id.in_(list_ids), *conditions)
        .group_by(model.list_id))
    return dict(rows.all())


def list_dicts(user_lists, viewer):
    """The JSON of each of `user_lists` for `viewer`, with the same few
    queries however many lists there are. `following` is whether `viewer`
    follows the list."""
    if not user_lists:
        return []
    list_ids = [user_list.id for user_list in user_lists]
    members = counts_by_list(ListMember, list_ids,
                             ListMember.removed_at.is_(None))
    followers = counts_by_list(ListFollow, list_ids)
    # .all() matters: dict() reads a Result as a mapping (it has keys()) and
    # subscripts it, which raises TypeError; a list of rows is read as pairs.
    owners = dict(db.session.execute(sa.select(User.id, User.username).where(
        User.id.in_({user_list.owner_id for user_list in user_lists}))).all())
    followed = set()
    viewer_id = viewer_id_of(viewer)
    if viewer_id is not None:
        followed = set(db.session.scalars(sa.select(ListFollow.list_id).where(
            ListFollow.user_id == viewer_id,
            ListFollow.list_id.in_(list_ids))))
    return [{
        'id': user_list.id,
        'slug': user_list.slug,
        'name': user_list.name,
        'description': user_list.description,
        'is_public': user_list.is_public,
        'owner_id': user_list.owner_id,
        'owner': owners[user_list.owner_id],
        'member_count': members.get(user_list.id, 0),
        'follower_count': followers.get(user_list.id, 0),
        'following': user_list.id in followed,
        'created_at': iso_z(user_list.created_at),
        'updated_at': iso_z(user_list.updated_at),
    } for user_list in user_lists]


def list_dict(user_list, viewer):
    """The JSON of one list for `viewer`."""
    return list_dicts([user_list], viewer)[0]
