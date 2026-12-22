"""Claims about the estate, with the evidence behind them and what to run.

A finding is an answer arriving without being asked. A resource can be wrong
while every surface reads healthy, so the rules are about the shapes a silence
can take, each derivable from the projection alone, which is why an extension
gets them without the host learning what it is. Deriving is pure, and a remedy
is a registered capability, absent for whoever cannot run it (``_resolved``).
"""

from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Annotated, Any, Literal, TypedDict, cast
from urllib.parse import parse_qs, urlsplit

from pydantic import ConfigDict, Field, create_model, with_config

from hq.domains.control_plane.providers import PROVIDERS, enabled_controller_actions, observed
from hq.platform.application.routes import reverse
lazy from hq.domains.control_plane.models import OperationRequest
lazy from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND

from ..action_links import (
    READ_NOW_CAPABILITY,
    ActionLink,
    action_with_return,
    carrying,
    command_action,
    read_link,
    read_now_link,
    topology_investigation_links,
)
from ..answer_fields import Pinned, SchemaVersion
from ..contracts import Effect
from ..derivations import derivation
from ..derived_inputs import FINDINGS_READS, estate_variant
from ..describe import Describe, listed
from ..entity_links import node_name
from ..first_seen import recorded
from ..integration_validation import required_capability_names
from ..integrations import held_graph
from ..non_empty import RequiredText
from ..projection import MAX_PAGE_SIZE, QUERY, projection_scope
from ..record_errors import RecordNotFound
from ..security import Principal
from ..tone import Tally, Tone
from ..topology import derive_topology
from ..topology_model import (
    JOINED_KINDS,
    Topology,
    TopologyNode,
)
from ..ui import ended
from ..workflows import WrittenAction, claim_identity
from . import (
    rules,
)
from .fold import Subsumed, beneath_causes, finding_key, finding_scopes
from .model import (
    PLAYBOOK_INVESTIGATION,
    Finding,
    FindingEstate,
    FindingEvidence,
    Gathered,
    parse_stamp,
    records_by_part,
    written_fact,
)
from .steps import ByHand, Do, Does, Outside, Plays, Press, Remedy, Runs, Step, Why, WrittenReason, WrittenSteps, Yours
lazy from .. import automation_runs, cadence, capabilities, instances, playbook_reach, references, sequences
lazy from ..domains import composition, resources_of
lazy from ..finding_flow import FINDING_RUN, at_work as finding_at_work
lazy from ..records.saves import row
lazy from .gathered import gather_findings

_CLAIM_NAMESPACE = "infrastructure.finding"


def _causal_edges(topology: Topology) -> dict[str, dict[str, set[str]]]:
    """Index only the relationship verbs causal findings traverse."""

    indexed = {kind: {} for kind in ("carries", "enables", "governs", "used_by")}
    for edge in topology.edges:
        if edge.kind == "governs":
            indexed[edge.kind].setdefault(edge.source, set()).add(edge.target)
        elif edge.kind in indexed:
            indexed[edge.kind].setdefault(edge.target, set()).add(edge.source)
    return indexed


def _controllers_by_kind(topology: Topology, by_id: dict[str, TopologyNode]) -> dict[str, frozenset[str]]:
    """Controllers a kind can be attributed to without guessing."""

    controllers_by_kind: dict[str, set[str]] = {}
    for resource_id, controllers in _proven_controllers(_causal_edges(topology)):
        node = by_id.get(resource_id)
        if node is None or not controllers:
            continue
        for kind in {node.kind_key, *(record.kind_key for record in node.records)} - {""}:
            controllers_by_kind.setdefault(kind, set()).update(controllers)
    return {kind: frozenset(items) for kind, items in controllers_by_kind.items()}


def _proven_controllers(indexed: dict[str, dict[str, set[str]]]) -> Iterator[tuple[str, set[str]]]:
    """Each resource the edges reach, with the controllers proven to read it:
    those carrying a connection it is used by, and the one enabling an ability
    that governs it."""

    for resource_id, connections in indexed["used_by"].items():
        yield resource_id, _carrying(indexed, connections)
    # Ability nodes are shared by a connection family. They prove a cause only
    # when exactly one controller enables that ability; otherwise attributing
    # every governed resource to both would manufacture knowledge HQ lacks.
    for ability, connections in indexed["enables"].items():
        controllers = _carrying(indexed, connections)
        if len(controllers) == 1:
            yield from ((resource_id, controllers) for resource_id in indexed["governs"].get(ability, set()))


