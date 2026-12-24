"""The standing questions asked of a topology, and the traces that follow one node's relationships."""

from collections.abc import Callable
from dataclasses import dataclass, replace

from .freshness import behind
from .moments import moment
from .tone import Tone
from .topology_model import JOINED_KINDS, Topology, TopologyEdge, TopologyNode, TopologyTrace

TRACE_DIRECTIONS = ("inbound", "outbound", "both")
MAX_TRACE_DEPTH = 5


@dataclass(frozen=True, slots=True)
class TopologyLens:
    """A standing question about the graph, answered from the graph itself.

    A lens owns no inventory and runs no query. It selects ids out of a
    projection already derived and already authorized, so a lens can only ever
    narrow what a principal sees: never widen it.
    """

    name: str
    label: str
    summary: str
    select: Callable[[Topology], frozenset[str]]


_ATTENTION_STATES = frozenset({Tone.ATTENTION, Tone.SERIOUS})


def _incoming_kinds(topology: Topology) -> dict[str, set[str]]:
    incoming: dict[str, set[str]] = {}
    for edge in topology.edges:
        incoming.setdefault(edge.target, set()).add(edge.kind)
    return incoming


def _without_inbound(topology: Topology, holds: Callable[[TopologyNode], bool], edge_kind: str) -> frozenset[str]:
    """Nodes ``holds`` picks that nothing currently relates to in one way.

    The absence is the finding: a resource nothing observes and a resource
    nothing governs are different gaps, and neither is visible from a node in
    isolation.
    """

    incoming = _incoming_kinds(topology)
    return frozenset(
        node.id for node in topology.nodes if holds(node) and edge_kind not in incoming.get(node.id, frozenset())
    )


def _holds_records(node: TopologyNode) -> bool:
    return bool(node.held)


def _needs_attention(topology: Topology) -> frozenset[str]:
    return frozenset(node.id for node in topology.nodes if node.status in _ATTENTION_STATES)


def _unobserved_resources(topology: Topology) -> frozenset[str]:
    return _without_inbound(topology, _holds_records, "used_by")


def _ungoverned_resources(topology: Topology) -> frozenset[str]:
    return _without_inbound(topology, _holds_records, "governs")


def _unobserved_abilities(topology: Topology) -> frozenset[str]:
    return _without_inbound(topology, lambda node: node.kind == "ability", "enables")


def _unresolved_dependencies(topology: Topology) -> frozenset[str]:
    return frozenset(node.id for node in topology.nodes if node.kind == "dependency")


def _stale_observations(topology: Topology) -> frozenset[str]:
    """Nodes a sweep passed over while it confirmed their siblings.

    Compared against the last read of the same ``kind_key`` rather than the
    clock. A kind on a slower cadence is not stale, it is slower, and an
    absolute threshold cannot tell those apart.
    """

    read = dict(topology.kinds_read)
    stale = set()
    for node in topology.nodes:
        for each in node.held or (node,):
            if not each.observed_at or each.kind in JOINED_KINDS or each.kind_key not in read:
                continue
            if behind(moment(each.observed_at, naive="keep"), read[each.kind_key]):
                stale.add(node.id)
    return frozenset(stale)


def _isolated(topology: Topology) -> frozenset[str]:
    related: set[str] = set()
    for edge in topology.edges:
        related.add(edge.source)
        related.add(edge.target)
    return frozenset(node.id for node in topology.nodes if node.id not in related)


# Derived from node kinds and edge kinds alone, so an extension that emits a
# resource or an ability answers them without knowing they exist. Nothing here
# names a domain, a provider, or an installed package.
TOPOLOGY_LENSES: tuple[TopologyLens, ...] = (
    TopologyLens("attention", "Has a problem", "Everything with a problem right now.", _needs_attention),
    TopologyLens(
        "unobserved-resources",
        "In HQ but not found by any connection",
        "Records HQ keeps that no connection reports using.",
        _unobserved_resources,
    ),
    TopologyLens(
        "ungoverned-resources",
        "In HQ but no connection can change it",
        "Records HQ keeps that none of its connections can change.",
        _ungoverned_resources,
    ),
    TopologyLens(
        "unobserved-abilities",
        "Things HQ could read but currently cannot",
        "What a service offers that no working connection reads now.",
        _unobserved_abilities,
    ),
    TopologyLens(
        "unresolved-dependencies",
        "Reached by a connection but not in HQ",
        "Things a connection uses that HQ keeps no record of.",
        _unresolved_dependencies,
    ),
    TopologyLens(
        "stale-observations",
        "Not read as recently as the rest",
        "Things last read well before others of the same type.",
        _stale_observations,
    ),
    TopologyLens("isolated", "Connected to nothing", "Things with no link to anything else.", _isolated),
)

