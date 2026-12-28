"""Who derives an answer that no longer stands, and what a request is served
meanwhile (docs/Architecture.md, Asked again when the change lands).

One thread at a time derives a given answer, and any other wanting it waits
for it (single flight). The keeper's pass gives way to requests in flight. A
request whose stored answer was outdated by writes the keeper has in hand,
none of them its reader's own, is served that answer while the pass refreshes
it, and the page is told once it has (``live.HUB.told``).

What a request derived, waited for another thread to derive, and was served
while refreshed, is named in its ``Server-Timing`` (``timed``).
"""

import pickle
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from typing import Any

lazy from django.db import connection

# ----- One thread derives an answer ---------------------------------------------


@dataclass(slots=True)
class _InFlight:
    """An answer being derived: set once it is derived, before it is stored,
    since storing waits for the write lock and a waiter needs only the answer."""

    done: threading.Event = field(default_factory=threading.Event)
    # The answer pickled as the cache keeps it, so no two threads share one
    # object, and its moment; None until it is derived, or where it cannot be.
    answer: tuple[bytes, datetime | None] | None = None


# The answers being derived right now, by key. A second thread that wants one
# waits for it, so an answer two requests need at once is derived by one of them.
_IN_FLIGHT: dict[Hashable, _InFlight] = {}
_IN_FLIGHT_LOCK = threading.Lock()
# Whether the block is deriving one, which a request may be waiting for.
_DERIVING: ContextVar[bool] = ContextVar("hq_deriving", default=False)
# The longest a thread waits for another's answer before deriving its own, in seconds.
WAITS = 5.0


def awaited(key: Hashable | None, name: str) -> tuple[Any, datetime | None] | None:
    """The answer and its moment another thread derives for ``key``, waited
    for and timed as ``awaited``; None when none is deriving it, or it failed
    or took too long. Never asked while this thread holds the write lock: the
    other thread may need it to read what it derives from, and would wait on it.
    """

    if key is None:
        return None
    with _IN_FLIGHT_LOCK:
        flight = _IN_FLIGHT.get(key)
    if flight is None:
        return None
    began = monotonic()
    done = flight.done.wait(WAITS)
    note("awaited", name, (monotonic() - began) * 1000)
    if not done or flight.answer is None:
        return None
    value, until = flight.answer
    return pickle.loads(value), until  # noqa: S301 - pickled by this process, as the cache's values are


@contextmanager
def deriving(key: Hashable | None) -> Iterator[Callable[[bytes | None, datetime | None], None]]:
    """Say that ``key`` is being derived, until it has been stored or failed;
    what it yields hands the pickled answer to those waiting, as soon as it is derived."""

    flight = _InFlight()
    with _IN_FLIGHT_LOCK:
        mine = key is not None and _IN_FLIGHT.setdefault(key, flight) is flight

    def derived(value: bytes | None, until: datetime | None) -> None:
        if mine:
            flight.answer = (value, until) if value is not None else None
            flight.done.set()

    try:
        with _DERIVING.set(True):
            yield derived
    finally:
        if mine and key is not None:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT.pop(key, None)
            flight.done.set()


# ----- The pass gives way to requests -------------------------------------------

# The requests in flight, each by a token of its own: one HQ's middleware answers,
# until its answer is made and never while its body streams, and one through any
# other door (MCP, the bridge) while it derives. Two threads at work each run at
# half speed, so the pass waits between two questions for requests to finish. It
# holds no answer then, so a request that waits on one the pass derives
# (``awaited``) never waits on a pass waiting on it. Their end, or the keeper
# asked meanwhile (``stop_giving_way``), ends the pass's wait.
_REQUESTS: set[object] = set()
_GIVE_WAY = threading.Condition()
_CUT_SHORT = threading.Event()
# The longest a pass waits before each question for requests to finish, in
# seconds: past it the pass asks beside them.
GIVES_WAY = 2.0


