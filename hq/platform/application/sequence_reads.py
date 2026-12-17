"""Every declared workflow's subjects, each read whole by its workflow's
name and its own key (``sequences.SequenceSpec.answer``), with the row its
instance is on Needs you as its reader reads it (``instances``): the one
answer the API, MCP and each page that draws a workflow share."""

from collections.abc import Mapping
from typing import Annotated, Any, TypedDict

from . import run_reads
from .describe import Describe
from .integration_specs import DetailRead, ListRead, ResourceSpec
from .projection import page_of, projection_scope
from .record_errors import RecordNotFound
from .resources import BoundedQuery
from .security import Capability, Principal
from .sequences import SequenceAnswer, SequenceSpec, declared, named
lazy from .dashboard import readable_queue
lazy from .decisions import doing


class PressAnswer(TypedDict):
    """The press of the person's next step, as the row on Needs you draws it."""

    capability: Annotated[str, Describe("The command the person's next step is taken by.")]
    offered: Annotated[bool, Describe("Whether its row offers it to you now.")]
    refusal: Annotated[str, Describe("Why its row draws it refused; empty while it is offered or not drawn.")]
    settles: Annotated[bool, Describe("Whether that refusal ends by itself, such as a run in the way ending.")]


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
    """Every subject of every declared workflow, workflow by workflow."""

    with projection_scope():
        page = page_of([(spec, key) for spec in declared() for key in spec.now()], limit)
        rows = _rows(principal)
        return {**page, "items": [_answer(spec, key, rows) for spec, key in page["items"]]}


def get_sequence(key: str, *, principal: Principal) -> InstanceAnswer:
    """The way ``<workflow>:<subject>`` names, or the instance ``<workflow>:<key>`` its work is filed under."""

    name, _, subject = key.partition(":")
    with projection_scope():
        spec = named(name)
        subjects = spec.now() if spec is not None else {}
        found = (
            subject
            if subject in subjects
            else next(
                (own for own, each in subjects.items() if spec is not None and spec.instance(own, each) == subject),
                None,
            )
        )
        if spec is None or found is None:
            raise RecordNotFound("No workflow's subject answers to that key.")
        return _answer(spec, found, _rows(principal))


def _rows(principal: Principal) -> Mapping[str, Mapping[str, Any]]:
    """Each row on Needs you as ``principal`` reads it, by the instance it is the row of."""

    return {item["instance"]: item for item in readable_queue(principal) if item["instance"]}


def _answer(spec: SequenceSpec[Any], key: str, rows: Mapping[str, Mapping[str, Any]]) -> InstanceAnswer:
    subject = spec.now()[key]
    instance = f"{spec.name}:{spec.instance(key, subject)}"
    row = rows.get(instance)
    next_press = spec.press(subject) if spec.read(key).next is not None else None
    pressed = next_press.capability if next_press is not None else ""
    link = next(
        (
            step["link"]
            for step in (row or {}).get("steps", ())
            if step["kind"] == "press" and step["link"]["capability"] == pressed
        ),
        None,
    )
    press: PressAnswer | None = (
        {
            "capability": pressed,
            "offered": link is not None and not link.get("refusal"),
            "refusal": str((link or {}).get("refusal") or ""),
            "settles": bool((link or {}).get("settles")),
        }
        if pressed
        else None
    )
    return {
        **spec.answer(key),
        "instance": instance,
        "row": str(doing(row)) if row is not None else "",
        "press": press,
    }


def resources() -> tuple[ResourceSpec, ...]:
    """The Runs section's resources: its work and runs, and each workflow
    those runs are steps of, each step linking the run that holds it."""

    return (
        *run_reads.resources(),
        ResourceSpec(
            "sequences",
            "Workflows",
            "Each workflow that crosses outside systems, such as an app update or a deploy, for each subject in "
            "progress: every step in order, with the state its record gives, linked to its run, the row it is on "
            "Needs you, and whether its next press is offered. Read one by its own key or by its `instance`. "
            "Read-only.",
            Capability.READ,
            listing=ListRead(list_sequences, BoundedQuery, InstanceAnswer),
            detail=DetailRead(get_sequence, InstanceAnswer),
            identifier="key",
            pass_principal=True,
        ),
    )
