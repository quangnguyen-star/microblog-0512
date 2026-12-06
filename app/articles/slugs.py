"""Article slugs and the redirects from old ones.

A slug is made from the title when the article is first saved and never
follows a later title edit. The author may change it with set_slug; the slug
it replaces moves to article_slug and keeps redirecting to the article.
"""
from dataclasses import dataclass
import re
import unicodedata
from urllib.parse import quote
from flask import current_app
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.articles import ArticleError, require_author
from app.models import Article, ArticleSlug
from app.moderation import utcnow

SLUG_MAX = 100
FALLBACK_SLUG = 'article'


@dataclass
class Redirect:
    """The answer for a slug the article has since left: the page now lives
    at `new_slug`."""
    new_slug: str


def fold(text):
    """`text` as lowercase ASCII words joined by single hyphens."""
    ascii_text = unicodedata.normalize('NFKD', text).encode(
        'ascii', 'ignore').decode('ascii')
    return re.sub(r'[^a-z0-9]+', '-', ascii_text.lower()).strip('-')


def slugify(text):
    return fold(text)[:SLUG_MAX].strip('-')


def article_id_of(slug):
    """The id of the article that has `slug` or had it once, else None."""
    current = db.session.scalar(
        sa.select(Article.id).where(Article.slug == slug))
    if current is not None:
        return current
    return db.session.scalar(
        sa.select(ArticleSlug.article_id).where(ArticleSlug.slug == slug))


def make_slug(title):
    """A slug for a new article: the title's words, with -2, -3 and so on
    added when another article has or had that slug."""
    base = slugify(title) or FALLBACK_SLUG
    candidate = base
    number = 2
    while article_id_of(candidate) is not None:
        suffix = '-%d' % number
        candidate = base[:SLUG_MAX - len(suffix)].rstrip('-') + suffix
        number += 1
    return candidate


def clean_slug(value):
    if not isinstance(value, str):
        raise ArticleError(400, _l('Enter a slug.'))
    slug = fold(value)
    if not slug:
        raise ArticleError(400, _l(
            'The slug needs at least one letter or number.'))
    if len(slug) > SLUG_MAX:
        raise ArticleError(400, _l(
            'The slug can be at most %(max)d characters.', max=SLUG_MAX))
    return slug


def set_slug(author, article, slug):
    """Give `article` the slug `slug` (read as words, so "My Page" is
    my-page) and keep the old one redirecting. A slug that another article
    has or had is a 409; one of this article's own old slugs is taken back.

    The check and the write are not one step, so two authors who pick the
    same slug, or one who picks the slug a new article was just given, can
    both pass the check. The write is a savepoint, and the one the database
    refuses gets the same 409 as if it had been late by a moment.
    """
    require_author(author, article)
    new_slug = clean_slug(slug)
    if new_slug == article.slug:
        return article
    owner = article_id_of(new_slug)
    if owner is not None and owner != article.id:
        raise ArticleError(409, _l('That slug is already in use.'))
    taken_back = db.session.get(ArticleSlug, new_slug)
    try:
        with db.session.begin_nested():
            if taken_back is not None:
                db.session.delete(taken_back)
            db.session.add(
                ArticleSlug(slug=article.slug, article_id=article.id))
            article.slug = new_slug
            article.updated_at = utcnow()
    except IntegrityError:
        db.session.rollback()
        raise ArticleError(
            409, _l('That slug is already in use.')) from None
    db.session.commit()
    return article


def find_by_slug(slug):
    """(article, redirected): the article that has `slug` now, or the one
    that had it, with redirected True; (None, False) when there is none."""
    article = db.session.scalar(
        sa.select(Article).where(Article.slug == slug))
    if article is not None:
        return article, False
    article = db.session.scalar(
        sa.select(Article)
        .join(ArticleSlug, ArticleSlug.article_id == Article.id)
        .where(ArticleSlug.slug == slug))
    return article, article is not None


def absolute_url(path):
    """`path` on the public address of the site, which is PUBLIC_BASE_URL
    rather than the request: it is also used where there is no request."""
    return current_app.config['PUBLIC_BASE_URL'].rstrip('/') + path


def public_url(slug):
    return absolute_url('/a/' + quote(slug))
