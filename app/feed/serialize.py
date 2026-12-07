"""The JSON shape of a post, for the API and for the pages that list posts."""
from datetime import timezone
import sqlalchemy as sa
from app import db
from app.models import PaginatedAPIMixin, PostLike, PostTag, Tag, User
from app.post_view import post_view, sponsor_usernames

POST_KEYS = (
    'id', 'body', 'timestamp', 'language', 'gif_url', 'content_warning',
    'user_id', 'username', 'tags', 'like_count', 'edited_at', 'article_id',
    'bot', 'sponsored_by')


def iso_z(value):
    """A stored naive-UTC datetime as an ISO 8601 string ending in Z."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def tag_names_by_post(post_ids):
    rows = db.session.execute(
        sa.select(PostTag.post_id, Tag.name)
        .join(Tag, Tag.id == PostTag.tag_id)
        .where(PostTag.post_id.in_(post_ids))
        .order_by(Tag.name))
    names = {}
    for post_id, name in rows:
        names.setdefault(post_id, []).append(name)
    return names


def like_counts_by_post(post_ids):
    rows = db.session.execute(
        sa.select(PostLike.post_id, sa.func.count())
        .where(PostLike.post_id.in_(post_ids))
        .group_by(PostLike.post_id))
    return dict(rows.all())


def authors_by_id(user_ids):
    """The users with these ids, in one query."""
    if not user_ids:
        return {}
    users = db.session.scalars(sa.select(User).where(User.id.in_(user_ids)))
    return {user.id: user for user in users}


def bot_of(author, owners):
    """{'owner': username} for a bot account, None for a person."""
    if not author.is_bot:
        return None
    owner = owners.get(author.owner_id)
    return {'owner': owner.username if owner else None}


def post_dicts(posts, viewer=None):
    """post_dict for each of `posts`, with the tags, likes, authors and bot
    owners read in one query each rather than one per post. The body and the
    GIF come from post_view, so a post `viewer` may not read (a subscriber-only
    one) shows the lock text in every listing, and no GIF, content warning,
    tags, language, edit time or article: each of them says something of what
    the post holds."""
    posts = list(posts)
    if not posts:
        return []
    sponsors = sponsor_usernames(posts)
    views = [post_view(post, viewer, sponsors) for post in posts]
    post_ids = [post.id for post in posts]
    tags = tag_names_by_post(post_ids)
    likes = like_counts_by_post(post_ids)
    authors = authors_by_id({post.user_id for post in posts})
    owners = authors_by_id({author.owner_id for author in authors.values()
                            if author.is_bot and author.owner_id})
    return [{
        'id': post.id,
        'body': str(view.body),
        'timestamp': iso_z(post.timestamp),
        'language': None if view.locked else post.language,
        'gif_url': view.gif_url,
        'content_warning': None if view.locked else post.content_warning,
        'user_id': post.user_id,
        'username': authors[post.user_id].username,
        'tags': [] if view.locked else tags.get(post.id, []),
        'like_count': likes.get(post.id, 0),
        'edited_at': None if view.locked else iso_z(post.edited_at),
        'article_id': None if view.locked else post.article_id,
        'bot': bot_of(authors[post.user_id], owners),
        'sponsored_by': view.sponsored_by,
    } for post, view in zip(posts, views)]


def post_dict(post, viewer=None):
    """The post as the API shows it to `viewer`."""
    return post_dicts([post], viewer)[0]


def post_page(query, page, per_page, endpoint, viewer, **kwargs):
    """One page of the posts `query` selects, in the shape of every other
    paginated collection: {items, _meta, _links}."""
    resources = db.paginate(query, page=page, per_page=per_page,
                            error_out=False)
    return PaginatedAPIMixin.collection_dict(
        resources, post_dicts(resources.items, viewer), page, per_page,
        endpoint, **kwargs)
