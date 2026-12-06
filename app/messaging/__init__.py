from app.moderation import ModerationError


class MessagingError(ModerationError):
    """The one error every messaging service raises and every route maps.

    `status` is the HTTP status to answer with: 400, 403, 404, 409, 413 or
    429. `message` is lazy-translated, because service code runs without a
    request. `retry_after` is how many seconds to wait before trying again,
    or None when waiting would not help.
    """

    def __init__(self, status, message, retry_after=None):
        super().__init__(status, message)
        self.retry_after = retry_after
