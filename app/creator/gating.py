"""Subscriber-only posts: who may read a post that is limited to a tier.

A post with required_tier_id is subscriber-only. Its author always reads it,
and so does anyone with a live subscription to that creator on the post's tier
or on a higher one. A tier's rank is its monthly price: a tier ranks at or
above another of the same creator when it costs at least as much.

A subscription is live while its status is active or past_due (a past due
subscriber keeps access until the subscription is cancelled), and one that is
ending (cancel_at_period_end) is live only until its current period is over.
Nothing else grants access. An admin or a moderator reads a locked post on the
moderation pages, which show the post itself and not post_view, and meets the
lock everywhere else; an anonymous viewer has no subscription.

locked_for works on anything that has required_tier_id and user_id, so a row
read from the database serves as well as a Post. readable_by and
search_filter are the same rule as an SQL condition and as an Elasticsearch
filter, for a listing that picks posts by their hashtags and for the search
to leave locked posts out (the search out of its hits and its total).

A listing asks locked_for once per post, so the tiers a viewer may read are
looked up once per request and kept on `g` (see readable_tier_ids_of); a write
to a subscription or a tier, or a rollback, drops them.
"""
import sqlalchemy as sa
import sqlalchemy.orm as so
from flask import g, has_request_context, request
from app import db
from app.feed.visibility import viewer_id_of
from app.models import Post, Subscription, Tier
from app.moderation import utcnow
from app.search import OPEN_TIER

LIVE_STATUSES = ('active', 'past_due')


def live_subscription(now):
    """The conditions under which a Subscription grants access at `now`."""
    return [Subscription.status.in_(LIVE_STATUSES),
            sa.or_(Subscription.cancel_at_period_end == False,
                   Subscription.current_period_end > now)]


def readable_tiers(viewer_id, now=None):
    """A select of the ids of every tier whose posts the user `viewer_id` may
    read through a subscription: the tiers of each creator they subscribe to,
    up to the tier they hold."""
    held = so.aliased(Tier)
    return (sa.select(Tier.id)
            .join(Subscription, Subscription.creator_id == Tier.creator_id)
            .join(held, held.id == Subscription.tier_id)
            .where(Subscription.subscriber_id == viewer_id,
                   held.price_cents >= Tier.price_cents,
                   *live_subscription(now or utcnow())))


def request_cache():
    """The tiers each viewer may read, as far as this request has looked them
    up: {viewer id: frozenset of tier ids}, or None outside a request. It is
    kept on `g` beside the request it was read for, because a test client
    that runs inside an app context shares one `g` between its requests, and
    a subscription made between two of them must not be missed."""
    if not has_request_context():
        return None
    current = request._get_current_object()
    cached = g.get('readable_tier_ids')
    if cached is None or cached[0] is not current:
        cached = g.readable_tier_ids = (current, {})
    return cached[1]


def forget_readable_tiers(*args, **kwargs):
    """Drop what this request knows of who may read what: a subscription or a
    tier has changed, or the change that was read is gone."""
    if has_request_context():
        g.pop('readable_tier_ids', None)


def changes_access(session, flush_context):
    if any(isinstance(row, (Subscription, Tier))
           for rows in (session.new, session.dirty, session.deleted)
           for row in rows):
        forget_readable_tiers()


def bulk_changes_access(state):
    table = getattr(state.statement, 'table', None)
    if (state.is_insert or state.is_update or state.is_delete) \
            and getattr(table, 'name', None) in (
                Subscription.__tablename__, Tier.__tablename__):
        forget_readable_tiers()


db.event.listen(db.session, 'after_flush', changes_access)
db.event.listen(db.session, 'do_orm_execute', bulk_changes_access)
db.event.listen(db.session, 'after_soft_rollback', forget_readable_tiers)


def readable_tier_ids_of(viewer_id, now=None):
    """The ids of the tiers the user `viewer_id` may read, as a frozenset: one
    query per viewer and request. A `now` asks about another moment and is
    never kept."""
    cache = request_cache() if now is None else None
    if cache is not None and viewer_id in cache:
        return cache[viewer_id]
    tier_ids = frozenset(db.session.scalars(readable_tiers(viewer_id, now)))
    if cache is not None:
        cache[viewer_id] = tier_ids
    return tier_ids


def readable_tier_ids(viewer, now=None):
    """The ids of the tiers `viewer` may read."""
    viewer_id = viewer_id_of(viewer)
    if viewer_id is None:
        return frozenset()
    return readable_tier_ids_of(viewer_id, now)


def readable_condition(viewer_id):
    """The SQL condition for a Post that the user `viewer_id` (None for an
    anonymous one) may read: it has no tier, is the user's own, or is limited
    to a tier they hold."""
    if viewer_id is None:
        return Post.required_tier_id.is_(None)
    return sa.or_(Post.required_tier_id.is_(None),
                  Post.user_id == viewer_id,
                  Post.required_tier_id.in_(readable_tiers(viewer_id)))


def readable_by(viewer):
    """The SQL condition for a Post that `viewer` may read. A listing that
    picks posts by something taken from their text, a hashtag, uses it so
    that the listing itself does not tell what a locked post says."""
    return readable_condition(viewer_id_of(viewer))


def locked_for_id(post, viewer_id):
    """locked_for for the user `viewer_id`, None for an anonymous one."""
    if post.required_tier_id is None:
        return False
    if viewer_id is None:
        return True
    if viewer_id == post.user_id:
        return False
    return post.required_tier_id not in readable_tier_ids_of(viewer_id)


def locked_for(post, viewer):
    """True when `post` is limited to a tier that `viewer` does not hold. A
    post whose tier is gone is locked for everyone but its author."""
    return locked_for_id(post, viewer_id_of(viewer))


def search_filter(viewer):
    """The Elasticsearch filter that keeps a hit only when `viewer` may read
    the post. Every document carries required_tier_id (OPEN_TIER for a post
    with no tier) and the author's id (see add_to_index), and the filter keeps
    a document only when one of them says so: the post is open, is the
    viewer's own, or is limited to a tier they hold. A document that has
    neither field was written before posts carried them and matches nothing,
    so it is never taken for an open post; `flask reindex-posts` rewrites it."""
    keep = [{'term': {'required_tier_id': OPEN_TIER}}]
    viewer_id = viewer_id_of(viewer)
    if viewer_id is not None:
        keep.append({'term': {'user_id': viewer_id}})
        tier_ids = sorted(readable_tier_ids(viewer))
        if tier_ids:
            keep.append({'terms': {'required_tier_id': tier_ids}})
    return {'bool': {'should': keep, 'minimum_should_match': 1}}
