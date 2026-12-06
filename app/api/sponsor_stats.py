"""Routes answer a JSON 501 until their card fills them in."""
from flask import abort
from app.api import bp
from app.api.bookmarks import MAX_POST_ID


@bp.route('/brand/campaigns/<int:id>/stats')
def campaign_stats(id):
    if not 0 < id <= MAX_POST_ID:
        abort(404)
    abort(501)
