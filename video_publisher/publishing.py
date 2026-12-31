"""What every platform publisher raises, so a desk treats a refusal and an unknown result the same way."""
from video_publisher.errors import Refused


class PublishError(Refused):
    """The platform did not post. The message carries no token and no response body. `status` is the HTTP status."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class PublishUnknown(PublishError):
    """The publish request was sent but its result is unknown; it may have posted. Never retried automatically."""
