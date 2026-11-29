"""How much one agent may ask of HQ: calls at once, a call rate, and listen streams open at once.

Held in this process's memory, which every request sees because HQ serves from
one process (``hq.config.serve``). The rate is a generic cell rate
algorithm bucket, one time per agent: pyrate-limiter keeps a timestamp per call
and a thread, and django-ratelimit needs a shared cache and a Django request.
"""

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import TracebackType

from django.conf import settings
from django.utils import timezone

from .moments import Span
from .refusal_codes import Code
from .refusal_status import Refusal

# A stream frees when its client lets it go or its token expires, so a client
# past its streams is told to wait longer than for a call.
STREAM_RETRY_AFTER = 60


@dataclass(frozen=True, slots=True)
class Limited:
    """A call refused for how much its agent asks: a code a client keys on, a
    sentence for it, and the whole seconds after which asking again can succeed."""

    code: Code
    reason: str
    retry_after: int

    @property
    def refusal(self) -> Refusal:
        """What every door answers, the wait with it."""

        return Refusal(self.code, self.reason, retry_after=self.retry_after)


class Slot:
    """One call at once, or one open stream, held for a ``with`` block and given back once, however the block ends."""

    def __init__(self, limits: Limits, actor: str) -> None:
        self._limits = limits
        self.actor = actor
        self._held = True

    def __enter__(self) -> Slot:
        return self

    def __exit__(self, *_: type[BaseException] | BaseException | TracebackType | None) -> None:
        self._limits.release(self)

    def given_back(self) -> bool:
        """Whether this is the first time it is given back, which marks it given back."""

        held, self._held = self._held, False
        return held


class StreamSlot(Slot):
    """One open listen stream: the resources it watches, and when each last changed."""

    def __init__(self, limits: Limits, actor: str, watching: tuple[str, ...] = ()) -> None:
        super().__init__(limits, actor)
        self.watching = watching
        self.opened_at = timezone.now()
        self._changed: dict[str, datetime] = {}

    def changed(self, resource: str) -> None:
        """``resource`` changed, and its stream was told."""

        self._changed[resource] = timezone.now()

    def last_changed(self, resource: str) -> datetime | None:
        return self._changed.get(resource)


class Limits:
    """The counts and rates of the agents calling now."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._full_again: dict[str, float] = {}
        self._running: dict[str, int] = {}
        self._listening: dict[str, list[StreamSlot]] = {}
        self._overall = 0

    def take(self, actor: str) -> Limited | None:
        """Spend one of ``actor``'s calls, or the refusal when it has none left."""

        spacing = 60 / settings.SEVERINO_AGENT_CALLS_PER_MINUTE
        depth = spacing * settings.SEVERINO_AGENT_CALL_BURST
        now = self._clock()
        with self._lock:
            full_again = max(self._full_again.get(actor, now), now) + spacing
            wait = full_again - now - depth
            if wait > 0:
                return Limited(Code.RATE_LIMITED, _rate_reason(wait), math.ceil(wait))
            self._full_again[actor] = full_again
            self._forget_recovered(now)
        return None

    def occupy(self, actor: str) -> Slot | Limited:
        """One of ``actor``'s calls at once, or the refusal when it, or every agent together, has them all."""

        with self._lock:
            if self._overall >= settings.SEVERINO_AGENT_CALLS_AT_ONCE_OVERALL:
                return Limited(
                    Code.TOO_MANY_CALLS, "HQ is answering all the agent calls it takes at once. Retry shortly.", 1
                )
            running = self._running.get(actor, 0)
            if running >= settings.SEVERINO_AGENT_CALLS_AT_ONCE:
                return Limited(
                    Code.TOO_MANY_CALLS, f"This agent already has {running} calls in flight. Retry when one answers.", 1
                )
            self._running[actor] = running + 1
            self._overall += 1
        return Slot(self, actor)

    def listen(self, actor: str, watching: tuple[str, ...] = ()) -> StreamSlot | Limited:
        """One of ``actor``'s listen streams, watching the resources ``watching``
        names, or the refusal when it has them all open.

        A stream is not a call: it waits on events for as long as its token
        lasts and holds no thread, so it takes none of the calls at once.
        """

        with self._lock:
            listening = self._listening.setdefault(actor, [])
            if len(listening) >= settings.SEVERINO_AGENT_STREAMS_AT_ONCE:
                if not listening:
                    del self._listening[actor]
                return Limited(
                    Code.TOO_MANY_CALLS,
                    f"This agent already has {len(listening)} listen streams open. Retry when one closes.",
                    STREAM_RETRY_AFTER,
                )
            slot = StreamSlot(self, actor, watching)
            listening.append(slot)
        return slot

    def listening(self, actor: str) -> int:
        """How many listen streams ``actor`` has open now."""

        return len(self.streams(actor))

    def streams(self, actor: str) -> tuple[StreamSlot, ...]:
        """The listen streams ``actor`` has open now, oldest first."""

        with self._lock:
            return tuple(self._listening.get(actor, ()))

    def release(self, slot: Slot) -> None:
        with self._lock:
            if not slot.given_back():
                return
            if isinstance(slot, StreamSlot):
                streams = self._listening[slot.actor]
                streams.remove(slot)
                if not streams:
                    del self._listening[slot.actor]
                return
            self._overall -= 1
            left = self._running.pop(slot.actor) - 1
            if left:
                self._running[slot.actor] = left

    def held(self) -> int:
        """How many agents this holds anything for: none once no agent is calling, listening or recovering."""

        with self._lock:
            self._forget_recovered(self._clock())
            return len(self._full_again.keys() | self._running.keys() | self._listening.keys())

    def _forget_recovered(self, now: float) -> None:
        # A bucket full again is the same as none, so it is not kept.
        for actor in [actor for actor, at in self._full_again.items() if at <= now]:
            del self._full_again[actor]


def _rate_reason(wait: float) -> str:
    return (
        f"This agent is calling faster than {settings.SEVERINO_AGENT_CALLS_PER_MINUTE} calls a minute. "
        f"Retry in {Span(timedelta(seconds=math.ceil(wait)))}."
    )


_LIMITS = Limits()


def limits() -> Limits:
    """The one set every request in this process shares, which the test runner renews for each test."""

    return _LIMITS
