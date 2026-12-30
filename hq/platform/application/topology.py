"""A live infrastructure topology derived from HQ's canonical contracts.

Nothing in this module is persisted. Connections are observations, resources
are declarations, and abilities come from the provider registry; this merely
joins them into nodes and edges for every delivery adapter. Manipulation is a
link to an existing application capability or web use case, never a graph-only
mutation that could drift from the thing it claims to represent.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, create_model

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.names import is_hostname, normalized_hostname
from hq.domains.control_plane.providers import PROVIDERS, observed_spec
from hq.platform.application.routes import reverse
lazy from hq.domains.control_plane.observations.portainer import CONTAINER_KIND

from .absence import Unreadable
from .action_links import (
    READ_NOW_CAPABILITY,
    Press,
    connection_action_links,
    offer,
    open_link,
    read_link,
    topology_url,
)
from .conditions import DRIFTED, holding
from .connections.catalog import CONTROLLER_CONNECTIONS, ConnectionGroup, connection_catalog
from .connections.contracts import ConnectionAbility
from .connections.lifecycle import STATE_FACT
from .connections.reachable import ConnectionLink, ConnectionSpec
from .derivations import derivation
from .derived_inputs import ESTATE_READS, estate_variant, removals_pending, shared_reader
from .entity_links import entity_link, kind_label, node_name, provider_label, record_name
from .infrastructure import ResourceState, declared_resources, resource_health
from .integration_validation import required_capability_names
from .integrations import IntegrationGraph, held_graph
from .json_schemas import as_written
from .process_caches import kept
from .projection import QUERY, iso, projection_scope
from .record_errors import RecordNotFound
from .references import Kind
from .resource_capabilities import REMOVAL_CAPABILITY, UPDATE_CAPABILITY, resource_capabilities
from .resource_context import record_summary, shared_names
from .resource_operations import RESTORES
from .security import Capability, Principal
from .tone import Tone
from .topology_answer import TOPOLOGY_SCHEMA_VERSION, TopologyAnswer, TopologySummary
from .topology_facts import add_connection_facts, add_observed_facts
from .topology_lenses import (
    MAX_TRACE_DEPTH,
    TOPOLOGY_LENSES,
    TRACE_DIRECTIONS,
    TopologyLens,
    apply_lens,
    apply_trace,
    lens_for,
)
from .topology_model import (
    NODE_KIND_ORDER,
    Topology,
    TopologyEdge,
    TopologyNode,
    TopologyRecord,
    TopologyTrace,
    ability_id,
    derived_id,
    edge_between,
    gate_covers,
    newest_stamp,
    read_kind,
)
lazy from . import derived_reads
lazy from .adoption import manages_through
lazy from .domains import host_traffic
lazy from .facts import kinds_read
lazy from .findings.derived import raised_findings
lazy from .findings.model import Finding
lazy from .integration_specs import DetailRead, ResourceSpec
lazy from .problems import Asked, asked, problems_url
lazy from .topology_estate import add_estate


def _focus_url(node_id: str) -> str:
    return topology_url(node_id)


def _resource_status(resource: ManagedResource) -> tuple[Tone, str, str]:
    health = resource_health(resource)
    return ResourceState(health["state"]).tone, health["label"], health["message"]


def _resource_presses(resource: ManagedResource, *, removal_pending: bool, manages) -> tuple[Press, ...]:
    key = resource.key
    presses = []
    capabilities = resource_capabilities(resource, running=(), removal_pending=removal_pending, manages=manages)
    if capabilities.offered.edits:
        presses.append(Press(UPDATE_CAPABILITY, key, name="edit"))
    drifted = bool(holding(resource.conditions, DRIFTED))
    if drifted:
        # Something changed it outside HQ: keeping that is the choice that
        # loses nothing, so it is offered, and first.
        presses.append(Press("infrastructure.resource.accept_observed", key, name="keep_live"))
    reconcile = capabilities.actions.get("reconcile")
    if reconcile and reconcile.enabled:
        presses.append(
            Press("infrastructure.resource.reconcile", key, variant=RESTORES if drifted else "", name="reconcile")
        )
    renew = capabilities.actions.get("renew")
    if renew and renew.enabled:
        presses.append(Press("certificate.renew", key, name="renew"))
    if capabilities.offered.removes:
        presses.append(Press(REMOVAL_CAPABILITY, key, variant=capabilities.removal_variant, name="remove"))
    return tuple(press.asked() for press in presses)


def offered[Record: TopologyRecord](node: Record, reader: Principal) -> Record:
    """``node`` as ``reader`` is shown it: what it opens, then each press they
    are offered. The map is kept for everyone who holds the same, so only what
    is answered is offered."""

    links = tuple(link for press in node.presses if (link := offer(press, reader)))
    return replace(node, actions=(*node.actions, *links), presses=())


def _link_node(
    link: ConnectionLink, *, kind: Kind, read_capabilities: tuple[str, ...], through: str = ""
) -> TopologyNode:
    """A node for something a connection names and HQ keeps no record of.

    A link carries a name and a page, and no noun for what the thing is. A
    target says which connection reaches it. Nothing reads a dependency.
    """

    node_id = derived_id(kind, link.url, link.label)
    reached = f"Reached through {through}" if through else "Reached by a connection"
    return TopologyNode(
        id=node_id,
        kind=kind,
        label=link.label,
        subtitle=reached if kind == "target" else Unreadable("nothing reads it").words,
        url=link.url,
        actions=open_link(link.label, link.url),
        read_capabilities=read_capabilities,
    )


def _named_by(nodes: dict[str, TopologyNode], node: TopologyNode) -> None:
    """Add a node a connection names, or widen who may read one another already named."""

    current = nodes.get(node.id)
    nodes[node.id] = (
        node
        if current is None
        else replace(current, read_capabilities=_least_gate(current.read_capabilities, node.read_capabilities))
    )


def _least_gate(current: tuple[str, ...], named: tuple[str, ...]) -> tuple[str, ...]:
    """The gate of a node more than one family names: a reader of either may be
    told of it, so the narrower gate where one holds the other, else both,
    since one gate cannot say either."""

    if gate_covers(named, current):
        return current
    if gate_covers(current, named):
        return named
    return tuple(dict.fromkeys((*current, *named)))


def _asserts_nothing(value: Any) -> bool:
    """Whether a declared value is the absence of a claim rather than a claim.

    A spec is a full model dump, so a TXT record carries a ``priority`` key
    because MX records exist; ``None`` there is the schema showing through.
    ``False`` and ``0`` are claims: an MX at priority zero said something.
    """

    return value is None or value in ("", [], {})


def _unconfirmed(resource: ManagedResource, provider) -> tuple[str, ...]:
    """What this declaration asserts that the last reading did not echo back.

    Drift compares only fields present in both, so a field the reading omits is
    unverified rather than agreed. Fields the provider declared it cannot
    report, and fields carrying no value, have nothing to confirm. A drifted
    record already says which fields the reading disagrees with.
    """

    if not resource.last_observed_at or holding(resource.conditions, DRIFTED):
        return ()
    # A kind no sweep reads has no reading in its spec's words: a certificate
    # declares what was asked for and its reconcile reports what exists, two
    # vocabularies never meant to overlap.
    observed = observed_spec(resource)
    if observed is None:
        return ()
    unobservable = provider.uncompared_fields
    # Without the empty-value clause every DNS record but an MX would assert an
    # unconfirmed ``priority`` nothing can clear, since the provider rightly
    # reads none back for a type that has none.
    return tuple(
        sorted(
            field
            for field, value in (resource.spec or {}).items()
            if field not in observed and field not in unobservable and not _asserts_nothing(value)
        )
    )


def _merge_controller_node(
    nodes: dict[str, TopologyNode],
    *,
    node_id: str,
    label: str,
    group_label: str,
    url: str,
    read_capabilities: tuple[str, ...],
    observed_at: str = "",
) -> None:
    """Join every distinct emitted connection workflow onto one controller.

    Its observed time is the newest of the connections it reports.
    """

    emitted = open_link(group_label, url)
    current = nodes.get(node_id)
    if current is None:
        nodes[node_id] = TopologyNode(
            id=node_id,
            kind="controller",
            label=label,
            subtitle="Controller",
            url=url,
            observed_at=observed_at,
            actions=emitted,
            presses=(Press(READ_NOW_CAPABILITY, name="command").asked(),),
            read_capabilities=read_capabilities,
        )
    else:
        additions = tuple(item for item in emitted if all(existing.url != item.url for existing in current.actions))
        nodes[node_id] = replace(
            current,
            observed_at=newest_stamp(current.observed_at, observed_at),
            actions=current.actions + additions,
            read_capabilities=_least_gate(current.read_capabilities, read_capabilities),
        )


def _connection_nodes(
    groups: tuple[ConnectionGroup, ...],
    nodes: dict[str, TopologyNode],
    edges: dict[str, TopologyEdge],
    read: Mapping[str, datetime],
) -> None:
    for group in groups:
        spec_actions = connection_action_links(group.spec)
        connection_url = spec_actions[0].url if spec_actions else ""
        _declared_ability_nodes(group, nodes, read)
        for connection in group.connections:
            instance = connection.instance
            node = _connection_node(group, connection, spec_actions, connection_url)
            nodes[node.id] = node
            if instance.controller_id:
                _controller_edge(group, instance, node, connection_url, nodes, edges)
            _target_edges(instance, node, nodes, edges)
            _dependency_edges(instance, node, nodes, edges)
            _ability_edges(group, connection, node.id, edges)


@kept
def _ability_nodes(graph: IntegrationGraph) -> dict[str, tuple[TopologyNode, ...]]:
    """Each ability ``graph`` declares, by its connection's name, as the node
    every map holds of it: what no reading or reader moves."""

    def node(spec: ConnectionSpec, ability: ConnectionAbility) -> TopologyNode:
        node_id = ability_id(spec.name, ability.name)
        return TopologyNode(
            id=node_id,
            kind="ability",
            label=ability.label,
            subtitle=spec.label,
            url=_focus_url(node_id),
            actions=(read_link("focus", "Show links", _focus_url(node_id)),),
            presses=(Press(ability.capability, name="command"),) if ability.capability else (),
            read_capabilities=required_capability_names(spec),
        )

    return {name: tuple(node(spec, ability) for ability in spec.abilities) for name, spec in graph.connections.items()}


def _declared_ability_nodes(group, nodes, read: Mapping[str, datetime]) -> None:
    # A declared ability exists even when no controller currently reports a
    # matching connection. Keeping it in the graph makes the difference
    # between unsupported and temporarily unobserved explicit, and keeps
    # resources of that kind discoverable instead of orphaning them. One that
    # reads a kind was observed when that kind was last read, and one that
    # declares a command names it, without the graph acquiring a way to run it.
    for node in _ability_nodes(held_graph())[group.spec.name]:
        if node.id in nodes:
            continue
        nodes[node.id] = replace(
            node,
            observed_at=iso(read.get(read_kind(node.id))) or "",
            presses=tuple(press.asked() for press in node.presses),
        )


def _connection_node(group, connection, spec_actions, connection_url) -> TopologyNode:
    instance = connection.instance
    link = entity_link("connection", instance.label)
    return TopologyNode(
        id=Kind.CONNECTION.of(f"{group.spec.name}:{instance.id}"),
        kind="connection",
        label=instance.label,
        # Called by the service it reaches, as every other mention of it is.
        name=link.label if link.label != instance.label else "",
        subtitle=provider_label(instance.kind) if group.spec.name == CONTROLLER_CONNECTIONS else group.spec.label,
        provider=instance.kind,
        connection_ref=instance.connection_ref,
        controller_id=instance.controller_id,
        status=connection.lifecycle.tone,
        status_label=connection.lifecycle.label,
        facts=((STATE_FACT, connection.lifecycle),),
        detail=instance.detail,
        # The connection's row on the connections page, unless its
        # spec routes it to a page of its own.
        url=(link.url if connection_url == reverse("control_plane:connections") else connection_url),
        kind_key=group.spec.name,
        observed_at=iso(instance.observed_at) or "",
        actions=spec_actions,
        read_capabilities=required_capability_names(group.spec),
    )


def _controller_edge(group, instance, node, connection_url, nodes, edges) -> None:
    controller_id = derived_id(Kind.CONTROLLER, instance.controller_id)
    _merge_controller_node(
        nodes,
        node_id=controller_id,
        label=instance.controller_id,
        group_label=group.spec.label,
        url=connection_url,
        read_capabilities=node.read_capabilities,
        observed_at=node.observed_at,
    )
    relation = edge_between(controller_id, node.id, "carries")
    edges[relation.id] = relation


def _target_edges(instance, connection, nodes, edges) -> None:
    connection_id = connection.id
    for target in instance.targets:
        node = _link_node(
            target, kind=Kind.TARGET, read_capabilities=connection.read_capabilities, through=instance.label
        )
        _named_by(nodes, node)
        relation = edge_between(connection_id, node.id, "reaches", status=connection.status)
        edges[relation.id] = relation
        # A target that is also a declaration using this connection.
        resource_id = Kind.RESOURCE.of(target.resource_key)
        if target.resource_key and resource_id in nodes:
            relation = edge_between(connection_id, resource_id, "used_by", status=connection.status)
            edges[relation.id] = relation


def _dependency_edges(instance, connection, nodes, edges) -> None:
    connection_id = connection.id
    for dependency in instance.dependencies:
        resource_id = Kind.RESOURCE.of(dependency.resource_key)
        if dependency.resource_key and resource_id in nodes:
            target_id = resource_id
        else:
            node = _link_node(dependency, kind=Kind.DEPENDENCY, read_capabilities=connection.read_capabilities)
            _named_by(nodes, node)
            target_id = node.id
        relation = edge_between(connection_id, target_id, "used_by", status=connection.status)
        edges[relation.id] = relation


def _ability_edges(group, connection, connection_id, edges) -> None:
    for state in connection.abilities:
        available = Tone.GOOD if state.available is True else Tone.SERIOUS if state.available is False else Tone.NEUTRAL
        relation = edge_between(
            connection_id, ability_id(group.spec.name, state.ability.name), "enables", status=available
        )
        edges[relation.id] = relation


def _measure(nodes: dict[str, TopologyNode]) -> None:
    """Give every node named like a host what that host actually served.

    Joined by name, as the service page joins: analytics stores a reading
    against a hostname and these nodes *are* hostnames, so no key ties them.
    It sits in the shared projection because a graph measuring nothing pays
    nothing.
    """

    # One query for the whole graph, and none when nothing is named like a
    # host. Its label is asked, never its kind: a target is a hostname, a
    # resource key sometimes is, and an extension may emit a kind of its own.
    candidates = {node.id: normalized_hostname(node.label) for node in nodes.values() if is_hostname(node.label)}
    if not candidates:
        return
    measured = host_traffic(candidates.values())
    if not measured:
        return
    for node_id, host in candidates.items():
        reading = measured.get(host)
        if reading:
            nodes[node_id] = replace(
                nodes[node_id],
                pageviews=reading["pageviews"],
                visits=reading["visits"],
            )


def derive_topology(*, principal: Principal) -> Topology:
    """Derive the complete topology visible to ``principal`` from live state,
    with no reader asked about its presses (``offered``)."""

    with projection_scope():
        return _derive(shared_reader(principal))


def topology_as_told(*, principal: Principal) -> Topology:
    """The topology as a page or an answer tells it: a thing an open problem
    is about stands no better than that problem. Findings are derived from
    ``derive_topology``, which never says one."""

    with projection_scope():
        drawn = derive_topology(principal=principal)
        open_on: dict[str, list[Finding]] = {}
        for finding in raised_findings(principal=principal):
            if finding.asks and finding.subject:
                open_on.setdefault(drawn.holding(finding.subject), []).append(finding)
        return replace(drawn, nodes=tuple(_as_told(node, open_on.get(node.id, ())) for node in drawn.nodes))


def _as_told(node: TopologyNode, problems: Iterable[Finding]) -> TopologyNode:
    """``node`` in the tone of the worst open problem about it, its words
    giving way to what the problems ask: "Online" in the attention tone
    contradicts itself."""

    asks = asked((_asks(node, each) for each in problems), every=node.url)
    if asks is None or Tone.worst((node.status, asks.tone)) == node.status:
        return node
    return replace(node, status=asks.tone, status_label=asks.words, status_url=asks.url)


def _asks(node: TopologyNode, problem: Finding) -> Asked:
    """``problem`` as ``node`` says it: led by its subject's name where that is a record of ``node``."""

    about = problem.subject_link.url if problem.subject_link else node.url
    said = problem.said_here if about == node.url else problem.said
    return Asked(problem.tone, said, problems_url(about))


