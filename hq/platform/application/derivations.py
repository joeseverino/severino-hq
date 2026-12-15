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
import pickle
import re
import threading
import time as monotonic_time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from functools import partial, wraps
from operator import attrgetter
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
lazy from django.core.cache import caches
lazy from django.core.cache.backends.base import DEFAULT_TIMEOUT
lazy from django.db import DatabaseError, OperationalError, connection, transaction

lazy from hq.platform.core import revisions
lazy from hq.platform.core.database import holds_write_lock, reads_before_writing, without_waiting
lazy from hq.platform.core.duties import tables
lazy from hq.platform.core.lapses import Lapse
lazy from hq.platform.core.revisions import CACHE_ALIAS, _uncounted

from .answer_clock import FRAME, Frame, reached
from .projection import answering, projection_scope, read_once, seeded

logger = logging.getLogger("severino.derivations")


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


# The tables a statement reads, as Django and this repository's own SQL quote them.
_TABLES_READ = re.compile(r'(?:FROM|JOIN)\s+"(\w+)"')
# Tables the block in progress reads as written with what its derivation
# reads (``written_with``).
_WRITTEN_WITH: ContextVar[frozenset[str]] = ContextVar("hq_derivation_written_with", default=frozenset())


def _bookkeeping() -> frozenset[str]:
    """The cache and revision tables, which every derivation touches."""

    if not _BOOKKEEPING:
        _BOOKKEEPING.append(frozenset(_uncounted()))
    return _BOOKKEEPING[0]


_BOOKKEEPING: list[frozenset[str]] = []


def _host_tables() -> frozenset[str]:
    """Every table a host model owns, which the host can name in a read set."""

    if not _HOST_TABLES:
        models = apps.get_models(include_auto_created=True)
        _HOST_TABLES.append(frozenset(each._meta.db_table for each in models if each.__module__.startswith("hq.")))
    return _HOST_TABLES[0]


_HOST_TABLES: list[frozenset[str]] = []


def _note(frame: Frame, execute: Callable, sql: str, params: Any, many: bool, context: dict) -> Any:
    """Record a table read that the derivation in ``frame`` did not declare,
    refused where reads are strict when it is the host's and the derivation
    does not learn what it reads.

    A derivation it asks reads in a frame of its own, and tells it what that
    one reads (``_tell``), so its statements are that frame's alone."""

    if FRAME.get() is not frame or frame.given_up():
        return execute(sql, params, many, context)
    for table in _TABLES_READ.findall(sql):
        if table not in frame.tables and table not in _bookkeeping() and table not in _WRITTEN_WITH.get():
            if not frame.learns and settings.SEVERINO_STRICT_READS and table in _host_tables():
                # A table the host could have named: its read set is wrong.
                raise _refused(ImproperlyConfigured(f"Derivation {frame.name!r} reads {table} without declaring it."))
            frame.undeclared.add(table)
    return execute(sql, params, many, context)


@contextmanager
def written_with(table: str, records: frozenset[str]) -> Iterator[None]:
    """Read ``table`` in the block as a function of the rows of ``records``:
    each of its rows the block reads is written in the transaction that
    writes a row of ``records``, and changes after only with a table the
    derivation in progress reads, so its answer moves with them. That
    derivation declares ``records``; one whose reads are learned learns them."""

    frame = FRAME.get()
    if frame is not None and not records <= frame.tables:
        if not frame.learns:
            missing = ", ".join(sorted(records - frame.tables))
            raise _refused(ImproperlyConfigured(f"A derivation reads {table} with {missing} without declaring it."))
        frame.undeclared |= records - frame.tables
    with _WRITTEN_WITH.set(_WRITTEN_WITH.get() | {table}):
        yield


_UNCACHED: ContextVar[bool] = ContextVar("hq_derivation_uncached", default=False)
_AHEAD: ContextVar[bool] = ContextVar("hq_derivation_ahead", default=False)