def _carrying(indexed: dict[str, dict[str, set[str]]], connections: set[str]) -> set[str]:
    """The controllers that carry any of ``connections``."""

    return {controller for connection in connections for controller in indexed["carries"].get(connection, set())}


def _estate(topology: Topology, principal: Principal | None = None) -> FindingEstate:
    observed: dict[str, datetime] = {}
    for node in (*topology.nodes, *(record for each in topology.nodes for record in each.records)):
        moment = parse_stamp(node.observed_at)
        if moment is None or not node.kind_key or node.kind in JOINED_KINDS:
            continue
        observed[node.id] = moment
    # A kind's read, never its newest record: HQ writes a record's observation
    # when it applies or adopts it, which says nothing of whether the kind
    # was read.
    latest = dict(topology.kinds_read)
    governed = frozenset(edge.target for edge in topology.edges if edge.kind == "governs")
    counts = Counter(
        record.kind_key for node in topology.nodes for record in node.held if record.managed and record.kind_key
    )
    by_id = {node.id: node for node in topology.nodes}
    return FindingEstate(
        topology,
        latest,
        observed,
        governed,
        frozenset(counts),
        counts,
        _controllers_by_kind(topology, by_id),
        principal,
    )


def _permitted(capability: str, principal: Principal) -> tuple[bool, Effect | None]:
    """Whether this principal may run it, and what the registry says it does."""

    spec = capabilities.capability_spec(capability)
    if spec is not None:
        return spec.permitted_to(principal), spec.effect
    # A rule naming a capability the registry does not hold is a contract error
    # the suite catches; at runtime the honest answer is to offer nothing.
    return False, None


def _playbooks(
    finding: Finding, subject: TopologyNode | None, principal: Principal, *, plays: bool
) -> tuple[list[Does], list[ActionLink]]:
    """Adopted fixes and read-only investigations for this rule and machine:
    its subject, or the one it names to look into where its subject is no
    machine. Each opens its run on the finding, which the run keeps, so its
    way reads the finding again once it ends (``finding_flow``); a run for a
    finding that is another workflow's row (a restart's) opens on that
    instance instead, offered only while it offers that run."""

    fixes: list[Does] = []
    investigations: list[ActionLink] = []
    machine = _machine(finding, subject)
    if not machine:
        return fixes, investigations
    owner, key = next(
        (
            (spec, key)
            for spec in sequences.declared()
            if spec is not FINDING_RUN and spec.offering is not None and (key := spec.row_key(finding))
        ),
        (FINDING_RUN, finding_key(finding)),
    )
    # A finding's own way offers its press only while no work or ask of it moves
    # (``Sequence.at_work``), as a step's press is offered only while it is the person's.
    if owner is FINDING_RUN and finding_at_work(finding):
        return fixes, investigations
    for manifest in automation_runs.playbooks_for(finding.rule, machine):
        name = automation_runs.capability_name(manifest.id)
        if owner is not FINDING_RUN and key not in owner.offers(name, principal, key):
            continue
        if not (url := owner.press_url(key, name, hosts=(machine,))):
            continue
        if finding.rule not in manifest.investigates:
            # A fix whose run needs an input of its own is the press of
            # whatever supplies that input: the person, through its form,
            # where its rule is a playbook's to settle (``Plays``), else the
            # workflow that runs it. One that destroys is never a finding's press.
            if (plays or automation_runs.asks_nothing(manifest)) and manifest.effect != Effect.DESTRUCTIVE:
                fixes.append(Does(name, url=url))
            continue
        allowed, _ = _permitted(name, principal)
        # An investigation is offered only where it reads what the finding names.
        if allowed and automation_runs.reads_what_is_named(manifest, finding.look_into.inputs):
            investigations.append(
                command_action(PLAYBOOK_INVESTIGATION, name, url, intent=capabilities.command_spec(name).label)
            )
    return fixes, investigations


def _machine(finding: Finding, subject: TopologyNode | None) -> str:
    """The machine a playbook about ``finding`` runs on: the one it names to
    look into, else its subject where that is a machine; "" for none."""

    return normalized_hostname(
        finding.look_into.machine or (subject.label if subject is not None and subject.kind == MACHINE_KIND else "")
    )


