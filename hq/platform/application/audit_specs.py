"""The audit log, as a searchable resource read a page at a time."""

from collections.abc import Mapping
from typing import Annotated, Any, TypedDict, override

from django.db.models import Case, CharField, F, Func, Q, QuerySet, TextField, Value, When
from django.db.models.expressions import Expression
from django.db.models.functions import Cast, Coalesce, Concat, NullIf, Replace
from pydantic import Field

from hq.platform.core.models import AuditLog, object_type_label
lazy from hq.domains.docs_index.models import DocumentationRecord
lazy from hq.platform.core.audit import (
    READ_REQUEST_AUDIT_TYPE,
    ROUTINE_EVENTS,
    audited_labels,
    derived_fields,
    private_fields,
)
lazy from hq.platform.core.audit_words import called, message_of, titled, who, withheld

from . import history
from .answer_fields import PageUrl
from .answers.page import ResourceCollection
from .command_fields import RequiredText
from .describe import Describe, listed
from .integration_specs import DetailRead, ListFilter, ListRead, ListSort, ListSpan, ListToggle, ResourceSpec
from .payload_words import path_words
from .projection import answered, guarded, iso, page_of
from .record_errors import RecordNotFound
from .records.fields import RecordId
from .resources import BoundedQuery
from .routes import reverse
from .search_contracts import SearchDefinition, lines, said
from .security import Capability, Principal
from .sensitivity import reads_whole, safe_records
from .ui import ended
lazy from .approvals import AUDIT_LABEL
lazy from .held_answer import awaiting_ids
lazy from .records.timeline import record_timeline


class AuditQuery(BoundedQuery):
    about: RequiredText | None = Field(
        default=None, max_length=200, description="Only the rows about the record with this key; absent, every row."
    )
    awaiting: bool = Field(default=False, description="True for only the requests still waiting for an operator.")
    events: bool = Field(
        default=False,
        description="True for one row per operation, its newest of those kept, in place of every row it wrote.",
    )


class AuditChange(TypedDict):
    """One row of the log: what was done to what, and by whom."""

    id: Annotated[int, Describe("The row's id, which its page names it by.")]
    url: PageUrl
    created_at: Annotated[str, Describe("When the row was written, an ISO 8601 date-time.")]
    action: Annotated[str, Describe(ended(f"What was done: {listed(AuditLog.Action.values)}"))]
    action_label: Annotated[str, Describe("What was done, in the words the log says it in.")]
    object_type: Annotated[str, Describe("The kind of record it was done to; empty for none.")]
    object_id: Annotated[str, Describe("That record's id; empty for none, or for a doc this reader may not read.")]
    object_repr: Annotated[
        str,
        Describe(
            "What that record was called when it was done; for a doc this reader may not read, only that it is one."
        ),
    ]
    message: Annotated[
        str,
        Describe("What it says happened; empty when it says nothing more, or is about a doc this reader may not read."),
    ]
    actor: Annotated[str, Describe("Who or what acted; empty for nobody recorded.")]


class AuditItem(AuditChange):
    """One row of the log, or with ``events`` one operation's line: what was
    done to what, by whom, where, and what else it changed."""

    title: Annotated[str, Describe("The entry's title: its record's name, else its operation.")]
    by: Annotated[str, Describe("Who started it, through which door, and who approved it, as the log says it.")]
    changed: Annotated[list[AuditChange], Describe("With `events`, the newest rows its operation changed; else none.")]
    more: Annotated[int, Describe("How many rows it changed past those in `changed`, which its page lists.")]
    source: Annotated[str, Describe(ended(f"Where it was recorded: {listed(dict(history.SOURCES))}"))]
    operation_id: Annotated[str, Describe("The operation it was written in; empty for a row of none.")]
    cause: Annotated[
        str, Describe("The operation that started this row's operation; empty for one that started itself.")
    ]
    trace: Annotated[
        str, Describe("The chain it is part of: its root operation's trace id, which every row of the chain carries.")
    ]
    subject: Annotated[str, Describe("The key of the record it is about; empty for a row about none.")]


def _change(event: AuditLog) -> AuditChange:
    return {
        "id": event.pk,
        "url": reverse("core:audit_detail", args=[event.pk]),
        "created_at": iso(event.created_at),
        "action": event.action,
        "action_label": event.get_action_display(),
        "object_type": event.object_type,
        "object_id": "" if withheld(event) else event.object_id,
        "object_repr": called(event),
        "message": message_of(event),
        "actor": who(event).actor,
    }


