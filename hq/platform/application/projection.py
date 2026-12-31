"""Primitives every read projection needs, declared once.

Dependency-free on purpose: modules serializing projects, assets, content,
expenses and infrastructure import it, and a shared module that reached for
their models would make importing one mean importing all. The rules every
surface shares (paging bounds, the page-size ceiling, timestamp rendering, the
refusal of an input that cannot narrow) are each defined once here.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import wraps
from inspect import unwrap
from typing import Any, cast, overload

from django.conf import settings
from django.db import connection
from django.db.models import FETCH_PEERS, FETCH_RAISE, Q, QuerySet, Value
lazy from django.utils import timezone
lazy from pydantic import ConfigDict

from hq.platform.core.demo_mode import Demo, current_demo
lazy from hq.platform.core import database, revisions

from .answer_clock import Shared, reuse, sharing
lazy from .answers.page import ResourceCollection

# The most rows any single read will return, whatever a caller asks for.
#
# A ceiling rather than a suggestion: these projections are reached from the
# web, the API and the MCP, and the last of those is driven by a model that will
# cheerfully ask for a million records and then try to read them.
MAX_PAGE_SIZE = 100


_MISSING = sentinel("_MISSING")
# Where a projection keeps the tables' revisions (``table_revisions``).
REVISIONS = "derivation.revisions"


@dataclass(slots=True)
class _Scope:
    """One answer's reads. Seeds survive invalidation, never the end of the answer."""

    version: tuple[object, int] | None
    seed: dict[str, Any] = field(default_factory=dict)
    values: dict[object, Any] = field(default_factory=dict)
    # What making a value was told, by its key, where it was told anything.
    told: dict[object, Shared] = field(default_factory=dict)
    closed: bool = False
    demo: Demo | None = field(default_factory=current_demo)

    def forget(self) -> None:
        """Hold its seed alone."""

        self.told.clear()
        self.values.clear()
        self.values.update(self.seed)


_READ_SCOPE: ContextVar[_Scope | None] = ContextVar("hq_projection_read_scope", default=None)


def _current() -> _Scope | None:
    scope = _READ_SCOPE.get()
    # A read made of a demo's stand-ins is never shared with one made of stored values.
    return scope if scope is not None and not scope.closed and scope.demo is current_demo() else None


@contextmanager
def _fresh(*, writing: bool) -> Iterator[_Scope]:
    scope = _Scope(database.read_version() if writing else None)
    with _READ_SCOPE.set(scope):
        try:
            yield scope
        finally:
            # A copied context can outlive the answer. It must neither retain
            # these values nor start sharing new ones after the block ends.
            scope.closed = True
            scope.seed.clear()
            scope.forget()


# A read's query model, which every door that serves the read publishes and
# validates by: an input the read does not take, or one not of its type, is
# refused rather than dropped or coerced, and the refusal never quotes it.
# A literal, so importing the module (as the settings do) never loads pydantic.
QUERY: ConfigDict = {"extra": "forbid", "strict": True, "hide_input_in_errors": True, "frozen": True}


@contextmanager
def projection_scope(
    seed: Mapping[str, Any] | None = None, *, apart: bool = False, shared: Mapping[str, Any] | None = None
) -> Iterator[None]:
    """Share reads for one answer. An independent answer starts from its seed
    alone, and from ``shared``, which a write in it drops as it drops any read."""

    current = None if apart else _current()
    with nullcontext(current) if current is not None else _fresh(writing=False) as scope:
        if seed:
            scope.seed.update(seed)
            scope.values.update(seed)
        if shared:
            scope.values.update(shared)
        yield


def shared_reads(kept: Callable[[str, Any], bool]) -> dict[str, Any]:
    """The named reads of the projection in progress that ``kept`` keeps."""

    scope = _current()
    if scope is None:
        return {}
    return {key: value for key, value in scope.values.items() if isinstance(key, str) and kept(key, value)}


@contextmanager
def shared_until_written() -> Iterator[None]:
    """Share checks until this connection writes or rolls back, reusing any surrounding projection."""

    if _current() is not None:
        yield
        return
    with _fresh(writing=True):
        yield


def serialized_reads[T](work: Callable[[], T]) -> T:
    """Give every transaction attempt a fresh projection, independent of earlier checks."""

    def scoped() -> T:
        with _fresh(writing=True):
            return work()

    return database.serialized(scoped)


def seeded() -> dict[str, Any]:
    """What the projection in progress was seeded with; nothing outside one."""

    scope = _current()
    return dict(scope.seed) if scope is not None else {}


