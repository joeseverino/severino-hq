"""The listen streams an agent holds open (``subscriptions/listen``), and what reaches them.

The SDK's in-memory bus with HQ's brakes in front of it, since the SDK delivers
to every stream alike: a stream records its caller as it opens, and an event
reaches only a caller ``agent_access.refusal`` lets act now; a braked one keeps
its stream and is owed the event. An open stream holds no thread or connection
and ends when its token expires.

A stream may watch up to ``WATCHES_AT_MOST`` resources
(``resourceSubscriptions``, each an ``hq://`` address). Each reading keeps the
tables its read read (``derivations.tables_read``). The stream hears the tables
each change wrote from the hub the pages hear (``core.live``), reads again as
its caller only each resource that read one of them, and is told
``notifications/resources/updated`` for each whose answer moved. Moved
is decided with each age in it read as the moment it counts from
(``moments.Age``, ``moments.Reworded``), so words that follow the clock alone
("5 minutes ago") are no change, whichever sentence says it. The spec leaves bounding this to the server: an update is a hint the client
answers with ``resources/read``, so one per change is enough, and a filter is
params like any other, refused with ``-32602`` when HQ will not take it.

Security:

- One agent's work is bounded inside the limits its calls meet: at most
  ``SEVERINO_AGENT_STREAMS_AT_ONCE`` streams of ``WATCHES_AT_MOST`` resources,
  each read again only when a table its read read was written, and each such
  read spending one of its agent's calls. A read its rate holds back waits for
  the rate, counted as a refused call is. A loop runs one pass at a time, and a
  change heard while one runs is read by that pass before it ends.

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
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from string.templatelib import Template
from typing import Annotated, Any

from asgiref.sync import sync_to_async
from django.dispatch import receiver
from mcp import types
from mcp.server.subscriptions import InMemorySubscriptionBus, ResourceUpdated, ServerEvent, ToolsListChanged
from mcp.shared.exceptions import MCPError
from pydantic import ConfigDict, Field, TypeAdapter

from hq.platform.application import agent_access, agent_admission, derivations
from hq.platform.application.agent_limits import StreamSlot
from hq.platform.application.agent_registry import STANDING_CHANGED, TOOLS_CHANGED, Aimed
from hq.platform.application.labels import Listed
from hq.platform.application.moments import Age, Reworded
from hq.platform.application.record_errors import HostRefusal
from hq.platform.application.security import Principal
from hq.platform.core import live
from hq.platform.core.answering import ANSWERING
from hq.platform.core.outside_requests import connections_of_its_own

from . import resources
from .identity import caller_address, current_principal

logger = logging.getLogger("severino.mcp")

# The most resources one stream watches: a change that moves every one is read
# again inside its agent's burst of calls (SEVERINO_AGENT_CALL_BURST).
WATCHES_AT_MOST = 16


class Watching(types.SubscriptionFilter):
    """What a stream asks to hear, as HQ takes it: a list of resources past
    ``WATCHES_AT_MOST`` is refused as invalid params, before anything is read."""

    model_config = ConfigDict(frozen=True)

    # The spec's list, as the SDK types it; the model is frozen, so it is never reassigned.
    resource_subscriptions: Annotated[list[str], Field(max_length=WATCHES_AT_MOST)] | None = None


class Listening(types.SubscriptionsListenRequestParams):
    """A ``subscriptions/listen`` request's params, its filter held to ``Watching``."""

    notifications: Watching


# When the listen stream this request opens must end: its token's expiry, as
# MCPBoundary read it from the token it admitted.
_ends_at: ContextVar[float | None] = ContextVar("hq_mcp_listen_ends_at", default=None)


@contextmanager
def ending_at(moment: float | None) -> Iterator[None]:
    """A listen stream opened in the block ends at ``moment``, on the loop's clock, or with its client for None."""

    with _ends_at.set(moment):
        yield


def ends_at() -> float | None:
    """When this request's listen stream ends, on the loop's clock: at once
    where this process answers no more; None outside the door."""

    return 0 if ANSWERING.ended else _ends_at.get()


_ANSWER = TypeAdapter(Any)


@dataclass(frozen=True, slots=True)
class Reading:
    """What one resource answered its stream's caller, hashed, and the tables
    that read read: a write to none of them leaves it standing."""

    said: str
    reads: frozenset[str]


def reading(uri: str, principal: Principal) -> Reading:
    """What ``uri`` answers ``principal`` now: the read ``resources/read``
    answers with, or its refusal."""

    with derivations.tables_read() as tables:
        found = _ANSWER.dump_json(_steady(resources.read(uri, principal)), by_alias=True, fallback=str)
    return Reading(hashlib.sha256(found).hexdigest(), frozenset(tables))


def _steady(value: Any) -> Any:
    """``value`` with each age as the moment it counts from, so the clock alone moves no hash."""

    if isinstance(value, Age):
        return (value.form, value.at.isoformat())
    if isinstance(value, Reworded):
        return (value.words.__qualname__, _steady(value.args))
    if isinstance(value, Template):
        return (value.strings, _steady(value.values))
    if isinstance(value, Listed):
        return _steady(tuple(value))
    if isinstance(value, Mapping):
        return {key: _steady(each) for key, each in value.items()}
    if isinstance(value, list | tuple):
        return [_steady(each) for each in value]
    return value


