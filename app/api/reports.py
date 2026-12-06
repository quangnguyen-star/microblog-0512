"""API endpoints for reporting a post."""
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import get_post_or_404
from app.api.moderation import iso, json_object
from app.moderation import ModerationError
from app.moderation.appeals import file_appeal
from app.moderation.reports import report_post


@bp.route('/posts/<int:id>/report', methods=['POST'])
@token_auth.login_required
def create_report(id):
    reporter = token_auth.current_user()
    data = json_object()
    post = get_post_or_404(id)
    report = report_post(reporter, post, data.get('reason'),
                         data.get('note'))
    return {
        'id': report.id,
        'post_id': report.post_id,
        'reason': report.reason,
        'note': report.note,
        'status': report.status,
        'created_at': iso(report.created_at)
    }, 201


@bp.route('/posts/<int:id>/appeal', methods=['POST'])
@token_auth.login_required
def create_appeal(id):
    author = token_auth.current_user()
    data = json_object()
    note = data.get('note')
    if note is not None and not isinstance(note, str):
        raise ModerationError(400, 'the note must be text')
    post = get_post_or_404(id)
    appeal = file_appeal(author, post, note)
    return {
        'id': appeal.id,
        'post_id': appeal.post_id,
        'status': appeal.status,
        'created_at': iso(appeal.created_at)
    }, 201
