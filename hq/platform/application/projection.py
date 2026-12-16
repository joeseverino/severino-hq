"""Primitives every read projection needs, declared once.

Dependency-free on purpose: modules serializing projects, assets, content,
expenses and infrastructure import it, and a shared module that reached for
their models would make importing one mean importing all. The rules every
surface shares (paging bounds, the page-size ceiling, timestamp rendering, the
refusal of an input that cannot narrow) are each defined once here.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, overload

from django.conf import settings
from django.db.models import FETCH_PEERS, FETCH_RAISE, Model, Q, QuerySet, Value
from pydantic import ConfigDict
lazy from django.utils import timezone

lazy from hq.platform.core import database

from .record_errors import RecordNotFound

# The most rows any single read will return, whatever a caller asks for.
#
# A ceiling rather than a suggestion: these projections are reached from the
# web, the API and the MCP, and the last of those is driven by a model that will
# cheerfully ask for a million records and then try to read them.
MAX_PAGE_SIZE = 100


_MISSING = sentinel("_MISSING")
_READ_SCOPE: ContextVar[dict[str, Any] | None] = ContextVar("hq_projection_read_scope", default=None)
# Where a scope keeps what it was seeded with, apart from what it read since.
_SEED = "projection.seed"
# Where a scope that forgets what it read once its connection writes keeps
# how many writes that connection had made when it last read.
_WRITES = "projection.writes"


class QueryRefusal(ValueError):
    """A narrowing input a projection cannot be read by.

    ``reason`` is HQ's own sentence for the caller, and the only text an
    adapter answers with: never ``str(exc)``, never the value sent.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# A read's query model, which every door that serves the read publishes and
# validates by: an input the read does not take, or one not of its type, is
# refused rather than dropped or coerced, and the refusal never quotes it.
QUERY = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, frozen=True)


@contextmanager
def projection_scope(seed: Mapping[str, Any] | None = None, *, apart: bool = False) -> Iterator[None]:
    """Share exact read results for one assembled projection, then forget them.

    Request and use-case memoization, never a process cache: two consumers
    assembling one answer cannot disagree or repeat a read, and the next request
    sees current state. ``apart`` opens a scope of its own, starting from
    ``seed`` alone, for asking a question again as it was first asked.
    """

    # Nested composers reuse the active scope; the outermost caller clears it.
    current = _READ_SCOPE.get()
    if current is not None and not apart:
        if seed:
            current.update(seed)
            current[_SEED] = {**current.get(_SEED, {}), **seed}
        yield
        return
    with _READ_SCOPE.set(scope := {**(seed or {}), _SEED: dict(seed or {})}):
        try:
            yield
        finally:
            # A context copied inside (a remembered question's) outlives the block.
            scope.clear()


@contextmanager
def shared_until_written() -> Iterator[None]:
    """One projection for work that writes as it goes, as a capability's
    checks before its transaction are: what it reads is shared until its
    connection writes, then read anew. Inside a projection already open, that
    one."""

    if _READ_SCOPE.get() is not None:
        yield
        return
    with _READ_SCOPE.set(_until_written()):
        yield


def _until_written() -> dict[str, Any]:
    return {_SEED: {}, _WRITES: database.writes()}


def serialized_reads[T](work: Callable[[], T]) -> T:
    """Run ``work`` as ``database.serialized`` does, what it reads before it
    first writes shared in one projection, as a page's GET is.

    The one way a capability runs (``capabilities``), so no handler derives
    the same thing twice. Each run reads afresh, in a projection of its own
    whatever was read before its transaction began, a run again after a stale
    read included, and each write has it read everything anew, so it never
    reads a value it has just changed.
    """

    def scoped() -> T:
        with _READ_SCOPE.set(_until_written()):
            return work()

    return database.serialized(scoped)


def seeded() -> dict[str, Any]:
    """What the projection in progress was seeded with; nothing outside one."""

    scope = _READ_SCOPE.get()
    return dict(scope.get(_SEED, {})) if scope is not None else {}


