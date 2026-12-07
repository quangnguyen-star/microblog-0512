"""API endpoints for reporting a list or a collection. A list or collection
the caller may not see is a 404, whatever the reason, and the caller's own is
a 403. A second report while the first is open answers it with a 200."""
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import iso, json_object
from app.lists import reports


def report_json(report):
    return {
        'id': report.id,
        'target_type': report.target_type,
        'target_id': report.target_id,
        'reason': report.reason,
        'note': report.note,
        'status': report.status,
        'created_at': iso(report.created_at),
    }


def file_for(kind, id):
    reporter = token_auth.current_user()
    data = json_object()
    report, created = reports.file_report(
        reporter, kind, id, data.get('reason'), data.get('note'))
    return report_json(report), 201 if created else 200


@bp.route('/lists/<int:id>/report', methods=['POST'])
@token_auth.login_required
def report_list(id):
    return file_for('list', id)


@bp.route('/collections/<int:id>/report', methods=['POST'])
@token_auth.login_required
def report_collection(id):
    return file_for('collection', id)