def _resource_node(resource: ManagedResource) -> TopologyNode:
    """A declaration as a node: its name, its kind's label, its page.

    A container is named as itself, with its machine in the subtitle: its
    key joins the two, and printed as the name it would repeat the machine
    wherever the machine is already the context.
    """

    name = str((resource.spec or {}).get("name", "") or "") if resource.kind == CONTAINER_KIND else ""
    host = str((resource.spec or {}).get("host", "") or "") if name else ""
    label = name or resource.key
    shown = record_name(resource.kind, resource.spec or {}, resource.key)
    return TopologyNode(
        id=Kind.RESOURCE.of(resource.key),
        kind="resource",
        label=label,
        name=shown if shown != label else "",
        subtitle=f"{kind_label(resource.kind)} on {host}" if host else kind_label(resource.kind),
        url=resource.get_absolute_url(),
        kind_key=resource.kind,
    )


@dataclass(frozen=True, slots=True)
class RelationGraph:
    """The estate's nodes and edges, and the join key of each estate node."""

    topology: Topology
    subjects: dict[str, Any]


def relation_graph(*, principal: Principal) -> RelationGraph:
    """Machines, services, domains, declarations and connections, and their edges.

    The topology's own node and edge code, without what only the topology page
    needs: health, actions, abilities' governance, traffic and perimeter facts.
    Read once per projection, so every page section shares one derivation.
    """

    return _relations(shared_reader(principal))


