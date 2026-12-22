"""The open problems as ``get_findings`` answers them: each action the tool call that carries it out.

An agent cannot follow a web path, so each action is a call built from what the
finding holds, never read back out of a URL but for the workflow instance a
press names there, which no other field of the finding holds. One none of these
derives is left out.
"""

from dataclasses import asdict
from typing import Annotated, Any, Literal, NotRequired, TypedDict, cast
from urllib.parse import parse_qs, urlsplit

from pydantic import ConfigDict, with_config

from hq.platform.application.action_links import INVESTIGATIONS, READ_NOW_CAPABILITY
from hq.platform.application.answer_fields import SchemaVersion
from hq.platform.application.cadence import CONTROLLER_REFRESH
from hq.platform.application.call_envelope import InstanceName
from hq.platform.application.capabilities import command_spec
from hq.platform.application.describe import Describe
from hq.platform.application.findings.derived import (
    NODE_READ,
    FindingFacts,
    FindingsSummary,
    finding_facts,
    narrowed_findings,
)
from hq.platform.application.findings.model import Finding, SaidEvidence, said_fact
from hq.platform.application.findings.steps import ByHand, Do, Press
from hq.platform.application.json_schemas import Written, as_written
from hq.platform.application.security import Principal
from hq.platform.application.sequence_steps import INSTANCE
from hq.platform.application.workflow_contracts import ActionLink

# The shape get_findings answers in, apart from the API's: it moves when this shape does.
AGENT_FINDINGS_SCHEMA_VERSION = 11

_CLOSED = ConfigDict(extra="forbid")

# Each finding carries its evidence and every call that acts on it, so an
# answer holds the most severe few unless asked for more, whatever the estate
# and its extensions raise. The API answers every one: its query is the same,
# so absent is the door's to read.
FIRST_FINDINGS = 2
type Label = Annotated[str, Describe("What the call does, in plain words.")]


@with_config(_CLOSED)
class CapabilityArguments(TypedDict):
    name: Annotated[str, Describe("The capability to run.")]
    target: Annotated[str | None, Describe("The record it runs on; null for a capability that takes none.")]
    payload: Annotated[
        dict[str, Any],
        Describe(
            "The fields HQ already knows. Add an `idempotency_key` where the effect is not `read`, and "
            "any field `describe_capabilities` marks required."
        ),
    ]
    instance: NotRequired[InstanceName]


@with_config(_CLOSED)
class CapabilityCall(TypedDict):
    """A command, run through ``execute_capability``."""

    label: Label
    tool: Literal["execute_capability"]
    arguments: CapabilityArguments
    effect: Annotated[
        str,
        Describe(
            "What running it does, in its command's own terms: `read`, `read_request`, `remote_write` or "
            "`infrastructure_change`. A `destructive` one is never offered. Any but `read` takes an "
            "`idempotency_key` in its payload."
        ),
    ]


@with_config(_CLOSED)
class TopologyArguments(TypedDict):
    focus: Annotated[str, Describe("The finding's subject, the node the trace starts from.")]
    direction: NotRequired[Annotated[str, Describe("Which way the trace follows the edges.")]]
    depth: NotRequired[Annotated[int, Describe("How many hops the trace follows.")]]


@with_config(_CLOSED)
class TopologyCall(TypedDict):
    """A trace of the topology around the finding's subject, read through ``get_topology``."""

    label: Label
    tool: Literal["get_topology"]
    arguments: TopologyArguments


@with_config(_CLOSED)
class RecordArguments(TypedDict):
    name: Annotated[str, Describe("The kind of record to read.")]
    identifier: Annotated[str, Describe("The record's identifier, the finding's subject.")]


@with_config(_CLOSED)
class RecordCall(TypedDict):
    """One record, read through ``get_resource``."""

    label: Label
    tool: Literal["get_resource"]
    arguments: RecordArguments


@with_config(_CLOSED)
class FindingsArguments(TypedDict):
    rule: Annotated[str, Describe("The finding's rule, so only its check runs.")]


@with_config(_CLOSED)
class FindingsCall(TypedDict):
    """This read again, narrowed to one rule, through ``get_findings``."""

    label: Label
    tool: Literal["get_findings"]
    arguments: FindingsArguments


type Call = CapabilityCall | TopologyCall | RecordCall | FindingsCall


@with_config(_CLOSED)
class AgentPress(TypedDict):
    """A command HQ runs, as the call that runs it."""

    kind: Annotated[Literal["press"], Describe("A command HQ runs, through `call`.")]
    call: CapabilityCall
    refusal: Annotated[
        str, Describe("Why HQ would refuse the call now, in its command's words; empty when it would take it.")
    ]


type AgentStep = AgentPress | Annotated[dict[str, Any], Written(ByHand)] | Annotated[dict[str, Any], Written(Do)]


