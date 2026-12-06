"""The JSON shape of a post, for the API and for the pages that list posts."""
from datetime import timezone
import sqlalchemy as sa
from app import db
from app.models import PaginatedAPIMixin, PostLike, PostTag, Tag, User

POST_KEYS = (
    'id', 'body', 'timestamp', 'language', 'gif_url', 'content_warning',
    'user_id', 'username', 'tags', 'like_count', 'edited_at', 'article_id',
    'bot')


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


def usernames_by_id(user_ids):
    if not user_ids:
        return {}
    rows = db.session.execute(
        sa.select(User.id, User.username).where(User.id.in_(user_ids)))
    return dict(rows.all())


def post_dicts(posts, viewer=None):
    """post_dict for each of `posts`, with the tags, likes and bot owners read
    in one query each rather than one per post."""
    posts = list(posts)
    if not posts:
        return []
    post_ids = [post.id for post in posts]
    tags = tag_names_by_post(post_ids)
    likes = like_counts_by_post(post_ids)
    owners = usernames_by_id({post.author.owner_id for post in posts
                              if post.author.is_bot and post.author.owner_id})
    return [{
        'id': post.id,
        'body': post.body,
        'timestamp': iso_z(post.timestamp),
        'language': post.language,
        'gif_url': post.gif_url,
        'content_warning': post.content_warning,
        'user_id': post.user_id,
        'username': post.author.username,
        'tags': tags.get(post.id, []),
        'like_count': likes.get(post.id, 0),
        'edited_at': iso_z(post.edited_at),
        'article_id': post.article_id,
        'bot': {'owner': owners.get(post.author.owner_id)}
        if post.author.is_bot else None,
    } for post in posts]


def post_dict(post, viewer=None):
    """The post as the API shows it. `viewer` is part of the frozen
    signature; no frozen key depends on who is asking."""
    return post_dicts([post], viewer)[0]


def post_page(query, page, per_page, endpoint, viewer, **kwargs):
    """One page of the posts `query` selects, in the shape of every other
    paginated collection: {items, _meta, _links}."""
    resources = db.paginate(query, page=page, per_page=per_page,
                            error_out=False)
    return PaginatedAPIMixin.collection_dict(
        resources, post_dicts(resources.items, viewer), page, per_page,
        endpoint, **kwargs)