@derivation("infrastructure.relations", reads=ESTATE_READS, vary=estate_variant)
def _relations(principal: Principal) -> RelationGraph:
    edges: dict[str, TopologyEdge] = {}
    resources = declared_resources()
    nodes = {node.id: node for node in map(_resource_node, resources)}
    _connection_nodes(connection_catalog(principal=principal), nodes, edges, kinds_read())
    subjects = add_estate(nodes, edges, resources)
    return RelationGraph(Topology(tuple(nodes.values()), tuple(edges.values())), subjects)


@derivation("infrastructure.topology", reads=ESTATE_READS, vary=estate_variant)
def _derive(principal: Principal) -> Topology:
    edges: dict[str, TopologyEdge] = {}
    resources = declared_resources()
    nodes = _resource_nodes(resources, principal)
    # Observed facts that decide a finding, attached to the resource they are
    # about. Read once here rather than by a rule, which must cost no queries.
    for resource_id, extra in add_observed_facts(resources).items():
        if resource_id in nodes:
            nodes[resource_id] = replace(nodes[resource_id], facts=extra)

    groups = connection_catalog(principal=principal)
    read = kinds_read()
    _connection_nodes(groups, nodes, edges, read)
    # Before the estate folds each record onto the real thing it stands for.
    _governs_edges(groups, resources, edges)
    add_estate(nodes, edges, resources)
    add_connection_facts(nodes)
    _measure(nodes)

    ordered_nodes = tuple(
        sorted(
            nodes.values(),
            key=lambda node: (NODE_KIND_ORDER.get(node.kind, 99), node.label.casefold(), node.id),
        )
    )
    ordered_edges = tuple(sorted(edges.values(), key=lambda edge: (edge.kind, edge.source, edge.target)))
    return Topology(ordered_nodes, ordered_edges, kinds_read=tuple(read.items()))


