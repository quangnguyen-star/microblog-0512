"""Tags of a post: the hashtags in its body, the tag rows they point at, and
who follows which tag. create_app imports this module so that the session
listeners below are attached."""
import re
import sqlalchemy as sa
import sqlalchemy.orm as so
from flask_babel import lazy_gettext as _l
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from app import db
from app.feed import FeedError
from app.feed.signals import record_signal
from app.feed.visibility import viewer_id_of
from app.models import Post, PostTag, Tag, TagFollow

TAG_MAX = 30
# a # that does not follow a word character or another #, then 2 to 30 word
# characters that are not followed by one more
TAG_PATTERN = re.compile(r'(?<![\w#])#(\w{2,30})(?!\w)')
TAG_NAME = re.compile(r'\w{2,30}')
BACKFILL_BATCH = 200
FLUSH_KEY = 'post_tags'
# names or ids in one IN (...): under SQLite's limit of 999 variables
IN_CHUNK = 500
INSERTS = {'sqlite': sqlite.insert, 'postgresql': postgresql.insert}


def bad_tag_name():
    return FeedError(400, _l(
        'A tag is 2 to 30 letters, digits or underscores.'))


def parse_tags(text):
    """The tags in `text`, lower-case, each once, in the order they first
    appear. The pattern is the spec's, so the #frag of a URL is a tag too."""
    names = {}
    for match in TAG_PATTERN.finditer(text or ''):
        name = match.group(1).lower()
        # lower-casing can lengthen a word or add a mark that is not a word
        # character (a dotted capital I), so what is stored is checked again
        if TAG_NAME.fullmatch(name) is not None:
            names[name] = None
    return list(names)


def tag_name_of(value):
    """The stored form of a tag name a person typed: one leading # dropped,
    lower-case. None when it is not a valid name."""
    name = value.strip() if isinstance(value, str) else ''
    if name.startswith('#'):
        name = name[1:]
    name = name.lower()
    if TAG_NAME.fullmatch(name) is None:
        return None
    return name


def stored_tag(name):
    """The Tag row called `name`, which is already in its stored form."""
    return db.session.scalar(sa.select(Tag).where(Tag.name == name))


def get_tag(name):
    """The tag called `name`, whatever its case and with or without the #,
    or None when there is none."""
    stored = tag_name_of(name)
    if stored is None:
        return None
    return stored_tag(stored)


def chunks(values):
    values = list(values)
    for start in range(0, len(values), IN_CHUNK):
        yield values[start:start + IN_CHUNK]


def insert_ignoring_duplicates(connection, table, rows, key):
    """Insert `rows` in one statement, skipping the ones whose `key` columns
    are held already. Two requests can both find a tag or a link missing and
    add it: the one that comes second must not fail."""
    if rows:
        connection.execute(
            INSERTS[connection.dialect.name](table)
            .on_conflict_do_nothing(index_elements=key), rows)


def find_tags(connection, names):
    """{name: id} of those of `names` that are tags."""
    table = Tag.__table__
    found = {}
    for part in chunks(names):
        for name, tag_id in connection.execute(
                sa.select(table.c.name, table.c.id)
                .where(table.c.name.in_(part))):
            found[name] = tag_id
    return found


def tag_ids_named(connection, names):
    """{name: id} for each of `names`. The tags that do not exist yet are
    inserted with ON CONFLICT DO NOTHING and read again, so a tag that
    another request made first is the one used, and no race loses the
    caller's work. The names are looked up and inserted in sorted order, so
    that two transactions adding the same new tags take their row locks in
    the same order and cannot deadlock."""
    names = sorted(set(names))
    found = find_tags(connection, names)
    missing = sorted(name for name in names if name not in found)
    if missing:
        insert_ignoring_duplicates(
            connection, Tag.__table__, [{'name': name} for name in missing],
            ['name'])
        found.update(find_tags(connection, missing))
    return found


def resolve_tag(tag, create=False):
    """`tag` as a Tag: it may already be one or be its name. An unknown name
    is created when `create` is set and raises a 404 otherwise; a name that
    cannot be a tag raises a 400."""
    if isinstance(tag, Tag):
        return tag
    name = tag_name_of(tag)
    if name is None:
        raise bad_tag_name()
    found = stored_tag(name)
    if found is None and create:
        insert_ignoring_duplicates(
            db.session.connection(), Tag.__table__, [{'name': name}],
            ['name'])
        found = stored_tag(name)
    if found is None:
        raise FeedError(404, _l('There is no such tag.'))
    return found


def store_tags(connection, work):
    """Make post_tag hold exactly the tags named for each post of `work`, a
    list of (post id, tag names). However many posts there are it takes one
    lookup of the tags (and one insert and one read-back for the new ones),
    one read of the rows the posts have, and one statement each to delete
    the rows that are gone and to insert the new ones. The insert skips a
    row that is there already, such as one a deleted post of the same id left
    behind where foreign keys are not enforced."""
    if not work:
        return
    ids = tag_ids_named(
        connection, {name for _, names in work for name in names})
    table = PostTag.__table__
    held = {}
    for part in chunks(post_id for post_id, _ in work):
        for post_id, tag_id in connection.execute(
                sa.select(table.c.post_id, table.c.tag_id)
                .where(table.c.post_id.in_(part))):
            held.setdefault(post_id, set()).add(tag_id)
    gone, added = [], []
    for post_id, names in work:
        wanted = {ids[name] for name in names}
        have = held.get(post_id, set())
        gone += [{'post': post_id, 'tag': tag_id}
                 for tag_id in sorted(have - wanted)]
        added += [{'post_id': post_id, 'tag_id': tag_id}
                  for tag_id in sorted(wanted - have)]
    if gone:
        connection.execute(
            sa.delete(table).where(table.c.post_id == sa.bindparam('post'),
                                   table.c.tag_id == sa.bindparam('tag')),
            gone)
    insert_ignoring_duplicates(connection, table, added,
                               ['post_id', 'tag_id'])


