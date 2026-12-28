"""What one node is related to, read off the relation graph.

A page about a machine, a service or a domain asks ``relationships_for`` with
the node's id. The answer is the node's edges from the topology's own relation
graph, in both directions, grouped by the phrase each edge says from where the
node stands and ordered by ``topology.relation_rank``. Nothing here derives a
relationship: an edge is either in the graph or not on the page.
"""

import json
from collections import Counter
from collections.abc import Collection, Iterator
from dataclasses import dataclass, replace
from itertools import chain
from typing import Any

from hq.domains.control_plane.observations import OBSERVATIONS

from .entity_links import EntityLink, node_link
from .facts import readings, unreadable_labels
from .labels import Listed, dotted
from .moments import moment
from .security import Principal
from .tables import Cell, Fact, Said
from .tone import Phrase, Tone
from .topology import relation_graph
from .topology_model import RELATIONS, RelationGroup, Relationship, TopologyEdge, relation_rank
lazy from .action_links import topology_investigation_links, topology_url
lazy from .workflow_contracts import ActionLink


@dataclass(frozen=True, slots=True)
class Relationships:
    node_id: str
    groups: tuple[RelationGroup, ...] = ()
    focus_url: str = ""
    # ``(label, text)``: each source's raw records, for a disclosure.
    readouts: tuple[tuple[str, str], ...] = ()
    # Labels of kinds whose last read was refused.
    unreadable: tuple[str, ...] = ()
    # Whether the relation graph holds the node at all.
    known: bool = True
    # The real thing the record asked for is a record of, whose
    # relationships these are; None where they are the node's own.
    of: EntityLink | None = None

    @property
    def home(self) -> EntityLink | None:
        """The machine, service or domain a record belongs to, if any."""

        ends = (item.entity for group in self.groups for item in group.items)
        return self.of or next((end for end in ends if end.kind in ("machine", "service", "zone")), None)

    @property
    def investigations(self) -> tuple[ActionLink, ...]:
        """The map around it and what stops working if it does, which a queue
        row whose title opens its page leaves to that page."""

        return topology_investigation_links(self.node_id) if self.focus_url else ()

    def __bool__(self) -> bool:
        return bool(self.groups or self.unreadable)

    @property
    def facts(self) -> tuple[Fact, ...]:
        """Each relation once with its ends beside it, and who read them and
        when: under them where one source read them all, else on each one's line."""

        return tuple(self._fact(group) for group in self.groups)

    def _fact(self, group: RelationGroup) -> Fact:
        shared = group.shared
        if shared is None and not group.bare:
            return Fact(group.phrase, tuple(dotted(_named(each), *_read(each, "through")) for each in group.items))
        source = shared is not None and shared.source is not None and shared.source.url not in self.read_through
        read = shared and (*_read(shared, "From" if source else ""),)
        ends = tuple(map(_named, group.items))
        return Fact(group.phrase, ends if group.read_down else dotted(*ends), dotted(*(read or ())))

    def phrases(self) -> tuple[str, ...]:
        return tuple(group.phrase for group in self.groups)

    def group(self, phrase: str) -> RelationGroup | None:
        return next((group for group in self.groups if group.phrase == phrase), None)

    def labels(self, phrase: str) -> tuple[str, ...]:
        found = self.group(phrase)
        return tuple(item.entity.label for item in found.items) if found else ()

    @property
    def read_through(self) -> frozenset[str]:
        """The connections the page names as what it is read through, so a
        group read by one of them says when, never who again."""

        found = self.group(RELATIONS["reaches"].inverse)
        return frozenset(item.entity.url for item in found.items if item.entity.url) if found else frozenset()

    def without(self, *phrases: str, said: Collection[str] = ()) -> Relationships:
        """The same answer less the groups a page already renders elsewhere,
        and the ends named by what the page already says (``said``, its own
        name), which a row would only repeat."""

        groups = (
            replace(group, items=tuple(item for item in group.items if item.entity.label not in said))
            for group in self.groups
            if group.phrase not in phrases
        )
        return replace(self, groups=tuple(group for group in groups if group.items))


def _named(end: Relationship) -> Listed[Any]:
    late = Phrase("Out of date", Tone.ATTENTION) if end.stale else None
    return Listed(end.entity, late, join="spaced")


def _read(end: Relationship, by: str) -> tuple[Said, Said]:
    """Who read an end, said ``by`` a word, and when."""

    return (
        Listed(by, end.source, join="spaced") if by and end.source else None,
        Cell.reading(at=end.observed_at, muted=True) if end.observed_at else None,
    )


