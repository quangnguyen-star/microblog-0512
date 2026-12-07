"""Post likes: one post_like row per user and post, and the count of them."""
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from sqlalchemy.exc import IntegrityError
from app import db
from app.analytics import hooks as analytics_hooks
from app.creator import gating
from app.feed import FeedError
from app.feed.serialize import like_counts_by_post
from app.feed.signals import record_signal
from app.feed.visibility import feed_filter, viewer_id_of
from app.models import Post, PostLike


def is_likeable(post_id):
    """Whether the post shows to everyone. feed_filter with no viewer is
    exactly that: no hidden post, and no companion of an unpublished article."""
    return db.session.scalar(
        sa.select(Post.id).where(Post.id == post_id, *feed_filter(None))
    ) is not None


def like_counts(post_ids):
    """{post id: number of likes} for each of `post_ids`, 0 for none."""
    post_ids = list(post_ids)
    if not post_ids:
        return {}
    counts = like_counts_by_post(post_ids)
    return {post_id: counts.get(post_id, 0) for post_id in post_ids}


def like_count(post):
    return like_counts([post.id])[post.id]


def liked_ids(user, post_ids):
    """The ids among `post_ids` that `user` liked. An anonymous user liked
    none."""
    post_ids = list(post_ids)
    user_id = viewer_id_of(user)
    if user_id is None or not post_ids:
        return set()
    return set(db.session.scalars(
        sa.select(PostLike.post_id).where(
            PostLike.user_id == user_id, PostLike.post_id.in_(post_ids))))


def like_post(user, post):
    """Like `post` as `user` and return its like count.

    Liking twice is the same as liking once, and only the first like records
    a signal and an analytics event. A hidden post is a 404, and so is a
    subscriber-only post the user cannot read (a like would weigh the post's
    tags in their For you feed), and your own post a 403. The like, its signal
    and its event are saved by one commit: record_signal and the analytics hook
    only stage their rows in this transaction.
    """
    user_id, post_id = user.id, post.id
    if not is_likeable(post_id) or gating.locked_for(post, user):
        raise FeedError(404, _l('That post does not exist.'))
    if post.user_id == user_id:
        raise FeedError(403, _l('You cannot like your own post.'))
    if db.session.get(PostLike, (user_id, post_id)) is None:
        try:
            # the savepoint takes only the insert with it when it fails
            with db.session.begin_nested():
                db.session.add(PostLike(user_id=user_id, post_id=post_id))
                db.session.flush()
        except IntegrityError:
            # a concurrent request liked the same post between our lookup and
            # our insert: answer as if the like already existed, with no
            # signal
            if db.session.get(PostLike, (user_id, post_id)) is None:
                raise FeedError(404, _l('That post does not exist.'))
        else:
            record_signal(user_id, 'like', post=post)
            analytics_hooks.post_liked(post, user)
            db.session.commit()
    return like_counts([post_id])[post_id]


def unlike_post(user, post):
    """Remove `user`'s like of `post` and return its like count. Unliking a
    post that is not liked changes nothing. A hidden post is a 404 unless the
    user has a like on it to take back, so the answer never says that a post
    the user cannot see exists."""
    user_id, post_id = user.id, post.id
    removed = db.session.execute(sa.delete(PostLike).where(
        PostLike.user_id == user_id, PostLike.post_id == post_id)).rowcount
    if removed:
        db.session.commit()
    elif not is_likeable(post_id):
        raise FeedError(404, _l('That post does not exist.'))
    return like_counts([post_id])[post_id]