def read_once[T](key: str, loader: Callable[[], T]) -> T:
    """Load once inside ``projection_scope``. Outside one, the load is a scope
    of its own, as a capability's run is: the reads it is assembled from are
    shared while it runs and forgotten when it returns, so a read asked outside
    a request costs what it costs inside one."""

    scope = _READ_SCOPE.get()
    if scope is None:
        with _READ_SCOPE.set(_until_written()), _ANSWERED.set(None):
            return loader()
    count = database.writes() if _WRITES in scope else None
    if count != scope.get(_WRITES):
        # A write since the last read: what was read may have changed, so it
        # is read anew and shared again from here.
        seed = scope[_SEED]
        scope.clear()
        scope.update({**seed, _SEED: seed, _WRITES: count})
    found = scope.get(key, _MISSING)
    if found is _MISSING:
        with _ANSWERED.set(None):
            found = loader()
        # A value a write landed in the middle of is not shared.
        if count is None or database.writes() == count:
            scope[key] = found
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
def iso(value: date, *, timespec: str = ...) -> str:
    pass


@overload
def iso(value: date | None, *, timespec: str = ...) -> str | None:
    pass


def iso(value: date | None, *, timespec: str = "auto") -> str | None:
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


def listing(
    rows: QuerySet[Any] | type[Model],
    serialize: Callable[[Any], object],
    *,
    order: tuple[str, ...] = ("slug",),
    limit: int = 50,
) -> dict[str, Any]:
    """One page of a list read.

    Domains differ only in the rows (a model, or a queryset a domain has
    already narrowed or joined), the serializer and the order. Each item is
    the serializer's, so a record's list item is the same shape as the record
    a save or a fetch answers.
    """

    return page_of(
        guarded(rows if isinstance(rows, QuerySet) else rows._default_manager.all()), limit, order=order, each=serialize
    )


def matched(rows, page: list[Any], limit: int) -> int:
    """How many rows the page was cut from: counted only when the page is full."""

    return len(page) if len(page) < page_size(limit) else rows.count()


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
    read cuts a list its handler derives whole, and, once a cut claims it,
    whether more follow."""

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
    order = (key for key in part.query.order_by if key.removeprefix("-") not in held)
    return part.order_by(*order).values("pk")[:count]


def page_of(
    rows: QuerySet | Combined | Sequence[Any],
    limit: int | None = None,
    *,
    order: tuple[str, ...] = (),
    maximum: int = MAX_PAGE_SIZE,
    then: Callable[[QuerySet], QuerySet] | None = None,
    each: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """One page of a list read: a queryset or a combined one, the rows its
    search finds, in the order its caller asked for, else the best match
    first, else the one its list declares first, else ``order``; or a list
    derived whole on every read, in its own order, answered whole with no
    ``limit``. ``then`` narrows the rows the filters and toggles kept by what
    depends on them all (one row per operation of those kept), and ``each``
    is what each row of the page is answered as. ``maximum`` is a page's
    ceiling where its list declares its own; an uncounted list reads one row
    past its page to learn whether more follow, and counts nothing."""

    scope = _claimed()
    limit = scope.limit if limit is None else limit
    size = len(rows) if limit is None and isinstance(rows, Sequence) else page_size(limit or 0, maximum=maximum)
    start = (scope.page - 1) * size
    total: int | None
    summed: dict[str, Any] = {}
    if isinstance(rows, Combined):
        # Uncounted, a page reads no row past the next page's first from any part.
        cut = None if scope.counted or scope.search or scope.totals or then else start + size + 1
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
        cut = list(rows[start : start + size + 1])
        page, more = cut[:size], len(cut) > size
        total = start + len(page) if not more and (page or not start) else rows.count() if scope.counted else None
    else:
        if scope.search is not None or scope.order or scope.keeps or scope.totals is not None:
            raise RuntimeError("A list derived whole has its own search, order and filters, so its read declares none.")
        page, more = list(rows[start : start + size]), start + size < len(rows)
        total = len(rows) if scope.counted else None
    scope.more = more
    if each is not None:
        page = [each(row) for row in page]
    return {
        "items": page,
        "count": len(page),
        "total": total,
        "truncated": more,
        # A list whose query has no page answers a top ``limit``, whose next
        # page nothing could read.
        "next": scope.page + 1 if more and scope.paged else None,
        "previous": scope.page - 1 if scope.page > 1 else None,
        **summed,
    }


def addressable(model, serialize, slug: str) -> dict[str, Any]:
    """One record by the slug every registered resource is addressed with."""

    try:
        row = model.objects.get(slug=slug)
    except model.DoesNotExist as exc:
        raise RecordNotFound("No record has that slug.") from exc
    return serialize(row, relationships=True)
