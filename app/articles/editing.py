"""Saving an article together with its slug, for the author pages and the
API."""
from flask_babel import lazy_gettext as _l
from app.articles import ArticleError, require_author
from app.articles.service import UNCHANGED, update_article
from app.articles.slugs import article_id_of, clean_slug, set_slug


def save_changes(author, article, *, slug=UNCHANGED, **fields):
    """update_article for `fields`, then the new `slug` when one is given.

    The slug is read and checked before anything is written, so a slug that
    another article has or had saves nothing. The only way to a save without
    the slug is for someone to take it between that check and the write, and
    that is a 409 as well.
    """
    require_author(author, article)
    new_slug = UNCHANGED
    if slug is not UNCHANGED:
        new_slug = clean_slug(slug)
        owner = article_id_of(new_slug)
        if owner is not None and owner != article.id:
            raise ArticleError(409, _l('That slug is already in use.'))
    update_article(author, article, **fields)
    if new_slug is not UNCHANGED:
        set_slug(author, article, new_slug)
    return article
