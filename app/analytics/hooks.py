"""Where the app tells analytics what readers do: a post shown on a page, a
profile opened, a link followed, a post liked.

A page that shows posts only queues what it showed, in the request's `g`, and
the queue is stored by one batch after the response is built: the number of
queries does not depend on the number of posts, and a page that fails stores
nothing. A click is a single event and is stored at once. A like or a follow
stages its event in its own transaction, under a savepoint, and never fails
because of it.

A visitor who is not signed in is never recorded: there is nobody to count
once.
"""
from flask import current_app, g, has_request_context, request
from app import db
from app.analytics import events
from app.moderation import utcnow
from app.moderation.author import MODERATED_STATUSES

PENDING = 'analytics_pending'


def viewer_id_of(viewer):
    """The id of the signed-in `viewer`, None for a visitor who is not."""
    return getattr(viewer, 'id', None)


def counts_for(post, viewer_id):
    """Whether `viewer_id` looking at `post` is audience: not its author, and
    not a moderator reading a post a moderation step or an admin hid."""
    return post.user_id != viewer_id and not post.hidden \
        and post.moderation_status not in MODERATED_STATUSES


def queue(item):
    """Keep `item`, an event of record_events, for the end of the request. Only
    a GET is a page view: a HEAD from a monitor is not."""
    if not has_request_context() or request.method != 'GET':
        return
    g.setdefault(PENDING, []).append(item)


def post_rendered(post, viewer, locked):
    """A page is showing `post` to `viewer`. A locked post, the author's own
    view and a post that is hidden are not views."""
    viewer_id = viewer_id_of(viewer)
    if viewer_id is None or locked or not counts_for(post, viewer_id):
        return
    queue(('post_view', post.user_id, post.id, viewer_id, utcnow()))


def profile_opened(profile, viewer):
    """`viewer` opened the profile page of the user `profile`."""
    viewer_id = viewer_id_of(viewer)
    if viewer_id is not None and viewer_id != profile.id:
        queue(('profile_visit', profile.id, None, viewer_id, utcnow()))


def flush_queue(response):
    """Store what the page queued, once the response is built (an
    after_request function). A page that answers an error stores nothing, and
    a failure here is logged by its class and never reaches the reader."""
    pending = g.pop(PENDING, None)
    if not pending or response.status_code >= 400:
        return response
    try:
        events.record_events(pending)
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        current_app.logger.warning('analytics views not stored: %s',
                                   type(error).__name__)
    return response


def link_followed(post, viewer, n):
    """`viewer` followed the `n`-th link of `post` through /out. The click is
    stored and committed at once, once per viewer, post, link and hour; a
    failure is logged and the redirect goes on."""
    viewer_id = viewer_id_of(viewer)
    if viewer_id is None or not counts_for(post, viewer_id):
        return
    try:
        events.record_event('link_click', post.user_id, post_id=post.id,
                            actor_id=viewer_id, link_number=n)
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        current_app.logger.warning('analytics click not stored: %s',
                                   type(error).__name__)


def record_staged(kind, creator_id, post_id=None, actor_id=None):
    """Stage an event in the transaction of a caller whose own work comes
    first: a like or a follow must succeed whatever happens here. The whole
    recording runs under one savepoint, so a database error takes only the
    event with it; the error is logged by its class and swallowed. This never
    commits or rolls the caller back, and the caller's own pending rows are
    flushed before the guard, so a failure of theirs is theirs to see."""
    db.session.flush()
    try:
        with db.session.begin_nested():
            events.record_event(kind, creator_id, post_id=post_id,
                                actor_id=actor_id)
    except Exception as error:
        current_app.logger.warning('analytics event not stored: %s',
                                   type(error).__name__)


def post_liked(post, user):
    """`user` liked `post`. The event joins the transaction of the like."""
    record_staged('like', post.user_id, post_id=post.id, actor_id=user.id)


def follow_changed(kind, creator, follower):
    """`follower` followed (`kind` follow) or unfollowed (unfollow) the user
    `creator`. The event joins the transaction of the change."""
    record_staged(kind, creator.id, actor_id=follower.id)
