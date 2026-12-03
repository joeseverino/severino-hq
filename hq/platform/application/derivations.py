"""Derived facts, computed once per change of what they read.

A derivation is a function of the rows of the tables it reads, its arguments
and the clock, declared once with ``@derivation`` and answered from the
projection in progress, then the ``derived`` cache, then by running it. Its
keys, the revisions, the clock, learned reads and asking ahead are
docs/Architecture.md#derived-once-per-change.
"""

import hashlib
import inspect
import logging
import math
import os
import pickle
import re
import sys
import threading
import time as monotonic_time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import partial, wraps
from pathlib import Path
from types import FrameType
from typing import Any

import django
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
lazy from django.apps import apps
lazy from django.core.cache import caches
lazy from django.db import DatabaseError, OperationalError, connection, transaction

lazy from hq.platform.core import revisions
lazy from hq.platform.core.database import holds_write_lock, without_waiting
lazy from hq.platform.core.revisions import CACHE_ALIAS, _uncounted

from .projection import answering, projection_scope, read_once, seeded

logger = logging.getLogger("severino.derivations")


# The clock, as the module holds it. The host's derivations reach it only
# through the functions below, which is what lets a test forbid every other way
# in, ``derivation_testing.frozen`` hold it still, and ``pinned`` hold it for
# one read.
_wall = timezone.now
_localdate = timezone.localdate


def clock() -> datetime:
    """Now, or the moment the block in progress is ``pinned`` at."""

    return _PINNED.get() or _wall()


@contextmanager
def pinned(moment: datetime) -> Iterator[None]:
    """Read the clock at ``moment`` in the block, deriving every answer
    afresh: one kept at another moment says that moment's words, and one
    derived at ``moment`` is kept for no other reader."""

    with _PINNED.set(moment), _UNCACHED.set(True):
        yield


# The longest an answer stands when its computation reads the instant itself,
# through Django's clock (``timezone.now``, ``localtime()``): the finest unit
# HQ words an age in.
UNSEEN = timedelta(minutes=1)
# How many ways of asking one derivation are asked again ahead of a request
# unless it says otherwise, and how long after a request last asked that way.
REMEMBERED = 8
ASKED_WITHIN = 24 * 60 * 60

# Every declared derivation, by name.
DERIVATIONS: dict[str, Derivation] = {}
# How many times each derivation ran its function, and was answered from the
# cache, in this process. Read by the budgets and the bench.
COMPUTED: Counter[str] = Counter()
SERVED: Counter[str] = Counter()


@dataclass
class _Frame:
    """One derivation in progress: what it may read, the instant it reads the
    clock at, and how long it holds."""

    tables: frozenset[str]
    until: datetime | None = None
    undeclared: set[str] = field(default_factory=set)
    # Whether what it reads is learned as it reads, not declared ahead.
    learns: bool = False
    at: datetime = field(default_factory=clock)

    def note(self, execute: Callable, sql: str, params: Any, many: bool, context: dict) -> Any:
        """Record a table read that the derivation did not declare."""

        for table in _TABLES_READ.findall(sql):
            if table not in self.tables and table not in _bookkeeping():
                self.undeclared.add(table)
        return execute(sql, params, many, context)

    def hold_until(self, moment: datetime) -> None:
        if self.until is None or moment < self.until:
            self.until = moment


# The tables a statement reads, as Django and this repository's own SQL quote them.
_TABLES_READ = re.compile(r'(?:FROM|JOIN)\s+"(\w+)"')
# Read by a derivation that never declared them, by derivation name.
UNDECLARED: dict[str, set[str]] = {}


def _bookkeeping() -> frozenset[str]:
    """The cache and revision tables, which every derivation touches."""

    if not _BOOKKEEPING:
        _BOOKKEEPING.append(frozenset(_uncounted()))
    return _BOOKKEEPING[0]


