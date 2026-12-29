"""Every declared workflow's subjects, each read whole by its workflow's
name and its own key (``sequences.SequenceSpec.answer``), with the row its
instance is in Notifications as its reader reads it (``instances``): the one
answer the API, MCP and each page that draws a workflow share."""

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Final, NotRequired, TypedDict

from django.db.models import BooleanField, ExpressionWrapper, Q
from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.models import ApprovalState, WorkflowEnd, WorkflowInstance
from hq.domains.jobs.models import JobState

from . import run_reads
from .answer_fields import PageUrl
from .answers.managed import AskedAt
from .answers.page import ResourceCollection
from .asks import StandingAnswer
from .call_envelope import InstanceName
from .describe import Describe, listed
from .held_answer import HELD
from .instance_rows import asker, by_id, named_to, newest, newest_named, open_row, ref, rows, told, way
from .integration_specs import DetailRead, ListFilter, ListRead, ListSort, Named, ResourceSpec
from .labels import dotted, say
from .projection import iso, page_of, projected, projection_scope
from .quoted import Quoted
from .record_errors import RecordNotFound
from .resources import BoundedQuery, HeldText
from .security import Capability, Principal
from .sequence_steps import PERSON, Sequence, Step
from .sequences import SequenceSpec, declared, named
from .tone import Toned
from .ui import ended, unended
from .work_runs import ACTION_NEEDED, NOT_STARTED
lazy from .capabilities import command_spec
lazy from .dashboard import readable_notifications

if TYPE_CHECKING:
    from .findings.told import Told

# The resource that reads one workflow instance, the one that lists them, and the field an answer names one by.
SEQUENCES = "sequences"
INSTANCES = "workflow_runs"
# The state of one that has not ended, and the column that puts it first, as its index holds it.
OPEN = "open"
_IS_OPEN: Final = ExpressionWrapper(Q(ended_at__isnull=True), output_field=BooleanField())
NAMES_ITS_INSTANCE = "instance"


class PartAnswer(TypedDict):
    title: Annotated[str, Describe("What it is, in the words its page shows.")]
    standing: StandingAnswer
    ended: Annotated[str, Describe("When it finished, as ISO 8601; empty while it has not, or where nothing says.")]
    by: Annotated[str, Describe("Who moves it on: `person`, or the key of the provider HQ admits.")]


class StepAnswer(PartAnswer):
    parts: Annotated[list[PartAnswer], Describe("What it is made of, such as each check; empty for none.")]
    request: Annotated[
        str,
        Describe(
            f"The id of the held request it waits on or was settled by, which `{HELD}` reads what it does by; "
            "empty for none, or for none you may read."
        ),
    ]
    failed_before: Annotated[int, Describe("How many runs of it failed before the one it stands on.")]
    last_failed: Annotated[
        str, Describe(f"The id of the newest of those, which `{run_reads.RUNS}` reads why by; empty for none.")
    ]


class SequenceAnswer(TypedDict):
    """One subject's way through a declared workflow, as its page draws it."""

    key: Annotated[str, Describe("`<workflow>:<subject>`, the key to read one by.")]
    sequence: Annotated[str, Describe("The workflow's name, such as `app_update` or `deploy`.")]
    about: Annotated[str, Describe("What the subject's way is of, in the words its page leads with.")]
    said: Annotated[str, Describe("Its status and the operator's next step, as its page's first line.")]
    at: Annotated[str | None, Describe("The current step's title. Null once every step is done.")]
    next: Annotated[str | None, Describe("The title of the step that is the person's to take; null for none.")]
    live: Annotated[bool, Describe("Whether a step is under way. Read again until it ends.")]
    steps: Annotated[list[StepAnswer], Describe("Each step in order, with the state its own record gives.")]
    audit: Annotated[str, Describe("The audit log narrowed to its subject's record; empty where it names none.")]
    url: Annotated[str, Describe("Its one page in HQ, the same before it moves, while it does and once it ended.")]


class PressCall(TypedDict):
    """What a press sends, as ``execute_capability`` and the API's call take it."""

    target: NotRequired[Annotated[str, Describe("The record it acts on, where its command takes one.")]]
    payload: NotRequired[Annotated[dict[str, Any], Describe("The fields its instance already knows.")]]
    instance: NotRequired[InstanceName]


