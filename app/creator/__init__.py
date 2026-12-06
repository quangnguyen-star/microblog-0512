from app.services import RetryableError


class CreatorError(RetryableError):
    """The error the creator mode, tier, subscription and tip services
    raise."""
