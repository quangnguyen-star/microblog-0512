"""Route that serves the image attached to a direct message."""
from flask import Response, abort
from flask_login import current_user, login_required
from app.main import bp
from app.messaging import MessagingError
from app.messaging.images import load_image_for


@bp.route('/messages/image/<int:message_id>')
@login_required
def message_image(message_id):
    try:
        data, mime = load_image_for(current_user, message_id)
    except MessagingError as error:
        abort(error.status)
    response = Response(data, mimetype=mime)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response