def as_of(lapse: Lapse, rows: Any) -> datetime:
    """The instant, which holds the derivation in progress until the first of
    ``rows`` lapses under ``lapse``: what an answer that filters by the lapse
    at the instant reads the clock through."""

    now = timezone.now()
    if (lapses := lapse.next(rows, now)) is not None:
        reached(lapses)
    return now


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
    # The derivations its ``reads`` name, whose answers key it in place of their tables.
    named: tuple[Derivation, ...] = ()
    # Whether a reader may be keyed on its answer, which is then a value made to be compared.
    compared: bool = False
    _tables: list[frozenset[str]] = field(default_factory=list, compare=False, repr=False)
    # Tables a computation was seen to read beyond ``reads``: an installed
    # extension's, which the host cannot name. Kept for the life of the process.
    _learned: set[str] = field(default_factory=set, compare=False, repr=False)
    # Compared derivations a learning computation was seen to ask.
    _learned_answers: set[Derivation] = field(default_factory=set, compare=False, repr=False)
    # The function that answers it, as ``@derivation`` returned it.
    _answer: list[Callable[..., Any]] = field(default_factory=list, compare=False, repr=False)

    @property
    def declared(self) -> frozenset[str]:
        """The database tables behind ``reads``, resolved once models load."""

        if not self._tables:
            self._tables.append(tables(self.reads))
        return self._tables[0]

    @property
    def tables(self) -> frozenset[str]:
        """Every table the answer is keyed on: the declared ones and any a
        computation was seen to read."""

        return self.declared | self._learned if self._learned else self.declared

    @property
    def answers(self) -> tuple[Derivation, ...]:
        """The derivations whose answers key this one, by name."""

        return tuple(sorted({*self.named, *self._learned_answers}, key=attrgetter("name")))

    def reads_table(self, table: str) -> bool:
        """Whether a write to ``table`` may move the answer, asked without building the set."""

        return table in self.declared or table in self._learned or any(each.reads_table(table) for each in self.answers)

    def learn(self, tables: set[str], answers: set[Derivation]) -> bool:
        """Key the answer on ``tables`` and ``answers`` too; whether any of them is new."""

        new, asked = tables - self.tables, answers - set(self.answers)
        self._learned.update(new)
        self._learned_answers.update(asked)
        return bool(new or asked)


