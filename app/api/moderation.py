"""API endpoints for the moderator queue and decisions."""
import math
from datetime import timezone
import sqlalchemy as sa
from flask import abort, request, url_for
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import MAX_POST_ID, get_post_or_404
from app.models import Appeal, Report
from app.moderation import ModerationError
from app.moderation.appeals import decide_appeal, reviewable_appeals
from app.moderation.decisions import check_can_decide, decide_reports
from app.moderation.reports import queue_rows
from app.moderation.scores import score_for_post, score_view
from app.pagination import requested_page


def iso(moment):
    """A naive-UTC database datetime as a tz-aware isoformat string."""
    return moment.replace(tzinfo=timezone.utc).isoformat()


def json_object():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ModerationError(400, 'the body must be a JSON object')
    return data


def require_moderator():
    user = token_auth.current_user()
    if not user.can_moderate():
        raise ModerationError(403, 'only moderators can use this endpoint')
    return user


def get_appeal_or_404(appeal_id):
    if not 0 < appeal_id <= MAX_POST_ID:
        abort(404)
    return db.get_or_404(Appeal, appeal_id)


def collection_dict(items, serialize, endpoint, **link_args):
    """The items/_meta/_links shape of to_collection_dict, paged by hand over
    a Python list. `link_args` are repeated in every link."""
    page = requested_page()
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    total = len(items)
    pages = math.ceil(total / per_page)
    start = (page - 1) * per_page
    return {
        'items': [serialize(item) for item in items[start:start + per_page]],
        '_meta': {
            'page': page,
            'per_page': per_page,
            'total_pages': pages,
            'total_items': total
        },
        '_links': {
            'self': url_for(endpoint, page=page, per_page=per_page,
                            **link_args),
            'next': url_for(endpoint, page=page + 1, per_page=per_page,
                            **link_args) if page < pages else None,
            'prev': url_for(endpoint, page=page - 1, per_page=per_page,
                            **link_args) if page > 1 else None
        }
    }


def queue_item(row):
    return {
        'post_id': row.post.id,
        'body': row.post.body,
        'author': {'id': row.author.id, 'username': row.author.username},
        'moderation_status': row.post.moderation_status,
        'report_count': row.count,
        'reasons': dict(row.reasons),
        'oldest_report_at': iso(row.oldest_report_at),
        'age_hours': row.age_hours,
        'overdue': row.overdue,
        'escalated': row.escalated,
        'ai': row.ai
    }


def appeal_item(appeal):
    decision = appeal.removal_decision
    return {
        'id': appeal.id,
        'post_id': appeal.post_id,
        'body': appeal.post.body,
        'note': appeal.note,
        'created_at': iso(appeal.created_at),
        'removal_reason': decision.reason if decision else None,
        'removal_note': decision.note if decision else None
    }


@bp.route('/moderation/queue', methods=['GET'])
@token_auth.login_required
def get_moderation_queue():
    sort = request.args.get('sort', 'age')
    rows = queue_rows(token_auth.current_user(), sort)
    link_args = {} if sort == 'age' else {'sort': sort}
    return collection_dict(rows, queue_item, 'api.get_moderation_queue',
                           **link_args)


@bp.route('/moderation/scores/<int:post_id>', methods=['GET'])
@token_auth.login_required
def get_moderation_score(post_id):
    moderator = require_moderator()
    post = get_post_or_404(post_id)
    check_can_decide(moderator, post)
    return {'post_id': post.id, **score_view(score_for_post(post.id))}


@bp.route('/moderation/posts/<int:id>/decision', methods=['POST'])
@token_auth.login_required
def decide_post_reports(id):
    moderator = require_moderator()
    data = json_object()
    post = get_post_or_404(id)
    decision = decide_reports(moderator, post, data.get('action'),
                              data.get('reason'), data.get('note'))
    closed = db.session.scalar(
        sa.select(sa.func.count()).select_from(Report).where(
            Report.decision_id == decision.id))
    return {
        'post_id': post.id,
        'action': decision.action,
        'post_status': post.moderation_status,
        'reports_closed': closed
    }


@bp.route('/moderation/appeals', methods=['GET'])
@token_auth.login_required
def get_moderation_appeals():
    moderator = require_moderator()
    return collection_dict(reviewable_appeals(moderator), appeal_item,
                           'api.get_moderation_appeals')


@bp.route('/moderation/appeals/<int:id>/decision', methods=['POST'])
@token_auth.login_required
def decide_moderation_appeal(id):
    moderator = require_moderator()
    data = json_object()
    appeal = get_appeal_or_404(id)
    decide_appeal(moderator, appeal, data.get('outcome'))
    return {
        'id': appeal.id,
        'status': appeal.status,
        'post_status': appeal.post.moderation_status
    }