def _press(
    fix: Does, principal: Principal, subject: TopologyNode | None, reads: cadence.ControllerSweepCommand | None
) -> Press | None:
    """The press that runs ``fix`` for this principal, drawn refused where its
    record will not take it now; None for one who may not run it, or where
    its command is not mounted.

    Absent for a reader not granted it, since a projection never advertises
    authority its reader lacks. The effect is the capability registry's, so a
    command that becomes destructive tomorrow is never offered tomorrow without
    anyone editing a rule. Reading again reads what the finding rests on
    (``reads``), posted at once, so a fix with nothing to read offers nothing,
    never the command's form.
    """

    allowed, effect = _permitted(fix.capability, principal)
    if not allowed or effect is None or effect is Effect.DESTRUCTIVE:
        return None
    if fix.capability == READ_NOW_CAPABILITY:
        read = read_now_link(principal, **asdict(reads), name="remedy", recommended=True) if reads else None
        return Press(read) if read else None
    action = next(
        (
            candidate
            for candidate in (subject.actions if subject else ())
            if candidate.capability == fix.capability and candidate.target == fix.target
        ),
        None,
    )
    url, method = (action_with_return(action, "control_plane:findings").url, action.method) if action else fix.reach
    if not url:
        return None
    return Press(
        command_action(
            "remedy",
            fix.capability,
            url,
            method=method,
            target=fix.target,
            variant=fix.variant,
            intent=fix.intent,
            recommended=True,
        )
    )


def _steps(
    finding: Finding,
    adopted: Iterable[Does],
    remedy: Remedy | None,
    principal: Principal,
    subject: TopologyNode | None,
    reads: cadence.ControllerSweepCommand | None,
    about: TopologyNode | None = None,
) -> tuple[Step, ...]:
    """What this principal is shown to do about ``finding``: its fixes as
    ``offered``, its remedy's command first where no fix names it, and what
    is done otherwise where no press would run now; for a playbook's remedy,
    its press, refused where none is adopted, with the command to run by
    hand only while no press is offered; else, where nothing is left, its
    remedy's step in words."""

    fixes: tuple[Does | ByHand | Do, ...] = finding.fixes
    if isinstance(remedy, Runs):
        # Reading again reads what the finding rests on, and names no target.
        again = remedy.capability == READ_NOW_CAPABILITY
        target = "" if again else remedy.target(finding, about or subject)
        if (again or target) and not any(
            isinstance(fix, Does) and fix.capability == remedy.capability for fix in fixes
        ):
            fixes = (Does(remedy.capability, target, intent=remedy.intent, variant=remedy.variant), *fixes)
        steps = offered((*fixes, *adopted), principal, subject, reads)
        if remedy.otherwise is None or any(isinstance(step, Press) and not step.link.refusal for step in steps):
            return steps
        return (*steps, remedy.otherwise.step)
    steps = offered((*fixes, *adopted), principal, subject, reads)
    if isinstance(remedy, Plays):
        # Refused, its press waits for an adoption; on a machine HQ runs no
        # playbook on, nothing would unblock it, so none is offered.
        machine = _machine(finding, subject)
        if not adopted and (not machine or playbook_reach.logged_in(machine)):
            refused = read_link(
                "remedy", remedy.step.label, reverse("control_plane:playbooks"), refused=Why.NO_PLAYBOOK
            )
            return (Press(refused), *steps)
        if any(isinstance(step, Press) for step in steps):
            return tuple(step for step in steps if not isinstance(step, ByHand))
    if steps:
        return steps
    return (remedy.step,) if isinstance(remedy, Outside | Yours | Plays) else ()


def _filed(finding: Finding, steps: tuple[Step, ...]) -> tuple[Step, ...]:
    """``steps``, each press that queues work or moves a declaration named as
    a step of the run started from ``finding`` (``finding_flow``), where no
    other workflow's step takes it, and left out while that way is at work:
    the one door every finding's press passes, so no work a finding starts
    is filed nowhere, and no row waiting on it offers it again."""

    def unfiled(link: ActionLink) -> bool:
        return (
            link.effect not in (Effect.READ, Effect.READ_REQUEST)
            and sequences.INSTANCE not in parse_qs(urlsplit(link.url).query)
            and instances.taken_by(link.capability) is None
        )

    filed = [step for step in steps if isinstance(step, Press) and unfiled(step.link)]
    # Its way offers such a press only while no work or ask of it moves, as ``_playbooks`` offers a run's.
    if filed and finding_at_work(finding):
        return tuple(step for step in steps if step not in filed)
    naming = FINDING_RUN.naming(finding_key(finding))
    return tuple(Press(carrying(step.link, naming)) if step in filed else step for step in steps)


