from app.services import RetryableError


class ListError(RetryableError):
    """The error the list and collection services raise."""
