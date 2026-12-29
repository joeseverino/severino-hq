"""Derived facts, computed once per change of what they read.

A derivation is a function of the rows of the tables it reads, its arguments
and the clock, declared once with ``@derivation`` and answered from the
projection in progress, then the ``derived`` cache, then by running it. Its
keys, the revisions, the clock, learned reads and asking ahead are
docs/Architecture.md#derived-once-per-change.
"""

import hashlib
import logging
import re
import threading
import time as monotonic_time
from collections import Counter
from collections.abc import Callable, Iterator, Set
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache, partial, wraps
from inspect import unwrap
from operator import attrgetter
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
lazy from django.db import connection

from hq.platform.core.demo_mode import showing_demo
lazy from hq.platform.core import revisions
lazy from hq.platform.core.attribution import bound
lazy from hq.platform.core.database import holds_write_lock
lazy from hq.platform.core.duties import tables
lazy from hq.platform.core.lapses import Lapse
lazy from hq.platform.core.revisions import _uncounted

from . import derived_flight, derived_store, passes
from .answer_clock import FRAME, Frame, alone, note_asked, reached, within
from .compared import asked_bare, comparable
from .projection import REVISIONS, answering, projection_scope, read_once, seeded, shared_reads, table_revisions
from .request import context as request_context
lazy from .request.identity import signed_in
lazy from .security import WEB_INTERFACE
lazy from .switched_on import held as switched_on
lazy from .visit_refresh import VISIT_REFRESH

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
TABLES_READ = re.compile(r'(?:FROM|JOIN)\s+"(\w+)"')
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
    for table in TABLES_READ.findall(sql):
        if (
            table not in frame.tables
            and table not in _bookkeeping()
            and table not in _WRITTEN_WITH.get()
            and not _read_through_an_answer(frame, table)
        ):
            if not frame.learns and settings.SEVERINO_STRICT_READS and table in _host_tables():
                # A table the host could have named: its read set is wrong.
                raise _refused(ImproperlyConfigured(f"Derivation {frame.name!r} reads {table} without declaring it."))
            frame.undeclared.add(table)
    return execute(sql, params, many, context)


def _read_through_an_answer(frame: Frame, table: str) -> bool:
    """Whether a compared answer the derivation in ``frame`` is keyed on
    declares ``table``: what it reads there is what that answer holds (the
    accounts' names, not when each last signed in), so the answer keys it."""

    return any((named := DERIVATIONS.get(name)) is not None and table in named.declared for name in frame.answers)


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
    # extension's, which the host cannot name. Kept for the life of the
    # composition it was read under (``forget``).
    _learned: set[str] = field(default_factory=set, compare=False, repr=False)
    # Compared derivations a learning computation was seen to ask.
    _learned_answers: set[Derivation] = field(default_factory=set, compare=False, repr=False)
    # The function that answers it, as ``@derivation`` returned it.
    _answer: list[Callable[..., Any]] = field(default_factory=list, compare=False, repr=False)

    def variant(self, args: tuple, kwargs: dict) -> str:
        """What tells one of its answers from another: what it is asked, and
        whether for a demo, whose private values are stand-ins."""

        asked = repr(self.vary(*args, **kwargs) if self.vary else (args, sorted(kwargs.items())))
        return f"demo {asked}" if showing_demo() else asked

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
    frozen dataclass or tuple of plain values (``compared``).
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
            variant = declared.variant(args, kwargs)
            _may_ask(declared)
            value, until, refreshed = read_once(
                f"derivation:{name}:{variant}",
                lambda: _asked(declared, answer, variant, args, kwargs),
            )
            # Told on every call, the first in a projection or not: whatever
            # asks reads what this reads, stands no longer than it does, and
            # is no more current than it is.
            _tell(declared, until, refreshed=refreshed)
            if page := _page():
                # However it was answered: one a derivation asked first is held
                # by the projection now, and may be the page's to read next time.
                read = _page_read(page)
                with _PAGE_ASKS_LOCK:
                    read.asked.add(_slot(declared, variant))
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
    if not isinstance(declared, Derivation) or not declared.compared or not asked_bare(declared.compute):
        raise ImproperlyConfigured(f"{answer!r} is named in a read set but is no compared derivation asked bare.")
    return declared