def _remedy(finding: Finding) -> Remedy | None:
    """How ``finding`` is settled: its own remedy, else its rule's; by the
    command it names where that is another, so nothing beside that command
    says HQ cannot."""

    rule = rules.rule_for(finding.rule)
    declared = finding.remedy or (rule.remedy if rule else None)
    command = next((fix for fix in finding.fixes if isinstance(fix, Does)), None)
    if command is None or (isinstance(declared, Runs) and declared.capability == command.capability):
        return declared
    return Runs(command.capability, intent=command.intent, variant=command.variant)


def offered(
    fixes: Iterable[Does | ByHand | Do],
    principal: Principal,
    subject: TopologyNode | None = None,
    reads: cadence.ControllerSweepCommand | None = None,
) -> tuple[Step, ...]:
    """What this principal is shown of ``fixes``, on a finding or any page: each
    command HQ runs that they may press, each route once, then the rest in
    order, a ``Does`` they may not press said by its ``by_hand``. ``reads`` is
    what a fix that reads again reads.

    Presses whose words repeat, each offered once per part (a mark per
    check), would not say side by side which does what: every press that
    names the page offering each part's own (``Does.at``) gives way to the
    one link there, and where none names it the first is offered alone, so
    a finding never loses its press."""

    pressed: dict[str, dict[tuple[str, str], tuple[Does, Press]]] = {}
    rest: list[ByHand | Do] = []
    for fix in fixes:
        if not isinstance(fix, Does):
            rest.append(fix)
        elif (press := _press(fix, principal, subject, reads)) is not None:
            pressed.setdefault(press.link.label, {}).setdefault((press.link.method, press.link.url), (fix, press))
        elif fix.by_hand is not None:
            rest.append(fix.by_hand)
    repeated = [tuple(same.values()) for same in pressed.values() if len(same) > 1]
    pages = {fix.at for same in repeated for fix, _ in same if fix.at is not None}
    kept: dict[tuple[str, str], Press] = {}
    for same in pressed.values():
        for fix, press in same.values():
            if fix.at in pages:
                kept.setdefault(("GET", fix.at.url), Press(fix.at))
            elif len(same) == 1 or (fix, press) == next(iter(same.values())):
                kept.setdefault((press.link.method, press.link.url), press)
    return (*kept.values(), *rest)


def _resolved(
    finding: Finding, principal: Principal, subject: TopologyNode | None, part: TopologyNode | None = None
) -> Finding:
    """What derivation adds to a detector's finding: its fixes as the steps
    this principal is shown, its reason, the read that checks it again and
    the pages about its subject; its link, to its ``part`` where its subject
    runs that as a node of its own (a watched container on its machine)."""

    remedy = _remedy(finding)
    adopted, diagnostics = _playbooks(finding, subject, principal, plays=isinstance(remedy, Plays))
    about = part or subject
    subject_reads = tuple(
        action
        for action in (subject.actions if subject else ())
        if action.effect == Effect.READ and action.method == "GET"
    )
    investigations = topology_investigation_links(subject.id) if subject else ()
    wanted = _read_subject(finding, subject)
    steps = _filed(finding, _steps(finding, adopted, remedy, principal, subject, wanted, about))
    # A remedy done outside HQ leads with where it is done, as does a press's
    # ``otherwise`` while it is what the steps say.
    otherwise = remedy.otherwise if isinstance(remedy, Runs) else None
    outside = otherwise if otherwise is not None and otherwise.step in steps else remedy
    # Every field the detector set carries through; only what derivation adds changes.
    return replace(
        finding,
        fixes=(),
        offers=(*finding.offers, *diagnostics, *subject_reads),
        investigations=investigations,
        subject_reads=subject_reads,
        steps=steps,
        remedy=remedy,
        primary=outside.page(finding, subject) if isinstance(outside, Outside) else finding.primary,
        subject_link=read_link("subject", node_name(about), about.url) if about and about.url else finding.subject_link,
        read_capabilities=_held_to(finding, subject, principal),
        read_now=wanted if wanted is not None and read_now_link(principal, **asdict(wanted)) else None,
        # Where no one reading dates it, its subject's last read does.
        observed_at=finding.observed_at or (parse_stamp(subject.observed_at) if subject else None),
    )