_BOOKKEEPING: list[frozenset[str]] = []
_FRAME: ContextVar[_Frame | None] = ContextVar("hq_derivation_frame", default=None)
_UNCACHED: ContextVar[bool] = ContextVar("hq_derivation_uncached", default=False)
_PINNED: ContextVar[datetime | None] = ContextVar("hq_derivation_pinned", default=None)
_AHEAD: ContextVar[bool] = ContextVar("hq_derivation_ahead", default=False)


# ----- The clock ---------------------------------------------------------------


def holds_until(moment: datetime) -> None:
    """Say the derivation in progress stops being true at ``moment``."""

    frame = _FRAME.get()
    if frame is not None:
        frame.hold_until(moment)


def reached(moment: datetime) -> bool:
    """Whether ``moment`` has come. False now turns true at ``moment``."""

    current = clock()
    if current >= moment:
        return True
    holds_until(moment)
    return False


def passed(moment: datetime) -> bool:
    """Whether ``moment`` is behind us. False now turns true just after it."""

    current = clock()
    if current > moment:
        return True
    holds_until(moment)
    return False


def since(moment: datetime) -> timedelta:
    """How long ago ``moment`` was, for wording as an age.

    An age is written to one unit: minutes inside the hour and no finer than
    hours after it. The wording therefore holds until the next whole minute of
    age, or the next whole hour once it is an hour old. A threshold is asked
    of ``reached`` or ``passed``, never of this.
    """

    current = clock()
    age = current - moment
    unit = timedelta(minutes=1) if abs(age) < timedelta(hours=1) else timedelta(hours=1)
    holds_until(moment + (math.floor(age / unit) + 1) * unit)
    return age


def whole(since: datetime, unit: timedelta) -> int:
    """Whole ``unit``s elapsed since ``since``; negative before it."""

    current = clock()
    count = math.floor((current - since) / unit)
    holds_until(since + (count + 1) * unit)
    return count


def today() -> date:
    """The local day, which holds until the next local midnight."""

    local = timezone.localtime(clock())
    holds_until(_midnight_after(local))
    return local.date()


def this_year() -> int:
    """The local year, which holds until the next local New Year: an answer that
    only asks the year is not derived again every midnight."""

    local = timezone.localtime(clock())
    holds_until(datetime(local.year + 1, 1, 1, tzinfo=timezone.get_current_timezone()))
    return local.year


def _midnight_after(local: datetime) -> datetime:
    following = datetime.combine(local.date() + timedelta(days=1), time.min)
    return timezone.make_aware(following, timezone.get_current_timezone())


# ----- Django's clock, read inside a derivation ----------------------------------
#
# An extension's code is not the host's to hold to the functions above, so
# Django's own clock says what it was asked: read inside a derivation, the day
# (``localdate()``) holds the answer until local midnight and the instant
# (``now()``, ``localtime()``) for one ``UNSEEN``. What a derivation reads
# nowhere else stands until a table it reads is written. Django's own
# machinery (the cache's expiry, a session) reads the clock for itself, never
# for the answer, and is not counted.

_DJANGO = str(Path(django.__file__).parent) + os.sep
_TIMEZONE = timezone.__file__


def _read_for_the_answer() -> bool:
    """Whether the code that read Django's clock is a derivation's own."""

    caller: FrameType | None = sys._getframe(2)
    while caller is not None and caller.f_code.co_filename == _TIMEZONE:
        caller = caller.f_back
    return caller is not None and not caller.f_code.co_filename.startswith(_DJANGO)


def _now() -> datetime:
    """``django.utils.timezone.now``, held to the instant inside a derivation."""

    if _FRAME.get() is None or not _read_for_the_answer():
        return _django_now()
    now = clock()
    local = timezone.localtime(now)
    holds_until(min(local + UNSEEN, _midnight_after(local)))
    return now


def _local_day(value: datetime | None = None, timezone: Any = None) -> date:
    """``django.utils.timezone.localdate``, held to the day inside a derivation."""

    if value is None and timezone is None and _FRAME.get() is not None and _read_for_the_answer():
        return today()
    return _localdate(value, timezone)