def _compared(declared: Derivation) -> str:
    """The answer of ``declared`` as it keys a reader."""

    return repr(declared._answer[0]())


def stored_for_a_page[**P, T](answer: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """The derivation ``answer`` read with a page's other stored answers, or
    worked out afresh inside another derivation, which reads less than it declares."""

    return (answer if FRAME.get() is None else unwrap(answer))(*args, **kwargs)


def last_kept[**P, T](answer: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T | None:
    """What the derivation ``answer`` was last kept as, current or not, None where
    nothing is kept: for words about what someone was shown, which are never
    worth deriving it again."""

    declared: Derivation = answer.derivation  # type: ignore[attr-defined]  # a function carries its declaration
    entry = derived_store.stored(_slot(declared, declared.variant(args, kwargs)), "")
    return derived_store.opened(entry)[0] if entry is not None else None


def every_revision() -> str | None:
    """One key that moves when any counted table is written; None when not kept.

    For an answer assembled from more tables than it is worth naming: it is
    "unchanged" only while nothing at all was written.
    """

    found = table_revisions()
    if found is None:
        return None
    counts = found.of(sorted(found.counts))
    return None if counts is None else ".".join(map(str, counts))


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
        with within(frame):
            yield
    finally:
        if frame.refused is not None:
            raise _refused(frame.refused)


def _tell(declared: Derivation, until: datetime | None, *, refreshed: bool) -> None:
    """Pass what one derivation reads, how long it stands, and whether it was
    served while refreshed, to the one asking."""

    note_asked(declared.name, until, refreshed=refreshed)
    parent = FRAME.get()
    if parent is not None and refreshed:
        parent.refreshed = True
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
) -> tuple[Any, datetime | None, str | None, bool]:
    """The answer, the moment it stops standing, the stamp it was found or
    stored under ("" where another thread stores it, None where it is not
    kept), and whether it is served while the keeper refreshes it."""

    key = None if _UNCACHED.get() else _key(declared, variant)
    entry = _stored_for_the_page(key)
    until, found, stamp = None, False, key.stamp if key is not None else None
    if entry is not None and key is not None:
        if entry.stamp == key.stamp:
            value, until, found = derived_store.opened(entry)
        elif _refreshing(declared, variant, key, entry):
            # Outdated only by writes the keeper has in hand: served while it
            # refreshes it, never waiting on the keeper's own derivation of it.
            value, until, found = derived_store.opened(entry)
            if found:
                derived_flight.note("refreshing", declared.name)
                return value, until, None, True
    if not found and not holds_write_lock() and (handed := derived_flight.awaited(key, declared.name)) is not None:
        # Another thread derived this very answer and stores it under ``key``.
        (value, until), found, stamp = handed, True, ""
    if found:
        SERVED[declared.name] += 1
    else:
        with (
            derived_store.together(),
            derived_flight.deriving(key) as derived,
            derived_flight.for_a_request(ahead=_AHEAD.get()),
            passes.PASSES.deriving(declared.name) as counted,
        ):
            value, until, learned, refreshed = _compute(declared, args, kwargs)
            if refreshed:
                # Built from an answer served while refreshed earlier in this
                # request: served so too, never stored or handed on as current.
                derived_flight.note("refreshing", declared.name)
                return value, until, None, True
            pickled = derived_store.pickled(value) if key is not None else None
            counted.same = int(entry is not None and entry.value == pickled)
            derived(pickled, until)
            if learned and key is not None:
                # Stored under a stamp that moves with what it was seen to read.
                key = _key(declared, variant)
                stamp = key.stamp if key is not None else None
            found = derived_store.keep(key, pickled, until)
    if found and key is not None:
        # What this projection was answered from, for asking ahead (``_again``).
        _answered()[key] = until
        return value, until, stamp, False
    return value, until, None, False


# What decides who a reader is and what they may read: accounts and their
# groups, each person's role and linked sign-in, the agents' pause, grants,
# blocks and devices, and the rules on capabilities. An answer is never served
# while refreshed across a change to what their rows say, so a revocation or a
# role change is never answered from before it. Listed by hand, since each door
# decides its reader by reads of its own, which no one call makes. Sessions are
# not among them: a request's own is read before it asks anything, and no
# answer is derived from one.
_ACCESS_READS = (
    "auth.User",
    "auth.Group",
    "auth.User_groups",
    "core.PersonRole",
    "core.LinkedAccount",
    "core.AgentAccess",
    "core.AgentIdentity",
    "core.AgentDevice",
    "control_plane.CapabilityRule",
)
# The one field of a table that says only when its row was last confirmed,
# which a sign-in, a renewal or an agent's call writes again. No answer is
# derived from it, and what it decides is decided before a request asks
# anything (docs/Architecture.md, Served while refreshed). Every field not
# named here counts.
_ACCESS_STAMPS = {
    "auth.User": "last_login",
    "core.PersonRole": "resolved_at",
    "core.AgentIdentity": "last_seen",
    "core.AgentDevice": "last_seen",
}
# What each access table's rows said when this process last read them, by table: its count then, and a digest.
_ACCESS_SAID: dict[str, tuple[int, str]] = {}


@cache
def _access_tables() -> dict[str, str]:
    """The model label of each access table, by the table."""

    return {apps.get_model(label)._meta.db_table: label for label in _ACCESS_READS}


def _access(found: revisions.Revisions) -> str | None:
    """What the access tables' rows say at the counts in ``found``, as a
    digest, reading only a table whose count moved since this process last
    did; None, which is never served while refreshed, where it cannot be told."""

    labels = _access_tables()
    if (counts := found.of(labels)) is None:
        return None
    said = _ACCESS_SAID.copy()
    if moved := {
        table: count for table, count in zip(labels, counts, strict=True) if said.get(table, (None,))[0] != count
    }:
        if connection.in_atomic_block:
            # Rows that may yet roll back, whose counts others would then reach.
            return None
        said |= {table: (count, _rows_say(labels[table])) for table, count in moved.items()}
        # The counts again after the rows, so a change that landed as they were read is never held under the ones before.
        if (now := revisions.read()) is None or now.of(labels) != counts:
            return None
        _ACCESS_SAID.update(said)
    return hashlib.sha256(repr([said[table][1] for table in labels]).encode()).hexdigest()


def _rows_say(label: str) -> str:
    """A digest of every row of the model ``label``, but for its stamp (``_ACCESS_STAMPS``)."""

    model = apps.get_model(label)
    fields = [each.attname for each in model._meta.concrete_fields if each.name != _ACCESS_STAMPS.get(label)]
    # Outside whatever derivation asks: what decides access is never one of its reads.
    with within(None):
        rows = list(model._base_manager.order_by("pk").values_list(*fields))
    return hashlib.sha256(repr(rows).encode()).hexdigest()


# Set while a reader's key is read, so the answers it is keyed on are never
# served while refreshed: a key made of one would stand for a stale answer.
_KEYING: ContextVar[bool] = ContextVar("hq_derivation_keying", default=False)


def _refreshing(declared: Derivation, variant: str, key: derived_store.Key, entry: derived_store.Entry) -> bool:
    """Whether a request may be served ``entry`` while the keeper refreshes it
    (``derived_flight.refreshing``): a question a request asks for itself,
    outside a transaction, which holds its own writes before they commit."""

    if FRAME.get() is not None or _AHEAD.get() or _KEYING.get() or connection.in_atomic_block:
        return False
    if key.access is None or entry.access != key.access:
        return False
    with _ASKS_LOCK:
        remembered = variant in _ASKS.get(declared.name, {})
    return derived_flight.refreshing(stored=entry.total, current=key.total, remembered=remembered, reader=reader)


def wrote(reader: tuple[str, str]) -> None:
    """``reader`` committed a change: read after the commit, so the revisions
    it marks are at least its own."""

    if (found := revisions.read()) is not None:
        derived_flight.wrote(reader, found.total)


def reader() -> tuple[str, str] | None:
    """Who the request in progress reads and writes as: the door of the
    operation bound to it and who acts there (its actor, else whoever the
    request signed in); None outside every request."""

    request = request_context.current()
    context = bound()
    if request is None or context is None:
        return None
    user = signed_in(request)
    return context.interface, context.actor or (user.get_username() if user is not None else "")


def writer() -> tuple[str, str] | None:
    """Whose own change the write in progress is (``reader``): nobody's where
    a page asks for its due readings as it opens, which no one pressed."""

    context = bound()
    return None if context is not None and context.operation == VISIT_REFRESH else reader()


def _keyed_on(declared: Derivation) -> tuple[str, ...]:
    """The answers that key ``declared``, as they key it."""

    # Asked as a key is read, outside whatever derivation asks ``declared``:
    # the answers that key it are its own reads, never the asker's.
    with _KEYING.set(True), within(None):
        return tuple(_compared(each) for each in declared.answers)


def _slot(declared: Derivation, variant: str) -> str:
    return f"{declared.name}:{hashlib.sha256(variant.encode()).hexdigest()}"


def _answered() -> dict[derived_store.Key, datetime | None]:
    """What each projection was answered from under this scope, and until when it stands (``_again``)."""

    return read_once("derivation.answered", dict[derived_store.Key, datetime | None])


def _key(declared: Derivation, variant: str) -> derived_store.Key | None:
    """Where this call's answer is stored, and the stamp it stands under at the
    tables' current revisions and the current answers it is keyed on."""

    found = table_revisions()
    counts = None if found is None else found.of(sorted(declared.tables))
    if found is None or counts is None:
        return None
    # An answer composed with a section is another one without it.
    on = None if (groups := switched_on()) is None else sorted(groups)
    stamp = hashlib.sha256(f"{counts}|{on}|{_keyed_on(declared)}".encode()).hexdigest()
    access = read_once("derivation.access", partial(_access, found))
    return derived_store.Key(_slot(declared, variant), stamp, found.total, access)


# ----- A page's stored answers, read in one statement ---------------------------

# Where a request's projection keeps the page it answers (``page_seed``).
_PAGE = "derivation.page"
# The questions each page last asked for itself, by page, the most recently
# asked last, so a page asked again reads their answers in one statement.
_PAGE_ASKS: dict[str, set[str]] = {}
_PAGE_ASKS_LOCK = threading.Lock()
# How many pages' questions are kept.
PAGES_KEPT = 256


def page_seed(page: str) -> dict[str, str]:
    """A projection seed naming the page a request asks for, by its address
    and the part of it asked for, so its stored answers are read together."""

    return {_PAGE: page}


def _apart() -> AbstractContextManager[None]:
    """A projection of a derivation's own, seeded as the one in progress but
    for the page: a key read in it asks outside every derivation, and only the
    request's own projection reads the page's answers, so the page's questions
    are never taken by a second read. It holds the derivations' current
    answers the one in progress already has, since asking one tells the asker
    what it reads however it is answered (``_tell``), and the revisions they
    were read under."""

    return projection_scope(
        {name: value for name, value in seeded().items() if name != _PAGE},
        apart=True,
        shared=shared_reads(_keys_others),
    )


def _keys_others(key: str, read: Any) -> bool:
    """Whether a named read is one a key is made of: the revisions, or a derivation's current answer."""

    return key == REVISIONS or (key.startswith("derivation:") and not read[2])


@dataclass(frozen=True, slots=True)
class _PageRead:
    """The questions a visit to a page asks for itself, by where each is
    stored, and what its last visit's questions found there, read before the
    first is needed: the newest answer of each, standing or not."""

    asked: set[str]
    found: dict[str, Any]


def _read_ahead(page: str) -> _PageRead:
    asked: set[str] = set()
    with _PAGE_ASKS_LOCK:
        last = frozenset(_PAGE_ASKS.pop(page, ()))
        _PAGE_ASKS[page] = asked
        while len(_PAGE_ASKS) > PAGES_KEPT:
            _PAGE_ASKS.pop(next(iter(_PAGE_ASKS)))
    try:
        found = derived_store.store().get_many(last) if last else {}
    except Exception:  # an unreadable cache is a miss, never an error page
        logger.exception("The derived cache could not be read; deriving instead.")
        return _PageRead(asked, {})
    return _PageRead(asked, found)


def _page() -> str:
    """The page asking for itself; "" inside a derivation or ahead of a request."""

    return "" if _UNCACHED.get() or FRAME.get() is not None or _AHEAD.get() else read_once(_PAGE, str)


def _page_read(page: str) -> _PageRead:
    return read_once("derivation.page_read", partial(_read_ahead, page))


def _stored_for_the_page(key: derived_store.Key | None) -> derived_store.Entry | None:
    """What ``derived_store.stored`` finds, read with every answer the page asked for
    itself last time when this one is the page's own question."""

    if key is None:
        return None
    if not (page := _page()):
        return derived_store.stored(key.slot, key.stamp)
    # What was read ahead answers only while it stands: one outdated may have
    # been stored anew since, by another derivation that asked it.
    entry = derived_store.entry_of(_page_read(page).found.get(key.slot))
    return entry if entry is not None and entry.stamp == key.stamp else derived_store.stored(key.slot, key.stamp)


def _compute(declared: Derivation, args: tuple, kwargs: dict) -> tuple[Any, datetime | None, bool, bool]:
    """The value, how long it holds, whether computing it showed a table its
    key did not yet move with, and whether it read an answer served while
    refreshed.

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
        apart = _apart() if declared.learns else nullcontext()
        # Kept for every reader, so derived whole.
        began = monotonic_time.perf_counter()
        with apart, connection.execute_wrapper(partial(_note, frame)), answering(None, None):
            value = declared.compute(*args, **kwargs)
        derived_flight.note("ran", declared.name, (monotonic_time.perf_counter() - began) * 1000)
    if declared.compared and not comparable(value):
        raise ImproperlyConfigured(f"Derivation {declared.name!r} is compared but answered {type(value).__name__}.")
    COMPUTED[declared.name] += 1
    learned = declared.learn(frame.undeclared, frame.unanswered)
    if learned:
        logger.info(
            "Derivation %s also reads %s; its answers are keyed on them from now on.",
            declared.name,
            ", ".join(sorted({*frame.undeclared, *(each.name for each in frame.unanswered)})),
        )
    return value, frame.until, learned, frame.refreshed


# ----- Asking again, ahead of the next request ----------------------------------


@dataclass
class _Ask:
    """One way a page asked a derivation, kept so it can be asked again."""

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
    # What the answer last found or stored is stamped with; "" until one is.
    stamp: str = ""

    def moved_by(self, written: Set[str]) -> bool:
        """Whether a write to those tables may have outdated its answer, or none was kept."""

        declared: Derivation = self.answer.derivation  # type: ignore[attr-defined]  # set by @derivation
        return not self.stamp or any(map(declared.reads_table, written))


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
) -> tuple[Any, datetime | None, bool]:
    """Answer, whether it is served while refreshed, and remember how a person's page asked."""

    value, until, stamp, refreshed = _answer(declared, variant, args, kwargs)
    if declared.ahead and FRAME.get() is None and not (_UNCACHED.get() or _AHEAD.get()) and _through_the_web():
        _remember(declared, variant, answer, args, kwargs, None if stamp is None else until, stamp or "")
    return value, until, refreshed


def _through_the_web() -> bool:
    """Whether a page asks, which a person waits on. An agent, a job and the
    controller ask by a clock of their own, so each is answered as it asks."""

    return (door := bound()) is not None and door.interface == WEB_INTERFACE


def _remember(
    declared: Derivation,
    variant: str,
    answer: Callable[..., Any],
    args: tuple,
    kwargs: dict,
    until: datetime | None,
    stamp: str,
) -> None:
    now = monotonic_time.monotonic()
    with _ASKS_LOCK:
        asks = _ASKS.setdefault(declared.name, {})
        asks.pop(variant, None)
        context = copy_context()
        # The projection it was asked in is not kept: it is asked again in one
        # of its own, from the same seed.
        context.run(alone)
        derived_flight.untimed(context)
        asks[variant] = _Ask(answer, args, kwargs, context, seeded(), now, until, stamp)
        # The most recently asked are kept; ``ahead`` 0 keeps none.
        while len(asks) > declared.ahead:
            asks.pop(next(iter(asks)))


def forget() -> None:
    """Remember no question, and no table a derivation learned it reads. For a
    test, and for a composition that changed: what an extension it no longer
    holds read keys nothing of this one."""

    for declared in list(DERIVATIONS.values()):
        declared._learned.clear()
        declared._learned_answers.clear()
    derived_store.forget()
    _ACCESS_SAID.clear()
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


def derive_ahead(between: Callable[[], None] = lambda: None, *, written: Set[str] | None = None) -> list[str]:
    """Ask again every remembered question whose answer no longer stands; the
    derivations asked. ``written`` is every table written since the last pass,
    whose readers alone are looked at. Every question is with None, and once
    an answer's moment has come, which may key others that no write moves.

    One that fails is forgotten and logged: the next request asks it afresh and
    is told what went wrong. Between two questions the pass waits for requests
    in flight (``derived_flight.give_way``), and finds what they stored
    standing, and then runs ``between``, where the keeper settles what was
    asked of it meanwhile. What it derived is stored as it ends.

    What keys an answer is read once for the pass, only to find that one
    stands: a write meanwhile is the next pass's to find.
    """

    if (due := next_due()) is not None and due <= timezone.now():
        written = None
    asked: list[str] = []
    seen: set[tuple[str, str]] = set()
    keyed: dict[str, Any] = {}
    with derived_store.storing(), derived_store.together():
        # A question first asked while the pass runs is asked in it too, so one a
        # request was served unstored while refreshed is never left to the next.
        while pending := [
            each for each in _remembered() if each[:2] not in seen and (written is None or each[2].moved_by(written))
        ]:
            for name, variant, ask in pending:
                seen.add((name, variant))
                derived_flight.give_way()
                between()
                derived_flight.moved_on()
                if _ask_once(name, variant, ask, keyed):
                    asked.append(name)
    return asked


def _ask_once(name: str, variant: str, ask: _Ask, keyed: dict[str, Any]) -> bool:
    """One question of the pass; one that fails is forgotten, never raised."""

    try:
        asked, kept = ask.context.copy().run(_again, ask, keyed)
    except Exception:  # one question failing must not stop the rest
        logger.exception("Derivation %s could not be asked again ahead.", name)
        asked, kept = False, False
    if not kept:
        with _ASKS_LOCK:
            _ASKS.get(name, {}).pop(variant, None)
    return asked


def _stands(ask: _Ask, keyed: dict[str, Any]) -> bool:
    """Whether what ``ask`` last stored stands, by what the pass has read to
    key answers, ``keyed``, read anew once the moment of any of it has come."""

    now = timezone.now()
    if ask.until is not None and ask.until <= now:
        return False
    if any(key != REVISIONS and read[1] is not None and read[1] <= now for key, read in keyed.items()):
        keyed.clear()
    declared: Derivation = ask.answer.derivation  # type: ignore[attr-defined]  # set by @derivation
    with projection_scope(ask.seed, apart=True, shared=keyed):
        key = _key(declared, declared.variant(ask.args, ask.kwargs))
        keyed.update(shared_reads(_keys_others))
    return key is not None and key.stamp == ask.stamp


def _again(ask: _Ask, keyed: dict[str, Any]) -> tuple[bool, bool]:
    """Ask once more as it was first asked: whether there was anything to
    derive, and whether to go on asking. An answer whose moment came while it
    was derived is not kept, which is no error, and is left to the next
    request; what could not be stored was logged as it failed (``derived_store.keep``)."""

    declared: Derivation = ask.answer.derivation  # type: ignore[attr-defined]  # set by @derivation
    with _AHEAD.set(True):
        if _stands(ask, keyed):
            # What it last stored stands, and is not read back to learn so.
            return False, True
    with _AHEAD.set(True), projection_scope(ask.seed, apart=True):
        variant = declared.variant(ask.args, ask.kwargs)
        key = _key(declared, variant)
        if key is None:
            # Nothing is kept while the revisions are not: deriving ahead
            # would store nothing a request could be answered from.
            return False, True
        if (entry := derived_store.stored(key.slot, key.stamp)) is not None and entry.stamp == key.stamp:
            # Derived since by a request: learn how long it stands.
            ask.until, ask.stamp = entry.until, entry.stamp
            return False, True
        ask.answer(*ask.args, **ask.kwargs)
        kept = _key(declared, variant)
        answered = _answered()
        if kept is None or kept not in answered:
            return True, False
        ask.until, ask.stamp = answered[kept], kept.stamp
        return True, True


@contextmanager
def tables_read() -> Iterator[set[str]]:
    """The tables the block reads, as a learning derivation learns them: each
    statement it runs, and every derivation it asks, answered from the cache
    or not. Filled as the block runs, so a write to none of them leaves what
    it read standing."""

    frame = Frame(frozenset(), learns=True)
    with within(frame), _apart(), connection.execute_wrapper(partial(_note, frame)):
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