# The fields of an item its operation's line words.
_LINED = frozenset({"url", "action", "action_label", "message", "title", "by", "changed", "more"})


def _item(event: AuditLog, line: history.HistoryLine | None = None) -> AuditItem:
    """One row, titled and attributed by its line: an operation's, else its own."""

    line = line or history.HistoryLine(event.created_at, events=(event,))
    return {
        **_change(event),
        "url": reverse("core:audit_detail", args=[line.page.pk]),
        "action": line.action,
        "action_label": line.action_label,
        "message": line.message,
        "title": line.title,
        "by": line.who.words,
        "changed": [_change(row) for row in line.items],
        "more": line.more,
        # The annotation audit_rows adds; the model has no such field.
        "source": vars(event)["source"],
        "operation_id": event.operation_id,
        "cause": event.cause,
        "trace": event.trace,
        "subject": event.subject,
    }


def _of_untold_doc() -> Q:
    """The audit rows about a doc that is not safe now, whatever it was when
    the row was written, one since removed among them: nothing says it was."""

    safe = safe_records().annotate(key=Cast("pk", CharField())).values("key")
    return Q(object_type=audited_labels()[DocumentationRecord]) & ~Q(object_id="") & ~Q(object_id__in=safe)


def told(rows: QuerySet[AuditLog], principal: Principal) -> QuerySet[AuditLog]:
    """``rows`` of the audit log as ``principal`` may be told them, none left
    out: each about a doc it may not read is marked ``withheld``, which every
    reader of a row's words asks (``core.audit_words``). ``told_message`` is
    the message to order by, so an order tells no withheld one."""

    if reads_whole(principal):
        return rows.annotate(told_message=F("message"))
    untold = _of_untold_doc()
    return rows.annotate(
        withheld=Case(When(untold, then=Value(True)), default=Value(False)),
        told_message=Case(When(untold, then=Value("", output_field=TextField())), default=F("message")),
    )


def audit_rows(principal: Principal, *, about: str | None = None, awaiting: bool = False) -> QuerySet[AuditLog]:
    """The rows of the log one record or the approval queue narrows it to, as
    ``principal`` may be told them, each with where it was recorded."""

    rows = told(record_timeline(about) if about else AuditLog.objects.all(), principal)
    rows = rows.select_related("user").annotate(source=history.source_of_event())
    if awaiting:
        rows = rows.filter(
            action=AuditLog.Action.CREATED, object_type=AUDIT_LABEL, object_id__in=awaiting_ids(principal)
        )
    return rows


def list_audit(
    *, principal: Principal, about: str | None = None, awaiting: bool = False, events: bool = False, limit: int = 50
) -> ResourceCollection:
    """The log a page at a time, newest first, never counted; with
    ``events``, each operation once, as its line."""

    rows = guarded(audit_rows(principal, about=about, awaiting=awaiting))
    if not events:
        return page_of(rows, limit, each=_item)
    # Each line reads its operation's other rows from those the filters kept.
    kept: list[QuerySet[AuditLog]] = []

    def heads(found: QuerySet[AuditLog]) -> QuerySet[AuditLog]:
        kept.append(found)
        return history.heads(found)

    def items(events: list[AuditLog]) -> list[AuditItem]:
        # A reader keeping nothing a line words, as a page drawing its records does, is answered without them.
        if (asked := answered(AuditItem)) is not None and asked.isdisjoint(_LINED):
            return [_item(event) for event in events]
        lines = history.entries(events, within=kept[0]) if events else []
        line_of = {row.pk: line for line in lines for row in line.events}
        return [_item(event, line_of.get(event.pk)) for event in events]

    return page_of(rows, limit, then=heads, together=items)


def get_event(event_id: int, *, principal: Principal) -> AuditItem:
    """One row of the log by its id."""

    event = audit_rows(principal).filter(pk=event_id).first()
    if event is None:
        raise RecordNotFound("No audit row has that id.")
    return _item(event)


def _recorded(object_type: str, action: str = AuditLog.Action.UPDATED) -> tuple[tuple[int], tuple[()]]:
    """A row the log leaves out until its toggle is on, kept."""

    return (AuditLog.objects.create(action=action, object_type=object_type, object_repr="Example").pk,), ()


def _routine() -> tuple[tuple[int], tuple[()]]:
    action, object_type = next(iter(ROUTINE_EVENTS))
    return _recorded(object_type, action)


# A row's changes as JSON holds them, each mark and what a sentence has in its place.
_MARKS = (
    ('"],"', "; "),
    ('","', " to "),
    *((mark, "") for mark in '{}[]"'),
    ("_", " "),
    (":", ": "),
    (",", ", "),
    ("\\u2022", "\u2022"),
)