class PressAnswer(TypedDict):
    """The press of the person's next step, as the row in Notifications draws it."""

    capability: Annotated[str, Describe("The command the person's next step is taken by.")]
    offered: Annotated[bool, Describe("Whether its row offers it to you now.")]
    refusal: Annotated[str, Describe("Why its row draws it refused; empty while it is offered or not drawn.")]
    settles: Annotated[bool, Describe("Whether that refusal ends by itself, such as checks that finish.")]
    call: Annotated[
        PressCall | None,
        Describe(
            "What to send `capability` while it is offered: its target or its command's fields, and the "
            "instance it is the press of; null while it is not."
        ),
    ]


class InstanceAnswer(SequenceAnswer):
    """One subject's way through a declared workflow, as its page draws it,
    and the one row its instance is in Notifications."""

    instance: Annotated[
        str, Describe("`<workflow>:<key>` as HQ files its work, the name a finding and a Notifications row carry.")
    ]
    row: Annotated[
        str,
        Describe("Where its one row stands in Notifications: `run`, `approve`, `yours` or `waiting`; empty for none."),
    ]
    press: Annotated[
        PressAnswer | None, Describe("The press of the person's next step, as its row draws it; null for none.")
    ]


@dataclass(frozen=True, slots=True)
class Addressed:
    """What an address names (``addressed``), as its reader may read it."""

    spec: SequenceSpec[Any]
    # What its work is filed under.
    key: str
    way: Sequence
    # The instance, None while its reader may read of no work filed in it.
    row: WorkflowInstance | None
    # Its row in Notifications, the first where several wait there.
    item: Told | None
    # The key and the subject it is of, None once that is gone or the instance ended.
    subject: tuple[str, Any] | None = None

    @property
    def name(self) -> str:
        return f"{self.spec.name}:{self.key}"

    @property
    def current(self) -> bool:
        """Whether it is under way or waits for someone: its row is in
        Notifications, or a step of it is live. One that runs on a clock of its own
        (``SequenceSpec.clocked``) is at rest while it runs, and current once
        it failed, whose row may be folded under what caused it."""

        moving = self.way.at is not None and not self.way.under_way if self.spec.clocked else self.way.live
        return bool(self.way.steps) and (self.item is not None or moving)


class InstanceItem(TypedDict):
    """One time through a workflow, as Runs lists it."""

    id: Annotated[str, Describe(f"Its id, which `{SEQUENCES}` reads its steps by.")]
    url: PageUrl
    title: Annotated[str, Describe("What it is of.")]
    state: Annotated[str, Describe(ended(f"`{OPEN}`, or how it ended: {listed(WorkflowEnd)}"))]
    state_label: Annotated[str, Describe("`state` as its row says it, an open one's by the step it stands at.")]
    tone: Annotated[str, Describe("The tone `state_label` is drawn in.")]
    step: Annotated[str, Describe("The step it stands at, or stopped at; empty once every step is done.")]
    said: Annotated[
        str,
        Describe(
            "What that step says, such as where it failed and why, or what the last one changed; its name "
            "first where `state_label` leaves which it is unsaid. Empty for nothing."
        ),
    ]
    asked_by: Annotated[str, Describe("Who first asked in it; empty where HQ alone has.")]
    opened_at: AskedAt
    ended_at: Annotated[str | None, Describe("When it ended; null while it is open.")]
    duration_seconds: Annotated[
        float | None, Describe("How long its runs worked, in seconds; null while it is open, or with none.")
    ]