def readings(uris: Iterable[str], principal: Principal) -> dict[str, Reading]:
    """Each of ``uris`` as ``principal`` reads it now; the first one it may not read raises its refusal."""

    return {uri: reading(uri, principal) for uri in uris}


@dataclass(frozen=True, slots=True)
class Opening:
    """What the stream this request opens watches: its slot, and each resource's reading as it opened."""

    slot: StreamSlot
    watched: dict[str, Reading]


_opening: ContextVar[Opening | None] = ContextVar("hq_mcp_listen_opening", default=None)


@contextmanager
def opening(slot: StreamSlot, watched: dict[str, Reading]) -> Iterator[None]:
    """A listen stream opened in the block holds ``slot`` and watches ``watched``."""

    with _opening.set(Opening(slot, watched)):
        yield


def everyone(_principal: Principal) -> bool:
    return True


@dataclass(eq=False, slots=True)
class Stream:
    """One open stream: who opened it, from where, the loop serving it, what
    it is owed, its slot, each resource it watches with its reading as last
    read, and those a write to a table they read owes a read."""

    principal: Principal
    source: str
    loop: asyncio.AbstractEventLoop
    owed: set[ServerEvent] = field(default_factory=set)
    slot: StreamSlot | None = None
    watched: dict[str, Reading] = field(default_factory=dict)
    due: set[str] = field(default_factory=set)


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
        # The loops with a pass under way. Each is touched only from its own
        # loop, so a pass's last look at what is due and its leaving are one step.
        self._passing: set[asyncio.AbstractEventLoop] = set()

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

    def heard(self, written: frozenset[str]) -> None:
        """Owe each stream a read of each resource it watches that read one of
        the tables ``written``, and start a pass on each loop serving one."""

        loops = set()
        with self._lock:
            for stream in self._open:
                due = {uri for uri, was in stream.watched.items() if was.reads & written}
                if due:
                    stream.due |= due
                    loops.add(stream.loop)
        for loop in loops:
            asyncio.run_coroutine_threadsafe(self.read_again(), loop)

    async def read_again(self) -> None:
        """Read each resource due on this loop's streams again, as its caller,
        and tell each stream of each whose answer moved: one pass at a time,
        which reads what came due while it ran before it ends."""

        loop = asyncio.get_running_loop()
        if loop in self._passing:
            return
        self._passing.add(loop)
        try:
            while True:
                with self._lock:
                    due = {stream: stream.due for stream in self._open if stream.loop is loop and stream.due}
                    for stream in due:
                        stream.due = set()
                if not due:
                    return
                moved, held = await sync_to_async(self._moved, thread_sensitive=False)(due)
                for stream, (wait, uris) in held.items():
                    loop.call_later(wait, self._owe, stream, uris)
                for uri in {uri for uris in moved.values() for uri in uris}:
                    await self._deliver(ResourceUpdated(uri), [stream for stream, uris in moved.items() if uri in uris])
        finally:
            self._passing.discard(loop)

    def _owe(self, stream: Stream, uris: set[str]) -> None:
        """Owe ``stream`` a read of ``uris`` its rate held back, now it may spend again."""

        with self._lock:
            if stream not in self._open:
                return
            stream.due |= uris & stream.watched.keys()
        asyncio.run_coroutine_threadsafe(self.read_again(), stream.loop)

    def _moved(self, due: dict[Stream, set[str]]) -> tuple[dict[Stream, set[str]], dict[Stream, tuple[int, set[str]]]]:
        """Each stream's due resources whose answer moved, each read again as
        its caller for one of its calls; one it may no longer read is dropped,
        and those its rate holds back, with how long until it may spend again."""

        moved: dict[Stream, set[str]] = {}
        held: dict[Stream, tuple[int, set[str]]] = {}
        with connections_of_its_own():
            for stream, uris in due.items():
                ordered = sorted(uris)
                for at, uri in enumerate(ordered):
                    limited = agent_admission.spend(stream.principal, source=stream.source)
                    if limited is not None:
                        held[stream] = (limited.retry_after or 0, set(ordered[at:]))
                        break
                    if self._read(stream, uri):
                        moved.setdefault(stream, set()).add(uri)
        return moved, held

    def _read(self, stream: Stream, uri: str) -> bool:
        """``uri`` read again as ``stream``'s caller and kept as its last reading; whether its answer moved."""

        with self._lock:
            was = stream.watched.get(uri)
        if was is None:
            return False
        try:
            now = reading(uri, stream.principal)
            moved = now.said != was.said
        except REFUSED:
            with self._lock:
                stream.watched.pop(uri, None)
            return False
        except Exception:  # the next write to what it reads reads it again
            logger.exception("listen.read_again_failed")
            return False
        with self._lock:
            if uri not in stream.watched:
                return False
            stream.watched[uri] = now
        return moved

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
REFUSED = (HostRefusal, MCPError)


# The one bus every server in this process publishes to, as every stream it
# serves is in this process's memory.
STREAMS = Streams()


@receiver(TOOLS_CHANGED)
def _tools_changed(*, aimed: Aimed, **_: object) -> None:
    STREAMS.soon(lambda streams: streams.publish(ToolsListChanged(), aimed=aimed))


@receiver(STANDING_CHANGED)
def _standing_changed(**_: object) -> None:
    STREAMS.soon(lambda streams: streams.settle_owed())


live.HUB.hear(STREAMS.heard)
