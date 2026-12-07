"""API endpoints for the exports of a creator's analytics: ask for one, list
them, and download a ready one with a signed link."""
from flask import abort, request, url_for
from app.analytics import exports
from app.api import bp
from app.api.auth import token_auth
from app.api.moderation import json_object
from app.roles import creator_required


def item_with_link(export, token):
    """An export as JSON, with the link that downloads it while `token` (a
    signed token from the service) is good, else None."""
    link = url_for('api.download_export', id=export.id, token=token) \
        if token else None
    return {**exports.export_item(export), 'download_url': link}


@bp.route('/me/exports', methods=['POST'])
@creator_required
def create_export():
    """Ask for an export from {kind: daily|posts, format: csv|json, from, to}
    with the two dates as YYYY-MM-DD, at most 365 days from the first to the
    last. A creator may ask for 3 a day (UTC): the 4th is a 429 with a
    Retry-After. 201 with the queued export; the job builds it and the
    creator is emailed when it is ready."""
    data = json_object()
    export = exports.request_export(
        token_auth.current_user(), data.get('kind'), data.get('format'),
        data.get('from'), data.get('to'))
    return item_with_link(export, None), 201


@bp.route('/me/exports', methods=['GET'])
@creator_required
def list_exports():
    """The creator's latest exports, newest first. A ready one carries a
    `download_url` with a fresh link, good for 24 hours."""
    return {'items': [
        item_with_link(export, token) for export, token
        in exports.list_exports(token_auth.current_user())]}


@bp.route('/me/exports/<int:id>/download', methods=['GET'])
@token_auth.login_required
def download_export(id):
    """The file of a ready export, for the creator it belongs to and with the
    signed `token` of the link. Every other request is a plain 404: a wrong
    user (an admin too), a bad signature, a link older than 24 hours, an
    export that is not ready or has expired, and an id that is not one."""
    stored = exports.open_download(
        token_auth.current_user(), id, request.args.get('token'))
    if stored is None:
        abort(404)
    return exports.download_response(stored)
