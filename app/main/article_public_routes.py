"""The public side of articles: the article page, the sitemap and an author's
RSS feed. None of them needs a sign-in; what an anonymous reader may see is
decided by service.get_public_article and feeds.published_articles."""
from flask import Response, abort, redirect, render_template, url_for
from flask_babel import _
from flask_login import current_user
from markupsafe import Markup
import sqlalchemy as sa
from app import db
from app.articles import ArticleError, feeds, seo, service
from app.articles.slugs import Redirect
from app.main import bp
from app.models import Article, User
from app.moderation.reports import REPORTABLE_STATUSES

UPDATED_AFTER_SECONDS = 60


@bp.app_template_global()
def article_card(post):
    """The published article that `post` is the companion post of, None for
    any other post. A timeline links to the article from the post."""
    if post.article_id is None:
        return None
    article = db.session.get(Article, post.article_id)
    if article is None or article.status != 'published':
        return None
    return article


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
    reportable = (
        not mine and companion is not None and not companion.hidden
        and companion.moderation_status in REPORTABLE_STATUSES)
    return render_template(
        'articles/show.html', title=article.title, article=article,
        author=db.session.get(User, article.author_id),
        body_html=Markup(service.render_markdown(article.body_md)),
        tags=service.tag_names_of(article), cta=visible_cta(article),
        seo=seo.seo_context(article),
        banner=banner_for(article, companion) if mine else None,
        mine=mine, updated=was_updated(article),
        report_url=url_for('main.report_post', post_id=companion.id)
        if reportable else None)


@bp.route('/sitemap.xml')
def sitemap():
    return Response(feeds.sitemap_xml(feeds.published_articles()),
                    mimetype='application/xml')


@bp.route('/authors/<username>/rss.xml')
def author_feed(username):
    author = db.first_or_404(sa.select(User).where(User.username == username))
    articles = feeds.published_articles(author, limit=feeds.FEED_LIMIT)
    return Response(feeds.rss_xml(author, articles),
                    mimetype='application/rss+xml')