def give_way() -> bool:
    """Wait for the requests in flight now to finish, at most ``GIVES_WAY``, or
    until the keeper is asked meanwhile; whether they did. One that comes
    after is not waited for, so traffic without a gap holds no pass."""

    with _GIVE_WAY:
        now = set(_REQUESTS)
        _GIVE_WAY.wait_for(lambda: now.isdisjoint(_REQUESTS) or _CUT_SHORT.is_set(), GIVES_WAY)
        finished = now.isdisjoint(_REQUESTS)
    _CUT_SHORT.clear()
    return finished


def stop_giving_way() -> None:
    """End the pass's wait for requests, so what the keeper was asked is
    settled before the next question."""

    _CUT_SHORT.set()
    with _GIVE_WAY:
        _GIVE_WAY.notify_all()


@contextmanager
def for_a_request(*, ahead: bool = False) -> Iterator[None]:
    """Say a request is in flight, so a pass waits its turn; nothing when the
    pass is what derives (``ahead``), or a visit no reader made (``behind_requests``)."""

    if ahead or _BEHIND.get():
        yield
        return
    request = object()
    with _GIVE_WAY:
        _REQUESTS.add(request)
    try:
        yield
    finally:
        with _GIVE_WAY:
            _REQUESTS.discard(request)
            _GIVE_WAY.notify_all()


# Whether the block's visit to a page answers no reader.
_BEHIND: ContextVar[bool] = ContextVar("hq_behind_requests", default=False)


def behind() -> bool:
    """Whether the request in progress is a visit of HQ's own (``behind_requests``), which its log line says."""

    return _BEHIND.get()


@contextmanager
def behind_requests() -> Iterator[None]:
    """Visit a page behind every reader's request: before each statement the
    visit sends, it waits for those in flight.

    A statement lets go of the interpreter, and a request beside a visit that
    computes gets it back only a switch interval later, so one that sends a
    hundred waits as many times. The visit goes on while it derives or is in a
    transaction, which a request may be waiting for, and once a wait was cut
    short or ``GIVES_WAY`` has passed since it began, so a request held by
    anything else of its (a process cache's lock) is held no longer than that."""

    until = monotonic() + GIVES_WAY

    def behind(execute: Callable[..., Any], *statement: Any) -> Any:
        nonlocal until
        if monotonic() < until and not _DERIVING.get() and not connection.in_atomic_block and not give_way():
            until = 0.0
        return execute(*statement)

    with _BEHIND.set(True), connection.execute_wrapper(behind):
        yield


# ----- Served while the keeper refreshes it --------------------------------------
#
# Every snapshot of the database is ordered, and every counted write moves one
# table's revision up, so the sum of the revisions (``Revisions.total``) orders
# snapshots: an answer stamped with a total at least another's was read from
# that snapshot or a later one.


@dataclass(slots=True)
class _Keeping:
    """What the keeper has in hand, as it last said."""

    # Whether its thread is running now; None where no keeper runs.
    alive: Callable[[], bool] | None = None
    # The total its last finished pass read: every remembered question it
    # asked again stands at that snapshot. None before its first pass ends.
    settled: int | None = None
    # The total its first pass read: an answer stamped before it predates
    # what this process knows of anybody's writes.
    since: int | None = None
    # When its pass in progress last moved on (woke, or began a question), on
    # the monotonic clock; None while it waits for a write.
    moved: float | None = None
    # When a request first found it waiting while a change it has not read
    # had landed; None once it moves.
    behind: float | None = None
    # How long a pass may go without moving on before it is taken as stuck.
    stalls: float = 0.0


_KEEPING = _Keeping()
_KEEPING_LOCK = threading.Lock()

# Each reader's newest own write, as the total its commit left, by who and
# through which door (``derivations.reader``). The fewest kept: one forgotten raises
# ``_FLOOR`` to its total, so a reader never finds an answer older than a write
# of theirs forgotten.
_WROTE: OrderedDict[tuple[str, str], int] = OrderedDict()
_FLOOR = [0]
WRITERS_KEPT = 1024


