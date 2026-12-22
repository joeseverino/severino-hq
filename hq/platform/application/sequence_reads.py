"""Every declared workflow's subjects, each read whole by its workflow's
name and its own key (``sequences.SequenceSpec.answer``), with the row its
instance is on Needs you as its reader reads it (``instances``): the one
answer the API, MCP and each page that draws a workflow share."""

from collections.abc import Mapping
from typing import Annotated, Any, NotRequired, TypedDict

from . import run_reads
from .asks import StandingAnswer
from .call_envelope import InstanceName
from .describe import Describe
from .integration_specs import DetailRead, ListRead, Named, ResourceSpec
from .projection import page_of, projection_scope
from .record_errors import RecordNotFound
from .resources import BoundedQuery
from .security import Capability, Principal
from .sequences import SequenceSpec, declared, named
lazy from .dashboard import readable_queue
lazy from .decisions import doing

# The resource that reads one workflow instance, and the field an answer names one by.
SEQUENCES = "sequences"
NAMES_ITS_INSTANCE = "instance"


class PartAnswer(TypedDict):
    title: Annotated[str, Describe("What it is, in the words its page shows.")]
    standing: StandingAnswer
    by: Annotated[str, Describe("Who moves it on: `person`, or the key of the provider HQ admits.")]
    told: Annotated[bool, Describe("Whether an event told HQ how it stands since its record was last read.")]


class StepAnswer(PartAnswer):
    parts: Annotated[list[PartAnswer], Describe("What it is made of, such as each check; empty for none.")]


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


class PressCall(TypedDict):
    """What a press sends, as ``execute_capability`` and the API's call take it."""

    target: NotRequired[Annotated[str, Describe("The record it acts on, where its command takes one.")]]
    payload: NotRequired[Annotated[dict[str, Any], Describe("The fields its instance already knows.")]]
    instance: NotRequired[InstanceName]


class PressAnswer(TypedDict):
    """The press of the person's next step, as the row on Needs you draws it."""

    capability: Annotated[str, Describe("The command the person's next step is taken by.")]
    offered: Annotated[bool, Describe("Whether its row offers it to you now.")]
    refusal: Annotated[str, Describe("Why its row draws it refused; empty while it is offered or not drawn.")]
    settles: Annotated[bool, Describe("Whether that refusal ends by itself, such as a run in the way ending.")]
    call: Annotated[
        PressCall | None,
        Describe(
            "What to send `capability` while it is offered: its target or its command's fields, and the "
            "instance it is the press of; null while it is not."
        ),
    ]


class InstanceAnswer(SequenceAnswer):
    """One subject's way through a declared workflow, as its page draws it,
    and the one row its instance is on Needs you."""

    instance: Annotated[
        str, Describe("`<workflow>:<key>` as HQ files its work, the name a finding and a Needs you row carry.")
    ]
    row: Annotated[
        str,
        Describe("Where its one row stands on Needs you: `run`, `approve`, `yours` or `waiting`; empty for none."),
    ]
    press: Annotated[
        PressAnswer | None, Describe("The press of the person's next step, as its row draws it; null for none.")
    ]


def list_sequences(*, principal: Principal, limit: int = 50) -> dict[str, Any]:
    """Every subject of every declared workflow ``principal`` may read (``SequenceSpec.now``), workflow by workflow."""

    with projection_scope():
        page = page_of([(spec, key) for spec in declared() for key in spec.now(principal)], limit)
        rows = _rows(principal)
        return {**page, "items": [_answer(spec, key, rows, principal) for spec, key in page["items"]]}


def get_sequence(key: str, *, principal: Principal) -> InstanceAnswer:
    """The way ``<workflow>:<subject>`` names, or the instance ``<workflow>:<key>`` its work is filed under."""

    name, _, subject = key.partition(":")
    with projection_scope():
        spec = named(name)
        own = ""
        if spec is not None:
            own = subject if subject in spec.now(principal) else (spec.subject_of(subject, principal) or ("",))[0]
        if spec is None or not own:
            raise RecordNotFound("No workflow's subject answers to that key.")
        return _answer(spec, own, _rows(principal), principal)


def _rows(principal: Principal) -> Mapping[str, Mapping[str, Any]]:
    """Each row on Needs you as ``principal`` reads it, by the instance it is the row of."""

    return {item["instance"]: item for item in readable_queue(principal) if item["instance"]}


def _answer(
    spec: SequenceSpec[Any], key: str, rows: Mapping[str, Mapping[str, Any]], reader: Principal
) -> InstanceAnswer:
    subject = spec.now(reader)[key]
    instance = f"{spec.name}:{spec.instance(key, subject)}"
    row = rows.get(instance)
    pressed = next_press.capability if (next_press := spec.press(subject)) and spec.read(key, reader).next else ""
    link = next(
        (
            step["link"]
            for step in (row or {}).get("steps", ())
            if step["kind"] == "press" and step["link"]["capability"] == pressed
        ),
        None,
    )
    offered = link is not None and not link.get("refusal")
    press: PressAnswer | None = (
        {
            "capability": pressed,
            "offered": offered,
            "refusal": str((link or {}).get("refusal") or ""),
            "settles": bool((link or {}).get("settles")),
            "call": _call(next_press.target or key, spec.instance(key, subject) and instance) if offered else None,
        }
        if next_press is not None and pressed
        else None
    )
    return {
        **spec.answer(key, reader),
        "instance": instance,
        "row": str(doing(row)) if row is not None else "",
        "press": press,
    }


def _call(aim: Named, instance: str) -> PressCall:
    """The call of a press that names ``aim``, its target or its command's
    fields (a dotted name a field of a nested one), as ``instance`` offers it."""

    call: PressCall = {"instance": instance} if instance else {}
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
            "Each workflow that crosses outside systems, such as an app update or a deploy, for each subject in "
            "progress: every step in order, with the state its record gives, linked to its run, the row it is on "
            "Needs you, and whether its next press is offered. Read one by its own key or by its `instance`. "
            "Read-only.",
            Capability.READ,
            listing=ListRead(list_sequences, BoundedQuery, InstanceAnswer),
            detail=DetailRead(get_sequence, InstanceAnswer, example="certificate_renewal:wildcard-example-com"),
            identifier="key",
            pass_principal=True,
        ),
    )
