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
