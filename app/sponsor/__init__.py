from app.services import RetryableError


class SponsorError(RetryableError):
    """The error the brand, campaign and sponsored post services raise."""