def resolved(finding: Finding, principal: Principal) -> Finding:
    """A finding a page raises of its own, about no node, with what this
    principal is shown to do about it, as derivation shows every finding."""

    return _resolved(finding, principal, None)


# The resource each part of a finding is read through, whose declared
# capabilities are that part's read gate: a topology node through the
# relationships around it, a declared kind through its records, an observed
# kind through its readings, a rule through its ``read_through``.
NODE_READ = "relationships"
_RECORDS_READ = "infrastructure"
_READINGS_READ = "readings"


def read_gate(finding: Finding, subject: TopologyNode | None) -> tuple[str, ...] | None:
    """What a reader must hold to be told ``finding``; None when it cannot be derived.

    The union of its subject node's gate, each scope's, its rule's section's
    and ``read_through``'s, what the record it is ``about`` is named under,
    and what its detector carried for the evidence it names. A subject that
    names no node, a scope no resource reads, or a claim about nothing that
    carries no gate leaves it underivable.
    """

    scopes = finding_scopes(finding)
    declared = rules.rule_for(finding.rule)
    section, through = (declared.domain, declared.read_through) if declared is not None else ("", "")
    if (finding.subject and subject is None) or not (
        subject or scopes or finding.read_capabilities or section or through or finding.about
    ):
        return None
    read = (*resources_of(section), *([through] if through else []))
    named = references.targets()[finding.about.kind].declared.requires if finding.about else ""
    gates = [finding.read_capabilities, (named,) if named else (), *(_resource_gate(name) for name in read)]
    if subject is not None:
        gates += [_resource_gate(NODE_READ), subject.read_capabilities]
    for scope in scopes:
        if (resource := _scope_resource(scope)) is None:
            return None
        gates.append(_resource_gate(resource))
    return tuple(dict.fromkeys(name for gate in gates for name in gate))


def _held_to(finding: Finding, subject: TopologyNode | None, principal: Principal) -> tuple[str, ...]:
    # Underivable fails closed: held at the authority it was derived at.
    gate = read_gate(finding, subject)
    return gate if gate is not None else tuple(sorted(str(item) for item in principal.capabilities))


def _scope_resource(scope: str) -> str | None:
    if scope in OBSERVATIONS:
        return _READINGS_READ
    if scope in PROVIDERS:
        return _RECORDS_READ
    return None


def _resource_gate(name: str) -> tuple[str, ...]:
    return required_capability_names(held_graph().resources[name])


def _read_subject(finding: Finding, subject: TopologyNode | None) -> cadence.ControllerSweepCommand | None:
    """What to read now so the check re-runs on fresh data; None when no reading
    is involved."""

    if subject is not None and subject.kind == "connection" and subject.connection_ref:
        return cadence.ControllerSweepCommand(connection_refs=(subject.connection_ref,))
    kind = finding.scope or (subject.kind_key if subject is not None else "")
    if observed(kind):
        return cadence.ControllerSweepCommand(kinds=(kind,))
    if finding.affected_scopes:
        return cadence.ControllerSweepCommand(every_connection=True)
    return None


