from flask import abort
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import get_post_or_404


def set_post_hidden(id, hidden):
    if not token_auth.current_user().is_admin:
        abort(403)
    post = get_post_or_404(id)
    post.hidden = hidden
    db.session.commit()
    return {'id': post.id, 'hidden': post.hidden}


@bp.route('/posts/<int:id>/hide', methods=['POST'])
@token_auth.login_required
def hide_post(id):
    return set_post_hidden(id, True)


@bp.route('/posts/<int:id>/unhide', methods=['POST'])
@token_auth.login_required
def unhide_post(id):
    return set_post_hidden(id, False)
