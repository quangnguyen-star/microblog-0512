"""The search and sharing markup of an article: the page title and
description, the Open Graph tags, the canonical address and the JSON-LD.

Addresses are built on PUBLIC_BASE_URL, so they are the same whether a request
or the scheduler asks for them.
"""
import json
from textwrap import shorten
from urllib.parse import quote
from app import db
from app.articles.service import plain_text, tag_names_of
from app.articles.slugs import absolute_url, public_url
from app.feed.serialize import iso_z
from app.models import User

DESCRIPTION_MAX = 160
ELLIPSIS = '...'


def seo_title(article):
    return article.title


def seo_description(article):
    """The first words of the article's text, at most DESCRIPTION_MAX
    characters and cut between words. An article with no text, or a first
    word too long to fit, is described by its title."""
    text = ' '.join(plain_text(article.body_md).split())
    if not text:
        return article.title
    description = shorten(text, width=DESCRIPTION_MAX, placeholder=ELLIPSIS,
                          break_long_words=False)
    if description == ELLIPSIS:
        return article.title
    return description


def canonical_url(article):
    return public_url(article.slug)


def open_graph(article):
    """The og: and article: properties of the page, as a dict from property
    name to content. The cover shows only when the article has one."""
    tags = {
        'og:type': 'article',
        'og:title': seo_title(article),
        'og:description': seo_description(article),
        'og:url': canonical_url(article),
        'twitter:card': 'summary_large_image' if article.cover_gif_url
        else 'summary',
    }
    if article.cover_gif_url:
        tags['og:image'] = article.cover_gif_url
    if article.published_at is not None:
        tags['article:published_time'] = iso_z(article.published_at)
    return tags


def json_ld_data(article):
    """The schema.org Article of the page as a dict."""
    author = db.session.get(User, article.author_id)
    data = {
        '@context': 'https://schema.org',
        '@type': 'Article',
        'headline': seo_title(article),
        'description': seo_description(article),
        'mainEntityOfPage': canonical_url(article),
        'author': {
            '@type': 'Person',
            'name': author.username,
            'url': absolute_url('/user/' + quote(author.username)),
        },
    }
    if article.published_at is not None:
        data['datePublished'] = iso_z(article.published_at)
    if article.updated_at is not None:
        data['dateModified'] = iso_z(article.updated_at)
    if article.cover_gif_url:
        data['image'] = article.cover_gif_url
    tags = tag_names_of(article)
    if tags:
        data['keywords'] = ', '.join(tags)
    return data


def json_ld(article):
    """The JSON-LD of the page as text that is safe inside a <script> tag: a
    title that says </script> cannot close the tag early, and the text is
    still the same JSON."""
    text = json.dumps(json_ld_data(article), ensure_ascii=False)
    return text.replace('</', '<\\/').replace('<!--', '\\u003c!--')


def seo_context(article):
    """What the article page's template needs in its head."""
    return {
        'title': seo_title(article),
        'description': seo_description(article),
        'canonical': canonical_url(article),
        'open_graph': open_graph(article),
        'json_ld': json_ld(article),
    }