def derive_findings(
    topology: Topology, *, principal: Principal, rule: str = "", gathered: Gathered | None = None
) -> tuple[Finding, ...]:
    """Every claim the projection and what was ``gathered`` support, most serious first.

    Pure: no query, no write. The projection was already narrowed to what this
    principal may see, so a finding cannot reveal a node the caller could not
    already read.
    """

    estate = _estate(topology, principal)
    wanted = rules.rule_for(rule) if rule else None
    raised: dict[str, tuple[Finding, ...]] = {}
    found = gathered or {}
    # One rule asked for runs alone; the check that could not run is every rule's.
    every = (wanted,) if wanted not in (None, rules.COULD_NOT_RUN) else rules.finding_rules()
    for declared in every:
        raised[declared.name] = found.get(declared.name, ()) if declared.gathered else rules.ran(declared, estate)

    # A rule that fired takes its subsumed rules off the same subject, and off
    # the whole kind when it speaks for one.
    subsumed = Subsumed(every, raised)
    by_id = {node.id: node for node in topology.nodes}
    # What a subject runs and the records it holds, by the name a finding
    # names it by as its part.
    parts = {
        **{
            (edge.source, part.label): part
            for edge in topology.edges
            if edge.kind == "runs" and (part := by_id.get(edge.target)) is not None
        },
        **records_by_part(topology),
    }
    findings = []
    for declared in every:
        for finding in raised[declared.name]:
            # A rule asked for answers with its own findings, or with its check that could not run.
            if wanted is not None and wanted.name not in (declared.name, finding.rule):
                continue
            node = by_id.get(finding.subject)
            part = parts.get((finding.subject, finding.part))
            if wanted is None and subsumed.silences(finding, declared, part or node):
                continue
            findings.append(_resolved(finding, principal, node, part))

    return tuple(sorted(beneath_causes(findings), key=lambda f: (f.severity.rank, f.rule, f.subject)))


def estate_findings(*, principal: Principal, rule: str = "") -> tuple[Any, ...]:
    """Every finding the topology ``principal`` may see supports, in one
    projection, so the topology and the gathered rules share each read."""

    with projection_scope():
        return _estate_findings(principal, rule)


@derivation(
    "estate.findings",
    reads=FINDINGS_READS,
    vary=lambda principal, rule: (estate_variant(principal), rule, composition()),
)
def _estate_findings(principal: Principal, rule: str) -> tuple[Any, ...]:
    topology = derive_topology(principal=principal)
    # A name no rule has asks for every finding, as derivation reads it, and
    # so does the rule every check that could not run is told under.
    asked = rule if rules.rule_for(rule) is not None and rule != rules.COULD_NOT_RUN.name else ""
    gathered = gather_findings(_estate(topology, principal), principal=principal, rule=asked)
    raised = derive_findings(topology, principal=principal, rule=rule, gathered=gathered)
    seen = recorded() if raised else {}
    # A notice says when in its own words; a detector may read when its condition began.
    return tuple(
        replace(finding, since=None if finding.notice else finding.since or seen.get(finding_key(finding)))
        for finding in raised
    )


def finding_id(finding: Finding) -> str:
    """A finding's id where an answer names it, derived from its key alone."""

    return claim_identity(_CLAIM_NAMESPACE, finding_key(finding))


def rule_of(item_key: str) -> str:
    """The rule a queue item's key names when the item is a finding, read
    back from ``finding_key`` behind its source; empty for any other item."""

    _, found, rest = item_key.partition("finding:")
    return rest.split(":", 1)[0] if found else ""


class FindingFacts(TypedDict):
    """What a finding says the same at every door: what it is about and why
    HQ cannot help where it cannot. Each door adds what it rests on, its steps
    and its actions, each as that door follows them."""

    id: Annotated[
        str,
        Describe("The problem's id, the same at every read while it is open."),
    ]
    rule: Annotated[str, Describe("The rule that found it, as the `rule` filter takes it.")]
    subject: Annotated[
        str | None,
        Describe("The id of the map node it is about. Null when it is about a whole type or check."),
    ]
    scope: Annotated[
        str | None,
        Describe("The record type, reading type or check it is about as a whole; null when it has none."),
    ]
    affected_scopes: Annotated[list[str], Describe("Other record types or reading types it bears on.")]
    title: Annotated[str, Describe("The problem, in a line.")]
    severity: Annotated[str, Describe(f"How serious it is: {listed(Tone)}, most severe first.")]
    gist: Annotated[
        str,
        Describe("What was read of this one, in a short sentence under its title. Empty where the title says it all."),
    ]
    no_help_reason: WrittenReason
    since: Annotated[
        str | None,
        Describe("When it was first seen open, an ISO 8601 instant; null where no read has recorded it."),
    ]
    instance: Annotated[
        str | None,
        Describe(
            "The workflow instance it is the row of, `<workflow>:<key>`, which the `sequences` read reads by: "
            "where it stands and whether its next press is offered. Null for none."
        ),
    ]