def _resource_nodes(resources, principal: Principal) -> dict[str, TopologyNode]:
    """One node per declaration, with its state and what may be done to it."""

    # Only an operator is offered presses, so only an operator's map reads these.
    operates = principal.permits(Capability.MANAGE_INFRASTRUCTURE)
    pending_removal = removals_pending() if operates else ()
    # Read on first use, once for every resource.
    manages = manages_through()
    named = {resource.key: _resource_node(resource) for resource in resources}
    shared = shared_names(node_name(node) for node in named.values())
    nodes: dict[str, TopologyNode] = {}
    for resource in resources:
        provider = PROVIDERS.get(resource.kind)
        status, status_label, detail = _resource_status(resource)
        node = named[resource.key]
        nodes[node.id] = replace(
            node,
            summary=record_summary(resource, node_name(node)) if node_name(node) in shared else "",
            status=status,
            status_label=status_label,
            detail=detail,
            observed_at=iso(resource.last_observed_at) or "",
            applied=resource.applied,
            reason=str((resource.conditions or [{}])[0].get("reason", "")).strip(),
            managed=resource.enabled,
            unconfirmed_fields=_unconfirmed(resource, provider),
            actions=open_link(node_name(node), resource.get_absolute_url()),
            presses=(
                _resource_presses(resource, removal_pending=resource.key in pending_removal, manages=manages)
                if operates
                else ()
            ),
        )
    return nodes


