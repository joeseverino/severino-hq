"""A finding as a reader is told it: one shape, read from the finding, its rule
and the work on it here alone, whichever page, answer or tool tells it.

A surface that says less names the fields it leaves out (``Leaving``), so a
field is described once and means one thing at every door.
"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import cache, cached_property
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    NotRequired,
    TypeAliasType,
    TypedDict,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

from pydantic import ConfigDict, GetCoreSchemaHandler, with_config
from pydantic_core import CoreSchema

from ..action_links import INVESTIGATIONS, READ_NOW_CAPABILITY, Press
from ..answer_fields import Since
from ..asks import StandingAnswer
from ..call_envelope import InstanceName
from ..decisions import Doing, doing
from ..describe import Describe, listed
from ..json_schemas import as_written
from ..projection import iso
from ..tone import Tone
from ..url_query import with_query
from ..workflows import WrittenAction
from .derived import NODE_READ, offered_finding
from .fold import as_one, beneath_causes, finding_key, said_beneath
from .model import ITS_KIND, Fact, Finding, FindingEvidence, written_fact
from .rules import rule_for
from .steps import ByHand, Do, OfferedPress, WrittenReason, WrittenSteps
lazy from .. import instances
lazy from ..cadence import CONTROLLER_REFRESH
lazy from ..domains import all_domains
lazy from ..instances import Stands
lazy from ..notification_sources import finding_why, raising_section
lazy from ..notifications import item_key, item_revision
lazy from ..routes import reverse
lazy from ..sequence_steps import INSTANCE

if TYPE_CHECKING:
    from ..security import Principal


_CLOSED = ConfigDict(extra="forbid")

type Label = Annotated[str, Describe("What the call does, in plain words.")]
type For = Annotated[
    Literal["press", "check", "read"],
    Describe(
        "What it is for: `press` settles the finding, `check` reads again what it rests on or runs its check, "
        "and `read` looks around its subject before acting."
    ),
]


@with_config(_CLOSED)
class CapabilityArguments(TypedDict):
    name: Annotated[str, Describe("The capability to run.")]
    target: Annotated[str | None, Describe("The record it runs on; null when it takes none.")]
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
    does: For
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
    refusal: Annotated[
        str, Describe("Why HQ would refuse the call now, in its command's words; empty when it would take it.")
    ]
    held: Annotated[bool, Describe("Whether the call waits for an operator's approval rather than running.")]


@with_config(_CLOSED)
class TopologyArguments(TypedDict):
    focus: Annotated[str, Describe("The finding's subject, the node the trace starts from.")]
    direction: NotRequired[Annotated[str, Describe("Which way the trace follows the edges.")]]
    depth: NotRequired[Annotated[int, Describe("How many hops the trace follows.")]]


@with_config(_CLOSED)
class TopologyCall(TypedDict):
    """A trace of the topology around the finding's subject, read through ``get_topology``."""

    label: Label
    does: For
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
    does: For
    tool: Literal["get_resource"]
    arguments: RecordArguments


@with_config(_CLOSED)
class FindingsArguments(TypedDict):
    rule: Annotated[str, Describe("The finding's rule, so only its check runs.")]


@with_config(_CLOSED)
class FindingsCall(TypedDict):
    """This read again, narrowed to one rule, through ``get_findings``."""

    label: Label
    does: For
    tool: Literal["get_findings"]
    arguments: FindingsArguments


type Call = CapabilityCall | TopologyCall | RecordCall | FindingsCall


