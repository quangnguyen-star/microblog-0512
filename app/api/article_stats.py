"""API endpoint for the numbers of one article."""
from flask import abort
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import MAX_POST_ID
from app.articles import analytics, require_author
from app.models import Article


@bp.route('/articles/<int:id>/stats')
@token_auth.login_required
def article_stats(id):
    """Views, reads, call-to-action clicks and the two rates of an article of
    the token's user. Anyone else's article is a 404, as one that does not
    exist is."""
    if not 0 < id <= MAX_POST_ID:
        abort(404)
    article = db.session.get(Article, id)
    require_author(token_auth.current_user(), article)
    return analytics.article_stats(article)