@with_config(_CLOSED)
class AgentFinding(FindingFacts):
    """One finding, its every action a tool call."""

    evidence: Annotated[
        list[SaidEvidence],
        Describe("What it rests on, a labeled line each, naming a record by its name alone."),
    ]
    steps: Annotated[
        list[AgentStep],
        Describe(
            "What to do about it, in order: a command HQ runs (`press`), a command the operator runs on their own "
            "machine (`run`), or what to do in words (`do`)."
        ),
    ]
    check: Annotated[
        list[Call],
        Describe("The calls that read again what it rests on and run its check, in order; empty for none."),
    ]
    offers: Annotated[list[RecordCall], Describe("Reads of its subject to make before acting.")]
    investigations: Annotated[
        list[TopologyCall], Describe("Traces around its subject: its neighborhood and what depends on it.")
    ]


@with_config(_CLOSED)
class AgentFindings(TypedDict):
    """What ``get_findings`` answers."""

    schema_version: SchemaVersion
    rule: Annotated[str | None, Describe("The rule the read was narrowed to; null for all rules.")]
    summary: FindingsSummary
    findings: Annotated[list[AgentFinding], Describe("The problems, most severe first.")]


def _command(
    label: str, capability: str, target: str, payload: dict[str, Any] | None = None, url: str = ""
) -> CapabilityCall:
    # A target where the capability takes one, or execute_capability refuses the call.
    spec = command_spec(capability)
    takes = bool(target) and bool(spec.target)
    arguments: CapabilityArguments = {"name": capability, "target": target if takes else None, "payload": payload or {}}
    # The workflow instance the press belongs to, which its address names.
    if instance := next(iter(parse_qs(urlsplit(url).query).get(INSTANCE, ())), ""):
        arguments["instance"] = instance
    return {"label": label, "tool": "execute_capability", "arguments": arguments, "effect": spec.effect}


def _trace(link: ActionLink, finding: Finding) -> TopologyCall | None:
    investigation = INVESTIGATIONS.get(link.name)
    if investigation is None or not finding.subject:
        return None
    arguments: TopologyArguments = {"focus": finding.subject}
    if investigation.direction:
        arguments["direction"] = investigation.direction
    if investigation.depth is not None:
        arguments["depth"] = investigation.depth
    return {"label": link.label, "tool": "get_topology", "arguments": arguments}


def _read(link: ActionLink, finding: Finding) -> RecordCall | None:
    # A read of the subject's own page; a page elsewhere (its connection's
    # settings, outside documentation) has no record to read.
    if link.name != "open" or not finding.subject:
        return None
    return {
        "label": link.label,
        "tool": "get_resource",
        "arguments": {"name": NODE_READ, "identifier": finding.subject},
    }


def _check(finding: Finding) -> list[Call]:
    """Read again what it rests on, where it asks to, then run its check."""

    again: FindingsCall = {"label": "Run its check", "tool": "get_findings", "arguments": {"rule": finding.rule}}
    if finding.read_now is None:
        return [again]
    payload = {field: value for field, value in asdict(finding.read_now).items() if value}
    return [_command(CONTROLLER_REFRESH.words(), READ_NOW_CAPABILITY, "", payload), again]


def _unique[T: Call](calls: list[T | None]) -> list[T]:
    kept: list[T] = []
    for call in calls:
        if call is not None and all(
            call["tool"] != seen["tool"] or call["arguments"] != seen["arguments"] for seen in kept
        ):
            kept.append(call)
    return kept


def _steps(finding: Finding) -> tuple[list[AgentStep], list[ActionLink]]:
    """Its steps as an agent takes them, and each press that runs no command
    but opens a page (a row's page that offers each of its presses, the
    playbooks a refused press waits on), which is no step an agent can take
    and is read as an offer is: its subject's record, else nothing, its
    refusal said as the finding's ``no_help_reason``."""

    steps: list[AgentStep] = []
    pages: list[ActionLink] = []
    for step in finding.steps:
        if not isinstance(step, Press):
            steps.append(as_written(step))
        elif not (link := step.link).capability:
            pages.append(link)
        else:
            call = _command(link.label, link.capability, link.target, url=link.url)
            steps.append({"kind": "press", "call": call, "refusal": link.refusal})
    return steps, pages


def agent_finding(finding: Finding) -> AgentFinding:
    steps, pages = _steps(finding)
    return {
        **finding_facts(finding),
        "evidence": [said_fact(*fact) for fact in finding.evidence],
        "steps": steps,
        "check": _check(finding),
        "offers": _unique([_read(link, finding) for link in (*finding.offers, *pages)]),
        "investigations": _unique([_trace(link, finding) for link in finding.investigations]),
    }


def agent_findings(*, principal: Principal, **narrowing: object) -> AgentFindings:
    """The open problems as ``get_findings`` answers them, the most severe
    ``FIRST_FINDINGS`` without a ``limit``; ``narrowing`` is ``FindingsQuery``'s."""

    if narrowing.get("limit") is None:
        narrowing["limit"] = FIRST_FINDINGS
    read = narrowed_findings(principal=principal, **narrowing)
    return cast(AgentFindings, read.answer(AGENT_FINDINGS_SCHEMA_VERSION, agent_finding))
