"""API endpoints for content plans: ask for a plan, read the plans of the
token's user, and keep an idea of a plan as a draft article.

The planner service owns the rules and raises ArticleError, which the API
answers as {"error": message} with the error's status.
"""
from flask import abort, request
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import MAX_POST_ID
from app.articles import ArticleError, planner, service
from app.creator.helper import seconds_until_reset


def retry_after_headers(error):
    """The Retry-After of a plan refused for today's quota (a 429): the
    seconds until the UTC day rolls over. No headers for any other refusal."""
    if error.status != 429:
        return {}
    return {'Retry-After': str(seconds_until_reset('day'))}


def plan_or_404(plan_id):
    """The plan of the token's user. Anyone else's is a 404, as one that
    does not exist is."""
    if not 0 < plan_id <= MAX_POST_ID:
        abort(404)
    return planner.get_plan(token_auth.current_user(), plan_id)


@bp.route('/content-plans')
@token_auth.login_required
def list_content_plans():
    plans = planner.list_plans(token_auth.current_user())
    return {'items': [planner.plan_dict(plan) for plan in plans]}


@bp.route('/content-plans', methods=['POST'])
@token_auth.login_required
def create_content_plan():
    """Ask Gemini for 4 to 8 ideas for `brief`. It answers in 30 to 50
    seconds, so a client waits longer than that; a 503 says the planner is
    off or failed, a 429 that the user has asked for 5 plans today, and its
    Retry-After is the seconds until the UTC day rolls over."""
    data = request.get_json(silent=True)
    brief = data.get('brief') if isinstance(data, dict) else None
    try:
        plan = planner.make_plan(token_auth.current_user(), brief)
    except ArticleError as error:
        headers = retry_after_headers(error)
        if not headers:
            raise
        return {'error': str(error.message)}, error.status, headers
    return planner.plan_dict(plan), 201, {}


@bp.route('/content-plans/<int:id>')
@token_auth.login_required
def get_content_plan(id):
    return planner.plan_dict(plan_or_404(id))


@bp.route('/content-plans/<int:id>/ideas/<int:n>/keep', methods=['POST'])
@token_auth.login_required
def keep_content_plan_idea(id, n):
    """Turn idea `n` into a draft article. The body may carry `edits`, an
    object of idea fields to change first. Answers the draft and the plan as
    it is now."""
    plan = plan_or_404(id)
    data = request.get_json(silent=True)
    edits = data.get('edits') if isinstance(data, dict) else None
    article = planner.keep_idea(token_auth.current_user(), plan, n, edits)
    return {'article': service.article_dict(article),
            'plan': planner.plan_dict(plan)}, 201
