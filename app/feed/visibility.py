"""The one place that decides which posts a viewer's listings may show."""
import sqlalchemy as sa
from app.models import (
    Article, MutedTerm, Post, PostTag, Tag, UserBlock, UserMute)


def viewer_id_of(viewer):
    """The id of a signed-in viewer, None for an anonymous one."""
    if viewer is None or not getattr(viewer, 'is_authenticated', False):
        return None
    return viewer.id


def is_unpublished_companion():
    """The post an article was announced with, while the article is not
    published: the article page is the only place it may show. Either link
    says so: the post names the article, or the article names the post."""
    return sa.exists().where(
        Article.status != 'published',
        sa.or_(Article.id == Post.article_id,
               Article.companion_post_id == Post.id))


def has_muted_word(viewer_id):
    """A muted word is a case-insensitive substring of the body. The match
    is a replace and a length check, so a % or _ in the word is just text.
    A subscriber-only post the viewer cannot read is never muted, by word or
    by tag: whether it vanished from a listing would tell the viewer what it
    says. One they can read (their own, or a tier they hold) is muted like
    any other.

    Case folding is the database's lower(): on SQLite it is ASCII-only, so an
    accented capital does not match its lowercase form; on PostgreSQL it
    depends on the database locale, so the same word can match in one
    deployment and not in another."""
    from app.creator.gating import readable_condition
    body = sa.func.lower(Post.body)
    word = sa.func.lower(MutedTerm.value)
    return sa.exists().where(
        MutedTerm.user_id == viewer_id, MutedTerm.kind == 'word',
        readable_condition(viewer_id),
        sa.func.length(sa.func.replace(body, word, ''))
        < sa.func.length(body))


def has_muted_tag(viewer_id):
    from app.creator.gating import readable_condition
    return sa.exists().where(
        MutedTerm.user_id == viewer_id, MutedTerm.kind == 'tag',
        readable_condition(viewer_id),
        PostTag.post_id == Post.id, Tag.id == PostTag.tag_id,
        sa.func.lower(Tag.name) == sa.func.lower(MutedTerm.value))


def feed_filter(viewer, *, strict=True, mutes=True, blocks=False):
    """The conditions a listing of posts adds to its query for `viewer`.

    strict leaves out every hidden post, admins' own view included; without it
    the listing keeps Post.visible_to, which shows an admin the hidden ones.
    mutes leaves out the viewer's muted words, tags and people; blocks leaves
    out a post by anyone the viewer blocked or who blocked the viewer. An
    anonymous viewer has neither. The companion post of an article that is not
    published never shows.
    """
    conditions = [
        Post.hidden == False if strict else Post.visible_to(viewer),
        ~is_unpublished_companion(),
    ]
    viewer_id = viewer_id_of(viewer)
    if viewer_id is None:
        return conditions
    if mutes:
        conditions += [
            ~has_muted_word(viewer_id),
            ~has_muted_tag(viewer_id),
            Post.user_id.not_in(sa.select(UserMute.muted_user_id).where(
                UserMute.user_id == viewer_id)),
        ]
    if blocks:
        conditions += [
            Post.user_id.not_in(sa.select(UserBlock.blocked_id).where(
                UserBlock.blocker_id == viewer_id)),
            Post.user_id.not_in(sa.select(UserBlock.blocker_id).where(
                UserBlock.blocked_id == viewer_id)),
        ]
    return conditions