def projected[**P, T](load: Callable[P, T]) -> Callable[P, T]:
    """Share this function's answer for the same hashable arguments within one projection."""

    @wraps(load)
    def read(*args: P.args, **kwargs: P.kwargs) -> T:
        if not args and not kwargs:
            return _read(load, load)
        return _read((load, args, tuple(kwargs.items())), lambda: load(*args, **kwargs))

    return read


def shares(read: Callable[[], Any]) -> bool:
    """Whether the projection in progress holds what the ``projected`` ``read`` answers, so asking it reads nothing."""

    scope = _current()
    return scope is not None and _version(scope) == scope.version and unwrap(read) in scope.values


def read_once[T](key: str, loader: Callable[[], T]) -> T:
    """Share a named read, for seeds, explicit shared keys and the SDK."""

    return _read(key, loader)


def table_revisions() -> revisions.Revisions | None:
    """The tables' revisions what this projection shares is stamped with: as
    they stood before the first statement of the first read it shares, so what
    another writer commits between two reads outdates the stamp, and an answer
    made of both is never stored as current. A read that asks the database
    nothing reads none."""

    scope = _current()
    if scope is None:
        return revisions.read()
    _version(scope)
    return _revisions_of(scope)


def _revisions_of(scope: _Scope) -> revisions.Revisions | None:
    if REVISIONS not in scope.values:
        # Held first, so its own statement asks for none.
        scope.values[REVISIONS] = None
        scope.values[REVISIONS] = revisions.read()
    return scope.values[REVISIONS]


def _stamping(scope: _Scope) -> AbstractContextManager[None]:
    """Read ``scope``'s revisions before the first statement of the block."""

    if REVISIONS in scope.values:
        return nullcontext()

    def first(execute: Callable[..., Any], *statement: Any) -> Any:
        _revisions_of(scope)
        return execute(*statement)

    return connection.execute_wrapper(first)


def _version(scope: _Scope) -> tuple[object, int] | None:
    """What this connection has written, ``scope`` holding its seed alone once that moved."""

    version = database.read_version() if scope.version is not None else None
    if version != scope.version:
        scope.forget()
        scope.version = version
    return version


def _read[T](key: object, loader: Callable[[], T]) -> T:
    scope = _current()
    if scope is None:
        with _fresh(writing=True), _ANSWERED.set(None):
            return loader()
    version = _version(scope)
    found = scope.values.get(key, _MISSING)
    if found is _MISSING:
        with _stamping(scope), _ANSWERED.set(None), sharing() as told:
            found = loader()
        # A write or rollback inside the loader invalidates its own result too.
        if version is None or database.read_version() == version:
            scope.values[key] = found
            if told.until or told.refreshed:
                scope.told[key] = told
    elif (made := scope.told.get(key)) is not None:
        reuse(made)
    return found


def day_span(first: date, last: date | None = None) -> tuple[datetime, datetime | None]:
    """A run of local days as the moments a datetime column is filtered by.

    Returns ``(start, end)``: the first day's midnight and the midnight after
    the last, in HQ's timezone, for ``column__gte=start, column__lt=end``; with
    ``last`` left out, from the first day on and ``end`` None. Compared as
    stored, the column can use its index, where ``column__date__gte=day`` makes
    SQLite call back into Python for every row.
    """

    def day(value: date) -> date:
        if isinstance(value, datetime):
            return timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
        if not isinstance(value, date):
            raise TypeError("day_span takes dates")
        return value

    zone = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day(first), time.min), zone)
    if last is None:
        return start, None
    return start, timezone.make_aware(datetime.combine(day(last) + timedelta(days=1), time.min), zone)


def years_of(model, field: str) -> list[int]:
    """Each calendar year a date column holds a row for, oldest first.

    The distinct days come off the column as stored. ``dates(field, "year")``
    truncates every row first, which on SQLite is a call back into Python per
    row to answer with a handful of years.
    """

    days = model.objects.exclude(**{field: None}).order_by().values_list(field, flat=True).distinct()
    return sorted({day.year for day in days})


def page_size(limit: int, *, maximum: int = MAX_PAGE_SIZE) -> int:
    """How many rows to actually return for a requested limit.

    Rejects nonsense rather than silently correcting it: a caller asking for
    zero or a negative page has a bug, and quietly handing back the default
    hides it behind a page that looks fine.
    """

    if limit < 1:
        raise ValueError("limit must be at least 1")
    return min(limit, maximum)


@overload
def iso(value: date | time, *, timespec: str = ...) -> str:
    pass


@overload
def iso(value: date | time | None, *, timespec: str = ...) -> str | None:
    pass


