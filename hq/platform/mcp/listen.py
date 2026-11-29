"""The listen streams an agent holds open (``subscriptions/listen``), and what reaches them.

The SDK's in-memory bus with HQ's brakes in front of it, since the SDK delivers
to every stream alike: a stream records its caller as it opens, and an event
reaches only a caller ``agent_access.refusal`` lets act now; a braked one keeps
its stream and is owed the event. An open stream holds no thread or connection
and ends when its token expires.

A stream may watch resources (``resourceSubscriptions``, each an ``hq://``
address). It hears the tables each change wrote from the hub the pages hear
(``core.live``), reads each resource it watches again as its caller, and is
told ``notifications/resources/updated`` for each whose answer moved.

Security:

- Each resource is read as the stream's caller when it opens, through the read
  ``resources/read`` answers with, so one the caller may not read refuses the
  whole listen with that read's refusal, and nothing is streamed.
- Each change reads it again as the caller, so a resource the caller can no
  longer read is dropped from its stream and never told of again.
- A notification names the address the caller asked for and nothing of the
  answer: the caller reads it through the door, recorded as any read is.
"""

import asyncio
import hashlib
import logging
import threading
from collections.abc import Callable, Coroutine, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from asgiref.sync import sync_to_async
from django.dispatch import receiver
from mcp.server.subscriptions import InMemorySubscriptionBus, ResourceUpdated, ServerEvent, ToolsListChanged
from mcp.shared.exceptions import MCPError
from pydantic import TypeAdapter

from hq.platform.application import agent_access
from hq.platform.application.agent_limits import StreamSlot
from hq.platform.application.agent_registry import STANDING_CHANGED, TOOLS_CHANGED, Aimed
from hq.platform.application.record_errors import HostRefusal
from hq.platform.application.resource_refusals import ResourceError
from hq.platform.application.security import AuthorizationError, Principal
from hq.platform.core import live
from hq.platform.core.outside_requests import connections_of_its_own

from . import resources
from .identity import caller_address, current_principal

logger = logging.getLogger("severino.mcp")

# When the listen stream this request opens must end: its token's expiry, as
# MCPBoundary read it from the token it admitted.
_ends_at: ContextVar[float | None] = ContextVar("hq_mcp_listen_ends_at", default=None)


@contextmanager
def ending_at(moment: float | None) -> Iterator[None]:
    """A listen stream opened in the block ends at ``moment``, on the loop's clock, or with its client for None."""

    with _ends_at.set(moment):
        yield


def ends_at() -> float | None:
    """When this request's listen stream ends, on the loop's clock; None outside the door."""

    return _ends_at.get()


_ANSWER = TypeAdapter(Any)


def digest(uri: str, principal: Principal) -> str:
    """What ``uri`` answers ``principal`` now, hashed: the read ``resources/read`` answers with, or its refusal."""

    found = resources.read(uri, principal)
    return hashlib.sha256(_ANSWER.dump_json(found, by_alias=True, fallback=str)).hexdigest()


def digests(uris: Iterable[str], principal: Principal) -> dict[str, str]:
    """Each of ``uris`` as ``principal`` reads it now, hashed; the first one it may not read raises its refusal."""

    return {uri: digest(uri, principal) for uri in uris}


@dataclass(frozen=True, slots=True)
class Opening:
    """What the stream this request opens watches: its slot, and each resource's answer as it opened."""

    slot: StreamSlot
    watched: dict[str, str]


_opening: ContextVar[Opening | None] = ContextVar("hq_mcp_listen_opening", default=None)


@contextmanager
def opening(slot: StreamSlot, watched: dict[str, str]) -> Iterator[None]:
    """A listen stream opened in the block holds ``slot`` and watches ``watched``."""

    with _opening.set(Opening(slot, watched)):
        yield


def everyone(_principal: Principal) -> bool:
    return True


@dataclass(eq=False, slots=True)
class Stream:
    """One open stream: who opened it, from where, the loop serving it, what
    it is owed, its slot, and each resource it watches with its answer as last read."""

    principal: Principal
    source: str
    loop: asyncio.AbstractEventLoop
    owed: set[ServerEvent] = field(default_factory=set)
    slot: StreamSlot | None = None
    watched: dict[str, str] = field(default_factory=dict)


