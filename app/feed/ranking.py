"""The For you ranking.

A post's score is the viewer's affinity for its author, plus their affinity
for each of its tags, plus 2 * ln(1 + likes), minus its age in hours over 12.
Only the last 7 days of posts compete, and only those the viewer's feed
filter lets through (blocks and mutes included). The viewer's own posts never
compete: they are not recommended to their author, and so no affinity for a
tag can lift them. A viewer with no affinity at all has nothing to personalise
by and is given the week's most-liked posts. Equal scores go to the post with
the higher id.

The week holds far more posts than a list needs, so a personalised ranking
scores a pool rather than all of them. Inside one age band of BAND_HOURS the
age term moves a score by under half a point, so likes decide, and the pool
takes the POOL_PER_BAND most liked posts of every band, as the whole site
counts the likes (a post the viewer's filter drops is not replaced by the next
one down). Posts that nobody has liked yet compete through the newest posts of
the week, and an affinity can only lift a post through its author or its tag,
so the pool adds the newest posts of the authors and of the tags the viewer
has a positive affinity for. The pool is bounded: at most BANDS * POOL_PER_BAND
liked posts, the newest `limit` posts or POOL_NEWEST (the larger), and
POOL_PER_AFFINITY for each of the two affinity branches.

This is an approximation, not a proof that the top of the pool is the top of
the week. A post left out trails POOL_PER_BAND posts of its own band that are
liked at least as much, so it scores at most half a point above each of them;
only a negative affinity for those posts, or a positive one for its own author
or tag that the newest POOL_PER_AFFINITY posts of that author or tag do not
reach, could still put it ahead.

The week's like counts do not depend on the viewer, so they are grouped once
into a WeekLikes and every ranking of one job run shares it.
"""
from collections import namedtuple
from datetime import timedelta
import math
import sqlalchemy as sa
from app import db
from app.feed.signals import affinity_scores, naive_utc
from app.creator.gating import readable_by
from app.feed.visibility import feed_filter
from app.models import Affinity, Post, PostLike, PostTag

WINDOW_DAYS = 7
TOP_N = 200
BAND_HOURS = 6
# One band for every BAND_HOURS of the window, and one more for a post exactly
# as old as the window.
BANDS = WINDOW_DAYS * 24 // BAND_HOURS + 1
POOL_PER_BAND = 30
POOL_NEWEST = 200
POOL_PER_AFFINITY = 200

# `factor` is what weighed most: 'author', 'tag' or 'popular', and
# `factor_ref` the author's or the tag's id (None for 'popular').
Ranked = namedtuple('Ranked', ['post', 'score', 'factor', 'factor_ref'])


def popularity(likes):
    return 2 * math.log1p(likes)