def iso(value: date | time | None, *, timespec: str = "auto") -> str | None:
    """A day or instant as a contract renders it, or None when there is none.

    None rather than an empty string, because these become JSON: a consumer can
    test for null, while "" is a value that has to be special-cased at every
    call site to mean absent. ``timespec`` is ``datetime.isoformat``'s, for an
    instant a reader needs only to the second or minute.
    """

    if not value:
        return None
    return value.isoformat(timespec=timespec) if isinstance(value, datetime) else value.isoformat()


def guarded(queryset: QuerySet) -> QuerySet:
    """A list read's queryset, with a fetch its rows did not plan for caught.

    A related or deferred field read from a row that did not fetch it costs a
    query per row. Under test and in development it raises ``FieldFetchBlocked``,
    so the first test that renders the list finds the missing ``select_related``;
    in production it is fetched once for the whole page. A reverse foreign key or
    many-to-many manager is beyond Django's fetch modes; a query budget holds it.
    """

    return queryset.fetch_mode(FETCH_RAISE if settings.SEVERINO_STRICT_FETCH else FETCH_PEERS)


# ----- Paging -------------------------------------------------------------------
#
# A list read is asked for a page by its number, 1 first, as GitHub's and
# GitLab's sortable lists are: a number holds under any order (a nullable
# column, an annotation, a search's rank), and an address that names one is
# bookmarked. A row that moves between two reads can be skipped or shown
# twice, which a single-writer list of thousands of rows accepts. The read
# opens ``paging`` around its handler with the page, the search and the order
# its caller asked for, and the first cut made inside it searches, orders and
# cuts the page and says whether more follow, so no handler passes a search, a
# sort or a page along.


@dataclass(slots=True)
class PageScope:
    """One list read's page, its search, the order its caller asked for and the
    one its list declares first, whether it counts its rows, the condition its
    filters and toggles keep a row by, what reads the matched rows' totals,
    whether its query offers a page after this one, the page's size where the
    read cuts a list its handler derives whole, whether every page is asked
    for as one, and, once a cut claims it, whether more follow."""

    page: int = 1
    # The rows the caller's text finds, ranked by ``_search_rank``.
    search: Callable[[QuerySet], QuerySet] | None = None
    order: tuple[str, ...] = ()
    default: tuple[str, ...] = ()
    counted: bool = True
    keeps: Q = field(default_factory=Q)
    totals: Callable[[QuerySet], Mapping[str, Any]] | None = None
    paged: bool = True
    limit: int | None = None
    whole: bool = False
    claimed: bool = False
    more: bool = False


_PAGE: ContextVar[PageScope | None] = ContextVar("hq_projection_page", default=None)
# The record type a read answers and the fields of it the answer keeps.
_ANSWERED: ContextVar[tuple[type, frozenset[str]] | None] = ContextVar("hq_projection_answered", default=None)


@contextmanager
def answering(kind: type | None, kept: frozenset[str] | None) -> Iterator[None]:
    """A read's handler runs here, so a record of ``kind`` it builds through
    ``records.saves.row`` derives only the fields ``kept``: a field mask is
    applied before its fields are derived, for every resource. With no kind
    or nothing kept, the records are whole."""

    with _ANSWERED.set((kind, kept) if kind is not None and kept is not None else None):
        yield


def answered(shape: type) -> frozenset[str] | None:
    """The fields of ``shape`` the read in progress keeps; None for all.

    A load shared beyond the read (``read_once``, a derivation) is whole,
    so a narrowed record is never what a later reader is answered from."""

    found = _ANSWERED.get()
    return found[1] if found is not None and found[0] is shape else None


@contextmanager
def paging(scope: PageScope) -> Iterator[PageScope]:
    """The scope a list read's handler runs in."""

    with _PAGE.set(scope):
        yield scope


def _claimed() -> PageScope:
    """The list read's scope for the first cut made inside it; the first page
    of all for any later cut, which is a page of its own inside one item, and
    for a cut made outside a read."""

    scope = _PAGE.get()
    if scope is None or scope.claimed:
        return PageScope(claimed=True)
    scope.claimed = True
    return scope


def _ordered(rows: QuerySet, order: tuple[str, ...]) -> QuerySet:
    """``rows`` in ``order``, with the primary key last so no two rows tie and
    a page holds the same rows on every read. It runs the way the last key
    does, so rows of one moment come newest first in a newest-first list."""

    keys = tuple(name.removeprefix("-") for name in order)
    if not any(key in ("pk", rows.model._meta.pk.name) for key in keys):
        order = (*order, "-pk" if order and order[-1].startswith("-") else "pk")
    return rows.order_by(*order)


