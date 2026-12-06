from app.services import ServiceError


class FeedError(ServiceError):
    """The error the tag, like, mute and feed services raise."""
