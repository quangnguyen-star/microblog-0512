"""API endpoints for the digest settings and the admin figures of a week."""
from flask import abort, request
from flask_babel import lazy_gettext as _l
from app.api import bp
from app.api.auth import token_auth
from app.digest import DigestError
from app.digest.preferences import digest_settings, update_digest_settings
from app.digest.report import requested_week, week_report


@bp.route('/me/digest')
@token_auth.login_required
def get_digest_settings():
    return digest_settings(token_auth.current_user())


@bp.route('/me/digest', methods=['PUT'])
@token_auth.login_required
def put_digest_settings():
    """Set whether the digest is on (`enabled`), the ISO weekday it comes on
    (`day`, 1 to 7) and the time zone (`timezone`, a name pytz knows). A key
    left out stays as it is; one that is wrong refuses them all, and so does
    a key that is not one of the three, or none at all."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise DigestError(400, _l(
            'Send a JSON object with enabled, day and timezone.'))
    return update_digest_settings(token_auth.current_user(), data)


@bp.route('/admin/digest')
@token_auth.login_required
def admin_digest():
    """The stored figures of an ISO week (`week`, this week when left out or
    blank): sent, opened, clicked, clicks, unsubscribes, summaries dropped and
    failed, failed and skipped digests, and the click-through of each post
    link position and of the For you link."""
    if not token_auth.current_user().is_admin:
        abort(403)
    return week_report(requested_week(request.args))