def age_band(now, timestamp):
    """The band of an age: 0 for under BAND_HOURS hours, 1 for the next
    BAND_HOURS and so on."""
    seconds = max((now - timestamp).total_seconds(), 0)
    return int(seconds // (BAND_HOURS * 3600))


class WeekLikes:
    """The likes of the last week's posts, counted once.

    One grouped statement counts them, so a job run builds one and hands it
    to every user it ranks instead of each user counting the week again. It
    holds `counts`, {post_id: likes} without the posts nobody liked,
    `most_liked`, the ids of the liked posts most liked first (equal likes go
    to the higher id), and `bands`, the same ids by age band as of `now`."""

    def __init__(self, now):
        rows = db.session.execute(
            sa.select(PostLike.post_id, Post.timestamp, sa.func.count())
            .select_from(PostLike).join(Post, Post.id == PostLike.post_id)
            .where(Post.timestamp >= now - timedelta(days=WINDOW_DAYS))
            .group_by(PostLike.post_id, Post.timestamp)).all()
        rows.sort(key=lambda row: (row[2], row[0]), reverse=True)
        self.counts = {post_id: likes for post_id, _, likes in rows}
        self.most_liked = [post_id for post_id, _, _ in rows]
        self.bands = {}
        for post_id, timestamp, _ in rows:
            self.bands.setdefault(age_band(now, timestamp), []).append(post_id)

    def likes(self, post_id):
        return self.counts.get(post_id, 0)

    def top_of_each_band(self, per_band):
        """The ids of the `per_band` most liked posts of every band."""
        return [post_id for ids in self.bands.values()
                for post_id in ids[:per_band]]


def main_factor(author_id, author_score, tag_id, tag_score, likes):
    """The largest of the author, the best tag and popularity as
    (factor, factor_ref); a personal factor has to be above zero to count."""
    best = max([(author_score, 'author', author_id),
                (tag_score, 'tag', tag_id),
                (popularity(likes), 'popular', None)],
               key=lambda candidate: candidate[0])
    if best[1] != 'popular' and best[0] <= 0:
        return 'popular', None
    return best[1], best[2]


def candidate_query(user, now):
    """The id, author and time of every post `user` may be shown from the last
    week, never one of their own. A subscriber-only post they cannot read is
    not one: its tags would weigh in the ranking and show in the line that
    says why the post is there."""
    return sa.select(Post.id, Post.user_id, Post.timestamp).where(
        Post.timestamp >= now - timedelta(days=WINDOW_DAYS),
        Post.user_id != user.id, readable_by(user),
        *feed_filter(user, blocks=True))


def tags_of_posts(user, post_ids):
    """{post_id: [tag ids]} of the posts `post_ids`, for the tags `user` has an
    affinity for."""
    rows = db.session.execute(
        sa.select(PostTag.post_id, PostTag.tag_id)
        .join(Affinity, sa.and_(Affinity.user_id == user.id,
                                Affinity.kind == 'tag',
                                Affinity.ref_id == PostTag.tag_id))
        .where(PostTag.post_id.in_(post_ids)))
    tags = {}
    for post_id, tag_id in rows:
        tags.setdefault(post_id, []).append(tag_id)
    return tags


def pooled_rows(user, query, week_likes, newest, per_band, per_affinity):
    """The rows of `query` worth scoring for `user`, by post id: the `per_band`
    most liked posts of each age band, the `newest` posts, and the newest
    `per_affinity` posts of the positively liked authors and as many of the
    positively liked tags. Four statements and a bounded number of rows,
    however many posts the week holds."""
    def liked(kind):
        return sa.select(Affinity.ref_id).where(
            Affinity.user_id == user.id, Affinity.kind == kind,
            Affinity.score > 0)

    def latest(selected, count):
        return selected.order_by(
            Post.timestamp.desc(), Post.id.desc()).limit(count)

    of_tags = sa.select(PostTag.post_id).where(
        PostTag.tag_id.in_(liked('tag')))
    rows = {}
    for selected in (
            query.where(Post.id.in_(week_likes.top_of_each_band(per_band))),
            latest(query, newest),
            latest(query.where(Post.user_id.in_(liked('author'))),
                   per_affinity),
            latest(query.where(Post.id.in_(of_tags)), per_affinity)):
        for row in db.session.execute(selected):
            rows.setdefault(row.id, row)
    return list(rows.values())


def most_liked_rows(query, week_likes, limit):
    """The `limit` rows of `query` with the most likes, equal likes to the
    higher id: what a viewer with nothing to personalise by is shown.

    The liked ones come from the first 2 * limit ids of the week's most liked,
    so a viewer whose filter drops up to half of them still gets a full list;
    the newest `limit` posts make up the rest when fewer than that are
    liked."""
    rows = {}
    for selected in (
            query.where(Post.id.in_(week_likes.most_liked[:2 * limit])),
            query.order_by(Post.id.desc()).limit(limit)):
        for row in db.session.execute(selected):
            rows.setdefault(row.id, row)
    return sorted(rows.values(),
                  key=lambda row: (week_likes.likes(row.id), row.id),
                  reverse=True)[:limit]


def personal_scores(rows, tags, scores, week_likes, now):
    """(score, row, factor, factor_ref) for each candidate row, best first.
    `tags` is {post_id: [tag ids]} and `scores` the viewer's affinities."""
    scored = []
    for row in rows:
        likes = week_likes.likes(row.id)
        author_score = scores.get(('author', row.user_id), 0.0)
        tag_scores = [(scores[('tag', tag_id)], tag_id)
                      for tag_id in tags.get(row.id, ())
                      if ('tag', tag_id) in scores]
        best_tag_score, best_tag_id = max(
            tag_scores, key=lambda tag: (tag[0], -tag[1]),
            default=(0.0, None))
        hours_old = max((now - row.timestamp).total_seconds(), 0) / 3600
        score = (author_score + sum(score for score, _ in tag_scores)
                 + popularity(likes) - hours_old / 12)
        factor, ref = main_factor(row.user_id, author_score, best_tag_id,
                                  best_tag_score, likes)
        scored.append((score, row, factor, ref))
    scored.sort(key=lambda entry: (entry[0], entry[1].id), reverse=True)
    return scored


def rank_for_user(user, now=None, limit=TOP_N, week_likes=None):
    """The best `limit` posts for `user` as of `now`, best first, as
    Ranked(post, score, factor, factor_ref). Never one of `user`'s own.

    `week_likes` is the WeekLikes of the same `now`, which a caller ranking
    many users builds once; without it the week's likes are counted here."""
    now = naive_utc(now)
    if week_likes is None:
        week_likes = WeekLikes(now)
    scores = affinity_scores(user.id, now)
    query = candidate_query(user, now)
    if scores:
        rows = pooled_rows(user, query, week_likes, max(POOL_NEWEST, limit),
                           POOL_PER_BAND, POOL_PER_AFFINITY)
        tags = tags_of_posts(user, [row.id for row in rows])
        scored = personal_scores(rows, tags, scores, week_likes,
                                 now)[:limit]
    else:
        scored = [(popularity(week_likes.likes(row.id)), row, 'popular', None)
                  for row in most_liked_rows(query, week_likes, limit)]
    posts = {post.id: post for post in db.session.scalars(
        sa.select(Post).where(Post.id.in_([row.id for _, row, _, _ in
                                           scored])))}
    return [Ranked(posts[row.id], score, factor, ref)
            for score, row, factor, ref in scored]