def state_word(spec: SequenceSpec[Any], way: Sequence, row: WorkflowInstance | None = None) -> Toned:
    """How a way stands, as its page's badge and its row on Runs say it: as
    ``row`` ended, else by the step it stands at; as rejected once a person's step was."""

    at, yours, ended_as = way.at, way.yours, row.ended_as if row is not None else None
    if at is not None and at.turned_down:
        return ApprovalState.REJECTED
    if ended_as and ended_as != WorkflowEnd.DONE:
        return WorkflowEnd(ended_as)
    if at is None or ended_as:
        return ACTION_NEEDED if any(step.standing.mark is ACTION_NEEDED for step in way.steps) else WorkflowEnd.DONE
    if (mark := at.standing.mark) is not None:
        return mark
    step = spec.declared(yours) if yours is not None else None
    # A person's step no press takes is an approval given on another page.
    approves = step is not None and (command_spec(step.takes).approves if step.takes else step.by == PERSON)
    if yours is None:
        return JobState.QUEUED
    return ApprovalState.PENDING if yours.held or approves else NOT_STARTED


def _line(way: Sequence, word: Toned, asker: str) -> str:
    """The one line a row says beside how it stands, ``word``: what the step
    it stands at says, else the last that said anything. That step is named
    where several could stand there and an approval's own word is not its state.
    ``asker``, whom the row names, is not named again."""

    step = way.at or next((each for each in reversed(way.steps) if each.detail), None)
    if step is None:
        return ""
    several = sum(each.by != PERSON for each in way.steps) > 1
    unsaid = way.at is not None and several and not isinstance(word, ApprovalState)
    return str(dotted(step.title if unsaid else "", unended(step.beside(asker).detail)))


def _item(row: WorkflowInstance, reader: Principal) -> InstanceItem:
    spec = named(row.workflow)
    if spec is None or (said := way(spec, row, reader)) is None:
        raise RecordNotFound(NO_WAY)
    word, asked_by = state_word(spec, said, row), asker(row, reader)
    # A wait for a person is between its runs, never in one.
    worked = [
        (run.completed_at - run.claimed_at).total_seconds() for run in row.runs if run.claimed_at and run.completed_at
    ]
    return {
        "id": str(row.pk),
        "url": spec.url(row),
        "title": Quoted(said.about),
        "state": row.ended_as or OPEN,
        "state_label": str(word.label),
        "tone": str(word.tone),
        "step": said.at.title if said.at is not None else "",
        "said": Quoted(_line(said, word, asked_by)),
        "asked_by": asked_by,
        "opened_at": iso(row.opened_at) or "",
        "ended_at": iso(row.ended_at),
        "duration_seconds": sum(worked) if row.ended_at and worked else None,
    }


def list_instances(*, principal: Principal, query: str = "", limit: int = 50) -> ResourceCollection:
    """Each time through a workflow ``principal`` may be told of (``instance_rows.told``)."""

    with projection_scope():
        item = partial(_item, reader=principal)
        found = rows().filter(told(principal), workflow__in=[spec.name for spec in declared()]).annotate(open=_IS_OPEN)
        if query:
            # What an open one is called is read live, never stored.
            live = [row.pk for row in found.filter(ended_at=None) if query.casefold() in item(row)["title"].casefold()]
            found = found.filter(Q(title__icontains=query) | Q(pk__in=live))
        return page_of(found, limit, each=item)


def get_instance(instance_id: str, *, principal: Principal) -> InstanceItem:
    """One of them by its id, as the list says it."""

    if (row := by_id(instance_id)) is None:
        raise RecordNotFound(NO_WAY)
    return _item(row, principal)


class InstanceQuery(BoundedQuery):
    query: HeldText = ""


def _open_first() -> tuple[str, ...]:
    """One still open leads those that ended, however long ago it opened."""

    now, ids = timezone.now(), []
    for ago, ends in (
        (5, {}),
        (1, {"ended_at": now, "ended_as": WorkflowEnd.DONE}),
        (3, {"ended_at": now, "ended_as": WorkflowEnd.DONE}),
    ):
        work = run_reads.applied(f"example-{ago}", "web", [])
        WorkflowInstance.objects.filter(operations=work).update(opened_at=now - timedelta(hours=ago), **ends)
        ids.append(str(work.instance_id))
    return tuple(ids)


class SequenceQuery(BoundedQuery):
    all: bool = Field(
        default=False,
        description="True for every subject, those at rest and those that never ran too; absent, only the "
        "subjects under way or waiting for you or an operator.",
    )


