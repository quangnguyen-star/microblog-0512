from werkzeug.http import HTTP_STATUS_CODES
from werkzeug.exceptions import HTTPException
from app.api import bp
from app.moderation import ModerationError
from app.services import ServiceError


def error_response(status_code, message=None):
    payload = {'error': HTTP_STATUS_CODES.get(status_code, 'Unknown error')}
    if message:
        payload['message'] = message
    return payload, status_code


def bad_request(message):
    return error_response(400, message)


@bp.errorhandler(HTTPException)
def handle_exception(e):
    return error_response(e.code)


@bp.errorhandler(ModerationError)
def handle_moderation_error(e):
    return error_response(e.status, str(e.message))


@bp.errorhandler(ServiceError)
def handle_service_error(e):
    return {'error': str(e.message)}, e.status
