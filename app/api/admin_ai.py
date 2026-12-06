"""API endpoints for the AI rubric and for re-scoring past decisions."""
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import iso, json_object
from app.moderation import ModerationError
from app.moderation.rescore import (
    control_rescore, get_batch, rescore_status, start_rescore)
from app.moderation.rubric import current_rubric, publish_rubric, \
    rubric_history
from app.moderation.rules import CRITERIA


def require_admin():
    user = token_auth.current_user()
    if not user.is_admin:
        raise ModerationError(403, 'only admins can use this endpoint')
    return user


def normalized(criteria):
    """The texts with line breaks as one character, as the web form does, so
    text saved unchanged from the page is not published as a new version."""
    if not isinstance(criteria, dict):
        return criteria
    return {name: text.replace('\r\n', '\n')
            if isinstance(text, str) else text
            for name, text in criteria.items()}


def rubric_dict(rubric):
    return {
        'version': rubric.id,
        'created_at': iso(rubric.created_at),
        'criteria': {name: rubric.criteria[name] for name in CRITERIA},
        'history': [
            {
                'version': version.id,
                'created_at': iso(version.created_at),
                'created_by': version.created_by.username
                if version.created_by else None
            } for version in rubric_history()
        ]
    }


@bp.route('/admin/rubric', methods=['GET'])
@token_auth.login_required
def get_rubric():
    require_admin()
    return rubric_dict(current_rubric())


@bp.route('/admin/rubric', methods=['PUT'])
@token_auth.login_required
def put_rubric():
    admin = require_admin()
    data = json_object()
    criteria = normalized(data.get('criteria'))
    rubric, created = publish_rubric(admin, criteria)
    return rubric_dict(rubric), 201 if created else 200


@bp.route('/admin/rescore', methods=['POST'])
@token_auth.login_required
def start_rescore_batch():
    admin = require_admin()
    data = json_object()
    batch = start_rescore(admin, data.get('limit'))
    return rescore_status(batch), 201


@bp.route('/admin/rescore/<int:batch_id>', methods=['GET'])
@token_auth.login_required
def get_rescore_batch(batch_id):
    require_admin()
    return rescore_status(get_batch(batch_id))


@bp.route('/admin/rescore/<int:batch_id>', methods=['POST'])
@token_auth.login_required
def control_rescore_batch(batch_id):
    admin = require_admin()
    data = json_object()
    batch = get_batch(batch_id)
    return rescore_status(
        control_rescore(admin, batch, data.get('action')))
