"""What the page-rendering code asks of the sponsored posts: the label of a
sponsored post and the promoted item that follows a post of the home
timeline."""
from flask import before_render_template, g, has_request_context, request
from flask_login import current_user
from app import db
from app.main import bp
from app.post_view import sponsor_username
from app.sponsor import promote


@bp.app_template_global('sponsored_by')
def sponsored_by(post):
    """The username of the brand behind `post`, None for any other post."""
    return sponsor_username(post)


@before_render_template.connect
def choose_promoted_items(app, template, context, **extra):
    """Choose and charge the promoted items of the home timeline just before
    its template renders, so that the money moves, and is committed, between
    the view and the page and never in the middle of it: a commit while the
    page renders would also commit whatever the render had staged by then.
    `index.html` is not touched; it asks `promoted_after` for each item.

    The context's `bookmarked_ids` gets the promoted posts too, as the view
    only looked up the posts of the page; if that lookup fails it is logged by
    the class of its exception and the page shows the promoted posts without
    their bookmark state. Only the home timeline, on a GET, for a signed-in
    user has items (see `promote.page_items`)."""
    if (not has_request_context() or template.name != 'index.html'
            or request.method != 'GET' or request.endpoint != 'main.index'
            or not current_user.is_authenticated):
        return
    posts = context.get('posts')
    if not posts:
        return
    items = promote.page_items(current_user, [post.id for post in posts])
    g.promoted_page = (posts, items)
    if items:
        try:
            with db.session.begin_nested():
                bookmarked = current_user.bookmarked_post_ids(
                    item.post.id for item in items)
        except Exception as exc:
            promote.log_failure('looking up the bookmarks', exc)
        else:
            context['bookmarked_ids'] = (
                set(context.get('bookmarked_ids') or ()) | bookmarked)


@bp.app_template_global('promoted_after')
def promoted_after(post, posts):
    """The promoted item that follows `post` on the page showing `posts`, or
    None: the one chosen for the slot after every 10th post. It only reads
    what `choose_promoted_items` chose; it never touches the session."""
    page = g.get('promoted_page')
    if page is None or page[0] is not posts:
        return None
    position = posts.index(post) + 1
    if position % promote.PAGE_SPAN:
        return None
    items = page[1]
    slot = position // promote.PAGE_SPAN - 1
    return items[slot] if slot < len(items) else None
