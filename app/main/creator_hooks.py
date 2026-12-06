"""The post render hook: a page shows a post through post_view, which also
tells the analytics that the post was viewed. What a page queued is stored once
its response is built."""
from app.analytics import hooks
from app.main import bp
from app.post_view import render_post_view


@bp.app_template_global('post_view')
def post_view_of(post, viewer):
    return render_post_view(post, viewer)


@bp.after_app_request
def store_queued_analytics(response):
    return hooks.flush_queue(response)
