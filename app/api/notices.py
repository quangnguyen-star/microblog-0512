"""API endpoints for a user's notices."""
import sqlalchemy as sa
from flask import request
from app.api import bp
from app.api.auth import token_auth
from app.models import Notice
from app.pagination import requested_page


@bp.route('/notifications', methods=['GET'])
@token_auth.login_required
def get_notifications():
    user = token_auth.current_user()
    page = requested_page()
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    query = sa.select(Notice).where(Notice.user_id == user.id).order_by(
        Notice.created_at.desc(), Notice.id.desc())
    return Notice.to_collection_dict(query, page, per_page,
                                     'api.get_notifications')
