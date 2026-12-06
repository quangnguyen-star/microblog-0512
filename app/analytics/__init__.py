from app.services import RetryableError


class AnalyticsError(RetryableError):
    """The error the creator analytics services raise."""