_django_now = _wall
timezone.now = _now
timezone.localdate = _local_day


# ----- Declaring and answering -------------------------------------------------


@dataclass(frozen=True, slots=True)
class Derivation:
    name: str
    reads: tuple[str, ...]
    compute: Callable[..., Any]
    vary: Callable[..., Any] | None
    # Whether what the computation reads is learned from the statements it
    # runs: an extension's, whose tables the host cannot name.
    learns: bool = False
    # How many ways a request asked it are asked again ahead of the next one.
    ahead: int = REMEMBERED
    _tables: list[frozenset[str]] = field(default_factory=list, compare=False, repr=False)
    # Tables a computation was seen to read beyond ``reads``: an installed
    # extension's, which the host cannot name. Kept for the life of the process.
    _learned: set[str] = field(default_factory=set, compare=False, repr=False)
    # The function that answers it, as ``@derivation`` returned it.
    _answer: list[Callable[..., Any]] = field(default_factory=list, compare=False, repr=False)

    @property
    def declared(self) -> frozenset[str]:
        """The database tables behind ``reads``, resolved once models load."""

        if not self._tables:
            self._tables.append(frozenset(apps.get_model(label)._meta.db_table for label in self.reads))
        return self._tables[0]

    @property
    def tables(self) -> frozenset[str]:
        """Every table the answer is keyed on: the declared ones and any a
        computation was seen to read."""

        return self.declared | self._learned if self._learned else self.declared

    def reads_table(self, table: str) -> bool:
        """Whether the answer is keyed on ``table``, asked without building the set."""

        return table in self.declared or table in self._learned

    def learn(self, tables: set[str]) -> bool:
        """Key the answer on ``tables`` too; whether any of them is new."""

        new = tables - self.tables
        self._learned.update(new)
        return bool(new)


