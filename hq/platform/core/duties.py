"""Work the keeper's turn settles beside the derived answers (``core.ahead``),
declared by the module that owns it.

Here rather than in ``core.ahead`` so the owner imports nothing of the keeper,
whose derived answers read the owner's tables in turn.
"""

import logging
import math
import threading
from collections.abc import Callable
from datetime import datetime
from time import monotonic

from django.utils import timezone

logger = logging.getLogger("severino.ahead")

# How long a duty that failed, or whose moment has come and settled nothing
# (a pass rung for that the controller has yet to answer), waits to be settled
# again when nothing it reads is written, in seconds.
AGAIN = 60.0
# How long past a duty's moment the thread wakes, in seconds, so the moment has come.
LATE_BY = 1.0


class Duty:
    """``settle`` does what is due now and names the next moment it may come
    due with time alone (None for none). A turn calls it when a table
    ``reads`` names was written, that moment came, or it was asked for."""

    def __init__(self, reads: Callable[[], frozenset[str]], settle: Callable[[], datetime | None]) -> None:
        self._reads = reads
        self._settle = settle
        self._asked = threading.Event()
        # Ends the keeper's wait while a keeper settles this duty.
        self.wakes: Callable[[], None] | None = None
        # When, on the monotonic clock, it is next settled with nothing written.
        self.at = -math.inf

    def ask(self) -> bool:
        """Have the keeper settle it off the caller's thread; False where no
        keeper does (a management command, a test), so the caller settles it."""

        if (wakes := self.wakes) is None:
            return False
        self._asked.set()
        wakes()
        return True

    @property
    def asked(self) -> bool:
        return self._asked.is_set()

    def settle(self, changed: set[str]) -> None:
        if not (self.asked or monotonic() >= self.at or not self._reads().isdisjoint(changed)):
            return
        self._asked.clear()
        self.at = monotonic() + AGAIN
        try:
            moment = self._settle()
        except Exception:  # settled again after AGAIN, and the answers are kept meanwhile
            logger.exception("ahead.duty_failed")
            return
        if moment is None:
            self.at = math.inf
        elif (left := (moment - timezone.now()).total_seconds()) > 0:
            self.at = monotonic() + left + LATE_BY
