from datetime import datetime, timezone


class ModerationError(Exception):
    """The one error every moderation service raises and every route maps.

    `status` is the HTTP status to answer with: 400, 403, 404 or 409.
    """

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)