def derivation[**P, T](
    name: str,
    *,
    reads: tuple[str | Callable[..., Any], ...],
    vary: Callable[..., Any] | None = None,
    learns: bool = False,
    ahead: int = REMEMBERED,
    compared: bool = False,
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Declare a function as a derived fact of the tables in ``reads``.

    ``reads`` names every model it queries, directly or through another
    derivation, as ``app_label.Model``, or a ``compared`` derivation, whose
    answer keys it in place of the tables that one reads; ``vary`` maps the
    call's arguments to what the answer depends on, with a stable ``repr``
    (left out, they must be plain values). ``learns`` keys it on every table it
    is seen to read besides; ``ahead`` is how many ways of asking are kept
    current. ``compared`` lets a reader name it, and holds its answer to a
    frozen dataclass or tuple of plain values (``_comparable``).
    """

    named = tuple(sorted((_named(each) for each in reads if not isinstance(each, str)), key=attrgetter("name")))

    def declare(function: Callable[P, T]) -> Callable[P, T]:
        tables = tuple(sorted({each for each in reads if isinstance(each, str)}))
        declared = Derivation(name, tables, function, vary, learns, ahead, named, compared)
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


def _named(answer: Callable[..., Any]) -> Derivation:
    """The derivation a read set names by its answering function, refused
    unless it was declared ``compared``: a reader keyed on anything else
    could be keyed on a value that never compares equal twice."""

    declared = getattr(answer, "derivation", None)
    if not isinstance(declared, Derivation) or not declared.compared or not _asked_bare(declared.compute):
        raise ImproperlyConfigured(f"{answer!r} is named in a read set but is no compared derivation asked bare.")
    return declared


# What a compared answer may hold: values whose ``repr`` is the same in every
# process for equal values, unlike a set's, a dict's order or an object's address.
_PLAIN = (type(None), bool, int, float, str, bytes, datetime, date, timedelta, Enum)


def _comparable(value: Any) -> bool:
    if isinstance(value, _PLAIN):
        return True
    if isinstance(value, tuple):
        return all(_comparable(each) for each in value)
    if is_dataclass(value) and not isinstance(value, type) and value.__dataclass_params__.frozen:  # type: ignore[attr-defined]  # every dataclass carries its parameters
        return all(_comparable(getattr(value, each.name)) for each in fields(value))
    return False


def _compared(declared: Derivation) -> str:
    """The answer of ``declared`` as it keys a reader."""

    return repr(declared._answer[0]())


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

    parent = FRAME.get()
    if parent is None or parent.learns or declared.name in parent.answers:
        return
    if declared.declared <= parent.tables and {each.name for each in declared.answers} <= parent.answers:
        return
    missing = ", ".join(
        sorted({*(declared.declared - parent.tables), *({each.name for each in declared.answers} - parent.answers)})
    )
    raise _refused(
        ImproperlyConfigured(f"A derivation calls {declared.name!r} without declaring what it reads: {missing}.")
    )


def _refused(misdeclared: Exception) -> Exception:
    """The refusal of the derivation in progress for reading what it did not declare.

    A misdeclaration is the host's defect, so it fails every derivation up to
    the one first asked, whatever catches it on its way out (a source that
    stands in for what it could not read): the frame keeps it, and
    ``_computing`` raises it again as the frame ends, its traceback still
    naming the read.
    """

    if (frame := FRAME.get()) is not None and frame.refused is None:
        frame.refused = misdeclared
    return misdeclared


@contextmanager
def _computing(frame: Frame) -> Iterator[None]:
    """Run the block as the derivation in ``frame``, failed by any refusal made in it."""

    try:
        with FRAME.set(frame):
            yield
    finally:
        if frame.refused is not None:
            raise _refused(frame.refused)


def _tell(declared: Derivation, until: datetime | None) -> None:
    """Pass what one derivation reads, and how long it stands, to the one asking."""

    parent = FRAME.get()
    if parent is None or declared.name in parent.answers:
        # One whose answer keys the one asking moves its key, never its moment.
        return
    if declared.compared and parent.learns:
        parent.unanswered.add(declared)
        return
    parent.undeclared |= declared.tables - parent.tables
    parent.unanswered |= {each for each in declared.answers if each.name not in parent.answers}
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
        # Another thread derived this very answer and stores it under ``key``.
        value, until = handed
        found = True
    if not found:
        with _deriving(key) as derived, _for_a_request():
            value, until, learned = _compute(declared, args, kwargs)
            derived(value, until)
            if learned and key is not None:
                # Stored under a key that moves with what it was seen to read.
                key = _key(declared, variant)
            found = _keep(key, value, until)
    if found and key is not None:
        # What this projection was answered from, for asking ahead (``_again``).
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
# How much sooner than its moment a stored answer expires, in seconds: well
# above the float error of the timestamp Django stamps an expiry from.
_STEP = 0.001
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


# The requests deriving for themselves, each by a token of its own. Two threads
# deriving at once each run at half speed, so the pass waits between two
# questions for requests to finish; a request never waits on the pass, only on
# a thread deriving the very answer it needs (``_awaited``). Their end, or the
# keeper asked meanwhile (``stop_giving_way``), ends the pass's wait.
_REQUESTS: set[object] = set()
_GIVE_WAY = threading.Condition()
_CUT_SHORT = threading.Event()
# The longest a pass waits between questions for requests to finish, in seconds.
GIVES_WAY = 2.0


def give_way() -> bool:
    """Wait for the requests deriving to finish, at most ``GIVES_WAY``, or
    until the keeper is asked meanwhile; whether none is deriving now."""

    with _GIVE_WAY:
        _GIVE_WAY.wait_for(lambda: not _REQUESTS or _CUT_SHORT.is_set(), GIVES_WAY)
        none = not _REQUESTS
    _CUT_SHORT.clear()
    return none


def stop_giving_way() -> None:
    """End the pass's wait for requests, so what the keeper was asked is
    settled before the next question."""

    _CUT_SHORT.set()
    with _GIVE_WAY:
        _GIVE_WAY.notify_all()


@contextmanager
def _for_a_request() -> Iterator[None]:
    """Say a request is deriving for itself, so a pass waits its turn."""

    if _AHEAD.get():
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
            if not _REQUESTS:
                _GIVE_WAY.notify_all()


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


def _answered(declared: Derivation) -> tuple[str, ...]:
    """The answers that key ``declared``, as they key it."""

    return tuple(_compared(each) for each in declared.answers)


def _key(declared: Derivation, variant: str, answered: tuple[str, ...] | None = None) -> str | None:
    """The cache key for this call at the tables' current revisions, and the
    current answers it is keyed on unless ``answered`` holds them."""

    found = table_revisions(declared.tables)
    if found is None:
        return None
    if answered is None:
        answered = _answered(declared)
    digest = hashlib.sha256(f"{variant}|{found}|{answered}".encode()).hexdigest()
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
    # Kept with the moment it stops standing, so a derivation answered from it
    # stands no longer; Django's cache refuses it once that moment comes.
    value, until = entry
    SERVED[key.partition(":")[0]] += 1
    return value, until, True


# ----- A page's stored answers, read in one statement ---------------------------

# Where a request's projection keeps the page it answers (``page_seed``).
_PAGE = "derivation.page"
# The questions each page last asked for itself, by page, the most recently
# asked last, so a page asked again reads their answers in one statement: each
# by its name, its variant and, for one keyed on other answers, those answers
# as they were, since reading them again would take a statement first.
_PAGE_ASKS: dict[str, set[tuple[str, str, tuple[str, ...]]]] = {}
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

    asked: set[tuple[str, str, tuple[str, ...]]]
    found: dict[str, Any]


def _read_ahead(page: str) -> _PageRead:
    asked: set[tuple[str, str, tuple[str, ...]]] = set()
    with _PAGE_ASKS_LOCK:
        last = tuple(_PAGE_ASKS.pop(page, ()))
        _PAGE_ASKS[page] = asked
        while len(_PAGE_ASKS) > PAGES_KEPT:
            _PAGE_ASKS.pop(next(iter(_PAGE_ASKS)))
    keys = frozenset(
        key
        for name, variant, answered in last
        if (declared := DERIVATIONS.get(name)) is not None and (key := _key(declared, variant, answered)) is not None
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

    page = read_once(_PAGE, str) if key is not None and FRAME.get() is None and not _AHEAD.get() else ""
    if not page or key is None:
        return _stored(key)
    read = read_once("derivation.page_read", partial(_read_ahead, page))
    with _PAGE_ASKS_LOCK:
        read.asked.add((declared.name, variant, _answered(declared)))
    return _served(key, read.found[key]) if key in read.found else _stored(key)


def _compute(declared: Derivation, args: tuple, kwargs: dict) -> tuple[Any, datetime | None, bool]:
    """The value, how long it holds, and whether computing it showed a table
    its key did not yet move with.

    A table read beyond ``reads``, the floor the host states, is learned (an
    extension's, which the host cannot name): whatever made it read one more
    was a change to a table it had read, so the stored answer was sound.
    """

    answers = frozenset(each.name for each in declared.answers)
    frame = Frame(declared.tables, learns=declared.learns, answers=answers, name=declared.name)
    with _computing(frame):
        # What a learning computation reads, the clock included, is seen as it
        # runs, so it runs in a projection of its own: a read another part of
        # the request already made is made again here, where it is seen.
        apart = projection_scope(seeded(), apart=True) if declared.learns else nullcontext()
        # Kept for every reader, so derived whole.
        with apart, connection.execute_wrapper(partial(_note, frame)), answering(None, None):
            value = declared.compute(*args, **kwargs)
    if declared.compared and not _comparable(value):
        raise ImproperlyConfigured(f"Derivation {declared.name!r} is compared but answered {type(value).__name__}.")
    COMPUTED[declared.name] += 1
    learned = declared.learn(frame.undeclared, frame.unanswered)
    if learned:
        logger.info(
            "Derivation %s also reads %s; its answers are keyed on them from now on.",
            declared.name,
            ", ".join(sorted({*frame.undeclared, *(each.name for each in frame.unanswered)})),
        )
    return value, frame.until, learned


def _keep(key: str | None, value: Any, until: datetime | None) -> bool:
    """Store the value under its key; whether it is there to be served again."""

    if key is None:
        return False
    if reads_before_writing():
        # Stored once the transaction commits, never in it: storing would take
        # the write lock for the rest of it, holding every writer back while it
        # derives, and fail it as stale where another committed since it
        # began. Its key is the revisions it read, so it stands after.
        transaction.on_commit(partial(_keep, key, value, until), robust=True)
        return False
    # Stored until its own moment, or the cache's own timeout, which bounds how
    # long a key no one asks for again is kept. Django serves an entry through
    # its expiry and the answer ends at it, so it expires a step before.
    timeout = DEFAULT_TIMEOUT
    if until is not None and (timeout := (until - timezone.now()).total_seconds() - _STEP) <= 0:
        return False

    # The pass stores what it asks. A request stores what it derived only if
    # the write lock is free: waiting behind an import would hold the page for
    # an answer it already has, and the pass stores it once the import commits.
    waits = _AHEAD.get()
    try:
        with nullcontext() if waits else without_waiting():
            _store().set(key, (value, until), timeout=timeout)
    except OperationalError:
        if waits:
            logger.exception("A derived value could not be stored.")
        return False
    except Exception:  # a value that cannot be stored is still the answer
        logger.exception("A derived value could not be stored.")
        return False
    return True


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
    if declared.ahead and FRAME.get() is None and not (_UNCACHED.get() or _AHEAD.get()):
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
        context.run(FRAME.set, None)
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


def derive_ahead(between: Callable[[], None] = lambda: None) -> list[str]:
    """Ask again every remembered question whose answer no longer stands; the
    derivations asked.

    One that fails is forgotten and logged: the next request asks it afresh and
    is told what went wrong. Between two questions the pass waits for requests
    that are deriving for themselves, and finds what they stored standing, and
    then runs ``between``, where the keeper settles what was asked of it
    meanwhile.
    """

    asked: list[str] = []
    for name, variant, ask in _remembered():
        give_way()
        between()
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
            if ask.until is not None and ask.until <= timezone.now():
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

    frame = Frame(frozenset(), learns=True)
    with FRAME.set(frame), projection_scope(seeded(), apart=True), connection.execute_wrapper(partial(_note, frame)):
        try:
            yield frame.undeclared
        finally:
            frame.undeclared.update(table for each in frame.unanswered for table in each.tables)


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