def tag_post(post):
    """Bring post_tag in step with the body of `post` now, even when nothing
    about the post changed since it was last flushed."""
    session = so.object_session(post) or db.session
    session.add(post)
    session.flush()
    store_tags(session.connection(), [(post.id, parse_tags(post.body))])


def sync_post_tags(session, flush_context=None, instances=None):
    """The before_flush listener: note the tags of every post this flush adds
    and every post whose body changed. It looks at the session once, whatever
    the size of the flush: this runs on every flush of the application,
    which for an import or a seed is thousands of posts.

    The rows are written by write_post_tags once the flush has given a new
    post its id. Called with a Post, it is tag_post. Called with a Session
    and no flush context, it flushes the session, which runs both listeners
    with a context of their own."""
    if isinstance(session, Post):
        return tag_post(session)
    if flush_context is None:
        return session.flush()
    work = []
    for obj in session.new:
        if isinstance(obj, Post):
            names = parse_tags(obj.body)
            if names:
                work.append((obj, names))
    for obj in session.dirty:
        if isinstance(obj, Post) and sa.inspect(
                obj).attrs.body.history.has_changes():
            work.append((obj, parse_tags(obj.body)))
    if work:
        flush_context.attributes[FLUSH_KEY] = work


def write_post_tags(session, flush_context):
    """The after_flush listener: write what sync_post_tags noted."""
    work = flush_context.attributes.pop(FLUSH_KEY, None)
    if work:
        store_tags(session.connection(),
                   [(post.id, names) for post, names in work])


db.event.listen(db.session, 'before_flush', sync_post_tags)
db.event.listen(db.session, 'after_flush', write_post_tags)


def backfill_tags():
    """Tag every post that has no tags yet. Answers the counts of posts
    looked at, posts that got tags and tags that were new."""
    tags_before = db.session.scalar(
        sa.select(sa.func.count()).select_from(Tag))
    looked_at = tagged = 0
    last_id = 0
    while True:
        posts = db.session.scalars(
            sa.select(Post)
            .where(Post.id > last_id,
                   ~sa.exists().where(PostTag.post_id == Post.id))
            .order_by(Post.id).limit(BACKFILL_BATCH)).all()
        if not posts:
            break
        last_id = posts[-1].id
        work = [(post.id, parse_tags(post.body)) for post in posts]
        store_tags(db.session.connection(), [
            (post_id, names) for post_id, names in work if names])
        db.session.commit()
        looked_at += len(posts)
        tagged += sum(1 for _, names in work if names)
    tags_after = db.session.scalar(
        sa.select(sa.func.count()).select_from(Tag))
    return {'posts': looked_at, 'tagged': tagged,
            'new_tags': tags_after - tags_before}


def follow_tag(user, tag):
    """Make `user` follow `tag`, a Tag or its name, so that the tag's posts
    reach their home timeline. Following twice changes nothing. Answers the
    Tag.

    The follow goes in under a savepoint, so that a follow made first by
    another request (a duplicate row) undoes this row only, and it is the
    idempotent answer: no signal is recorded. For a follow this call made,
    record_signal stages its rows on the session and the commit saves them
    with the follow, once: a signal recorded after the commit would be
    rolled back with the request."""
    tag = resolve_tag(tag, create=True)
    user_id, tag_id = user.id, tag.id
    if is_following_tag(user, tag):
        return tag
    # the caller's staged work goes first, so an error of its own is raised
    # as what it is and not taken for a duplicate follow
    db.session.flush()
    try:
        with db.session.begin_nested():
            db.session.add(TagFollow(user_id=user_id, tag_id=tag_id))
    except IntegrityError:
        db.session.commit()
        return tag
    record_signal(user_id, 'follow_tag', tag_ids=(tag_id,))
    db.session.commit()
    return tag


def unfollow_tag(user, tag):
    """Stop `user` following `tag`. True when they were following it."""
    tag = resolve_tag(tag)
    removed = db.session.execute(sa.delete(TagFollow).where(
        TagFollow.user_id == user.id, TagFollow.tag_id == tag.id)).rowcount
    db.session.commit()
    return removed > 0


def is_following_tag(user, tag):
    user_id = viewer_id_of(user)
    if user_id is None:
        return False
    return db.session.get(TagFollow, (user_id, tag.id)) is not None


def followed_tags(user):
    """The tags `user` follows, by name."""
    return db.session.scalars(
        sa.select(Tag).join(TagFollow, TagFollow.tag_id == Tag.id)
        .where(TagFollow.user_id == user.id).order_by(Tag.name)).all()