class Told(TypedDict):
    """A finding as a reader is told it."""

    key: Annotated[str, Describe("Its key, the same at every read while it is open, which dismissing it names it by.")]
    rule: Annotated[str, Describe("The rule that found it, as the `rule` filter takes it.")]
    source_id: Annotated[str, Describe("The stable id of the part of HQ it comes from, such as `containers`.")]
    source: Annotated[str, Describe("The part of HQ it comes from, in words, such as `Containers`.")]
    node: Annotated[
        str | None,
        Describe("The id of the map node it is about. Null when it is about a whole type or check."),
    ]
    scope: Annotated[
        str | None,
        Describe("The record type, reading type or check it is about as a whole; null when it has none."),
    ]
    affected_scopes: Annotated[list[str], Describe("Other record types or reading types it bears on.")]
    title: Annotated[str, Describe("The problem, or what needs doing, in a line.")]
    severity: Annotated[str, Describe(f"How serious it is: {listed(Tone)}, most severe first.")]
    gist: Annotated[
        str,
        Describe("What was read of this one, in a short sentence under its title. Empty where the title says it all."),
    ]
    count: Annotated[int, Describe("How many items it covers, at least 1.")]
    evidence: Annotated[list[FindingEvidence], Describe("What it rests on, a labeled line each.")]
    subject: Annotated[
        WrittenAction | None, Describe("The thing it is about, as a link to its own page; null for none.")
    ]
    url: Annotated[str, Describe("The page where it is dealt with.")]
    action: Annotated[
        str,
        Describe(
            "Its main action: the button that opens it, such as `Open containers`, else the first command HQ runs for it. Empty for neither."
        ),
    ]
    presses: Annotated[
        list[WrittenAction],
        Describe("The commands HQ runs for it and the decisions this reader may take on it, in order."),
    ]
    steps: WrittenSteps
    no_help_reason: WrittenReason
    links: Annotated[list[WrittenAction], Describe("Read-only pages to look into it, such as where it sits.")]
    calls: Annotated[
        list[Call],
        Describe(
            "What can be done about it as tool calls, in order: each command HQ runs for it, what reads again what "
            "it rests on and runs its check, then the reads around its subject."
        ),
    ]
    instance: Annotated[
        str | None,
        Describe(
            "The workflow instance it is the row of, `<workflow>:<key>`, which the `sequences` read reads by: "
            "where it stands and whether its next press is offered. Null for none."
        ),
    ]
    notice: Annotated[bool, Describe("Whether it only reports something, with nothing to resolve.")]
    since: Since
    observed_at: Annotated[str, Describe("When the reading it is drawn from was taken, in ISO 8601; empty for none.")]
    doing: Doing
    dismissed: Annotated[
        bool,
        Describe(
            "Whether the person you act for dismissed it: it waits on nobody until it gets worse or changes, "
            "and Notifications keeps it under Dismissed."
        ),
    ]
    # The tone it is drawn in, neutral while the fix it awaits is on its way (``Finding.tone``).
    tone: str
    # What was read and the bar it crossed (``notification_sources.finding_why``), and what clears it, or "".
    why: str
    clears: str
    # What brings it back once dismissed (``notifications.item_revision``).
    revision: str
    # Whether it says at once what each of its consequences says alone (``Finding.grouped``).
    grouped: bool
    # Its line on its subject's own page, which names the subject already, and
    # its line under its family's heading: what it is about alone where its
    # claim is the family's name.
    claim: str
    in_family: str
    family: str
    # The page of the workflow it is the row of, which its title opens (``Stands.opens``), or "".
    opens: str
    # Its lead is the list of every record of its subject's kind (``findings.model.opens_its_kind``).
    lists_its_kind: bool
    # What to read again so its check runs on fresh data, as the read's payload; null where none is asked.
    read_now: dict[str, tuple[str, ...] | bool] | None
    # The kind of reading ``observed_at`` dates, or "".
    reads: str
    # A request a person decides, never dismissed, and the one it is decided on, by id, or "".
    held: bool
    # Begun work that waits on an approval, never dismissed either (``Finding.decided``).
    decided: bool
    asked: str
    # How the work HQ does on it now stands, how the step it stands at does,
    # who asked for that work, and whether its title and gist are that work's
    # own words (``instances.Stands``).
    under_way: StandingAnswer | None
    standing: StandingAnswer | None
    asked_by: str
    says_its_work: bool
    # ISO 8601 of when it settles on its own (``Finding.until``), or "".
    until: str
    # What follows from it, each told as it is.
    consequences: list[Any]
    # Whether, beneath its cause, it draws no line there (``Finding.quiet``).
    quiet: bool


# What a page draws from and no answer publishes.
_DRAWN = (
    *(
        "tone",
        "why",
        "clears",
        "revision",
        "grouped",
        "claim",
        "in_family",
        "family",
        "opens",
        "lists_its_kind",
        "read_now",
        "reads",
    ),
    *(
        "held",
        "decided",
        "asked",
        "under_way",
        "standing",
        "asked_by",
        "says_its_work",
        "until",
        "consequences",
        "quiet",
    ),
)


