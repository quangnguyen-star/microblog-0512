"""The brand dashboard's figures for one campaign."""
from flask import abort
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import MAX_POST_ID
from app.roles import brand_required
from app.sponsor import campaigns, stats


@bp.route('/brand/campaigns/<int:id>/stats')
@brand_required
def campaign_stats(id):
    """Spend by day, views, clicks, cost per click and the remaining budget
    of one campaign of the signed-in brand. Another brand's campaign is a
    404, like one that does not exist."""
    if not 0 < id <= MAX_POST_ID:
        abort(404)
    campaign = campaigns.get_for_brand(token_auth.current_user(), id)
    return stats.campaign_stats(campaign)
