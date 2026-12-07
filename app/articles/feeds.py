"""What the public sees of the published articles as a list: the sitemap and
an author's RSS feed.

Both show only an article that is published and whose companion post is not
hidden or removed, which is the same rule as the article page.
"""
from datetime import timezone
from email.utils import format_datetime
import re
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET
from flask import current_app
from flask_babel import gettext as _
import sqlalchemy as sa
from app import db
from app.articles.seo import seo_description
from app.articles.slugs import absolute_url, public_url
from app.models import Article, ArticleTag, Post, Tag

SITEMAP_LIMIT = 50000
FEED_LIMIT = 50
SITEMAP_NAMESPACE = 'http://www.sitemaps.org/schemas/sitemap/0.9'
XML_ILLEGAL = re.compile(
    r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]')


def is_listed():
    """The conditions of an article the public may list: it is published and
    its companion post, when it has one, is not hidden or removed."""
    return sa.and_(Article.status == 'published',
                   sa.or_(Post.id.is_(None), Post.hidden.is_(False)))


def published_articles(author=None, limit=FEED_LIMIT):
    """The newest published articles, of `author` when one is given, as whole
    entities. The feed needs the text of each, so keep `limit` small."""
    query = (
        sa.select(Article)
        .outerjoin(Post, Post.id == Article.companion_post_id)
        .where(is_listed())
        .order_by(Article.published_at.desc(), Article.id.desc())
        .limit(limit))
    if author is not None:
        query = query.where(Article.author_id == author.id)
    return list(db.session.scalars(query))


def sitemap_entries(limit=SITEMAP_LIMIT):
    """The newest published articles as rows of the three columns the sitemap
    reads. An article carries up to BODY_MAX characters of text, which a
    sitemap of SITEMAP_LIMIT entries must not load."""
    query = (
        sa.select(Article.slug, Article.updated_at, Article.published_at)
        .select_from(Article)
        .outerjoin(Post, Post.id == Article.companion_post_id)
        .where(is_listed())
        .order_by(Article.published_at.desc(), Article.id.desc())
        .limit(limit))
    return list(db.session.execute(query))


def clean_text(value):
    """`value` without the characters XML cannot hold."""
    return XML_ILLEGAL.sub('', value or '')


def last_modified(article):
    return max(article.updated_at, article.published_at or article.updated_at)


def sitemap_xml(articles):
    """The sitemap of `articles`, anything with a slug, an updated_at and a
    published_at, as UTF-8 XML."""
    urlset = ET.Element('urlset', xmlns=SITEMAP_NAMESPACE)
    for article in articles:
        url = ET.SubElement(urlset, 'url')
        ET.SubElement(url, 'loc').text = public_url(article.slug)
        ET.SubElement(url, 'lastmod').text = last_modified(article).strftime(
            '%Y-%m-%dT%H:%M:%SZ')
    return ET.tostring(urlset, encoding='utf-8', xml_declaration=True)


def tag_names_by_article(article_ids):
    names = {}
    if not article_ids:
        return names
    rows = db.session.execute(
        sa.select(ArticleTag.article_id, Tag.name)
        .join(Tag, Tag.id == ArticleTag.tag_id)
        .where(ArticleTag.article_id.in_(article_ids))
        .order_by(Tag.name))
    for article_id, name in rows:
        names.setdefault(article_id, []).append(name)
    return names


def guid_of(article):
    """An identifier of the feed item that follows the article, not its
    address: a new slug does not make readers see a new item."""
    host = urlsplit(current_app.config['PUBLIC_BASE_URL']).hostname
    return 'article-%d@%s' % (article.id, host)


def rfc822(value):
    return format_datetime(value.replace(tzinfo=timezone.utc))


def rss_xml(author, articles):
    """The RSS 2.0 feed of `articles`, which are `author`'s, as UTF-8 XML."""
    rss = ET.Element('rss', version='2.0')
    channel = ET.SubElement(rss, 'channel')
    profile = absolute_url('/user/' + quote(author.username))
    ET.SubElement(channel, 'title').text = clean_text(
        _('Articles by %(username)s', username=author.username))
    ET.SubElement(channel, 'link').text = profile
    ET.SubElement(channel, 'description').text = clean_text(
        _('The articles %(username)s has published.',
          username=author.username))
    if articles:
        ET.SubElement(channel, 'lastBuildDate').text = rfc822(
            max(last_modified(article) for article in articles))
    tags = tag_names_by_article([article.id for article in articles])
    for article in articles:
        item = ET.SubElement(channel, 'item')
        link = public_url(article.slug)
        ET.SubElement(item, 'title').text = clean_text(article.title)
        ET.SubElement(item, 'link').text = link
        ET.SubElement(item, 'guid', isPermaLink='false').text = guid_of(
            article)
        if article.published_at is not None:
            ET.SubElement(item, 'pubDate').text = rfc822(article.published_at)
        ET.SubElement(item, 'description').text = clean_text(
            seo_description(article))
        for name in tags.get(article.id, ()):
            ET.SubElement(item, 'category').text = clean_text(name)
    return ET.tostring(rss, encoding='utf-8', xml_declaration=True)
