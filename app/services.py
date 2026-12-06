from app.moderation import ModerationError


class ServiceError(Exception):
    """The one error every feed and creator service raises.

    `status` is the HTTP status to answer with: 400, 403, 404, 409, 413 or
    429. `message` is lazy-translated, because service code runs without a
    request, so str() it only inside one. Each part subclasses this, and the
    API answers every subclass as {"error": message}.
    """

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class RetryableError(ModerationError):
    """The base of the room, payment, creator, sponsor, analytics, list and
    practice errors, which are ModerationError subclasses like MessagingError
    is.

    `status` is the HTTP status to answer with: 400, 403, 404, 409, 429 or
    503. `message` is lazy-translated, so str() it only inside a request.
    `retry_after` is how many seconds to wait before trying again (the API
    sends it as Retry-After), or None when waiting would not help.
    """

    def __init__(self, status, message, retry_after=None):
        super().__init__(status, message)
        self.retry_after = retry_after
