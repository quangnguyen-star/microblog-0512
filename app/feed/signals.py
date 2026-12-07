"""What a user does that says what they like, for the For you ranking.

Each signal adds to an affinity: a score a user has for one author or one
tag. A score decays lazily: it is stored with the time it last changed, and
what it is worth at a later time is that score halved once for every 14 days
in between. Nothing rewrites the table to decay it. No score falls below
AFFINITY_FLOOR or rises above AFFINITY_CEILING.
"""
from datetime import timezone
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from app import db
from app.creator.gating import locked_for_id
from app.models import Affinity, PostTag
from app.moderation import utcnow

SIGNAL_KINDS = ('follow_author', 'like', 'bookmark', 'show_less',
                'follow_tag')
HALF_LIFE_DAYS = 14
# No affinity falls below this, so showing less over and over cannot dig a
# hole that a lifetime of likes would not climb out of.
AFFINITY_FLOOR = -10
# Nor does one rise above this, so an action that can be undone and done again
# (like then unlike, follow then unfollow, bookmark then remove) cannot farm
# an affinity past what a few genuine signals earn.
AFFINITY_CEILING = 50
# What a signal adds to the author's affinity and to each tag's.
SIGNAL_WEIGHTS = {
    'follow_author': (5, 0),
    'like': (2, 1),
    'bookmark': (3, 2),
    'show_less': (-4, -3),
    'follow_tag': (0, 5),
}


def naive_utc(value=None):
    """`value` as a naive UTC datetime, the form the database stores; now
    when it is None."""
    if value is None:
        return utcnow()
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def decayed(score, updated_at, now):
    """What `score`, last changed at `updated_at`, is worth at `now`."""
    seconds = max((naive_utc(now) - naive_utc(updated_at)).total_seconds(), 0)
    return score * 0.5 ** (seconds / 86400 / HALF_LIFE_DAYS)


def affinity_scores(user_id, now=None):
    """The non-zero affinities of `user_id` worth what they are at `now`:
    {('author', user_id) | ('tag', tag_id): score}."""
    now = naive_utc(now)
    scores = {}
    for row in db.session.scalars(
            sa.select(Affinity).where(Affinity.user_id == user_id)):
        score = decayed(row.score, row.updated_at, now)
        if score:
            scores[(row.kind, row.ref_id)] = score
    return scores


def bump_affinity(user_id, kind, ref_id, change, now):
    """Add `change` to the affinity, decaying what it held first, and keep it
    between AFFINITY_FLOOR and AFFINITY_CEILING.

    Only Core statements run, so no object of the caller's session is loaded
    or flushed: INSERT ... ON CONFLICT DO NOTHING makes sure the row exists
    (at 0, so a lost first-insert race is no error), SELECT ... FOR UPDATE
    holds it while the new score is worked out, and one UPDATE writes it.
    Concurrent signals for the same key queue up on the row lock instead of
    overwriting each other. Call it inside `db.session.no_autoflush`, as
    record_signal does."""
    insert = (postgresql.insert
              if db.session.get_bind().dialect.name == 'postgresql'
              else sqlite.insert)
    key = (Affinity.user_id == user_id, Affinity.kind == kind,
           Affinity.ref_id == ref_id)
    db.session.execute(
        insert(Affinity)
        .values(user_id=user_id, kind=kind, ref_id=ref_id, score=0.0,
                updated_at=now)
        .on_conflict_do_nothing(
            index_elements=['user_id', 'kind', 'ref_id']))
    score, updated_at = db.session.execute(
        sa.select(Affinity.score, Affinity.updated_at).where(*key)
        .with_for_update()).one()
    db.session.execute(
        sa.update(Affinity).where(*key)
        .values(score=min(max(decayed(score, updated_at, now) + change,
                              AFFINITY_FLOOR),
                          AFFINITY_CEILING),
                updated_at=now)
        .execution_options(synchronize_session='evaluate'))


def record_signal(user_id, kind, *, post=None, author_id=None, tag_ids=(),
                  now=None):
    """Note that `user_id` did `kind`, one of SIGNAL_KINDS, to `post` or its
    author or the tags with `tag_ids`.

    The author is `author_id`, else the post's author; the tags are
    `tag_ids`, else the post's tags. Following an author, liking, bookmarking
    and showing less add to the author's affinity and to each tag's by the
    weights above; following a tag adds to the tag's only. Acting on your own
    posts says nothing about an author, so it adds to the tags alone. The tags
    of a subscriber-only post the user cannot read are not taken from it: they
    come from its text, and the For you feed would show them back.

    It joins the caller's transaction and never commits or rolls back, so the
    signal is kept or lost with the action itself. It never flushes the
    caller's session either: every statement runs under `no_autoflush`, so
    what the caller has staged (a new Bookmark, a PostLike) is still pending
    when it returns and any constraint error it carries is still raised at
    the caller's own commit. A user who has no id yet records nothing.
    """
    if kind not in SIGNAL_WEIGHTS:
        raise ValueError(f'unknown signal kind: {kind}')
    if user_id is None:
        return None
    author_change, tag_change = SIGNAL_WEIGHTS[kind]
    now = naive_utc(now)
    with db.session.no_autoflush:
        if author_id is None and post is not None:
            author_id = post.user_id
        if author_change and author_id is not None and author_id != user_id:
            bump_affinity(user_id, 'author', author_id, author_change, now)
        if tag_change:
            if not tag_ids and post is not None and post.id is not None \
                    and not locked_for_id(post, user_id):
                tag_ids = db.session.scalars(
                    sa.select(PostTag.tag_id).where(
                        PostTag.post_id == post.id)).all()
            for tag_id in sorted(set(tag_ids)):
                bump_affinity(user_id, 'tag', tag_id, tag_change, now)
    return None