class SerializedFinding(FindingFacts):
    """One finding as the API answers it; MCP's `get_findings` makes its actions tool calls."""

    evidence: Annotated[list[FindingEvidence], Describe("What it rests on, a labeled line each.")]
    steps: WrittenSteps
    offers: Annotated[list[WrittenAction], Describe("Reads of its subject this reader may run before acting.")]
    investigations: Annotated[
        list[WrittenAction],
        Describe("Where on the map to look around its subject: its neighborhood and what it affects."),
    ]


def _computed(finding: Finding) -> dict[str, Any]:
    return {"id": finding_id(finding), "title": finding.said, "instance": next(iter(instances.names_of(finding)), None)}


def finding_facts(finding: Finding) -> FindingFacts:
    return row(finding, FindingFacts, **_computed(finding))


def serialize_finding(finding: Finding) -> SerializedFinding:
    evidence = [written_fact(*fact) for fact in finding.evidence]
    return row(finding, SerializedFinding, **_computed(finding), evidence=evidence)


# Built from the declarations, so a type checker reads each as a value.
_SEVERITY: Any = Literal[tuple(tone.value for tone in Tone)]


# The API's query and get_findings' arguments are both this model, so the two
# doors publish one schema and refuse one input in one sentence.
FindingsQuery = create_model(
    "FindingsQuery",
    __config__=QUERY,
    __doc__="What a read of the open problems is narrowed by.",
    rule=(
        RequiredText | None,
        Field(None, description="Only this rule's problems, by its name; absent, every rule's."),
    ),
    severity=(
        _SEVERITY | None,
        Field(None, description="The least severe finding to return: `attention` also returns `serious`."),
    ),
    limit=(
        int | None,
        Field(
            None,
            ge=1,
            le=MAX_PAGE_SIZE,
            description=(
                f"How many problems to return, 1 to {MAX_PAGE_SIZE}, most severe first; the summary still counts "
                "every one."
            ),
        ),
    ),
)


# The shape findings answers in; it moves when that shape does.
FINDINGS_SCHEMA_VERSION = 6


class FindingsSummary(TypedDict):
    """How many problems there are, and how many came back."""

    findings: Annotated[int, Describe("How many problems there are in all, counted before the floor and the limit.")]
    tones: Annotated[dict[str, int], Describe("How many at each tone their urgency is drawn in; a notice is neutral.")]
    returned: Annotated[int, Describe("How many came back in the list.")]
    truncated: Annotated[bool, Describe("Whether the limit held back some that the floor let through.")]


# Closed, the findings within it too: every field is HQ's own, so one a
# serializer adds fails until it is declared here.
@with_config(ConfigDict(extra="forbid"))
class Findings(TypedDict):
    """What ``findings`` answers."""

    schema_version: Annotated[SchemaVersion, Pinned(FINDINGS_SCHEMA_VERSION)]
    rule: Annotated[str | None, Describe("The rule the read was narrowed to; null for every rule's.")]
    summary: FindingsSummary
    findings: Annotated[
        list[SerializedFinding],
        Describe("The problems, most severe first, as far as the floor and the limit let through."),
    ]


def findings(*, principal: Principal, **narrowing: object) -> Findings:
    """The serialized claims, in the shape the machine API answers; MCP writes its own (``mcp.finding_actions``)."""

    return cast(
        Findings, narrowed_findings(principal=principal, **narrowing).answer(FINDINGS_SCHEMA_VERSION, serialize_finding)
    )


@dataclass(frozen=True, slots=True)
class NarrowedFindings:
    """The findings a read returns, before a door writes them in its own shape."""

    rule: str | None
    summary: FindingsSummary
    kept: tuple[Finding, ...]

    def answer(self, version: int, write: Callable[[Finding], Any]) -> dict[str, Any]:
        """The read as a door answers it: its shape's version, and each finding as ``write`` writes it."""

        return {
            "schema_version": version,
            "rule": self.rule,
            "summary": self.summary,
            "findings": [write(finding) for finding in self.kept],
        }


