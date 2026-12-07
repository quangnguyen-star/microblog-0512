"""API endpoint for the administrators' practice quota: how many practice
rooms a month one user may open. Only an administrator may call it (403 for
anyone else, before the user is looked up, so the answer does not tell which
user ids exist) and it shows no answer text: the quota is a number."""
from flask_babel import lazy_gettext as _l
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import json_object
from app.api.rooms import plain
from app.models import User
from app.practice import PracticeError
from app.practice.quota import set_quota

# Ids beyond the database integer range cannot match a row, and sqlite raises
# on them instead of answering with no rows.
MAX_USER_ID = 2 ** 63 - 1


def require_admin():
    admin = token_auth.current_user()
    if not admin.is_admin:
        raise PracticeError(403, _l('Only an administrator can do that.'))
    return admin


@bp.route('/admin/users/<int:id>/practice-quota', methods=['PUT'])
@token_auth.login_required
def set_practice_quota(id):
    """Set the rooms a month of user `id` from {"limit": n}: a whole number
    from 0 (the door is closed) to 1,000, or null for the default of 3.
    Answers the user's quota as the Practice page shows it."""
    admin = require_admin()
    data = json_object()
    if 'limit' not in data:
        raise PracticeError(400, _l(
            'Send the limit, or null for the default.'))
    user = db.session.get(User, id) if 0 < id <= MAX_USER_ID else None
    if user is None:
        raise PracticeError(404, _l('This user does not exist.'))
    return plain({'user_id': id, **set_quota(admin, user, data['limit'])})