def _governs_edges(groups, resources, edges: dict[str, TopologyEdge]) -> None:
    """An ability governs every declaration of the kinds it names."""

    resources_by_kind: dict[str, list[str]] = {}
    for resource in resources:
        resources_by_kind.setdefault(resource.kind, []).append(Kind.RESOURCE.of(resource.key))
    for group in groups:
        for ability in group.spec.abilities:
            governor = ability_id(group.spec.name, ability.name)
            for kind in ability.governs_kinds:
                for resource_id in resources_by_kind.get(kind, ()):
                    relation = edge_between(governor, resource_id, "governs")
                    edges[relation.id] = relation


# Built from the declarations, so a type checker reads each as a value.
_LENS: Any = Literal[tuple(lens.name for lens in TOPOLOGY_LENSES)]
_DIRECTION: Any = Literal[TRACE_DIRECTIONS]

# The API's query and get_topology's arguments are both this model, so the
# two doors publish one schema and refuse one input in one sentence.
TopologyQuery = create_model(
    "TopologyQuery",
    __config__=QUERY,
    __doc__="What a read of the map is narrowed by.",
    lens=(_LENS | None, Field(None, description="A question the graph is narrowed to, such as what has a problem.")),
    focus=(
        Annotated[str, StringConstraints(strip_whitespace=True)],
        Field("", description="A node's id, whose neighborhood a trace follows."),
    ),
    direction=(
        _DIRECTION,
        Field(
            "both",
            description="Where a trace from focus goes: `inbound` to what stops when it does, `outbound` to what it "
            "stops without, `both` along every edge.",
        ),
    ),
    depth=(int, Field(2, ge=1, le=MAX_TRACE_DEPTH, description="How many hops a trace from focus follows.")),
)