def narrowed_findings(*, principal: Principal, **narrowing: object) -> NarrowedFindings:
    """The findings ``narrowing`` keeps and the summary of them, for every door
    that answers a read of the open problems.

    The summary still counts every finding, and says whether ``limit`` held
    some back.
    """

    query = FindingsQuery.model_validate(narrowing).model_dump()
    rule: str = query["rule"] or ""
    if rule and rules.rule_for(rule) is None:
        raise RecordNotFound("No finding rule has that name; the findings page lists each rule by its name.")
    limit: int | None = query["limit"]
    floor = Tone(query["severity"]).rank if query["severity"] else len(Tone)
    raised = estate_findings(principal=principal, rule=rule)
    eligible = [finding for finding in raised if finding.severity.rank <= floor]
    kept = tuple(eligible[:limit])
    return NarrowedFindings(
        rule=rule or None,
        summary={
            "findings": len(raised),
            "tones": Tally(finding.urgency for finding in raised).tones,
            "returned": len(kept),
            "truncated": len(kept) < len(eligible),
        },
        kept=kept,
    )


# ----- what may be repaired without asking -------------------------------
#
# The graph is what makes this judgeable. A finding on its own says one record
# is wrong; the relationships around it say whether acting is sane. Three gates,
# all read off the projection rather than guessed:
#
#   - if the whole kind is unreached, the sweep is the fault and fanning a
#     reconcile across every record of it is an amplifier, not a repair;
#   - if the connection that governs the kind is not currently reachable, the
#     work would fail a minute later in a job result;
#   - and a cap, because a class-wide condition fires on the whole class at once.
#
# HQ forms no opinion about what is safe to run unattended. That judgment is
# already written down, per kind and per action, in the controller contract,
# so the only actions considered here are the ones it already declares
# automatic, and withdrawing one there withdraws it here.

_AUTO_RULES = ("skipped-by-a-sweep", "never-observed")


@dataclass(frozen=True, slots=True)
class Repair:
    """One finding judged safe to queue, and why."""

    resource_key: str
    rule: str
    reason: str


def auto_remediable(*, principal: Principal, limit: int = 10) -> tuple[Repair, ...]:
    """Findings whose remedy the controller contract already runs unattended.

    Returns what should be *queued*, never anything executed here. HQ queues and
    the controller pulls; reversing that would put a provider credential in the
    web process, which is the one property the cadence design exists to protect.
    """

    automatic_kinds = {
        kind
        for kind, action in enabled_controller_actions(automatic_only=True)
        if action == OperationRequest.Action.RECONCILE
    }
    if not automatic_kinds:
        return ()

    topology = derive_topology(principal=principal)
    raised = estate_findings(principal=principal)

    # A kind the sweep never reached: the fault is the sweep. Repairing each
    # record of it would queue the whole class against a provider that is not
    # answering, which is the amplifier this guard exists to prevent.
    unreached = {finding.scope for finding in raised if finding.rule == "kind-never-swept"}
    unreachable = _unreachable_kinds(topology)
    held = {(node.id, ""): node for node in topology.nodes} | records_by_part(topology)

    repairs = []
    for finding in raised:
        if finding.rule not in _AUTO_RULES or not finding.presses:
            continue
        node = held.get((finding.subject, finding.part))
        if node is None or node.kind_key not in automatic_kinds:
            continue
        if node.kind_key in unreached or node.kind_key in unreachable:
            continue
        repairs.append(
            Repair(
                resource_key=node.label,
                rule=finding.rule,
                reason=ended(f"Automatic repair of a problem HQ found: {finding.rule}"),
            )
        )
        if len(repairs) >= limit:
            break
    return tuple(repairs)


def _unreachable_kinds(topology: Topology) -> frozenset[str]:
    """Kinds governed only by abilities whose connection is not answering.

    Traversed rather than assumed: connection -> enables -> ability -> governs
    -> kind. A kind with no reachable path to a live connection cannot be
    repaired right now, and offering to try is the offer that fails later.
    """

    status_of = {node.id: node.status for node in topology.nodes}
    live_abilities = {
        edge.target for edge in topology.edges if edge.kind == "enables" and status_of.get(edge.source) != Tone.SERIOUS
    }
    governed_by: dict[str, set[str]] = {}
    kinds_of = {node.id: {record.kind_key for record in node.held} - {""} for node in topology.nodes}
    for edge in topology.edges:
        if edge.kind != "governs":
            continue
        for kind_key in kinds_of.get(edge.target, ()):
            governed_by.setdefault(kind_key, set()).add(edge.source)
    return frozenset(
        kind_key for kind_key, abilities in governed_by.items() if abilities and not (abilities & live_abilities)
    )