@dataclass(frozen=True)
class Leaving:
    """``Told`` less the fields it names, one of a line within it by its
    dotted name (``evidence.url``), published as ``name``: what one surface
    tells of a finding. ``Annotated[Told, <one>]`` types an answer that holds it."""

    name: str
    says: str
    fields: tuple[str, ...]

    @cached_property
    def _within(self) -> dict[str, frozenset[str]]:
        """Each field it names, with what it leaves out of each line of it: nothing named, the field whole."""

        named: dict[str, frozenset[str]] = {}
        for each in self.fields:
            outer, _, inner = each.partition(".")
            named[outer] = named.get(outer, frozenset()) | ({inner} if inner else frozenset())
        return named

    @cached_property
    def shape(self) -> Any:
        """Its TypedDict, each field as ``Told`` declares it."""

        return _shape(_fields(), self.name, self.says, self._within)

    def of(self, told: Mapping[str, Any]) -> Told:
        """``told`` as this surface tells it."""

        return cast(
            Told,
            {
                name: [{key: line[key] for key in line.keys() - left} for line in value]
                if (left := self._within.get(name))
                else value
                for name, value in told.items()
                if self._within.get(name) != frozenset()
            },
        )

    def __get_pydantic_core_schema__(self, _source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        return handler(self.shape)


@cache
def _fields() -> dict[str, Any]:
    """Each field of ``Told`` by the name every shape that holds it publishes it under, so a schema says it once."""

    return {
        key: TypeAliasType(f"Finding{key.title().replace('_', '')}", hint) if get_origin(hint) is Annotated else hint
        for key, hint in get_type_hints(Told, include_extras=True).items()
    }


def _shape(of: Mapping[str, Any], name: str, says: str, left: Mapping[str, frozenset[str]]) -> Any:
    if unknown := left.keys() - of.keys():
        raise TypeError(f"{name} has no {', '.join(sorted(unknown))} to leave out.")
    kept = {key: hint for key, hint in of.items() if key not in left}
    for key, less in left.items():
        if less:
            # A described list, each line of it less what is named.
            lines, *said = get_args(of[key].__value__)
            (line,) = get_args(lines)
            fields = get_type_hints(line, include_extras=True)
            shorter = _shape(fields, f"{name}{line.__name__}", line.__doc__, dict.fromkeys(less, frozenset()))
            kept[key] = Annotated[cast(Any, list)[shorter], *said]
    shape = cast(Any, TypedDict)(name, kept)
    shape.__doc__ = says
    return with_config(ConfigDict(extra="forbid"))(shape)


FINDING = Leaving(
    "ToldFinding",
    "One open problem.",
    (*_DRAWN, "count", "url", "action", "calls", "notice", "observed_at", "doing", "dismissed"),
)
NOTIFICATION = Leaving(
    "Notification",
    "One notification: what needs doing, where, and the calls and commands that do it.",
    (*_DRAWN, "rule", "node", "scope", "affected_scopes", "calls"),
)
HQS_PROBLEM = Leaving(
    "Problem",
    "One open problem about HQ itself.",
    (
        *NOTIFICATION.fields,
        *("source_id", "source", "count", "evidence", "action", "presses", "steps", "no_help_reason", "links"),
        *("instance", "notice", "observed_at", "doing", "dismissed"),
    ),
)
# An agent follows no web path: what a page or a press is reached at is left to ``calls``.
AGENT_FINDING = Leaving(
    "AgentFinding",
    "One finding, its every action a tool call.",
    (*(each for each in FINDING.fields if each != "calls"), "evidence.url", "subject", "presses", "links"),
)


# A finding as an answer kept for several readers holds it: ``Told`` but what
# its reader is asked about, with the finding that is read from and the words
# of the page it leads with. No one's to read until ``told_to`` tells it.
type Kept = dict[str, Any]


def kept(finding: Finding, source_id: str, source: str, work: Mapping[str, Stands]) -> Kept:
    """``finding`` as ``source`` raises it, said in its rule's words, with what
    ``work`` holds, by its key, of the workflow instance it is the row of, as the
    caller read it (``notification_sources.standings``): wording one reads nothing."""

    carried = work.get(finding_key(finding), Stands())
    rule = rule_for(finding.rule)
    primary = carried.lead or finding.primary
    # A finding of a page's own (an unmet check, a step a request contradicts) has no rule the findings page lists.
    listed_at = with_query(reverse("control_plane:findings"), {"rule": finding.rule}) if rule else ""
    # A rule's findings are one kind of matter, named as the rule names itself.
    family = rule.title if rule is not None else ""
    standing = carried.standing or carried.under_way
    return {
        "finding": finding,
        "lead": primary.label if primary else "",
        "key": item_key(source_id, finding_key(finding)),
        "rule": finding.rule,
        "source_id": source_id,
        "source": source,
        "node": finding.subject or None,
        "scope": finding.scope or None,
        "affected_scopes": list(finding.affected_scopes),
        "title": carried.title or finding.said,
        "severity": finding.severity,
        "tone": finding.tone,
        "gist": carried.said or finding.gist,
        "count": finding.count or 1,
        "evidence": [written_fact(*fact) for fact in finding.evidence],
        "subject": as_written(finding.subject_link) if finding.subject_link else None,
        "url": primary.url if primary else listed_at,
        "instance": carried.instance or None,
        "notice": finding.notice is not None,
        "since": iso(finding.since) or "",
        "observed_at": iso(finding.observed_at) or "",
        "why": finding_why(finding, rule),
        "clears": (finding.crossed.clears if finding.crossed else "") or (rule.clears if rule is not None else ""),
        "revision": item_revision(finding),
        "grouped": finding.grouped,
        "claim": carried.title or finding.said_here,
        "in_family": carried.title or (finding.named if finding.named and finding.claim == family else finding.said),
        "family": family,
        "opens": carried.opens,
        "lists_its_kind": primary is not None and primary.name == ITS_KIND,
        "read_now": {key: value for key, value in asdict(finding.read_now).items() if value}
        if finding.read_now
        else None,
        "reads": finding.reads,
        "held": finding.held,
        "decided": finding.decided,
        "asked": carried.asked,
        "under_way": carried.under_way.as_json() if carried.under_way else None,
        # Its step's own standing, else the work it waits on: the one mark its row draws.
        "standing": standing.as_json() if standing else None,
        "asked_by": carried.asked_by,
        "says_its_work": carried.own_words,
        "until": iso(finding.until) or "",
        "consequences": [kept(each, source_id, source, work) for each in finding.consequences],
        "quiet": finding.quiet,
    }


def every_row(row: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    """``row`` and everything that follows from it, itself first (``Finding.every``)."""

    return (row, *(found for each in row["consequences"] for found in every_row(each)))


def with_beneath(row: Kept, beneath: list[Kept]) -> Kept:
    """``row`` with ``beneath`` as all that follows from it: its lines, its
    severity and its reason said again of those alone."""

    def lines(rows: list[Kept]) -> list[Fact]:
        return [fact for each in rows for fact in said_beneath(each["finding"], row["finding"])]

    was, now = lines(row["consequences"]), lines(beneath)
    dropped = [written_fact(*fact) for fact in was]
    finding = replace(
        row["finding"],
        evidence=(*(fact for fact in row["finding"].evidence if fact not in was), *now),
        consequences=tuple(each["finding"] for each in beneath),
    )
    return {
        **row,
        "finding": finding,
        "severity": finding.severity,
        "tone": finding.tone,
        "why": finding_why(finding, rule_for(finding.rule)),
        "revision": item_revision(finding),
        "evidence": [
            *(line for line in row["evidence"] if line not in dropped),
            *(written_fact(*fact) for fact in now),
        ],
        "consequences": beneath,
    }


def of_those_left(row: Mapping[str, Any], left: Sequence[Mapping[str, Any]]) -> Kept:
    """``row``, which says several at once (``Finding.grouped``), said again of those ``left`` alone."""

    if len(left) == 1:
        return dict(left[0])
    finding = as_one([each["finding"] for each in left])
    return {**kept(finding, row["source_id"], row["source"], {}), "consequences": [*left]}


def standing_rows(rows: Iterable[Kept]) -> list[Kept]:
    """``rows`` whose cause left, each beneath the next cause among them that stands (``fold.beneath_causes``)."""

    by_key = {finding_key(row["finding"]): row for row in rows}
    found = []
    for finding in beneath_causes(row["finding"] for row in by_key.values()):
        row = by_key[finding_key(finding)]
        new = finding.consequences[len(row["consequences"]) :]
        beneath = [{**by_key[finding_key(each)], "finding": each, "quiet": each.quiet} for each in new]
        alone = {**row, "finding": replace(row["finding"], quiet=False), "quiet": False}
        found.append(with_beneath(alone, [*row["consequences"], *beneath]) if beneath else alone)
    return found


def raised_rows(findings: Iterable[Finding], work: Mapping[str, Stands]) -> list[Kept]:
    """The estate's ``findings``, each under the section that raises it
    (``notification_sources.raising_section``), so one told anywhere has the key its item in Notifications has."""

    labels = {domain.id: domain.label for domain in all_domains()}
    return [kept(each, section := raising_section(each), labels[section], work) for each in findings]


def told(findings: Iterable[Finding], reader: Principal, surface: Leaving) -> list[Told]:
    """The estate's ``findings`` as ``surface`` tells ``reader``, each in its
    own words: the work on it is named, and said by Notifications."""

    raised = tuple(findings)
    work = {finding_key(each): Stands(instances.stands(each).instance) for each in raised}
    return [surface.of(told_to(row, reader)) for row in raised_rows(raised, work)]


def told_to(row: Mapping[str, Any], reader: Principal) -> Told:
    """``row`` with what ``reader`` is offered to do about it
    (``findings.derived.offered_finding``), after the decisions it holds for
    them (``notification_sources.readable_by``)."""

    finding = offered_finding(row["finding"], reader)
    presses = finding.offered
    found = {
        **{field: value for field, value in row.items() if field not in ("finding", "lead")},
        # The page it opens, else the first command HQ runs for it now; a step
        # a person takes elsewhere is said among its steps, never as the words
        # of a link to somewhere it is not done.
        "action": row["lead"] or next((press.label for press in presses if not press.refusal), ""),
        "presses": [*row.get("presses", ()), *map(as_written, presses)],
        "steps": [as_written(step) for step in finding.steps if isinstance(step, ByHand | Do)],
        "no_help_reason": finding.no_help_reason,
        # A title that opens its subject's page leaves that page's links to it.
        "links": [as_written(link) for link in (finding.own_pages if finding.subject_link else finding.pages)],
        "calls": calls_of(finding),
        "dismissed": row.get("dismissed", False),
        "consequences": [told_to(each, reader) for each in row["consequences"]],
    }
    return cast(Told, {**found, "doing": doing(found)})


# ----- what can be done about it, as the tool calls that do it ------------
#
# An agent cannot follow a web path, so each action is a call built from what the
# finding holds, never read back out of a URL. One none of these derives is left out.


def calls_of(finding: Finding) -> list[Call]:
    """Every call that acts on ``finding``, as it was offered to its reader, each once."""

    kept: list[Call] = []
    for call in (*_presses(finding), *_check(finding), *_reads(finding)):
        if all((call["tool"], call["arguments"]) != (seen["tool"], seen["arguments"]) for seen in kept):
            kept.append(call)
    return kept


def _presses(finding: Finding) -> Iterator[Call]:
    # One that runs no command but opens a page (a row's page that offers each
    # of its presses, the playbooks a refused press waits on) is no call an
    # agent can make: its refusal is said as the finding's ``no_help_reason``.
    for step in finding.steps:
        if isinstance(step, OfferedPress) and step.press is not None:
            link = step.link
            yield _call(step.press, link.label, "press", refusal=link.refusal, held=link.held)


def _call(
    press: Press,
    label: str,
    does: Literal["press", "check"],
    payload: dict[str, Any] | None = None,
    *,
    refusal: str = "",
    held: bool = False,
) -> CapabilityCall:
    """``press`` as the call that makes it: its record where its command takes
    one, else the fields that name it, and the workflow instance it is a step of."""

    spec = press.spec
    named = {} if isinstance(press.target, str) else dict(press.target)
    arguments: CapabilityArguments = {
        "name": press.capability,
        "target": press.subject or None if spec.target else None,
        "payload": payload or named,
    }
    if instance := press.given.get(INSTANCE):
        arguments["instance"] = str(instance)
    return {
        "label": label,
        "does": does,
        "tool": "execute_capability",
        "arguments": arguments,
        "effect": spec.effect,
        "refusal": refusal,
        "held": held,
    }


def _check(finding: Finding) -> Iterator[Call]:
    """Read again what it rests on, where it asks to, then run its check."""

    if finding.read_now is not None:
        payload = {field: value for field, value in asdict(finding.read_now).items() if value}
        yield _call(Press(READ_NOW_CAPABILITY), CONTROLLER_REFRESH.words(), "check", payload)
    yield {"label": "Run its check", "does": "check", "tool": "get_findings", "arguments": {"rule": finding.rule}}


def _reads(finding: Finding) -> Iterator[Call]:
    """Its subject's record, where one of its pages is that record's own, then
    each trace around it. A page elsewhere (its connection's settings, outside
    documentation) has no record to read."""

    if not finding.subject:
        return
    if (opened := next((link for link in finding.subject_reads if link.name == "open"), None)) is not None:
        yield {
            "label": opened.label,
            "does": "read",
            "tool": "get_resource",
            "arguments": {"name": NODE_READ, "identifier": finding.subject},
        }
    for link in finding.pages:
        if (trace := INVESTIGATIONS.get(link.name)) is None:
            continue
        around: TopologyArguments = {"focus": finding.subject}
        if trace.direction:
            around["direction"] = trace.direction
        if trace.depth is not None:
            around["depth"] = trace.depth
        yield {"label": link.label, "does": "read", "tool": "get_topology", "arguments": around}