def list_sequences(*, principal: Principal, limit: int = 50, all: bool = False) -> ResourceCollection:
    """The subjects of every declared workflow ``principal`` may read
    (``SequenceSpec.now``) that are ``current``, workflow by workflow, or ``all`` of them."""

    with projection_scope():
        rows = {item["instance"]: item for item in reversed(readable_notifications(principal))}
        found = [
            _of_subject(spec, *each, spec.open().get, rows.get, principal)
            for spec in declared()
            for each in spec.now(principal).items()
        ]
        # A time through whose subject has gone on to another still waits while its row does.
        behind = rows.keys() - {each.name for each in found} - {None}
        last = newest_named(behind)

        def stored(name: str, live: bool) -> WorkflowInstance | None:
            row = last.get(name) if name in behind else _stored(name, live)
            return None if live and row is not None and row.ended_at is not None else row

        for name in sorted(behind):
            # One named by its id is that one, whatever stands under its name now.
            row = last.get(name) if ":" not in name else None
            # One whose row they may read and whose way they may not.
            with suppress(RecordNotFound):
                found.append(_named(row.name if row is not None else name, row, principal, stored, rows.get))
        return page_of([each for each in found if all or each.current], limit, each=_said)


def get_sequence(key: str, *, principal: Principal) -> InstanceAnswer:
    """The way ``key`` names (``addressed``)."""

    with projection_scope():
        return _said(addressed(key, principal))


@projected
def addressed(address: str, reader: Principal) -> Addressed:
    """What ``address`` names, for its read and its page alike: the subject
    ``<workflow>:<subject>`` or the instance ``<workflow>:<key>`` its work is
    filed under, open or the last that ended, or one instance by its id."""

    row = by_id(address)
    return _named(address if row is None else row.name, row, reader, _stored, partial(_row, reader))


def _stored(name: str, live: bool) -> WorkflowInstance | None:
    """The instance named ``name``, the open one alone where ``live``."""

    workflow, _, key = name.partition(":")
    return (open_row if live else newest)(workflow, key)


def _named(
    address: str,
    row: WorkflowInstance | None,
    reader: Principal,
    stored: Callable[[str, bool], WorkflowInstance | None],
    drawn: Callable[[str], Told | None],
) -> Addressed:
    """What ``address``, a workflow's name and a key, names, or ``row`` where
    its id did: one instance or each of a list's, by how ``stored`` reads them
    and ``drawn`` their rows in Notifications."""

    name, _, own = address.partition(":")
    if (spec := named(name)) is not None:
        if row is None or row.ended_at is None:
            found = spec.subject_of(own, reader)
            filed = spec.instance(*found) if found is not None else own
            # A key its own work alone is filed under (``filed_as``) names that work once it ended too.
            row = stored(f"{spec.name}:{filed}", found is not None and filed == found[0])
            under = row if row is not None and row.ended_at is None else None
            if found is not None and (row is None or under is not None or spec.waits_at(filed)):
                return _of_subject(spec, *found, lambda _filed: under, drawn, reader)
        if row is not None and (told := way(spec, row, reader)) is not None:
            told = replace(told, steps=tuple(_naming_the_next(spec, step, reader) for step in told.steps))
            return Addressed(spec, row.key, told, row, drawn(ref(row)))
    raise RecordNotFound(NO_WAY)


def _naming_the_next(spec: SequenceSpec[Any], step: Step, reader: Principal) -> Step:
    """``step``, naming the workflow that replaced it by the title its page has now."""

    if not (key := step.replaced_by):
        return step
    row = by_id(key) or _stored(key, live=False)
    found = way(spec, row, reader) if row is not None else None
    if found is None:
        return replace(step, standing=replace(step.standing, note="", url=""))
    return replace(step, standing=replace(step.standing, note=say(t"Replaced by {Quoted(found.about)}")))


# What a name that no instance has, and one its reader may not read, are both answered.
NO_WAY: Final = "No workflow's subject answers to that key."


def _row(reader: Principal, instance: str) -> Told | None:
    """The row of ``instance`` in Notifications as ``reader`` reads it, no other row's reader asked."""

    return next(iter(readable_notifications(reader, only=lambda item: item["instance"] == instance)), None)