def _changed() -> Expression:
    """What a row that stored no message changed, HQ's own fields left out
    (``audit.derived_fields``), as "state: queued to claimed"."""

    changes = Func(F("metadata"), Value("$.changes"), function="json_extract", output_field=CharField())
    own = {label: sorted(derived_fields(label)) for label in sorted(set(audited_labels().values()))}
    words: Expression = Case(
        *(
            When(
                object_type=label,
                then=Func(changes, *(Value(f"$.{name}") for name in names), function="json_remove"),
            )
            for label, names in own.items()
            if names
        ),
        default=changes,
        output_field=CharField(),
    )
    # A result's snippet is cut from these words, so JSON's own marks go.
    for mark, instead in _MARKS:
        words = Replace(words, Value(mark), Value(instead))
    return words


def _tells_a_private_field(label: str) -> Q:
    """The rows about a ``label`` whose stored message lists a private field
    HQ itself fills (a balance a bank reports, a name copied beside its
    reference), as an older one does: no reader is told it (``message_of``)."""

    told = Q(pk__in=())
    for name in sorted(derived_fields(label) & private_fields(label)):
        told |= Q(message__contains=f"{path_words((name,))}: ")
    return Q(object_type=label) & told


class AuditSearch(SearchDefinition):
    """The log found by its rows' words as every reader says them, and never
    by words its reader is not told."""

    @override
    def words(self) -> Mapping[str, Expression]:
        action = said("action", {value: str(label) for value, label in AuditLog.Action.choices})
        kinds = sorted(set(audited_labels().values()))
        kind = said("object_type", {each: label for each in kinds if (label := object_type_label(each)) != each})
        relisted = [_tells_a_private_field(each) for each in kinds if derived_fields(each) & private_fields(each)]
        message = Case(*(When(each, then=_changed()) for each in (Q(message=""), *relisted)), default=said("message"))
        return {
            "title": Concat(action, Value(" "), Coalesce(NullIf(said("object_repr"), Value("")), kind)),
            "identifiers": lines(action, *map(said, ("object_type", "object_id", "operation_id"))),
            "body": lines(message),
        }

    @override
    def title(self, instance: Any) -> str:
        return titled(instance)

    @override
    def untold(self, principal: Principal) -> QuerySet[AuditLog] | None:
        return None if reads_whole(principal) else AuditLog.objects.filter(_of_untold_doc())


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "audit",
            "Audit log",
            "Security-sensitive audit entries indexed by HQ.",
            Capability.READ_AUDIT_LOG,
            listing=ListRead(
                list_audit,
                AuditQuery,
                AuditItem,
                sorts=(
                    *ListSort.both("-created_at", "Newest event", "Oldest event"),
                    *ListSort.both("object_type", "Type"),
                    *ListSort.both("user__username", "User"),
                    *ListSort.both("action", "Action"),
                    ListSort("message", "Message A–Z", ("told_message",)),
                    ListSort("-message", "Message Z–A", ("-told_message",)),
                ),
                filters=(
                    ListFilter("source", "Where", history.SOURCES, tools=history.TOLD_BY),
                    ListFilter("action", "Action", AuditLog.Action.choices),
                    # Every row of one chain (``AuditLog.trace``), asked by its id.
                    ListFilter(history.CHAIN, "Chain", typed=True, lookup="trace", pattern=history.CHAIN_PATTERN),
                ),
                # Off until asked for: an ask for a fresh reading, or routine work, changes nothing.
                toggles=(
                    ListToggle(
                        "reads",
                        "Read requests",
                        "True for the asks for a fresh reading too; absent, they are left out.",
                        Q(),
                        lambda: _recorded(READ_REQUEST_AUDIT_TYPE),
                        unasked=~history.read_requests(),
                    ),
                    ListToggle(
                        "routine",
                        "Routine work",
                        "True for the work HQ did on its own that changed nothing too; absent, it is left out.",
                        Q(),
                        _routine,
                        unasked=~history.routine(),
                    ),
                ),
                counted=False,
                span=ListSpan("created_at", "Written"),
            ),
            detail=DetailRead(get_event, example=1),
            identifier="id",
            identifier_type=RecordId,
            pass_principal=True,
            search=AuditSearch.of(
                AuditLog,
                "pk",
                (),
                badge_field="type_label",
                timestamp_field="created_at",
            ),
            web_route="core:audit_list",
        ),
    )
