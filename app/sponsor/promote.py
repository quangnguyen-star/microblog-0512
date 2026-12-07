"""Choosing the promoted posts of a timeline.

A page of the home timeline shows at most one promoted post for each 10 posts
on it (a page of 25 has room for two, a page of 9 for none). A post is a
candidate when its offer is posted, its campaign is running and in its dates,
the campaign carries one of the topics the viewer follows (`user_topic`), the
post is visible, it passes the same filter as the timeline itself
(`feed_filter`: the viewer's muted people, words and tags, and the people who
blocked or are blocked by the viewer) and neither the brand nor the creator is
blocked by or blocking the viewer, nor is the brand muted. A post the viewer
already has on the page, their own posts and the posts of a brand they run are
never shown to them.

Candidates the viewer has not been charged for today come first, then the
campaigns that have used the smaller share of today's cap, then a hash of the
post and the viewer, so no campaign is always first and no viewer always sees
the same post first.

Serving a candidate is `pacing.serve`: it takes the price from the hourly and
the daily slot, or refuses, and a post charged to the viewer earlier the same
day is shown again for free. `page_items` commits after each candidate so the
money and the locks never wait for the page to render, and it never raises: a
step that fails costs the page its promoted items, never the page. A savepoint
cannot be committed alone, so each commit takes whatever else the session has
staged: the caller runs it before the page renders (`choose_promoted_items` in
app/main/sponsor_hooks.py), when the home view has staged nothing, and never
from inside the template.
"""
from dataclasses import dataclass
import sqlalchemy as sa
from flask import current_app
from app import db
from app.creator import gating
from app.feed.visibility import feed_filter
from app.models import (
    Campaign, Offer, PacingSlot, Post, PromotedView, UserBlock, UserMute)
from app.moderation import utcnow
from app.sponsor import pacing
from app.sponsor.topics import user_topics

# One promoted item for each this many posts on a page.
PAGE_SPAN = 10

# At most this many candidates are looked at for one page.
CANDIDATES_MAX = 20

# The numbers of `viewer_hash`: Knuth's multiplier and a Mersenne prime, so
# that the product of two of them stays inside 64 bits.
HASH_MULTIPLIER = 2654435761
HASH_MODULUS = 2147483647

# What `serve_one` answers when the viewer may not read the post (LOCKED) and
# when serving failed (FAILED); the other answers are `pacing.CHARGED`,
# `pacing.REPEAT` and None (refused).
LOCKED = 'locked'
FAILED = 'failed'


@dataclass(frozen=True)
class Promoted:
    """A post chosen for a slot of the page. `charged` is False when the
    viewer had paid for it earlier today."""
    post: Post
    campaign_id: int
    charged: bool


def slots_for(post_count):
    """How many promoted items a page of `post_count` posts has room for."""
    return post_count // PAGE_SPAN


def viewer_hash(post_id, viewer_id):
    """A number fixed by the post and the viewer that orders posts of equal
    standing in a way that differs from one viewer to the next. Written with
    operators only, so it is the same arithmetic in Python (`post_id` an int,
    for a test) and in SQL (`post_id` the column)."""
    mixed = (post_id + viewer_id) % HASH_MODULUS * HASH_MULTIPLIER
    return mixed % HASH_MODULUS


def used_share():
    """The share of its daily cap that a campaign has used today, from the
    day's sentinel slot: 0 for nothing, 1 for all. A campaign without that
    slot (the job has not made it yet) cannot serve, so it counts as full."""
    return sa.func.coalesce(
        sa.cast(PacingSlot.spent_cents, sa.Float)
        / sa.func.nullif(PacingSlot.allowance_cents, 0), 1.0)


