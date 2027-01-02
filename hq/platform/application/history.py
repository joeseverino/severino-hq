"""One history across what HQ did and what its readings saw change.

Each source dates its own events in its own place: the audit log what anyone
did through HQ and when a reading's records changed (``inventory._record_change``),
GitHub its deployments, Docker when each container last started. The audit log
page lays them on one line, and a drift finding asks it what happened near when
it was first seen. Read only from what is already stored; nothing here polls.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from hashlib import blake2s
from itertools import pairwise
from typing import Any
from uuid import UUID

from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
    Window,
)
from django.db.models.functions import RowNumber
from django.utils import timezone

from hq.domains.control_plane.observations.portainer import RuntimeRecord
lazy from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
lazy from hq.domains.docs_index.models import DocumentationRecord
lazy from hq.platform.core.audit import READ_REQUEST_AUDIT_TYPE, ROUTINE_EVENTS, audited_labels, object_type_plural
lazy from hq.platform.core.audit_words import called, message_of, operation_title, subject_reference, titled, who
lazy from hq.platform.core.models import AuditLog, object_type_label
lazy from hq.platform.core.tracing import chain_of

from .derivations import written_with
from .doors import Attribution
from .entity_links import container_link, kind_label
from .facts import records_of
from .figured import Figure
from .labels import Listed, lower_first, short_commit
from .moments import Span, epoch, moment
from .projection import read_once
from .quoted import Quoted
from .references import Reference, pages_of
from .routes import reverse
from .tables import Cell, DataTable, Field, Group, Row
from .ui import counted
from .url_query import with_query
from .web_addresses import web_url
lazy from . import deploy_outcomes
lazy from .github_estate import repositories
lazy from .held_answer import request_url
lazy from .infrastructure import declared_resources
lazy from .instances import workflow_of
lazy from .inventory import READING_AUDIT_TYPE
lazy from .work_runs import run_url

# How far either side of a moment counts as near it.
NEAR = timedelta(hours=6)
# The most moments one read answers.
MOMENTS = 200
# The actions a person or HQ took that change something. Views, sign-ins and
# routine connection probes are left out of "near": a drift explained by a
# page view is noise.
_CHANGES = ("created", "updated", "deleted", "settings_changed", "failed", "imported", "uploaded")

# The most of what one event changed that a line of the history carries. The
# rest are counted beside them and listed on the event's own page, so what a
# page reads and draws grows with its events, never with one event's size.
SHOWN = 5

# The audit list's filter to every row of one chain, by its id, and the ids it takes.
CHAIN = "chain"
CHAIN_PATTERN = r"^[A-Za-z0-9_.:-]{0,128}$"
# What every page that draws a chain heads it: its rows are the audit log's entries.
ENTRIES = "Audit entries"

# How far a run of like moments reaches back from its newest: a host's boot
# or a `compose up` starts every container it holds within a few minutes, so
# a quarter of an hour holds a slow host's whole start, while starts an hour
# apart (two deploys, a crash and its restart) stay two events.
RUN = timedelta(minutes=15)

# The columns of every table of history (``partials/_history_table.html``),
# the audit log's among them: each heading and its column's css. ``WHO`` is
# the column a reader who may not read the audit log is not shown. Action
# stands only in a wide box, since a narrow row says it in its name.
COLUMNS = (
    ("Type", ""),
    ("Time", "date-col key-col"),
    ("User", "optional-col"),
    ("Action", "wide-only"),
    ("Message", ""),
)
WHO = "User"

# Where an entry was recorded, as the audit page filters by it.
THROUGH_HQ = "hq"
OUTSIDE_HQ = "outside"
DEPLOYS = "deploy"
CONTAINERS = "container"
SOURCES = (
    (THROUGH_HQ, "Done in HQ"),
    (OUTSIDE_HQ, "Changed outside HQ"),
    (DEPLOYS, "Deploys"),
    (CONTAINERS, "Containers"),
)
# The sources that live in a connection's reading rather than in the audit log, each with that reading.
TOLD_BY: Mapping[str, tuple[str, ...]] = frozendict(
    {DEPLOYS: ("github.repository",), CONTAINERS: ("portainer.container",)}
)
EXTERNAL = frozenset(TOLD_BY)


def source_of_event():
    """The source an audit row belongs to, as a query expression.

    A reading that found its records changed is the one thing in the log that
    happened outside HQ; everything else was done through it.
    """

    return Case(
        When(
            Q(action=AuditLog.Action.OBSERVED, object_type=READING_AUDIT_TYPE),
            then=Value(OUTSIDE_HQ),
        ),
        default=Value(THROUGH_HQ),
        output_field=CharField(),
    )


@dataclass(frozen=True, slots=True)
class Moment:
    at: datetime
    # Where it was recorded: "HQ", "Reading", "Deploy", "Container".
    source: str
    title: str
    detail: str = ""
    url: str = ""
    # Who dated it, when it is not HQ's own log.
    actor: str = ""
    # What a run of moments like it counts, and what happened to them all:
    # ("container", "containers", "started on docker-host-01"). Moments that share it, from
    # one source, within ``RUN``, read as one event. Empty: always its own.
    like: tuple[str, str, str] | tuple[()] = ()

    @property
    def external(self) -> bool:
        return bool(web_url(self.url))

    @property
    def page(self) -> str:
        """The page in HQ the moment is shown on, without the place on it, or nothing."""

        return "" if self.external else self.url.partition("#")[0]


@dataclass(frozen=True, slots=True)
class HistoryLine:
    """One line of the history: an event, or a moment another source dated.

    An event is the rows one chain of operations wrote that were read, newest
    first (``AuditLog.trace``), or a row that belongs to none. Its own rows
    are the ones about an operation itself (a job's ending, an approval's
    request and decision: the row whose object is the operation's id); the
    rest are the items it changed. A chain of one operation reads the newest
    ``SHOWN`` items beneath it and counts the others in ``kinds``; a chain of
    several reads each operation beneath it as a step, in the order they ran.
    """

    at: datetime
    events: tuple[Any, ...] = ()
    moment: Moment | None = None
    # The event a row is read beneath, by its fold: set on an item's own line.
    under: str = ""
    # How many items of each object type the event changed, every one, newest type first.
    kinds: tuple[tuple[str, int], ...] = ()
    # The event whose items past those shown this line counts.
    rest: HistoryLine | None = None
    # A run of like moments, newest first, read as one event (``RUN``).
    burst: tuple[Moment, ...] = ()
    # Each operation of a chain of several, oldest first, as a line of its own.
    steps: tuple[HistoryLine, ...] = ()
    # Where its title, and each row beneath it, opens (``_step_pages``).
    opens: str = ""
    # A later step's: how long after its chain's first step it was, "" at the moment of the one before it.
    later: str | None = None

    @property
    def own(self) -> tuple[Any, ...]:
        return tuple(event for event in self.events if event.operation_id and event.object_id == event.operation_id)

    @property
    def head(self) -> Any:
        """The row the event is named by and opens to, if one row stands for it."""

        own = self.own
        if own:
            return own[0]
        return self.events[0] if len(self.events) == 1 else None

    @property
    def event(self) -> Any:
        return self.head

    @property
    def page(self) -> Any:
        """The row whose page reads the whole event: its head, else its newest row."""

        head = self.head
        return head if head is not None else self.events[0]

    @property
    def items(self) -> tuple[Any, ...]:
        """What the event changed, newest first, as many as a line carries."""

        if len(self.events) < 2 or self.steps:
            return ()
        own = set(map(id, self.own))
        return tuple(event for event in self.events if id(event) not in own)[:SHOWN]

    @property
    def counts(self) -> tuple[tuple[str, int], ...]:
        """How many items of each object type it changed, newest type first."""

        # A row alone is the event itself, whatever operation wrote it.
        if len(self.events) < 2:
            return ()
        if self.kinds:
            return self.kinds
        return tuple(Counter(item.object_type for item in self.items).items())

    @property
    def total(self) -> int:
        """How many items it changed, shown or not; a run, how many moments it holds."""

        if self.burst:
            return len(self.burst)
        if self.steps:
            return len(self.steps)
        return sum(count for _kind, count in self.counts)

    @property
    def shown(self) -> tuple[HistoryLine, ...]:
        """The lines read beneath it: its newest ``SHOWN`` items, or moments of a run."""

        fold = self.fold
        if self.burst:
            return tuple(HistoryLine(item.at, moment=item, under=fold) for item in self.burst[:SHOWN])
        if self.steps:
            return tuple(replace(step, under=fold) for step in self.steps)
        return tuple(HistoryLine(item.created_at, events=(item,), under=fold, opens=self.opens) for item in self.items)

    @property
    def more(self) -> int:
        """How many of its items its line leaves to its page: none of a chain's steps."""

        if self.steps:
            return 0
        return self.total - min(self.total, SHOWN) if self.burst else self.total - len(self.items)

    @property
    def more_words(self) -> str:
        """The count of what its line leaves out, in what it counts."""

        if self.burst and (like := self.burst[0].like):
            noun, nouns, _ = like
            return counted(self.more, f"more {noun}", f"more {nouns}")
        return counted(self.more, "more change", "more changes")

    @property
    def grouped(self) -> bool:
        """Whether lines fold beneath this one: never beneath a line it is folded under."""

        return bool(self.burst or self.items or self.steps) and not self.under

    @property
    def url(self) -> str:
        """Where the line's title opens, or nothing when it has nowhere to go.

        An event opens the workflow its work is filed in, else its entry; a
        step of a chain filed in none its operation or its record. The row
        counting what a fold leaves out opens the log of every row of its
        operation. A moment opens what it names; a run of them the one page
        all its moments are shown on, when they share one.
        """

        if self.rest is not None:
            return self.rest.rest_url
        if self.burst:
            pages = {item.page for item in self.burst}
            return pages.pop() if len(pages) == 1 else ""
        if self.moment is not None:
            return self.moment.url
        return self.opens or self.entry_url

    @property
    def entry_url(self) -> str:
        """Its own row's entry, else its newest row's, which reads its whole chain."""

        return reverse("core:audit_detail", args=[self.page.pk]) if self.events else ""

    @property
    def rest_url(self) -> str:
        """The list of everything this line's fold leaves out, or nothing when no page lists it."""

        if self.burst:
            return self.url
        return chain_url(self.page.trace)

    @property
    def pk(self) -> int | None:
        """The row's id for selection; an event no one row stands for, or a moment, has none."""

        head = self.head
        return head.pk if head is not None else None

    @property
    def fold(self) -> str:
        """The id its items name, to be read beneath it."""

        if self.burst:
            first = self.burst[0]
            return f"run-{blake2s(repr((first.source, first.like, first.at)).encode(), digest_size=6).hexdigest()}"
        return f"event-{self.events[-1].pk}" if self.grouped else ""

    @property
    def lines(self) -> tuple[HistoryLine, ...]:
        """This line, then a line of each item beneath it, and one counting the rest."""

        # A run whose moments share no page has no list of the rest to open,
        # so its title's count says how many it holds and no row counts them.
        rest = (HistoryLine(self.at, under=self.fold, rest=self),) if self.more and self.rest_url else ()
        return (self, *self.shown, *rest)

    @property
    def title(self) -> str:
        """What the event was: a chain's first step, else its own row's name, its operation's words or what it changed."""

        name, after = self.named
        return f"{name}{after}"

    @property
    def named(self) -> tuple[str, str]:
        """``title`` as what it names and the words after that name, so a page
        draws the name in bold and the words after it as text."""

        if self.steps:
            return self.steps[0].named
        if self.burst and (like := self.burst[0].like):
            noun, nouns, happened = like
            return f"{counted(self.total, noun, nouns)} {happened}", ""
        head = self.head
        if head is not None and head.object_repr:
            return called(head), ""
        newest = head or self.events[0]
        named = operation_title(newest)
        if named:
            return named, ""
        if head is not None:
            return head.type_label, ""
        # Nothing declared its words, so the event is named by what it changed.
        return called(newest) or newest.type_label, f" and {counted(self.total - 1, 'more', 'more')}"

    @property
    def type_label(self) -> str:
        head = self.steps[0].head if self.steps else self.head
        if head is None:
            return ""
        kind = _record_kind(head) if head.object_type == audited_labels()[ManagedResource] else ""
        said = kind_label(kind) if kind else head.type_label
        # Said once, where its title is no more than its kind.
        return said if called(head) not in ("", said) else ""

    @property
    def who(self) -> Attribution:
        """Who did what its line says: the row its action comes from (``page``).
        Who started a chain and who approved it are said by its record's page."""

        return who(self.page)

    @property
    def action(self) -> str:
        """How it came out: its own row's action, else its newest row's."""

        return self.page.action

    @property
    def state(self) -> AuditLog.Action | str:
        """Its action as the member its pill is drawn from; an action HQ no
        longer names stays its word, drawn in no tone."""

        return AuditLog.Action(self.action) if self.action in AuditLog.Action.values else self.action

    @property
    def action_label(self) -> str:
        state = self.state
        return state.label if isinstance(state, AuditLog.Action) else state

    @property
    def message(self) -> str:
        """What its own row said beyond its action, else what it changed, by type."""

        head = self.head
        if head is not None:
            said = message_of(head)
            return "" if said == self.action_label else said
        return ", ".join(
            counted(count, lower_first(object_type_label(kind)), lower_first(object_type_plural(kind)))
            if kind
            else counted(count, "event")
            for kind, count in self.counts
        )


@dataclass(frozen=True, slots=True)
class HistoryGroup:
    """Lines of history under one heading of a table's rows; ``folds`` is the
    row they start folded away under. A group with no label is a table's only one."""

    lines: tuple[HistoryLine, ...]
    label: str = ""
    folds: str = ""
    # The id a link to its lines names.
    id: str = ""


def columns(*, hide_who: bool = False) -> tuple[Field[Any], ...]:
    """The headings of a table of history, without who did each where ``hide_who``."""

    return tuple(Field(heading, css=css) for heading, css in COLUMNS if not (hide_who and heading == WHO))


def table(
    label: str,
    groups: Iterable[HistoryGroup],
    headings: tuple[Field[Any], ...],
    *,
    selectable: bool = False,
    sorted_by: str | None = None,
    here: str = "",
) -> DataTable:
    """The table of history ``{% data_table %}`` draws: each event's line, then
    the lines folded beneath it, under ``headings`` (``COLUMNS``, the Who column
    left out where the reader may not read the audit log). A group that starts
    folded away folds each of its rows under its heading. A title that opens
    ``here``, the page the table is drawn on, opens its own entry instead."""

    who = any(column.label == WHO for column in headings)
    return DataTable(
        label,
        headings,
        groups=tuple(
            Group(
                group.label,
                tuple(
                    _row(
                        line,
                        who=who,
                        folded=group.folds,
                        key=line.pk if selectable and not line.rest else None,
                        here=here,
                    )
                    for event in group.lines
                    for line in event.lines
                ),
                counted=True,
                folds=group.folds,
                id=group.id,
            )
            for group in groups
        ),
        selectable=selectable,
        sorted_by=sorted_by,
    )


def _record_kind(row: Any) -> str:
    """The kind of the record an audit row is about, "" once HQ holds it no more."""

    about = subject_reference(row.subject)
    return next((each.kind for each in declared_resources() if each.key == about.identity), "")


def _row(line: HistoryLine, *, who: bool, folded: str, key: Any, here: str) -> Row:
    """One line as its row: what it was, when, who, how it came out and what it
    said; on a phone only What and When stay, so What's second line says how it
    came out, in the action's own word, which the Action column says wider."""

    folds, under = ("", folded) if folded else (line.fold if line.grouped else "", line.under)
    if line.rest is not None:
        return Row((Cell(line.rest.more_words, line.url),), across=True, folds=folds, folded=under)
    if (moment := line.burst[0] if line.burst else line.moment) is not None:
        title = (
            Cell(line.title, line.url, role="data", fold=True)
            if line.burst
            else Cell(moment.title, line.url, external=moment.external, role="data")
        )
        person, outcome = Cell(moment.actor), Cell.toned(moment.source, "neutral")
        said = Cell(moment.detail, muted=True, role="data")
    else:
        action = Cell(line.action_label, muted=True, shows="narrow")
        name, after = line.named
        title = Cell(
            Quoted(name),
            next((url for url in (line.url, line.entry_url) if url.partition("#")[0] != here), ""),
            after=after,
            name=True,
            fold=line.grouped,
            count=line.total if line.grouped and line.head is not None else None,
            lines=(Cell(line.type_label, muted=True, parts=Listed(action)) if line.type_label else action,),
        )
        person = line.who.cell
        state = line.state
        outcome = Cell.state(state) if isinstance(state, AuditLog.Action) else Cell.toned(state, "neutral")
        # The row's own text as stored, which an older release may have worded.
        said = Cell(Quoted(line.message), muted=True, role="data")
    when = (
        Cell(Figure(line.later, epoch(line.page.created_at)) if line.later else "", muted=True, blank=not line.later)
        if line.later is not None
        else Cell(moment=line.at, muted=True)
    )
    return Row((title, when, *((person,) if who else ()), outcome, said), key=key, folds=folds, folded=under)


def moments(*, since: datetime, until: datetime | None = None) -> tuple[Moment, ...]:
    """Every change dated between ``since`` and ``until``, newest first."""

    until = until or timezone.now()
    found = [*_recorded(since, until), *external(EXTERNAL, since=since, until=until)]
    return tuple(sorted(found, key=lambda item: item.at, reverse=True)[:MOMENTS])


def near(at: datetime, *, limit: int = 5) -> tuple[Moment, ...]:
    """What happened close to ``at``, closest first."""

    around = moments(since=at - NEAR, until=at + NEAR)
    return tuple(sorted(around, key=lambda item: abs(item.at - at))[:limit])


def external(sources: Iterable[str], *, since: datetime | None = None, until: datetime | None = None) -> list[Moment]:
    """The deploys and container starts HQ's readings hold, within the bounds."""

    wanted = set(sources)
    found = []
    if DEPLOYS in wanted:
        found += _deploys(since, until)
    if CONTAINERS in wanted:
        found += _starts(since, until)
    return found


def heads(rows: QuerySet) -> QuerySet:
    """One row per event in ``rows``: the newest of each chain's, and every
    row that belongs to none.

    A row is a chain's newest unless one of its siblings in ``rows`` came
    later, so a page of these is a page of events, read from the indexes on
    ``created_at`` and ``trace`` with nothing counted.
    """

    later = rows.order_by().filter(
        Q(created_at__gt=OuterRef("created_at")) | Q(created_at=OuterRef("created_at"), pk__gt=OuterRef("pk")),
        trace=OuterRef("trace"),
    )
    return rows.filter(Q(trace="") | ~Exists(later))


def entries(
    events: Sequence[Any], found: Iterable[Moment] = (), *, within: QuerySet | None = None, steps: bool = False
) -> list[HistoryLine]:
    """Events and moments on one line, newest first.

    ``events`` is one row per event (``heads``), newest first; each chain's
    other rows are read from ``within``, in one query, so it lists what the
    event changed. Without ``within`` each row is a line of its own, which
    opens its entry. A chain read as ``steps`` opens each step where a chain
    of several does, even a chain of one.
    """

    chains: dict[str, dict[str, list[Any]]] = {}
    kinds: dict[str, dict[str, int]] = {}
    traces = {event.trace for event in events if event.trace}
    if within is not None and traces:
        for row in _newest_of_each_kind(within, traces):
            chains.setdefault(row.trace, {}).setdefault(row.operation_id, []).append(row)
            if not row.own_row:
                kinds.setdefault(row.operation_id, {}).setdefault(row.object_type, row.of_kind)
    opens = _step_pages(chains.values(), alone=steps)
    lines: list[HistoryLine] = [
        _chain(event, chains.get(event.trace) or {event.operation_id: [event]}, kinds, opens, steps_alone=steps)
        for event in events
    ]
    lines += runs(found)
    lines.sort(key=lambda line: line.at, reverse=True)
    return lines


def _chain(
    event: Any,
    steps: dict[str, list[Any]],
    kinds: dict[str, dict[str, int]],
    opens: dict[str, str],
    *,
    steps_alone: bool = False,
) -> HistoryLine:
    """The line of ``event``'s chain: its one operation's, else each
    operation a step beneath it, oldest first."""

    lines = [
        HistoryLine(
            rows[0].created_at,
            events=tuple(rows),
            kinds=tuple(kinds.get(operation, {}).items()),
            opens=opens.get(operation, ""),
        )
        for operation, rows in steps.items()
    ]
    if len(lines) == 1 and not steps_alone:
        return lines[0]
    ordered = sorted(lines, key=lambda line: (line.events[-1].created_at, line.events[-1].pk))
    since = [f"+{Span(line.page.created_at - ordered[0].page.created_at)}" for line in ordered]
    ordered[1:] = [
        replace(line, later="" if said == before else said)
        for line, (before, said) in zip(ordered[1:], pairwise(since), strict=True)
    ]
    if len(ordered) == 1:
        return ordered[0]
    every = tuple(sorted((row for line in lines for row in line.events), key=_newest))
    return HistoryLine(event.created_at, events=every, steps=tuple(ordered))


def chain(trace: str, among: QuerySet | None = None) -> tuple[HistoryLine, ...]:
    """The operations of the chain ``trace``, oldest first, each a line with
    what it changed beneath it, of its rows in ``among`` (every row by default)."""

    return _chain_of((AuditLog.objects.all() if among is None else among).filter(trace=trace))


def chains_made(*work: ApprovalRequest | OperationRequest) -> tuple[HistoryLine, ...]:
    """``chain`` of each chain ``work`` was made in, once, oldest first: a run's
    page draws the press, the approval and the merge that set it going, and
    what it set going itself. Queued work holds its chain; a held change's is
    that of the row that made it."""

    labels = audited_labels()
    held = {chain_of(getattr(each, "traceparent", "")) for each in work} - {""}
    made = AuditLog.objects.filter(
        object_type__in={labels[type(each)] for each in work},
        object_id__in=[str(each.pk) for each in work],
        action=AuditLog.Action.CREATED,
    ).exclude(trace="")
    return _chain_of(AuditLog.objects.filter(Q(trace__in=held) | Q(trace__in=made.values("trace"))))


def _chain_of(rows: QuerySet) -> tuple[HistoryLine, ...]:
    rows = rows.select_related("user")
    found = entries(list(heads(rows)), within=rows, steps=True)
    return tuple(step for line in reversed(found) for step in line.steps or (line,))


def chain_url(trace: str) -> str:
    """The audit log narrowed to every row of the chain ``trace``, or nothing for none."""

    return with_query(reverse("core:audit_list"), {CHAIN: trace}) if trace else ""


def _newest(row: Any) -> tuple[float, int]:
    return (-row.created_at.timestamp(), -row.pk)


def _step_pages(chains: Iterable[dict[str, list[Any]]], *, alone: bool) -> dict[str, str]:
    """The page each operation of ``chains`` opens, by its id: that of the
    workflow the work it asked for, decided or did is filed in
    (``workflow_of``). Filed in none, a step of several, or one read ``alone``,
    opens that work's own page (``_work_page``), else its record's (``_record``)."""

    asked, held = (audited_labels()[model] for model in (OperationRequest, ApprovalRequest))
    names = {
        operation: [*(row.object_id for row in rows if row.object_type == held), operation]
        + [row.object_id for row in rows if row.object_type == asked]
        for steps in chains
        for operation, rows in steps.items()
        if operation
    }
    ids = _uuids({name for each in names.values() for name in each})
    work = {
        str(each.pk): each
        for model in (ApprovalRequest, OperationRequest)
        for each in (model._default_manager.filter(pk__in=ids).select_related("instance") if ids else ())
    }
    about = {operation: [work[name] for name in each if name in work] for operation, each in names.items()}
    pages = {
        operation: link.url
        for operation, found in about.items()
        if (link := next(filter(None, map(workflow_of, found)), None)) is not None
    }
    for operation, each in about.items():
        if each and operation not in pages:
            pages[operation] = _work_page(each[0])
    records = {
        operation: record
        for steps in chains
        if alone or len(steps) > 1
        for operation, rows in steps.items()
        if operation and operation not in pages and (record := _record(rows)) is not None
    }
    opened = pages_of(records.values())
    return {operation: opened.get(record, "") for operation, record in records.items()} | pages


def _work_page(work: ApprovalRequest | OperationRequest) -> str:
    """The page that holds the whole of ``work``: a held request's entry, or an operation's."""

    if isinstance(work, ApprovalRequest):
        return request_url(work.pk)
    return run_url(str(work.pk))


def _uuids(operations: Iterable[str]) -> list[UUID]:
    """The operations a queued request can be: those named by a uuid."""

    return [named for named in map(_uuid, operations) if named is not None]


def _uuid(operation: str) -> UUID | None:
    try:
        return UUID(operation)
    except ValueError:
        return None


def _record(rows: list[Any]) -> Reference | None:
    """The one record a step's ``rows`` are about: its own rows' ``subject``,
    else the rest's (a merge's, never the run it queued), as ``subject_reference``
    reads it; None for a step about several, which its entry lists."""

    own = HistoryLine(rows[0].created_at, events=tuple(rows)).own
    about = {row.subject for row in own if row.subject} or {row.subject for row in rows if row.subject}
    return subject_reference(about.pop()) if len(about) == 1 else None


def runs(found: Iterable[Moment]) -> list[HistoryLine]:
    """Moments as lines, newest first: each run of like ones (``Moment.like``,
    from one source, within ``RUN`` of the run's newest) as one line, every
    other moment a line of its own."""

    gathered: list[list[Moment]] = []
    open_runs: dict[tuple[str, tuple[str, ...]], list[Moment]] = {}
    for item in sorted(found, key=lambda each: each.at, reverse=True):
        key = (item.source, item.like)
        run = open_runs.get(key) if item.like else None
        if run is not None and run[0].at - item.at <= RUN:
            run.append(item)
            continue
        run = [item]
        gathered.append(run)
        if item.like:
            open_runs[key] = run
    return [
        HistoryLine(run[0].at, burst=tuple(run)) if len(run) > 1 else HistoryLine(run[0].at, moment=run[0])
        for run in gathered
    ]


def _newest_of_each_kind(within: QuerySet, traces: Iterable[str]) -> QuerySet:
    """The chains' rows a line can carry, newest first, each counted with its kind.

    The newest ``SHOWN`` of each operation's own rows and of each object type
    it changed, which hold the newest ``SHOWN`` items of all: the rows read
    grow with the page, the steps of a chain and the types of record, never
    with what one operation changed.
    """

    own = ExpressionWrapper(Q(object_id=F("operation_id")), output_field=BooleanField())
    kind = (F("trace"), F("operation_id"), own, F("object_type"))
    return (
        within.filter(trace__in=traces)
        .annotate(
            own_row=own,
            place=Window(RowNumber(), partition_by=kind, order_by=(F("created_at").desc(), F("pk").desc())),
            of_kind=Window(Count("pk"), partition_by=kind),
        )
        .filter(place__lte=SHOWN)
        .order_by("-created_at", "-pk")
    )


def read_requests() -> Q:
    """The rows that are an ask for a fresh reading, as a filter."""

    return Q(object_type=READ_REQUEST_AUDIT_TYPE)


def routine() -> Q:
    """HQ looking with nobody asking: the rows ``prune_routine`` removes in time."""

    kinds = Q(pk__in=[])
    for action, object_type in ROUTINE_EVENTS:
        kinds |= Q(action=action, object_type=object_type)
    return kinds & Q(user__isnull=True)


def recent(of: QuerySet[AuditLog], *, limit: int) -> list[HistoryLine]:
    """The newest ``limit`` events of ``of``, read requests and routine work left out."""

    rows = of.select_related("user").exclude(read_requests()).exclude(routine())
    page = list(heads(rows).order_by("-created_at", "-pk")[:limit])
    return entries(page, within=rows)


@dataclass(frozen=True)
class Acts:
    """The records ``ids`` names, of any of ``object_types``, whose first audit
    row (of ``action``, and changing the field ``changed``, given either) says
    who did each."""

    object_types: tuple[str, ...]
    ids: Iterable[object]
    action: str = ""
    changed: str = ""
    # Who each record says did it itself, for one no row records.
    own: Mapping[str, Attribution] = field(default_factory=dict)


def who_did_each(*asked: Acts) -> list[dict[str, Attribution]]:
    """Who did each act ``asked`` names, by id, for each of ``asked`` in its
    order, read in one query: a page naming records of several kinds asks once, and a record of one kind
    is never taken for another's of the same id. A part of the page asking
    again for any of ``asked``, alone or with others, is answered by that one
    query (``read_once``)."""

    wanted = [frozenset(str(one) for one in acts.ids) for acts in asked]
    keys = [
        f"history.who_did_each:{(acts.object_types, sorted(ids), acts.action, acts.changed)!r}"
        for acts, ids in zip(asked, wanted, strict=True)
    ]
    found = read_once("|".join(keys), lambda: _who_did_each(asked, wanted))
    for key, each in zip(keys, found, strict=True):
        # Kept as a call asking for that part alone keeps it.
        read_once(key, partial(list, (each,)))
    return [{**acts.own, **each} for acts, each in zip(asked, found, strict=True)]


def _who_did_each(asked: Sequence[Acts], ids: Sequence[frozenset[str]]) -> list[dict[str, Attribution]]:
    each = []
    for place, (acts, wanted) in enumerate(zip(asked, ids, strict=True)):
        # Asked about no record it still asks, so a page costs the same
        # whether it names none or many.
        condition = Q(object_type__in=acts.object_types) & (Q(object_id__in=wanted) if wanted else Q(pk__lt=0))
        if acts.action:
            condition &= Q(action=acts.action)
        if acts.changed:
            condition &= Q(metadata__changes__has_key=acts.changed)
        each.append((place, condition))
    found: list[dict[str, Attribution]] = [{} for _ in asked]
    rows = AuditLog.objects.filter(Q(*(condition for _place, condition in each), _connector=Q.OR))
    if any(acts.action == AuditLog.Action.CREATED for acts in asked):
        rows = rows.annotate(retried=_made_in_its_like())
    # Which act a row answers, which only a call asking for several has to be told.
    if len(each) > 1:
        rows = rows.annotate(asked=Case(*(When(condition, then=Value(place)) for place, condition in each)))
    labels = {label for acts in asked for label in acts.object_types}
    records = frozenset(model._meta.db_table for model, label in audited_labels().items() if label in labels)
    # A record's audit row is written in the transaction that writes the
    # record, and changes after only when its user is deleted, a write to the
    # user table read with it: who did each moves with the records.
    reading = written_with(AuditLog._meta.db_table, records) if len(records) == len(labels) else nullcontext()
    with reading:
        # A record has few rows of an act, so the first is kept as they are read.
        for row in rows.select_related("user").order_by("created_at", "pk"):
            answers = found[getattr(row, "asked", 0)]
            if row.object_id not in answers:
                answers[row.object_id] = replace(who(row), retried=getattr(row, "retried", False))
    return found


def _made_in_its_like() -> Exists:
    """Whether a row that created a record was written in the operation of an earlier one of the same
    kind and name: the same work, which HQ asked for again as that ended. A step that only follows another is named apart."""

    earlier = AuditLog.objects.filter(
        action=AuditLog.Action.CREATED,
        object_type=OuterRef("object_type"),
        object_id=OuterRef("operation_id"),
        object_repr=OuterRef("object_repr"),
    )
    return Exists(earlier.exclude(object_id=OuterRef("object_id")).exclude(object_repr=""))


def asking(model: type, records: Iterable[Any], *, changed: str = "") -> Acts:
    """The audit rows that created each of ``records`` (or first changed its
    field ``changed``: a decision's), of ``model``, under its audit label,
    read with others' by ``who_did_each``. Each record holds who asked for it,
    which answers for work HQ asked itself for: that leaves no row."""

    label, held = audited_labels()[model], list(records)
    ids = [record.pk for record in held]
    if changed:
        return Acts((label,), ids, AuditLog.Action.UPDATED, changed)
    own = {str(record.pk): Attribution(record.requested_actor, record.requested_interface) for record in held}
    return Acts((label,), ids, AuditLog.Action.CREATED, own=own)


def asked_by(model: type, records: Iterable[Any]) -> dict[str, Attribution]:
    """Who asked for each of ``records`` (a held change, a queued operation),
    by id (``asking``)."""

    (found,) = who_did_each(asking(model, records))
    return found


def changes(since: datetime, until: datetime):
    """The audit rows that changed something, as the history counts them."""

    return (
        AuditLog.objects.filter(created_at__gte=since, created_at__lte=until)
        .annotate(source=source_of_event())
        .filter(Q(action__in=_CHANGES) | Q(source=OUTSIDE_HQ))
    )


def _recorded(since: datetime, until: datetime) -> list[Moment]:
    # Told to every reader of a finding alike, an agent among them, so it names
    # no doc: a doc's own edit moves nothing HQ manages.
    docs = Q(object_type=audited_labels()[DocumentationRecord])
    events = changes(since, until).exclude(docs).select_related("user").order_by("-created_at")[:500]
    return [
        Moment(event.created_at, "Reading", f"{called(event)}: {message_of(event)}")
        if event.source == OUTSIDE_HQ
        else Moment(
            event.created_at,
            "HQ",
            titled(event),
            detail=who(event).words,
        )
        for event in events
    ]


def _between(stamp: object, since: datetime | None, until: datetime | None) -> datetime | None:
    at = moment(stamp)
    if at is None or (since is not None and at < since) or (until is not None and at > until):
        return None
    return at


def _deploys(since: datetime | None, until: datetime | None) -> list[Moment]:
    found = []
    for name, repository in repositories().items():
        for deployment in repository.deployments:
            # GitHub makes a deployment before anyone approves it, so a deploy is
            # dated by its end. One since replaced keeps only when it was made.
            replaced = deployment.state == "inactive"
            ended = deployment.ended_at or (deployment.created_at if replaced else deployment.state_at)
            at = _between(ended, since, until) if deployment.ended else None
            if at is None:
                continue
            went = replaced or deploy_outcomes.went_live(deployment)
            sha = short_commit(deployment.sha)
            environment = deployment.environment or "an environment"
            found.append(
                Moment(
                    at,
                    "Deploy",
                    f"Deployed {sha} to {environment}" if went else f"Deploy of {sha} to {environment} did not finish",
                    detail=name,
                    url=web_url(deployment.url),
                    actor="GitHub",
                    like=("deploy", "deploys", f"of {name} to {environment}"),
                )
            )
    return found


def _starts(since: datetime | None, until: datetime | None) -> list[Moment]:
    found = []
    for record in records_of(RuntimeRecord):
        at = _between(record.started_at, since, until)
        if at is not None:
            found.append(
                Moment(
                    at,
                    "Container",
                    f"{record.container} started on {record.host}",
                    # Its row on its machine's page: a start is dated for every
                    # container, tracked or not.
                    url=container_link(record.host, record.container).url,
                    actor="Docker",
                    like=("container", "containers", f"started on {record.host}"),
                )
            )
    return found
