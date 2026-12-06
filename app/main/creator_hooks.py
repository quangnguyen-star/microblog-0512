"""The post render hook: a page shows a post through post_view, which also
tells the analytics that the post was viewed."""
from app.main import bp
from app.post_view import render_post_view


@bp.app_template_global('post_view')
def post_view_of(post, viewer):
    return render_post_view(post, viewer)
