"""The public side of articles: the article page, the sitemap and an author's
RSS feed. None of them needs a sign-in; what an anonymous reader may see is
decided by service.get_public_article and feeds.published_articles."""
from flask import Response, abort, before_render_template, make_response, \
    redirect, render_template, request, session, url_for
from flask_babel import _
from flask_login import current_user
from jinja2 import pass_context
from markupsafe import Markup
import sqlalchemy as sa
from app import db
from app.articles import ArticleError, feeds, seo, service
from app.articles.slugs import Redirect
from app.main import bp
from app.models import Article, Post, User
from app.moderation.reports import REPORTABLE_STATUSES

UPDATED_AFTER_SECONDS = 60
SHARED_CACHE = 'public, max-age=300'
VIEWER_CACHE = 'private, no-cache'
NO_STORE_CACHE = 'private, no-store'


def published_cards(article_ids):
    """{id: card} for each of `article_ids`, where a card has the id and the
    slug of the article, and is None for one that is not published. It is the
    least the post card needs, so no article text is loaded."""
    found = {row.id: row for row in db.session.execute(
        sa.select(Article.id, Article.slug)
        .where(Article.id.in_(sorted(article_ids)),
               Article.status == 'published'))}
    return {article_id: found.get(article_id) for article_id in article_ids}


@before_render_template.connect
def load_cards_of_listed_posts(sender, template, context, **extra):
    """Give the post card the articles of whichever page hands the template a
    list of posts, in one query, rather than one for each post."""
    posts = context.get('posts')
    if not isinstance(posts, (list, tuple)):
        return
    article_ids = {post.article_id for post in posts
                   if isinstance(post, Post) and post.article_id is not None}
    if article_ids:
        context['article_cards'] = published_cards(article_ids)


@bp.app_template_global()
@pass_context
def article_card(context, post):
    """The published article that `post` is the companion post of, as the card
    published_cards makes, None for any other post. A timeline links to the
    article from the post. A post that the page did not list is asked for on
    its own."""
    if post.article_id is None:
        return None
    cards = context.get('article_cards') or {}
    if post.article_id not in cards:
        cards = published_cards([post.article_id])
    return cards[post.article_id]


def viewer_wrote(article):
    return current_user.is_authenticated \
        and current_user.id == article.author_id


def banner_for(article, companion):
    """The sentence above an article that only its author can see, or None
    for one anyone can read."""
    if article.status != 'published':
        return {
            'draft': _('This is a draft. Only you can see it.'),
            'scheduled': _('This article is scheduled. Only you can see it '
                           'until it is published.'),
            'unpublished': _('This article is unpublished. Only you can '
                             'see it.'),
        }[article.status]
    if companion is not None and companion.hidden:
        return _('Moderators have hidden or removed the post of this '
                 'article, so only you can see it. You can appeal on your '
                 'profile.')
    return None


def visible_cta(article):
    """The call to action to show, None when there is none or its domain is
    not on the allow-list any more."""
    cta = service.current_cta(article)
    if cta is None:
        return None
    try:
        service.validate_cta(cta['url'])
    except ArticleError:
        return None
    return cta


def was_updated(article):
    """Whether the article changed after it was published."""
    if article.published_at is None:
        return False
    return (article.updated_at - article.published_at).total_seconds() \
        > UPDATED_AFTER_SECONDS


def cacheable(response, shared=True):
    """`response` with a cache lifetime and an ETag of its body, so that a
    request that sends the ETag back is answered with a 304. A shared cache
    may keep what an anonymous reader sees for five minutes; the page of a
    signed-in reader carries their name and their forms, so it is kept by
    their browser alone, which asks again each time."""
    response.headers['Cache-Control'] = SHARED_CACHE if shared \
        else VIEWER_CACHE
    response.add_etag()
    return response.make_conditional(request)


@bp.route('/a/<slug>')
def article_page(slug):
    found = service.get_public_article(slug, current_user)
    if found is None:
        abort(404)
    if isinstance(found, Redirect):
        return redirect(url_for('main.article_page', slug=found.new_slug),
                        301)
    article = found
    companion = service.companion_of(article)
    mine = viewer_wrote(article)
    banner = banner_for(article, companion) if mine else None
    reportable = (
        not mine and companion is not None and not companion.hidden
        and companion.moderation_status in REPORTABLE_STATUSES)
    # Read before rendering: base.html takes the flashes out of the session,
    # and a page that shows one must not reach a shared cache.
    flashed = not current_user.is_authenticated and bool(
        session.get('_flashes'))
    response = make_response(render_template(
        'articles/show.html', title=article.title, article=article,
        author=db.session.get(User, article.author_id),
        body_html=Markup(service.render_markdown(article.body_md)),
        tags=service.tag_names_of(article), cta=visible_cta(article),
        seo=seo.seo_context(article), banner=banner, mine=mine,
        updated=was_updated(article),
        report_url=url_for('main.report_post', post_id=companion.id)
        if reportable else None))
    # The page is translated per Accept-Language; a cache must not share one
    # reader's language with the next.
    response.vary.add('Accept-Language')
    if banner:
        response.headers['Cache-Control'] = NO_STORE_CACHE
        response.headers['X-Robots-Tag'] = 'noindex'
        return response
    if flashed:
        response.headers['Cache-Control'] = NO_STORE_CACHE
        return response
    return cacheable(response, shared=not current_user.is_authenticated)


@bp.route('/sitemap.xml')
def sitemap():
    return cacheable(Response(feeds.sitemap_xml(feeds.sitemap_entries()),
                              mimetype='application/xml'))


@bp.route('/authors/<username>/rss.xml')
def author_feed(username):
    author = db.first_or_404(sa.select(User).where(User.username == username))
    articles = feeds.published_articles(author, limit=feeds.FEED_LIMIT)
    response = Response(feeds.rss_xml(author, articles),
                        mimetype='application/rss+xml')
    response.vary.add('Accept-Language')
    return cacheable(response)