def derivation[**P, T](
    name: str,
    *,
    reads: tuple[str, ...],
    vary: Callable[..., Any] | None = None,
    learns: bool = False,
    ahead: int = REMEMBERED,
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Declare a function as a derived fact of the tables in ``reads``.

    ``reads`` names every model it queries, directly or through another
    derivation, as ``app_label.Model``; ``vary`` maps the call's arguments to
    what the answer depends on, with a stable ``repr`` (left out, they must be
    plain values). ``learns`` keys it on every table it is seen to read besides;
    ``ahead`` is how many ways of asking are kept current.
    """

    def declare(function: Callable[P, T]) -> Callable[P, T]:
        declared = Derivation(name, tuple(sorted(set(reads))), function, vary, learns, ahead)
        # Checked and claimed in one step, so of two declaring one name at once
        # the second is refused, never left answering with a declaration nobody reads.
        if DERIVATIONS.setdefault(name, declared) is not declared:
            raise ImproperlyConfigured(f"Derivation {name!r} is declared twice.")

        @wraps(function)
        def answer(*args: P.args, **kwargs: P.kwargs) -> T:
            variant = repr(vary(*args, **kwargs) if vary else (args, sorted(kwargs.items())))
            _may_ask(declared)
            value, until = read_once(
                f"derivation:{name}:{variant}",
                lambda: _asked(declared, answer, variant, args, kwargs),
            )
            # Told on every call, the first in a projection or not: whatever
            # asks reads what this reads and stands no longer than it does.
            _tell(declared, until)
            return value

        answer.derivation = declared  # type: ignore[attr-defined]  # a function carries its declaration
        declared._answer.append(answer)
        return answer

    return declare


def table_revisions(tables: frozenset[str] | tuple[str, ...]) -> tuple[int, ...] | None:
    """The revisions of ``tables``, read once per projection; None when not kept."""

    found = read_once("derivation.revisions", revisions.read)
    return None if found is None else found.of(sorted(tables))


def every_revision() -> str | None:
    """One key that moves when any counted table is written; None when not kept.

    For an answer assembled from more tables than it is worth naming: it is
    "unchanged" only while nothing at all was written.
    """

    found = read_once("derivation.revisions", revisions.read)
    if found is None:
        return None
    counts = found.of(sorted(found.counts))
    return None if counts is None else ".".join(map(str, counts))


def _store():
    return caches[CACHE_ALIAS]


def _may_ask(declared: Derivation) -> None:
    """Refuse a derivation that asks another without declaring what it reads.

    One whose reads are learned, not declared, is held to nothing here: what
    the other reads becomes what it reads.
    """

    parent = _FRAME.get()
    if parent is None or parent.learns or declared.declared <= parent.tables:
        return
    missing = ", ".join(sorted(declared.declared - parent.tables))
    raise ImproperlyConfigured(f"A derivation calls {declared.name!r} without declaring what it reads: {missing}.")


def _tell(declared: Derivation, until: datetime | None) -> None:
    """Pass what one derivation reads, and how long it stands, to the one asking."""

    parent = _FRAME.get()
    if parent is None:
        return
    parent.undeclared |= declared.tables - parent.tables
    if until is not None:
        parent.hold_until(until)


def _answer(
    declared: Derivation, variant: str, args: tuple, kwargs: dict
) -> tuple[Any, datetime | None, datetime | None]:
    """The answer, the moment it stops standing, and that moment again when
    the answer is kept to be served (None when it is not)."""

    key = None if _UNCACHED.get() else _key(declared, variant)
    value, until, found = _stored_for_the_page(declared, variant, key)
    if not found and (handed := _awaited(key)) is not None:
        # Another thread derived this very answer and is storing it.
        value, until = handed
        return value, until, None
    if not found:
        with _deriving(key) as derived, _for_a_request():
            value, until, learned = _compute(declared, args, kwargs)
            derived(value, until)
            if learned and key is not None:
                # Stored under a key that moves with what it was seen to read.
                key = _key(declared, variant)
            found = _keep(key, value, until)
    if found and key is not None:
        # What this projection was answered from, for ``standing``.
        read_once("derivation.answered", dict)[key] = until
        return value, until, until
    return value, until, None


@dataclass(slots=True)
class _InFlight:
    """An answer being derived: set once it is derived, before it is stored,
    since storing waits for the write lock and a waiter needs only the answer."""

    done: threading.Event = field(default_factory=threading.Event)
    # The answer and its moment, pickled as the cache would keep them, so no
    # two threads share one object.
    answer: bytes = b""


# The answers being derived right now, by key. A second thread that wants one
# waits for it, so an answer two requests need at once is derived by one of them.
_IN_FLIGHT: dict[str, _InFlight] = {}
_IN_FLIGHT_LOCK = threading.Lock()
# The longest a thread waits for another's answer before deriving its own, in seconds.
WAITS = 5.0


def _awaited(key: str | None) -> tuple[Any, datetime | None] | None:
    """The answer and its moment another thread derives for ``key``, waited
    for; None when none is deriving it, or it failed or took too long.

    Never while this thread holds the write lock: the other thread may need
    it to read what it derives from, and would wait on it.
    """

    if key is None or holds_write_lock():
        return None
    with _IN_FLIGHT_LOCK:
        flight = _IN_FLIGHT.get(key)
    if flight is None or not flight.done.wait(WAITS) or not flight.answer:
        return None
    return pickle.loads(flight.answer)  # noqa: S301 - pickled by this process, as the cache's values are


# Set unless a request is deriving for itself. Two threads deriving at once
# each run at half speed, so the pass waits between two questions for requests
# to finish; a request never waits on the pass, only on a thread deriving the
# very answer it needs (``_awaited``).
_NO_REQUEST = threading.Event()
_NO_REQUEST.set()
# The requests deriving for themselves, each by a token of its own, under _IN_FLIGHT_LOCK.
_REQUESTS: set[object] = set()
# The longest a pass waits between questions for requests to finish, in seconds.
GIVES_WAY = 2.0


@contextmanager
def _for_a_request() -> Iterator[None]:
    """Say a request is deriving for itself, so a pass waits its turn."""

    if _AHEAD.get():
        yield
        return
    request = object()
    with _IN_FLIGHT_LOCK:
        _REQUESTS.add(request)
        _NO_REQUEST.clear()
    try:
        yield
    finally:
        with _IN_FLIGHT_LOCK:
            _REQUESTS.discard(request)
            if not _REQUESTS:
                _NO_REQUEST.set()


@contextmanager
def _deriving(key: str | None) -> Iterator[Callable[[Any, datetime | None], None]]:
    """Say that ``key`` is being derived, until it has been stored or failed;
    what it yields hands the answer to those waiting, as soon as it is derived."""

    flight = _InFlight()
    with _IN_FLIGHT_LOCK:
        mine = key is not None and _IN_FLIGHT.setdefault(key, flight) is flight

    def derived(value: Any, until: datetime | None) -> None:
        if mine:
            try:
                flight.answer = pickle.dumps((value, until))
            except Exception:  # an answer that cannot be pickled is not handed on, nor stored
                logger.debug("A derived answer could not be handed on.", exc_info=True)
            flight.done.set()

    try:
        yield derived
    finally:
        if mine and key is not None:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT.pop(key, None)
            flight.done.set()


def _key(declared: Derivation, variant: str) -> str | None:
    """The cache key for this call at the tables' current revisions."""

    found = table_revisions(declared.tables)
    if found is None:
        return None
    digest = hashlib.sha256(f"{variant}|{found}".encode()).hexdigest()
    return f"{declared.name}:{digest}"


def _stored(key: str | None) -> tuple[Any, datetime | None, bool]:
    if key is None:
        return None, None, False
    try:
        entry = _store().get(key)
    except Exception:  # an unreadable cache is a miss, never an error page
        logger.exception("The derived cache could not be read; deriving instead.")
        return None, None, False
    return _served(key, entry)


def _served(key: str, entry: Any) -> tuple[Any, datetime | None, bool]:
    if entry is None:
        return None, None, False
    value, until = entry
    if until is not None and clock() >= until:
        return None, None, False
    SERVED[key.partition(":")[0]] += 1
    return value, until, True


# ----- A page's stored answers, read in one statement ---------------------------

# Where a request's projection keeps the page it answers (``page_seed``).
_PAGE = "derivation.page"
# The questions each page last asked for itself, by page, the most recently
# asked last, so a page asked again reads their answers in one statement.
_PAGE_ASKS: dict[str, set[tuple[str, str]]] = {}
_PAGE_ASKS_LOCK = threading.Lock()
# How many pages' questions are kept.
PAGES_KEPT = 256


def page_seed(page: str) -> dict[str, str]:
    """A projection seed naming the page a request asks for, by its address
    and the part of it asked for, so its stored answers are read together."""

    return {_PAGE: page}


@dataclass(frozen=True, slots=True)
class _PageRead:
    """The questions a visit to a page asks for itself, and the answers to its
    last visit's questions found stored, read before the first is needed.

    Only what was found is kept: a miss read ahead goes stale as soon as this
    request stores that answer, whichever derivation asked it."""

    asked: set[tuple[str, str]]
    found: dict[str, Any]


def _read_ahead(page: str) -> _PageRead:
    asked: set[tuple[str, str]] = set()
    with _PAGE_ASKS_LOCK:
        last = tuple(_PAGE_ASKS.pop(page, ()))
        _PAGE_ASKS[page] = asked
        while len(_PAGE_ASKS) > PAGES_KEPT:
            _PAGE_ASKS.pop(next(iter(_PAGE_ASKS)))
    keys = frozenset(
        key
        for name, variant in last
        if (declared := DERIVATIONS.get(name)) is not None and (key := _key(declared, variant)) is not None
    )
    try:
        found = _store().get_many(keys) if keys else {}
    except Exception:  # an unreadable cache is a miss, never an error page
        logger.exception("The derived cache could not be read; deriving instead.")
        return _PageRead(asked, {})
    return _PageRead(asked, found)


def _stored_for_the_page(declared: Derivation, variant: str, key: str | None) -> tuple[Any, datetime | None, bool]:
    """What ``_stored`` finds, read with every answer the page asked for
    itself last time when this one is the page's own question."""

    page = read_once(_PAGE, str) if key is not None and _FRAME.get() is None and not _AHEAD.get() else ""
    if not page or key is None:
        return _stored(key)
    read = read_once("derivation.page_read", partial(_read_ahead, page))
    with _PAGE_ASKS_LOCK:
        read.asked.add((declared.name, variant))
    return _served(key, read.found[key]) if key in read.found else _stored(key)


def _compute(declared: Derivation, args: tuple, kwargs: dict) -> tuple[Any, datetime | None, bool]:
    """The value, how long it holds, and whether computing it showed a table
    its key did not yet move with.

    A table read beyond ``reads``, the floor the host states, is learned (an
    extension's, which the host cannot name): whatever made it read one more
    was a change to a table it had read, so the stored answer was sound.
    """

    frame = _Frame(declared.tables, learns=declared.learns)
    # A derivation and every one it asks read the clock at one instant, the
    # outermost's, so a rule set's rules all judge one moment.
    with _FRAME.set(frame), _PINNED.set(_PINNED.get() or frame.at):
        # What a learning computation reads, the clock included, is seen as it
        # runs, so it runs in a projection of its own: a read another part of
        # the request already made is made again here, where it is seen.
        apart = projection_scope(seeded(), apart=True) if declared.learns else nullcontext()
        # Kept for every reader, so derived whole.
        with apart, connection.execute_wrapper(frame.note), answering(None, None):
            value = declared.compute(*args, **kwargs)
    COMPUTED[declared.name] += 1
    learned = declared.learn(frame.undeclared)
    if learned:
        UNDECLARED.setdefault(declared.name, set()).update(frame.undeclared)
        logger.info(
            "Derivation %s also reads %s; its answers are keyed on them from now on.",
            declared.name,
            ", ".join(sorted(frame.undeclared)),
        )
    return value, frame.until, learned


def _keep(key: str | None, value: Any, until: datetime | None) -> bool:
    """Store the value under its key; whether it is there to be served again."""

    if key is None:
        return False
    # Its own moment, read on this module's clock when it is asked for
    # (``_stored``), is when it stops standing; the cache's timeout only
    # bounds how long a key no one asks for again is kept.
    if until is not None and until <= clock():
        return False

    # The pass stores what it asks. A request stores what it derived only if
    # the write lock is free: waiting behind an import would hold the page for
    # an answer it already has, and the pass stores it once the import commits.
    waits = _AHEAD.get()
    try:
        with nullcontext() if waits else without_waiting():
            _store().set(key, (value, until))
    except OperationalError:
        if waits:
            logger.exception("A derived value could not be stored.")
        return False
    except Exception:  # a value that cannot be stored is still the answer
        logger.exception("A derived value could not be stored.")
        return False
    return True


@dataclass(frozen=True, slots=True)
class DerivedKey:
    """What an answer was derived at, and the moment it stops holding."""

    key: str
    until: datetime | None


def standing_key(function: Callable[..., Any], *args: Any) -> str | None:
    """The key this call is answered under now; None when that cannot be known.

    It moves whenever a table the derivation reads is written or the arguments
    it varies by change. None when ``function`` is not a derivation or its
    revisions are not kept: a caller then computes, and never reads silence as
    "unchanged".
    """

    declared = getattr(function, "derivation", None)
    if declared is None:
        return None
    return _key(declared, repr(declared.vary(*args) if declared.vary else (args, [])))


def standing(function: Callable[..., Any], *args: Any) -> DerivedKey | None:
    """The key and the expiry of the answer this projection was just given.

    None unless the call was answered in the projection in progress from a
    stored value, or stored by it.
    """

    key = standing_key(function, *args)
    answered = read_once("derivation.answered", dict)
    if key is None or key not in answered:
        return None
    return DerivedKey(key, answered[key])


# ----- Asking again, ahead of the next request ----------------------------------


@dataclass
class _Ask:
    """One way a request asked a derivation, kept so it can be asked again."""

    answer: Callable[..., Any]
    args: tuple
    kwargs: dict
    # Everything ambient the question was asked in, and what its projection
    # was seeded with: who is reading, how they reached HQ, a demo or not.
    context: Context
    seed: dict[str, Any]
    asked: float
    # The moment the last answer stops standing; None when it names none.
    until: datetime | None = None


# Every remembered question, by derivation and by what it varied on.
_ASKS: dict[str, dict[str, _Ask]] = {}
_ASKS_LOCK = threading.Lock()


def asked_ahead() -> bool:
    """Whether the question in progress is asked on the next request's behalf.

    An input that says whether anybody is using HQ reads this: the request
    being answered ahead is itself that use.
    """

    return _AHEAD.get()


def _asked(
    declared: Derivation, answer: Callable[..., Any], variant: str, args: tuple, kwargs: dict
) -> tuple[Any, datetime | None]:
    """Answer, and remember how a request asked."""

    value, until, kept_until = _answer(declared, variant, args, kwargs)
    if declared.ahead and _FRAME.get() is None and not (_UNCACHED.get() or _AHEAD.get()):
        _remember(declared, variant, answer, args, kwargs, kept_until)
    return value, until


def _remember(
    declared: Derivation,
    variant: str,
    answer: Callable[..., Any],
    args: tuple,
    kwargs: dict,
    until: datetime | None,
) -> None:
    now = monotonic_time.monotonic()
    with _ASKS_LOCK:
        asks = _ASKS.setdefault(declared.name, {})
        asks.pop(variant, None)
        context = copy_context()
        # The projection it was asked in is not kept: it is asked again in one
        # of its own, from the same seed.
        context.run(_FRAME.set, None)
        asks[variant] = _Ask(answer, args, kwargs, context, seeded(), now, until)
        # The most recently asked are kept; ``ahead`` 0 keeps none.
        while len(asks) > declared.ahead:
            asks.pop(next(iter(asks)))


def forget() -> None:
    """Remember no question. For a test, and for a composition that changed."""

    with _ASKS_LOCK:
        _ASKS.clear()
    with _PAGE_ASKS_LOCK:
        _PAGE_ASKS.clear()


def _remembered() -> list[tuple[str, str, _Ask]]:
    """Every question still worth asking again, the stale ones forgotten."""

    horizon = monotonic_time.monotonic() - ASKED_WITHIN
    with _ASKS_LOCK:
        for asks in _ASKS.values():
            for variant in [variant for variant, ask in asks.items() if ask.asked < horizon]:
                del asks[variant]
        return [(name, variant, ask) for name, asks in _ASKS.items() for variant, ask in asks.items()]


def derive_ahead() -> list[str]:
    """Ask again every remembered question whose answer no longer stands; the
    derivations asked.

    One that fails is forgotten and logged: the next request asks it afresh and
    is told what went wrong. Between two questions the pass waits for requests
    that are deriving for themselves, and finds what they stored standing.
    """

    asked: list[str] = []
    for name, variant, ask in _remembered():
        _NO_REQUEST.wait(GIVES_WAY)
        derived, _key = _ask_once(name, variant, ask)
        if derived:
            asked.append(name)
    return asked


def _ask_once(name: str, variant: str, ask: _Ask) -> tuple[bool, str]:
    """One question of the pass; one that fails is forgotten, never raised."""

    try:
        return ask.context.copy().run(_again, ask)
    except Exception:  # one question failing must not stop the rest
        logger.exception("Derivation %s could not be asked again ahead.", name)
        with _ASKS_LOCK:
            _ASKS.get(name, {}).pop(variant, None)
        return False, ""


def _again(ask: _Ask) -> tuple[bool, str]:
    """Ask once more as it was first asked: whether there was anything to
    derive, and the key the answer stands under ("" when none is kept)."""

    declared: Derivation = ask.answer.derivation  # type: ignore[attr-defined]  # set by @derivation
    with _AHEAD.set(True), projection_scope(ask.seed, apart=True):
        variant = repr(
            declared.vary(*ask.args, **ask.kwargs) if declared.vary else (ask.args, sorted(ask.kwargs.items()))
        )
        key = _key(declared, variant)
        if key is None:
            # Nothing is kept while the revisions are not: deriving ahead
            # would store nothing a request could be answered from.
            return False, ""
        if _standing_stored(key):
            if ask.until is not None and ask.until <= clock():
                # Derived since by a request: learn how long that stands.
                ask.until = _stored(key)[1]
            return False, key
        ask.answer(*ask.args, **ask.kwargs)
        kept = _key(declared, variant)
        answered = read_once("derivation.answered", dict)
        if kept is None or kept not in answered:
            raise LookupError(f"The answer of {declared.name} could not be kept.")
        ask.until = answered[kept]
        return True, kept


def derive_after_commit(*namespaces: str) -> None:
    """Once the transaction in progress commits, derive and store every
    derivation named within one of ``namespaces`` that is asked with no
    arguments, so the first request after a write that changes them all (an
    import) finds each one stored.

    Unlike ``derive_ahead`` it needs no request to have asked first, and it runs
    in the writer's own process. One that fails is logged, never raised.
    """

    transaction.on_commit(partial(_derive_every, namespaces))


def _derive_every(namespaces: tuple[str, ...]) -> None:
    with _AHEAD.set(True), projection_scope(apart=True):
        for name, declared in list(DERIVATIONS.items()):
            if not name.startswith(tuple(f"{within}." for within in namespaces)) or not _asked_bare(declared.compute):
                continue
            try:
                declared._answer[0]()
            except Exception:  # one failing must not stop the rest
                logger.exception("Derivation %s could not be derived after a write.", name)


def _asked_bare(function: Callable[..., Any]) -> bool:
    try:
        inspect.signature(function).bind()
    except TypeError:
        return False
    return True


def _standing_stored(key: str) -> bool:
    try:
        return bool(_store().has_key(key))
    except DatabaseError:  # an unreadable cache is a miss
        return False


def asked_of(table: str) -> bool:
    """Whether a remembered question reads ``table``, so a write to it is news."""

    with _ASKS_LOCK:
        asked = [name for name, asks in _ASKS.items() if asks]
    return any((declared := DERIVATIONS.get(name)) is not None and declared.reads_table(table) for name in asked)


@contextmanager
def tables_read() -> Iterator[set[str]]:
    """The tables the block reads, as a learning derivation learns them: each
    statement it runs, and every derivation it asks, answered from the cache
    or not. Filled as the block runs, so a write to none of them leaves what
    it read standing."""

    frame = _Frame(frozenset(), learns=True)
    with _FRAME.set(frame), projection_scope(seeded(), apart=True), connection.execute_wrapper(frame.note):
        yield frame.undeclared


def next_due() -> datetime | None:
    """The earliest moment a remembered answer stops standing; None when none does."""

    moments = [ask.until for _name, _variant, ask in _remembered() if ask.until is not None]
    return min(moments) if moments else None


@contextmanager
def counting() -> Iterator[tuple[Counter[str], Counter[str]]]:
    """What ran and what was served from the cache inside the block."""

    ran: Counter[str] = Counter()
    served: Counter[str] = Counter()
    before_ran, before_served = Counter(COMPUTED), Counter(SERVED)
    try:
        yield ran, served
    finally:
        ran.update(COMPUTED - before_ran)
        served.update(SERVED - before_served)
