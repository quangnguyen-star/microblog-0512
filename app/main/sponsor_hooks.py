"""What the page-rendering code asks of the sponsored posts: the label of a
sponsored post and the promoted item that follows a post of the home
timeline."""
from flask import g, request
from flask_login import current_user
from app.main import bp
from app.post_view import sponsor_username
from app.sponsor import promote


@bp.app_template_global('sponsored_by')
def sponsored_by(post):
    """The username of the brand behind `post`, None for any other post."""
    return sponsor_username(post)


@bp.app_template_global('promoted_after')
def promoted_after(post, posts):
    """The promoted item that follows `post` on the page showing `posts`, or
    None. Only the home timeline, on a GET, has them, one after every 10th
    post. The page is looked at once, on the first call, and each item is
    charged then (see `promote.page_items`)."""
    if (request.method != 'GET' or request.endpoint != 'main.index'
            or not current_user.is_authenticated):
        return None
    position = posts.index(post) + 1
    if position % promote.PAGE_SPAN:
        return None
    page = g.get('promoted_page')
    if page is None or page[0] is not posts:
        page = g.promoted_page = (
            posts, promote.page_items(current_user, [p.id for p in posts]))
    items = page[1]
    slot = position // promote.PAGE_SPAN - 1
    return items[slot] if slot < len(items) else None
