"""API endpoints for the articles of the signed-in author.

Every endpoint is the author's own: an article of someone else, like one
that does not exist, is a 404. The services raise ArticleError, which the
ServiceError handler answers as {"error": message}.
"""
from datetime import datetime
from flask import request, url_for
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import MAX_POST_ID
from app.articles import ArticleError, not_found, require_author, service
from app.articles.editing import save_changes
from app.models import Article
from app.pagination import requested_page

FIELDS = ('title', 'body_md', 'tags', 'cover_gif_url', 'cta')
EDIT_FIELDS = FIELDS + ('slug',)
SCHEDULE_FIELDS = ('publish_at', 'scheduled_for')


def json_object():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ArticleError(400, _l('The body must be a JSON object.'))
    return data


def only(data, allowed):
    """The members of `data` named in `allowed`; any other member is a 400,
    so a misspelt field is not dropped without a word."""
    for name in data:
        if name not in allowed:
            raise ArticleError(400, _l('Unknown field: %(name)s.', name=name))
    return {name: data[name] for name in allowed if name in data}


def own_article(article_id):
    """(author, article) for an article of the signed-in author."""
    author = token_auth.current_user()
    if not 0 < article_id <= MAX_POST_ID:
        raise not_found()
    article = db.session.get(Article, article_id)
    require_author(author, article)
    return author, article


def publish_time(data):
    """The time asked for in `data` as a datetime, or None when it is
    missing or not one, which the service answers with a 400."""
    fields = only(data, SCHEDULE_FIELDS)
    value = fields.get('publish_at', fields.get('scheduled_for'))
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


@bp.route('/articles', methods=['GET'])
@token_auth.login_required
def list_articles():
    author = token_auth.current_user()
    status = request.args.get('status')
    if status is not None and status not in service.STATUSES:
        raise ArticleError(400, _l('Unknown status.'))
    page = requested_page()
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    query = sa.select(Article).where(Article.author_id == author.id)
    if status is not None:
        query = query.where(Article.status == status)
    query = query.order_by(Article.updated_at.desc(), Article.id.desc())
    resources = db.paginate(query, page=page, per_page=per_page,
                            error_out=False)
    filters = {'status': status} if status is not None else {}

    def link(number):
        return url_for('api.list_articles', page=number, per_page=per_page,
                       **filters)

    return {
        'items': service.article_dicts(resources.items),
        '_meta': {
            'page': page,
            'per_page': per_page,
            'total_pages': resources.pages,
            'total_items': resources.total
        },
        '_links': {
            'self': link(page),
            'next': link(page + 1) if resources.has_next else None,
            'prev': link(page - 1) if resources.has_prev else None
        }
    }


@bp.route('/articles', methods=['POST'])
@token_auth.login_required
def create_article():
    author = token_auth.current_user()
    fields = only(json_object(), FIELDS)
    article = service.create_article(
        author, title=fields.get('title'), body_md=fields.get('body_md'),
        tags=fields.get('tags'), cover_gif_url=fields.get('cover_gif_url'),
        cta=fields.get('cta'))
    return service.article_dict(article), 201


@bp.route('/articles/<int:id>', methods=['GET'])
@token_auth.login_required
def get_article(id):
    return service.article_dict(own_article(id)[1])


@bp.route('/articles/<int:id>', methods=['PUT', 'PATCH'])
@token_auth.login_required
def update_article(id):
    author, article = own_article(id)
    fields = only(json_object(), EDIT_FIELDS)
    save_changes(author, article, **fields)
    return service.article_dict(article)


@bp.route('/articles/<int:id>', methods=['DELETE'])
@token_auth.login_required
def delete_article(id):
    author, article = own_article(id)
    service.delete_article(author, article)
    return '', 204


@bp.route('/articles/<int:id>/schedule', methods=['POST'])
@token_auth.login_required
def schedule_article(id):
    author, article = own_article(id)
    service.schedule_article(author, article, publish_time(json_object()))
    return service.article_dict(article)


@bp.route('/articles/<int:id>/unschedule', methods=['POST'])
@token_auth.login_required
def unschedule_article(id):
    author, article = own_article(id)
    service.unschedule_article(author, article)
    return service.article_dict(article)


@bp.route('/articles/<int:id>/publish', methods=['POST'])
@token_auth.login_required
def publish_article(id):
    author, article = own_article(id)
    service.publish_article(author, article)
    return service.article_dict(article)


@bp.route('/articles/<int:id>/unpublish', methods=['POST'])
@token_auth.login_required
def unpublish_article(id):
    author, article = own_article(id)
    service.unpublish_article(author, article)
    return service.article_dict(article)


@bp.route('/articles/<int:id>/revisions', methods=['GET'])
@token_auth.login_required
def get_article_revisions(id):
    author, article = own_article(id)
    return {'items': [service.revision_dict(revision) for revision
                      in service.list_revisions(author, article)]}
