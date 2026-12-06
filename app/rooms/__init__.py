from app.services import RetryableError


class RoomError(RetryableError):
    """The error the audio room services raise."""
