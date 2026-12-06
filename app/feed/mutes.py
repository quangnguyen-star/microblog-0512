"""Muted words, tags and people. A mute is the viewer's own: the filters in
app.feed.visibility read these rows, and nothing here touches what anyone
else sees."""
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from sqlalchemy.exc import IntegrityError
from app import db
from app.feed import FeedError
from app.feed.tags import bad_tag_name, tag_name_of
from app.models import MutedTerm, User, UserMute

MUTE_KINDS = ('word', 'tag')
MUTE_LIMIT = 100
MUTE_VALUE_MAX = 50


def clean_term(kind, value):
    """The form of a muted word or tag that is stored: lower-case, and for a
    tag without its #."""
    if kind not in MUTE_KINDS:
        raise FeedError(400, _l('Mute a word or a tag.'))
    text = value.strip() if isinstance(value, str) else ''
    if kind == 'tag':
        name = tag_name_of(text)
        if name is None:
            raise bad_tag_name()
        return name
    if not text:
        raise FeedError(400, _l('Enter a word to mute.'))
    # the length is that of the stored form: lower-casing can lengthen a word
    # (a dotted capital I becomes two characters), and the column holds 50
    word = text.lower()
    if len(word) > MUTE_VALUE_MAX:
        raise FeedError(400, _l('A muted word is at most %(max)d characters.',
                                max=MUTE_VALUE_MAX))
    return word


def find_term(user, kind, value):
    return db.session.scalar(sa.select(MutedTerm).where(
        MutedTerm.user_id == user.id, MutedTerm.kind == kind,
        MutedTerm.value == value))


def held_count(user):
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(MutedTerm)
        .where(MutedTerm.user_id == user.id))


def too_many_terms():
    return FeedError(409, _l('You can mute at most %(max)d words and tags.',
                             max=MUTE_LIMIT))


def add_mute(user, kind, value):
    """Mute a word or a tag ('word' or 'tag') for `user`: posts that contain
    the word or carry the tag leave their listings. Answers the MutedTerm;
    muting what is already muted changes nothing. A user holds at most
    MUTE_LIMIT terms.

    The user's row is locked first, which makes two requests that add a term
    for the same user take turns on PostgreSQL (SQLite locks the whole
    database). The count is taken again once the term is in, as a second
    guard, and a term over the limit is rolled back."""
    value = clean_term(kind, value)
    db.session.execute(sa.select(User.id).where(User.id == user.id)
                       .with_for_update())
    term = find_term(user, kind, value)
    if term is not None:
        return term
    if held_count(user) >= MUTE_LIMIT:
        raise too_many_terms()
    term = MutedTerm(user_id=user.id, kind=kind, value=value)
    db.session.add(term)
    try:
        db.session.flush()
        if held_count(user) > MUTE_LIMIT:
            db.session.rollback()
            raise too_many_terms()
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return find_term(user, kind, value)
    return term


def remove_mute(user, kind, value):
    """Unmute a word or a tag. True when it was muted."""
    value = clean_term(kind, value)
    removed = db.session.execute(sa.delete(MutedTerm).where(
        MutedTerm.user_id == user.id, MutedTerm.kind == kind,
        MutedTerm.value == value)).rowcount
    db.session.commit()
    return removed > 0


def resolve_user(target):
    """`target` as a User: it may already be one or be a username."""
    if isinstance(target, User):
        return target
    found = None
    if isinstance(target, str):
        found = db.session.scalar(
            sa.select(User).where(User.username == target))
    if found is None:
        raise FeedError(404, _l('There is no such user.'))
    return found


def mute_user(user, target):
    """Mute a person, a User or a username, for `user`: their posts leave
    `user`'s listings, though not their profile. Muting twice changes
    nothing. Answers the muted User."""
    target = resolve_user(target)
    if target.id == user.id:
        raise FeedError(400, _l('You cannot mute yourself.'))
    if db.session.get(UserMute, (user.id, target.id)) is None:
        db.session.add(UserMute(user_id=user.id, muted_user_id=target.id))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
    return target


def unmute_user(user, target):
    """Unmute a person. True when they were muted."""
    target = resolve_user(target)
    removed = db.session.execute(sa.delete(UserMute).where(
        UserMute.user_id == user.id,
        UserMute.muted_user_id == target.id)).rowcount
    db.session.commit()
    return removed > 0


def is_muting_user(user, target):
    return db.session.get(UserMute, (user.id, target.id)) is not None


def list_mutes(user):
    """What `user` has muted: {'words': [...], 'tags': [...], 'users': [User,
    ...]}, each list in alphabetical order."""
    terms = db.session.scalars(
        sa.select(MutedTerm).where(MutedTerm.user_id == user.id)
        .order_by(MutedTerm.value)).all()
    people = db.session.scalars(
        sa.select(User).join(UserMute, UserMute.muted_user_id == User.id)
        .where(UserMute.user_id == user.id).order_by(User.username)).all()
    return {
        'words': [term.value for term in terms if term.kind == 'word'],
        'tags': [term.value for term in terms if term.kind == 'tag'],
        'users': list(people),
    }