_LENS_BY_NAME = {lens.name: lens for lens in TOPOLOGY_LENSES}


def topology_lenses() -> tuple[TopologyLens, ...]:
    """Every standing question any adapter may ask of the topology."""

    return TOPOLOGY_LENSES


def lens_for(name: str) -> TopologyLens | None:
    """Resolve a requested lens, or ``None`` when no declaration claims it."""

    return _LENS_BY_NAME.get(name)


def apply_lens(topology: Topology, lens: TopologyLens) -> Topology:
    """Narrow a derived projection to one lens, keeping only surviving edges.

    An edge whose other end the lens excluded is dropped rather than left
    dangling: every adapter resolves an edge's endpoints against the node set.
    """

    selected = lens.select(topology)
    return replace(
        topology,
        nodes=tuple(node for node in topology.nodes if node.id in selected),
        edges=tuple(edge for edge in topology.edges if edge.source in selected and edge.target in selected),
    )


def apply_trace(
    topology: Topology,
    focus: str,
    *,
    direction: str = "both",
    depth: int | str = 2,
) -> tuple[Topology, TopologyTrace | None]:
    """Select a bounded dependency neighborhood without deriving new state.

    ``inbound`` answers what stops when the focus does, ``outbound`` what the
    focus stops without. Unknown inputs leave the
    projection unchanged and report no applied trace, so a page opened from a
    stale link still draws; the machine adapters refuse them first, in
    ``topology.topology``.
    """

    if focus not in {node.id for node in topology.nodes}:
        return topology, None
    selected_direction = direction if direction in TRACE_DIRECTIONS else "both"
    selected_depth = _trace_depth(depth)
    hops = _hops_from(focus, _neighbors(topology, selected_direction), selected_depth)

    narrowed = replace(
        topology,
        nodes=tuple(node for node in topology.nodes if node.id in hops),
        edges=tuple(edge for edge in topology.edges if _walked(edge, hops, selected_direction)),
    )
    trace = TopologyTrace(
        focus=focus,
        direction=selected_direction,
        depth=selected_depth,
        hops=tuple(sorted(hops.items(), key=lambda item: (item[1], item[0]))),
    )
    return narrowed, trace


def _steps(edge: TopologyEdge, direction: str) -> tuple[tuple[str, str], ...]:
    """Each way a trace crosses ``edge``, as the card it leaves and the one it
    reaches: ``inbound`` to the end that depends on the other, ``outbound``
    from it, ``both`` either way."""

    ways = ((edge.source, edge.target), (edge.target, edge.source))
    if direction == "both":
        return ways
    end = 1 if direction == "inbound" else 0
    return tuple(way for way in ways if way[end] == edge.dependent)


def _walked(edge: TopologyEdge, hops: dict[str, int], direction: str) -> bool:
    """Whether a trace took ``edge`` from one step to the next, so the links
    it shows are the ones that reached each card, never a link between two
    neighbors of the focus."""

    return any(
        left in hops and reached in hops and hops[reached] == hops[left] + 1
        for left, reached in _steps(edge, direction)
    )


def _trace_depth(depth: int | str) -> int:
    """The hops a trace follows: the asked number held between one and
    ``MAX_TRACE_DEPTH``, or two when the ask is not a number."""

    try:
        asked = int(depth)
    except TypeError, ValueError:
        asked = 2
    return min(max(asked, 1), MAX_TRACE_DEPTH)


def _neighbors(topology: Topology, direction: str) -> dict[str, set[str]]:
    """Each node's next step in the direction a trace follows."""

    adjacent: dict[str, set[str]] = {node.id: set() for node in topology.nodes}
    for edge in topology.edges:
        for left, reached in _steps(edge, direction):
            adjacent[left].add(reached)
    return adjacent


def _hops_from(focus: str, adjacent: dict[str, set[str]], depth: int) -> dict[str, int]:
    """The shortest hop count to every node within ``depth`` of the focus."""

    hops = {focus: 0}
    frontier = {focus}
    for hop in range(1, depth + 1):
        frontier = {neighbor for node_id in frontier for neighbor in adjacent[node_id] if neighbor not in hops}
        if not frontier:
            break
        hops.update(dict.fromkeys(frontier, hop))
    return hops


# Lanes the map holds back until asked: what a credential could read,
# public lookups, an extension's accounts and items, and names nothing in HQ
# answers for. They are context for the lanes that stay, never the question.
QUIET_KINDS = frozenset({"ability", "registry", "target", "dependency"})


def kept_on_the_map(kind: str, degree: int) -> bool:
    """Whether the map's main lanes show a card, before its Everything view: its lane
    is not a quiet one, and something links to it."""

    return kind not in QUIET_KINDS and degree > 0