@dataclass(frozen=True, slots=True)
class Combined:
    """Rows of several models read as one list (jobs and runs): each part a
    ``values_list`` of the same columns, whose annotations name every lookup
    the list narrows by. A union cannot be filtered once it is joined, so each
    part is narrowed first."""

    parts: tuple[QuerySet, ...]

    def kept(self, keeps: Q | None = None, *, order: tuple[str, ...] = (), first: int | None = None) -> QuerySet:
        """The parts' rows that ``keeps`` keeps, as one queryset to order and
        cut; with ``first``, each part's first rows in ``order`` alone, so the
        union sorts a page of each part, each read in order from its index."""

        parts = [part.filter(keeps or Q()).order_by() for part in self.parts]
        if first is not None:
            parts = [part.filter(pk__in=_first(_ordered(part, order), first)) for part in parts]
        head, *rest = parts
        return head.union(*rest, all=True)


def _first(part: QuerySet, count: int) -> QuerySet:
    """The keys of ``part``'s first ``count`` rows in its order, leaving out
    each key the part holds at one value: it orders nothing within the part,
    and SQLite sorts by an index only where each key is one of its columns
    (sqlite.org/queryplanner.html#_sorting_by_index)."""

    held = {name for name, value in part.query.annotations.items() if isinstance(value, Value)}
    order = (key for key in part.query.order_by if not (isinstance(key, str) and key.removeprefix("-") in held))
    return part.order_by(*order).values("pk")[:count]


def page_of(
    rows: QuerySet | Combined | Sequence[Any],
    limit: int | None = None,
    *,
    order: tuple[str, ...] = (),
    maximum: int = MAX_PAGE_SIZE,
    then: Callable[[QuerySet], QuerySet] | None = None,
    each: Callable[[Any], Any] | None = None,
    together: Callable[[list[Any]], list[Any]] | None = None,
) -> ResourceCollection:
    """One page of a list read: a queryset or a combined one, the rows its
    search finds, in the order its caller asked for, else the best match
    first, else the one its list declares first, else ``order``; or a list
    derived whole on every read, in its own order, answered whole with no
    ``limit``. ``then`` narrows the rows the filters and toggles kept by what
    depends on them all (one row per operation of those kept), and ``each``
    is what each row of the page is answered as, or ``together`` what they
    all are where they are read at once. ``maximum`` is a page's
    ceiling where its list declares its own; an uncounted list reads one row
    past its page to learn whether more follow, and counts nothing."""

    scope = _claimed()
    limit = scope.limit if limit is None else limit
    size: int | None = None
    # A list whose query has no page is cut at its limit however it is asked.
    if not (scope.whole and scope.paged):
        size = len(rows) if limit is None and isinstance(rows, Sequence) else page_size(limit or 0, maximum=maximum)
    start = (scope.page - 1) * (size or 0)
    end = None if size is None else start + size
    total: int | None
    summed: dict[str, Any] = {}
    if isinstance(rows, Combined):
        # Uncounted, a page reads no row past the next page's first from any part.
        cut = None if end is None or scope.counted or scope.search or scope.totals or then else end + 1
        rows = rows.kept(scope.keeps, order=scope.order or scope.default or order, first=cut)
    elif isinstance(rows, QuerySet):
        rows = rows.filter(scope.keeps)
    if isinstance(rows, QuerySet):
        if then is not None:
            rows = then(rows)
        if scope.search is not None:
            rows = scope.search(rows)
        if scope.totals is not None:
            summed["totals"] = scope.totals(rows)
        rows = _ordered(rows, scope.order or (("_search_rank",) if scope.search else scope.default or order))
        ahead = list(rows[start : None if end is None else end + 1])
        page, more = ahead[:size], size is not None and len(ahead) > size
        total = start + len(page) if not more and (page or not start) else rows.count() if scope.counted else None
    else:
        if scope.search is not None or scope.order or scope.keeps or scope.totals is not None:
            raise RuntimeError("A list derived whole has its own search, order and filters, so its read declares none.")
        page, more = list(rows[start:end]), end is not None and end < len(rows)
        total = len(rows) if scope.counted else None
    scope.more = more
    if each is not None:
        page = [each(row) for row in page]
    elif together is not None:
        page = together(page)
    answer = {
        "items": page,
        "count": len(page),
        "total": total,
        "truncated": more,
        # A list whose query has no page answers a top ``limit``, whose next
        # page nothing could read.
        "next": scope.page + 1 if more and scope.paged else None,
        "previous": scope.page - 1 if scope.page > 1 else None,
    }
    # Its totals are typed by what reads them (``ListRead.totals``).
    return cast("ResourceCollection", answer | summed)
