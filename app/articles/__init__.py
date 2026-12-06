from flask_babel import lazy_gettext as _l
from app.services import ServiceError


class ArticleError(ServiceError):
    """The error the article services raise."""


def not_found():
    return ArticleError(404, _l('This article does not exist.'))


def require_author(author, article):
    """Raise a 404 unless `article` exists and `author` wrote it. A draft is
    private, so another person's article is as good as missing."""
    if article is None or article.author_id != getattr(author, 'id', None):
        raise not_found()