def kept_by(alive: Callable[[], bool] | None, *, settles: float = 0.0) -> None:
    """The keeper starts (``alive`` says whether its thread still runs) or stops (None).

    ``settles`` is the longest it waits for writes to settle before a pass. A
    pass moves on at least that often, plus the longest it gives way to
    requests between two questions, plus one question as long as a thread
    waits for another's answer before deriving its own: past that it is
    stuck, and requests derive, so a stuck keeper never holds a page to an
    old answer."""

    with _KEEPING_LOCK:
        _KEEPING.alive, _KEEPING.settled, _KEEPING.since = alive, None, None
        _KEEPING.moved = _KEEPING.behind = None
        _KEEPING.stalls = settles + GIVES_WAY + WAITS


def moved_on() -> None:
    """The keeper's pass woke for a change, or began a question."""

    with _KEEPING_LOCK:
        _KEEPING.moved, _KEEPING.behind = monotonic(), None


def settled(total: int) -> None:
    """A pass that read ``total`` asked again every remembered question."""

    with _KEEPING_LOCK:
        _KEEPING.settled = total
        _KEEPING.moved = _KEEPING.behind = None
        if _KEEPING.since is None:
            _KEEPING.since = total


def wrote(reader: tuple[str, str], total: int) -> None:
    """``reader`` committed a write, after which the revisions summed to
    ``total``: no answer older than it is served to them while refreshed."""

    with _KEEPING_LOCK:
        _WROTE[reader] = max(_WROTE.pop(reader, 0), total)
        while len(_WROTE) > WRITERS_KEPT:
            _FLOOR[0] = max(_FLOOR[0], _WROTE.popitem(last=False)[1])


def refreshing(*, stored: int, current: int, remembered: bool, reader: Callable[[], tuple[str, str] | None]) -> bool:
    """Whether an answer stamped ``stored`` may be served to a request that
    read ``current``, while the keeper refreshes it.

    Only while the keeper runs, its first pass ended, and it asks the question
    again (``remembered``) or has already: either the answer is from this
    request's snapshot or later, or the keeper has not yet ended a pass past
    ``current``. Never one older than the reader's own last write, nor than
    the keeper's start, which knows nobody's writes before it.
    """

    with _KEEPING_LOCK:
        alive, last, since = _KEEPING.alive, _KEEPING.settled, _KEEPING.since
        floor = _FLOOR[0]
        moving = stored >= current or _moving(monotonic())
    if alive is None or last is None or since is None or not remembered or stored < max(since, floor):
        return False
    if stored < current and last >= current:
        # The pass has been past this snapshot and left no answer for it.
        return False
    if not moving or not alive():
        return False
    who = reader()
    if who is None:
        return False
    with _KEEPING_LOCK:
        own = _WROTE.get(who, 0)
    return stored >= own


def _moving(now: float) -> bool:
    """Whether the keeper moved on within ``stalls``: in a pass, since it last
    did; waiting, since a request first found a change it had not read."""

    if _KEEPING.moved is not None:
        return now - _KEEPING.moved <= _KEEPING.stalls
    if _KEEPING.behind is None:
        _KEEPING.behind = now
    return now - _KEEPING.behind <= _KEEPING.stalls


# ----- What a request derived, for its Server-Timing ----------------------------

_TIMED: ContextVar[list[tuple[str, str, float | None]] | None] = ContextVar("hq_derived_timed", default=None)


@contextmanager
def timed() -> Iterator[list[tuple[str, str, float | None]]]:
    """Collect what the block derives (``ran``), waits for another thread to
    derive (``awaited``) and is served while refreshed (``refreshing``): each
    by kind, derivation and milliseconds."""

    found: list[tuple[str, str, float | None]] = []
    with _TIMED.set(found):
        yield found


def note(kind: str, name: str, milliseconds: float | None = None) -> None:
    if (found := _TIMED.get()) is not None:
        found.append((kind, name, milliseconds))


def untimed(context: Any) -> None:
    """Leave a context kept for later out of the request it was copied from."""

    context.run(_TIMED.set, None)