def candidate_query(viewer, topics, exclude_ids, day):
    """The posts that may be promoted to `viewer` on `day`, with their
    campaign's id: the ones they have not been charged for today first, then
    the campaigns that used the smaller share of their cap today, then by
    `viewer_hash`."""
    blocked = sa.select(UserBlock.blocked_id).where(
        UserBlock.blocker_id == viewer.id)
    blockers = sa.select(UserBlock.blocker_id).where(
        UserBlock.blocked_id == viewer.id)
    muted = sa.select(UserMute.muted_user_id).where(
        UserMute.user_id == viewer.id)
    return (
        sa.select(Post, Campaign.id).select_from(Post)
        .join(Offer, Offer.id == Post.sponsor_offer_id)
        .join(Campaign, Campaign.id == Offer.campaign_id)
        .outerjoin(PromotedView, sa.and_(
            PromotedView.post_id == Post.id,
            PromotedView.user_id == viewer.id, PromotedView.day == day))
        .outerjoin(PacingSlot, sa.and_(
            PacingSlot.campaign_id == Campaign.id, PacingSlot.day == day,
            PacingSlot.hour == pacing.DAY_SLOT_HOUR))
        .where(Offer.status == 'posted', Campaign.status == 'running',
               Campaign.starts_on <= day, Campaign.ends_on >= day,
               sa.or_(*[Campaign.topics_json.contains('"%s"' % name)
                        for name in topics]),
               Post.moderation_status == 'visible',
               Post.id.not_in(exclude_ids), Post.user_id != viewer.id,
               Campaign.brand_id != viewer.id,
               Campaign.brand_id.not_in(blocked),
               Campaign.brand_id.not_in(blockers),
               Campaign.brand_id.not_in(muted),
               *feed_filter(viewer, strict=True, mutes=True, blocks=True))
        .order_by(sa.case((PromotedView.id.is_(None), 0), else_=1),
                  used_share(), viewer_hash(Post.id, viewer.id),
                  Post.id.desc())
        .limit(CANDIDATES_MAX))


def log_failure(step, exc):
    """Say that `step` failed, by the class of the exception only."""
    current_app.logger.warning('promoted items: %s failed: %s', step,
                               type(exc).__name__)


def commit_page():
    """Commit without expiring what the page is made of: a plain commit would
    have the template reload each post and author it has left to show with a
    query of its own."""
    session = db.session()
    expire = session.expire_on_commit
    session.expire_on_commit = False
    try:
        session.commit()
    finally:
        session.expire_on_commit = expire


def serve_one(campaign_id, post, viewer, now):
    """`pacing.serve` for one candidate, committed at once, or LOCKED when
    the viewer may not read the post. It runs in a savepoint, so a failure
    undoes what it took and leaves the page as it was, and answers FAILED."""
    try:
        with db.session.begin_nested():
            if gating.locked_for(post, viewer):
                return LOCKED
            outcome = pacing.serve(campaign_id, post, viewer, now)
    except Exception as exc:
        log_failure('serving', exc)
        return FAILED
    try:
        commit_page()
    except Exception as exc:
        db.session.rollback()
        log_failure('the commit', exc)
        return FAILED
    return outcome


def candidates(viewer, post_ids, day):
    """The posts that may be promoted to `viewer` on `day` with their
    campaign's id, none when the viewer follows no topic. One query for the
    page, whatever its size."""
    topics = user_topics(viewer)
    if not topics:
        return []
    return db.session.execute(
        candidate_query(viewer, topics, list(post_ids), day)).all()


def page_items(viewer, post_ids, now=None):
    """The promoted items for a page showing the posts `post_ids` to
    `viewer`, in the order of its slots: at most `slots_for(len(post_ids))`,
    none outside the serving hours. Each item is charged to its campaign (see
    `pacing.serve`), and each charge is committed here.

    A failure, in choosing the candidates or in serving one, is logged by the
    class of its exception and ends the choosing: the page shows the items
    that were chosen before it, or none."""
    now = now or utcnow()
    slots = slots_for(len(post_ids))
    if not slots or not pacing.is_serving_hour(now):
        return []
    try:
        with db.session.begin_nested():
            rows = candidates(viewer, post_ids, now.date())
    except Exception as exc:
        log_failure('choosing the candidates', exc)
        return []
    items = []
    refused = set()
    for post, campaign_id in rows:
        if len(items) == slots:
            break
        if campaign_id in refused:
            continue
        outcome = serve_one(campaign_id, post, viewer, now)
        if outcome == FAILED:
            break
        if outcome == LOCKED:
            continue
        if outcome is None:
            refused.add(campaign_id)
            continue
        items.append(Promoted(post, campaign_id,
                              outcome == pacing.CHARGED))
    return items