class Streams:
    """The SDK's in-memory bus, delivering each event only to the streams whose caller may act now."""

    def __init__(self) -> None:
        self._bus = InMemorySubscriptionBus()
        self._lock = threading.Lock()
        self._open: list[Stream] = []
        # The streams the event being published reaches. Set just before the
        # SDK's bus calls its listeners, which it does before its first await,
        # so each publish reads its own.
        self._reaching: frozenset[Stream] = frozenset()

    def subscribe(self, listener: Callable[[ServerEvent], None]) -> Callable[[], None]:
        """Register one stream's ``listener`` for the caller of this request."""

        opened = _opening.get()
        stream = Stream(current_principal(), caller_address(), asyncio.get_running_loop())
        if opened is not None:
            stream.slot, stream.watched = opened.slot, dict(opened.watched)

        def deliver(event: ServerEvent) -> None:
            if stream in self._reaching:
                listener(event)
                if isinstance(event, ResourceUpdated) and stream.slot is not None:
                    stream.slot.changed(event.uri)

        unsubscribe = self._bus.subscribe(deliver)
        with self._lock:
            self._open.append(stream)

        def close() -> None:
            with self._lock:
                if stream in self._open:
                    self._open.remove(stream)
            unsubscribe()

        return close

    def open_streams(self) -> list[Stream]:
        with self._lock:
            return list(self._open)

    async def publish(self, event: ServerEvent, *, aimed: Aimed = everyone) -> None:
        """Deliver ``event`` to each stream on this loop whose caller ``aimed`` admits and the brakes let act."""

        loop = asyncio.get_running_loop()
        await self._deliver(event, [s for s in self.open_streams() if s.loop is loop and aimed(s.principal)])

    async def settle_owed(self) -> None:
        """Deliver each stream on this loop what it was held back, to each caller now let act."""

        loop = asyncio.get_running_loop()
        owing = [stream for stream in self.open_streams() if stream.loop is loop and stream.owed]
        for event in {event for stream in owing for event in stream.owed}:
            await self._deliver(event, [stream for stream in owing if event in stream.owed])

    async def read_again(self) -> None:
        """Read each resource each stream on this loop watches again, as its
        caller, and tell each stream of each whose answer moved."""

        loop = asyncio.get_running_loop()
        watching = [stream for stream in self.open_streams() if stream.loop is loop and stream.watched]
        if not watching:
            return
        moved = await sync_to_async(_moved, thread_sensitive=False)(watching)
        for uri in {uri for uris in moved.values() for uri in uris}:
            await self._deliver(ResourceUpdated(uri), [stream for stream, uris in moved.items() if uri in uris])

    async def _deliver(self, event: ServerEvent, streams: list[Stream]) -> None:
        if not streams:
            return
        refused = await sync_to_async(_refused, thread_sensitive=False)(streams)
        for stream in streams:
            if stream in refused:
                stream.owed.add(event)
            else:
                stream.owed.discard(event)
        self._reaching = frozenset(streams) - refused
        await self._bus.publish(event)

    def soon(self, publish: Callable[[Streams], Coroutine[Any, Any, None]]) -> None:
        """Run ``publish(self)`` on each loop serving a stream, from any thread."""

        for loop in {stream.loop for stream in self.open_streams()}:
            asyncio.run_coroutine_threadsafe(publish(self), loop)


def _refused(streams: list[Stream]) -> frozenset[Stream]:
    """The streams whose caller the brakes refuse now: the question a tool call is asked, unrecorded."""

    with connections_of_its_own():
        return frozenset(stream for stream in streams if agent_access.refusal(stream.principal) is not None)


# What a read refuses with: the caller may not read it, or it is no longer there.
REFUSED = (AuthorizationError, HostRefusal, ResourceError, MCPError)


def _moved(streams: list[Stream]) -> dict[Stream, set[str]]:
    """Each stream's resources whose answer moved since it last read them,
    each read again as its caller; one it may no longer read is dropped."""

    moved: dict[Stream, set[str]] = {}
    with connections_of_its_own():
        for stream in streams:
            for uri, was in list(stream.watched.items()):
                try:
                    now = digest(uri, stream.principal)
                except REFUSED:
                    stream.watched.pop(uri, None)
                    continue
                except Exception:  # the next change reads it again
                    logger.exception("listen.read_again_failed")
                    continue
                if now != was:
                    stream.watched[uri] = now
                    moved.setdefault(stream, set()).add(uri)
    return moved


# The one bus every server in this process publishes to, as every stream it
# serves is in this process's memory.
STREAMS = Streams()


@receiver(TOOLS_CHANGED)
def _tools_changed(*, aimed: Aimed, **_: object) -> None:
    STREAMS.soon(lambda streams: streams.publish(ToolsListChanged(), aimed=aimed))


@receiver(STANDING_CHANGED)
def _standing_changed(**_: object) -> None:
    STREAMS.soon(lambda streams: streams.settle_owed())


def _heard(_tables: frozenset[str]) -> None:
    STREAMS.soon(lambda streams: streams.read_again())


live.HUB.hear(_heard)
