"""The post render hooks: a page shows a post through post_view, which also
tells the analytics that the post was viewed, and asks post_locked when it
only needs to know whether the viewer may read the post. What a page queued is
stored once its response is built. The linkify filter shows the post's text
with its links going through /out, so a click can be recorded."""
from markupsafe import escape
from app.analytics import hooks
from app.analytics.links import linkify
from app.creator import gating
from app.main import bp
from app.post_view import render_post_view


@bp.app_template_global('post_view')
def post_view_of(post, viewer):
    return render_post_view(post, viewer)


@bp.app_template_global('post_locked')
def post_locked(post, viewer):
    """Whether `post` is locked for `viewer`. It only asks: it queues no
    analytics view, so a partial that is not the post body can use it
    without counting the view twice."""
    return gating.locked_for(post, viewer)


@bp.app_template_filter('linkify')
def linkify_of(shown, post):
    """The text of a PostView as HTML: escaped, with the links of `post`
    pointing at /out. A locked or hidden post has no links to follow, so its
    text is only escaped."""
    if shown.locked or post.hidden:
        return escape(str(shown.body))
    return linkify(shown.body, post.id)


@bp.after_app_request
def store_queued_analytics(response):
    return hooks.flush_queue(response)