def _of_subject(
    spec: SequenceSpec[Any],
    key: str,
    subject: Any,
    row_of: Callable[[str], WorkflowInstance | None],
    drawn: Callable[[str], Told | None],
    reader: Principal,
) -> Addressed:
    """``subject``, whose key is ``key``, in the open instance ``row_of`` reads
    by what files it, with the row in Notifications ``drawn`` reads by its name."""

    row = row_of(filed := spec.instance(key, subject))
    told = way(spec, row, reader) if row is not None else None
    item = drawn(f"{spec.name}:{filed}")
    return Addressed(
        spec, filed, told or named_to(spec.of(subject, key), reader), row if told else None, item, (key, subject)
    )


def _said(found: Addressed) -> InstanceAnswer:
    return {
        **found.spec.answer(found.way, found.row or found.key),
        "instance": found.name,
        "row": str(found.item["doing"]) if found.item is not None else "",
        "press": _press(found),
    }


def _press(found: Addressed) -> PressAnswer | None:
    if found.subject is None or not found.way.next:
        return None
    key, subject = found.subject
    if (press := found.spec.press(subject)) is None:
        return None
    links = found.item["presses"] if found.item else []
    link = next((each for each in links if each["capability"] == press.capability), None)
    offered = link is not None and not link.get("refusal")
    return {
        "capability": press.capability,
        "offered": offered,
        "refusal": str((link or {}).get("refusal") or ""),
        "settles": bool((link or {}).get("settles")),
        "call": _call(press.target or key, found.name) if offered else None,
    }


def _call(aim: Named, instance: str) -> PressCall:
    """The call of a press that names ``aim``, its target or its command's
    fields (a dotted name a field of a nested one), as ``instance`` offers it."""

    call: PressCall = {"instance": instance}
    if not isinstance(aim, Mapping):
        return {**call, "target": aim}
    payload: dict[str, Any] = {}
    for name, value in aim.items():
        *outer, last = name.split(".")
        held = payload
        for each in outer:
            held = held.setdefault(each, {})
        held[last] = list(value) if isinstance(value, tuple) else value
    return {**call, "payload": payload}


def resources() -> tuple[ResourceSpec, ...]:
    """The Runs section's resources: its work and runs, and each workflow
    those runs are steps of, each step linking the run that holds it."""

    return (
        *run_reads.resources(),
        ResourceSpec(
            SEQUENCES,
            "Workflows",
            "Each workflow that crosses outside systems, such as an app update or a deploy: every step in order, "
            "with the state its record gives, linked to its run, the held request it waits on, its row in "
            "Notifications, and whether its next press is offered. The list answers the subjects under way or waiting "
            "for you or an operator, and a unit on a timer only once it failed, so an empty list says nothing is under way; "
            "`all=true` answers every subject, those at rest too. Read one, at rest or not, by its own key or by "
            "its `instance`. Read-only.",
            Capability.READ,
            listing=ListRead(list_sequences, SequenceQuery, item=InstanceAnswer),
            detail=DetailRead(get_sequence, example="certificate_renewal:wildcard-example-com"),
            identifier="key",
            pass_principal=True,
        ),
        ResourceSpec(
            INSTANCES,
            "Workflow runs",
            f"Each time through a workflow, open or ended, as Runs lists it. `{SEQUENCES}` reads one whole by its id, "
            "and `work` lists every job and operation behind them.",
            Capability.READ,
            listing=ListRead(
                list_instances,
                InstanceQuery,
                InstanceItem,
                sorts=(
                    ListSort("open", "Open first", ("-open", "-opened_at"), example=_open_first),
                    ListSort("-open", "Open last", ("open", "-opened_at")),
                    *ListSort.both("-opened_at", "Newest first", "Oldest first"),
                ),
                filters=(
                    ListFilter(
                        "state",
                        "Status",
                        ((OPEN, "Open"), *WorkflowEnd.choices),
                        narrows=lambda states: (
                            Q(ended_as__in=states) | (Q(ended_at=None) if OPEN in states else Q(pk=None))
                        ),
                    ),
                ),
                counted=False,
            ),
            detail=DetailRead(get_instance),
            identifier="id",
            web_route="jobs:list",
            pass_principal=True,
        ),
    )