def _counts(topology: Topology) -> TopologySummary:
    kinds = Counter(node.kind for node in topology.nodes)
    return {"nodes": len(topology.nodes), "edges": len(topology.edges), "kinds": dict(sorted(kinds.items()))}


def serialize_topology(
    topology: Topology,
    *,
    principal: Principal,
    lens: TopologyLens | None = None,
    trace: TopologyTrace | None = None,
) -> TopologyAnswer:
    return {
        "schema_version": TOPOLOGY_SCHEMA_VERSION,
        "lens": lens.name if lens else None,
        "trace": (
            {
                "focus": trace.focus,
                "direction": trace.direction,
                "depth": trace.depth,
                "hops": [{"node": node_id, "hop": hop} for node_id, hop in trace.hops],
            }
            if trace
            else None
        ),
        "summary": _counts(topology),
        "nodes": [
            as_written(
                replace(offered(node, principal), records=tuple(offered(each, principal) for each in node.records))
            )
            for node in topology.nodes
        ],
        "edges": [as_written(edge) for edge in topology.edges],
    }


def topology(*, principal: Principal, **narrowing: object) -> TopologyAnswer:
    """The shared serialized projection for machine delivery adapters.

    Nodes come with a lens or a focus. Asked for neither, it answers what the
    estate holds and the lenses that would narrow it, since the whole graph is
    more than a client can read. ``narrowing`` is judged by ``TopologyQuery``
    once the caller may read, and one that names nothing is refused with the
    choices that would.
    """

    query = TopologyQuery.model_validate(narrowing).model_dump()
    selected: TopologyLens | None = lens_for(query["lens"]) if query["lens"] else None
    projection = topology_as_told(principal=principal)
    focus: str = projection.holding(query["focus"])
    if not selected and not focus:
        return {
            "schema_version": TOPOLOGY_SCHEMA_VERSION,
            "lens": None,
            "trace": None,
            "summary": _counts(projection),
            "lenses": [{"name": item.name, "label": item.label, "summary": item.summary} for item in TOPOLOGY_LENSES],
        }
    if selected is not None:
        projection = apply_lens(projection, selected)
    if focus and focus not in {node.id for node in projection.nodes}:
        raise RecordNotFound(
            "The focus names no node on the map; it is a node's id, as a lens's answer gives each one."
        )
    projection, trace = apply_trace(projection, focus, direction=query["direction"], depth=query["depth"])
    return serialize_topology(projection, principal=principal, lens=selected, trace=trace)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "relationships",
            "Relationships",
            "One machine, service, domain or record and everything related to it.",
            Capability.READ,
            detail=DetailRead(derived_reads.get_relationships, example="zone:example.com"),
            identifier="node",
            web_route="control_plane:topology",
            pass_principal=True,
        ),
    )
