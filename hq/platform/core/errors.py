"""Errors shared across layers."""

from datetime import datetime


class UpstreamUnavailable(RuntimeError):
    """A service outside HQ could not be reached or is not configured.

    Every such error derives from this, so code that reads from any source can
    degrade on one class instead of knowing each upstream's own.
    ``retry_at`` is when the service said to ask again, where it said.
    """

    def __init__(self, *said: object, retry_at: datetime | None = None) -> None:
        super().__init__(*said)
        self.retry_at = retry_at
