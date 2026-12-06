"""Where the app tells analytics what readers do: a post shown on a page, a
profile opened, a link followed, a post liked.

A page that shows posts only queues what it showed, in the request's `g`, and
the queue is stored by one batch after the response is built: the number of
queries does not depend on the number of posts, and a page that fails stores
nothing. A click or a like is a single event and is stored at once.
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
    if locked or not counts_for(post, viewer_id):
        return
    queue(('post_view', post.user_id, post.id, viewer_id, utcnow()))


def profile_opened(profile, viewer):
    """`viewer` opened the profile page of the user `profile`."""
    viewer_id = viewer_id_of(viewer)
    if viewer_id != profile.id:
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


def link_followed(post, viewer):
    """`viewer` followed a link of `post` through /out. The click is stored
    and committed at once; a failure is logged and the redirect goes on."""
    viewer_id = viewer_id_of(viewer)
    if not counts_for(post, viewer_id):
        return
    try:
        events.record_event('link_click', post.user_id, post_id=post.id,
                            actor_id=viewer_id)
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        current_app.logger.warning('analytics click not stored: %s',
                                   type(error).__name__)


def post_liked(post, user):
    """`user` liked `post`. The event joins the transaction of the like."""
    events.record_event('like', post.user_id, post_id=post.id,
                        actor_id=user.id)