def _rows(edge: TopologyEdge, node_id: str, nodes: dict[str, Any]):
    """``(phrase, relationship)`` for each thing one edge relates the node to."""

    outbound = edge.source == node_id
    other = nodes[edge.target if outbound else edge.source]
    observed = moment(edge.observed_at, naive="keep")
    stale = edge.status == Tone.ATTENTION
    if edge.kind == "reading":
        if outbound:
            yield RELATIONS["reading"].inverse, Relationship(node_link(other), None, observed, stale)
            return
        if _stated_between_services(edge):
            return
        source = node_link(other)
        for entity in edge.entities or (EntityLink(edge.detail or edge.label),):
            yield edge.label, Relationship(entity, source, observed, stale)
        return
    relation = RELATIONS[edge.kind]
    for entity in edge.entities or (node_link(other),):
        yield relation.phrase if outbound else relation.inverse, Relationship(entity)


def _stated_between_services(edge: TopologyEdge) -> bool:
    """A redirect reading is shown as the ``redirects_to`` edge between the two services."""

    spec = OBSERVATIONS.get(edge.source_kind)
    return spec is not None and spec.redirects


def _one_step_on(node_id: str, edges: Collection[TopologyEdge]) -> Iterator[tuple[str, TopologyEdge]]:
    """Each edge of a thing the node is related to that the node says too, with
    the words it says it in (``RelationKind.said_for``)."""

    reached: dict[str, set[str]] = {}
    for edge in edges:
        if node_id in (edge.source, edge.target):
            reached.setdefault(edge.kind, set()).add(edge.target if edge.source == node_id else edge.source)
    for edge in edges:
        for through, phrase in RELATIONS[edge.kind].said_for.items():
            if edge.source in reached.get(through, ()) and edge.target != node_id:
                yield phrase, edge


def relationships_for(node_id: str, *, principal: Principal) -> Relationships:
    """Every edge of one node, grouped by what it says from that node; for a
    record of a real thing the map draws once, that thing's; and what a reader
    goes on to from there (``_one_step_on``)."""

    graph = relation_graph(principal=principal)
    nodes = {node.id: node for node in graph.topology.nodes}
    held = {record.id: (node, record) for node in nodes.values() for record in node.records}
    holder, record = held.get(node_id, (None, None))
    # A certificate's own record has the certificate's page, which is its own.
    of = node_link(holder) if holder is not None and record is not None and holder.url != record.url else None
    node_id = holder.id if holder is not None else node_id
    if node_id not in nodes:
        return Relationships(node_id=node_id, known=False)
    subject = graph.subjects.get(node_id)
    # An end whose page is this page (a zone's own declaration, a proxy's own
    # name routed by itself) says nothing here.
    own_url = node_link(nodes[node_id]).url
    grouped: dict[str, tuple[int, list[Relationship]]] = {}
    edges = graph.topology.edges
    own = (("", edge) for edge in edges if node_id in (edge.source, edge.target) and edge.source != edge.target)
    for said, edge in chain(own, _one_step_on(node_id, edges)):
        rank = relation_rank(edge)
        for its_own, row in _rows(edge, edge.source if said else node_id, nodes):
            phrase = said or its_own
            if own_url and row.entity.url == own_url:
                continue
            current_rank, items = grouped.setdefault(phrase, (rank, []))
            if row not in items:
                items.append(row)
            grouped[phrase] = (min(current_rank, rank), items)
    groups = tuple(
        RelationGroup(
            phrase,
            rank,
            tuple(sorted(items, key=lambda row: row.entity.label.casefold())),
        )
        for phrase, (rank, items) in sorted(grouped.items(), key=lambda pair: (pair[1][0], pair[0]))
    )
    return Relationships(
        node_id=node_id,
        groups=groups,
        focus_url=topology_url(node_id),
        readouts=_readouts(subject),
        unreadable=_unreadable_for(subject),
        of=of,
    )


def links_held(*, principal: Principal) -> Counter[str]:
    """How many relationships each node has, by its id."""

    return Counter(
        end for edge in relation_graph(principal=principal).topology.edges for end in (edge.source, edge.target)
    )


def _unreadable_for(subject) -> tuple[str, ...]:
    """Refused kinds that could change what this node's page says; none without
    a subject, since nothing joins to it."""

    return unreadable_labels(subject) if subject else ()


def readout_records(subject) -> tuple[tuple[str, str, str, tuple[dict[str, Any], ...]], ...]:
    """``(kind, label, connection ref, records)`` for each source joined to a subject.

    The records are the stored, schema-filtered ones, once each.
    """

    if not subject:
        return ()
    found: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for joined in readings().about(subject):
        records = found.setdefault((joined.kind, joined.label, joined.connection_ref), [])
        record = joined.record.stored()
        if record not in records:
            records.append(record)
    return tuple((kind, label, ref, tuple(records)) for (kind, label, ref), records in found.items())


def _readouts(subject) -> tuple[tuple[str, str], ...]:
    """Each source's schema-filtered records joined to the node, as JSON."""

    merged: dict[str, list[dict[str, Any]]] = {}
    for _kind, label, _ref, records in readout_records(subject):
        kept = merged.setdefault(label, [])
        kept.extend(record for record in records if record not in kept)
    return tuple((label, json.dumps(records, indent=2, sort_keys=True)) for label, records in merged.items())
