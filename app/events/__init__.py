from app.moderation import utcnow


class EventError(Exception):
    """The one error every event service raises and every route maps.

    `status` is the HTTP status to answer with: 400, 403, 404 or 409.
    """

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def effective_status(event, now=None):
    """The status an event has right now.

    A published event is ended once its end has passed. A draft or a cancelled
    event never becomes ended by the clock.
    """
    if event.status == 'published' and (now or utcnow()) >= event.ends_at:
        return 'ended'
    return event.status
