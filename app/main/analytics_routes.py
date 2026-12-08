"""Article statistics: the author's week and the admin's top articles, and the
three places a reader is counted (the page, the read beacon and the click on
the call to action).

The numbers and what counts are decided in app/articles/analytics.py; these
routes only pass it the request and commit what it staged.
"""
import hmac
from flask import abort, current_app, redirect, render_template, request, \
    url_for
from flask_babel import _
from flask_login import current_user, login_required
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from app import db
from app.articles import ArticleError, analytics as stats
from app.articles.service import validate_cta
from app.main import bp
from app.main.routes import admin_required
from app.models import Article

# Article ids beyond the database integer range cannot match a row, and
# sqlite raises on them instead of answering with no rows.
MAX_ARTICLE_ID = 2 ** 63 - 1

# A page the browser asked about again, and was told had not changed, is
# still a reader opening the article.
VIEWED_STATUSES = (200, 304)


def article_or_none(article_id):
    if not 0 < article_id <= MAX_ARTICLE_ID:
        abort(404)
    return db.session.get(Article, article_id)


@bp.app_template_filter('rate_percent')
def rate_percent(rate):
    """A rate such as 0.4 as 40.0%. A click rate can pass 100%."""
    return '%.1f%%' % (rate * 100)


@bp.app_template_global()
def cta_click_url(article):
    """The link a reader follows for the call to action of `article`: it
    counts the click and sends them on. None when there is no call to
    action."""
    if not article.cta_url or not article.cta_token:
        return None
    return url_for('main.article_cta', article_id=article.id,
                   token=article.cta_token)


@bp.route('/analytics')
@login_required
def analytics():
    return render_template('article_stats/index.html',
                           title=_('Article stats'),
                           weekly=stats.author_weekly(current_user))


@bp.route('/admin/article-stats')
@admin_required
def admin_article_stats():
    return render_template('article_stats/top.html',
                           title=_('Top articles'), top=stats.admin_top())


def cta_target(article, token):
    """The link a click with `token` would be sent to, or None, under the
    same checks as stats.record_cta_click and without staging anything. It is
    read first for every request, so that what a click is sent to never
    depends on the count succeeding, and a HEAD request or a prefetch sees
    the answer a click gets."""
    stored = article.cta_token
    if not article.cta_url or not stored:
        return None
    try:
        given = token.encode()
    except UnicodeEncodeError:
        return None
    if not hmac.compare_digest(stored.encode(), given) \
            or not stats.is_countable(article):
        return None
    try:
        return validate_cta(article.cta_url)
    except ArticleError:
        return None


def not_counted(what, error):
    """A failure to count never reaches the reader: undo what was staged and
    log the class of the error, nothing else."""
    db.session.rollback()
    current_app.logger.warning(
        'article %s not counted: %s', what, type(error).__name__)


@bp.route('/c/<int:article_id>/<token>')
def article_cta(article_id, token):
    """Count a click on the call to action of an article and send the reader
    to its link. Only a link on the allow-list is ever followed: a wrong
    token, an article that is not public or a link that has left the list
    is a 404. A HEAD request and a prefetch get the answer a click gets and
    count nothing. The target is read first for every request, and the
    insert and its commit are one attempt that may fail, so a failure to
    count still sends the reader on."""
    article = article_or_none(article_id)
    if article is None:
        abort(404)
    url = cta_target(article, token)
    if url is None:
        abort(404)
    info = stats.request_info_of(request)
    if not stats.is_probe(info):
        try:
            stats.record_cta_click(article, token, info)
            db.session.commit()
        except SQLAlchemyError as error:
            not_counted('click', error)
    response = redirect(url)
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/a/<int:article_id>/read', methods=['POST'])
def article_read(article_id):
    """Count a read of an article, sent by static/article_read.js when the
    reader has scrolled most of the way down. The answer is 204 whether or
    not it counted, so it says nothing about an article that is not public,
    and a failure to count is no different. It needs no sign-in, but it is
    checked like every other POST: the script asks for a token of the
    reader's own session (`GET /csrf-token/public`) just before it sends the
    beacon, because the page itself is cached for anyone and cannot carry
    one."""
    article = article_or_none(article_id)
    if article is not None:
        try:
            stats.record_read(article, stats.request_info_of(request))
            db.session.commit()
        except SQLAlchemyError as error:
            not_counted('read', error)
    return '', 204


@bp.after_app_request
def count_article_view(response):
    """Count a view of the article page that was just answered. A failure to
    count never reaches the reader; it is logged by its class."""
    if request.endpoint != 'main.article_page' or request.method != 'GET' \
            or response.status_code not in VIEWED_STATUSES:
        return response
    try:
        article = db.session.scalar(sa.select(Article).where(
            Article.slug == request.view_args.get('slug')))
        if article is not None:
            stats.record_view(article, stats.request_info_of(request))
        db.session.commit()
    except SQLAlchemyError as error:
        db.session.rollback()
        current_app.logger.warning(
            'article view not counted: %s', type(error).__name__)
    return response
