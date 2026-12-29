"""The topology's vocabulary: nodes, the edges between them, a trace, and what a node is related to.

Also how each relation ranks on a page, and the one way an edge is emitted, so
every module that adds edges gives them the same stable id and phrase.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, GetPydanticSchema
from pydantic_core import core_schema

from hq.domains.control_plane.models import Applied
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.providers import observed, unswept

from .action_links import ActionLink as TopologyAction, Press
from .answer_fields import NotRead, ObservedAt
from .describe import Describe, listed
from .entity_links import EntityLink
from .json_schemas import ObservedMoment
from .moments import moment
from .projection import iso
from .references import Kind
from .tone import Tone, Urgency
from .ui import ended


@dataclass(frozen=True, slots=True)
class RelationKind:
    """What an edge kind says from each end, and where it ranks on a page.

    ``phrase`` reads from the source, ``inverse`` from the target. A lower
    ``rank`` is shown first. ``stops`` is the end that stops when the other
    does, "" where neither does. ``said_for`` names each relation
    whose other end says this one too, in the words given: a container what the
    names it answers are routed by, a service its container's firewall rules.
    """

    phrase: str
    inverse: str
    rank: int
    stops: Literal["source", "target", ""]
    said_for: Mapping[str, str] = field(default_factory=dict)


# Every structural edge kind, stated once. Reading edges take their phrase from
# the reading's ``relation`` and their rank from its facet.
RELATIONS: dict[str, RelationKind] = {
    "runs_on": RelationKind("Runs on", "Serves", 10, "source"),
    "runs": RelationKind("Runs", "Runs on", 15, "target"),
    "talks_to": RelationKind("Shares a network with", "Shares a network with", 20, ""),
    "contains": RelationKind("Names", "Domain", 30, "target"),
    "redirects_to": RelationKind("Redirects to", "Redirected from", 25, "source"),
    "reaches": RelationKind("Reads", "Read through", 70, ""),
    # A target a connection names as an estate node, kept apart from it by
    # its gate: the inverse is the fact a folded target leaves on that node.
    "stands_for": RelationKind("Stands for", "Reached as", 71, ""),
    # A connection to the container its endpoint is.
    "answered_by": RelationKind("Answered by", "Answers connection", 40, "source"),
    # A name to the container a request for it passes through (``machines.PASSES_THROUGH``).
    "routes": RelationKind("Routed by", "Routes", 41, "source", {"runs_in": "Routed by"}),
    "resolves": RelationKind("Resolved by", "Resolves", 42, "source", {"runs_in": "Resolved by"}),
    # HQ's own service to the one at its issuer's name, and a site to the container its proxy asks who is signed in.
    "signs_in": RelationKind(
        "Signs people in through", "Signs people in to", 43, "source", {"runs_in": "Signs people in through"}
    ),
    # A certificate to each connection one of its installs goes through.
    "installs": RelationKind("Installed through", "Installs", 50, ""),
    # A service to each record HQ keeps that names it: a DNS record, a proxy
    # host or a route is a thing of its own, and may serve several names.
    "served_through": RelationKind("Served through", "Serves", 80, "source"),
    # A service to the container of the app that answers it.
    "runs_in": RelationKind("Runs in", "Runs", 79, "source", {"served_through": "Served by"}),
    # A domain to each record of a name under it, and to each certificate for one.
    "records": RelationKind("Records", "Domain", 82, "target"),
    "secured_by": RelationKind("Certificate", "Domain", 30, ""),
    # A service to the certificate it is served with, and that to each machine a request meets it at.
    "served_with": RelationKind("Certificate", "Used by", 45, "source"),
    "served_at": RelationKind("Served by", "Certificates", 46, ""),
    # What a firewall's rule leads from to what it leads to, and either to the
    # machine whose firewall it is, said as the rules.
    "opens": RelationKind("May open", "Opened by", 59, ""),
    "let_through": RelationKind("Firewall rules", "Lets through", 60, "", {"runs_in": "Firewall rules"}),
    "carries": RelationKind("Holds", "Held on", 85, "target"),
    "used_by": RelationKind("Reads", "Read through", 85, ""),
    "enables": RelationKind("Can read", "Read through", 85, "target"),
    "governs": RelationKind("Can change", "Changed through", 85, ""),
    "reading": RelationKind("", "Reads", 88, ""),
}

# Where a reading's relation ranks, by the facet it supplies. What serves a
# name comes first; a protective overlay with no facet (Access) comes last.
READING_RANKS: dict[str, int] = {
    "runtime": 20,
    "network": 20,
    "dns": 35,
    "proxy": 40,
    "certificate": 50,
    "registration": 60,
    "": 90,
}

# Every node kind, in the order a page lists them.
NODE_KIND_ORDER = {
    "controller": 0,
    "connection": 1,
    "machine": 2,
    "service": 3,
    "zone": 4,
    "certificate": 5,
    "ability": 6,
    "resource": 7,
    "registry": 8,
    "target": 9,
    "dependency": 10,
}


@dataclass(frozen=True, slots=True)
class TopologyRecord:
    """One addressable thing in the derived topology: a node, or a record of
    the real thing a node is, which that node holds."""

    id: Annotated[
        str,
        Describe(
            "This node's id across the answer and later reads, such as an edge's source or a problem's "
            "subject. Stable while the thing exists."
        ),
    ]
    kind: Annotated[str, Describe(ended(f"What sort of thing it is: {listed(NODE_KIND_ORDER)}"))]
    label: Annotated[
        str,
        Describe("The key commands and pages address it by: a record's key, a machine's name or a hostname."),
    ]
    subtitle: Annotated[str, Describe("What it is, in a few words under its name, such as the service it reads.")]
    name: Annotated[
        str,
        Describe(
            "The record's own name, where it differs from `label`. Empty when `label` already reads as that name."
        ),
    ] = ""
    summary: Annotated[
        str,
        Describe(
            "What the record holds, shortened, when another record goes by the same name: "
            "what tells the two apart. Empty otherwise."
        ),
    ] = ""
    status: Annotated[str, Describe(ended(f"How it stands: {listed(Tone)}"))] = Tone.NEUTRAL
    status_label: Annotated[
        str,
        Describe("How it stands, in the words a page shows beside it: the open problem about it, or how many, if any."),
    ] = ""
    status_url: Annotated[
        str,
        Describe("Where the open problems `status_label` says are shown. Empty when it says none."),
    ] = ""
    detail: Annotated[str, Describe("Why it has its status, in a line. Empty when there is nothing to add.")] = ""
    url: Annotated[
        str,
        Describe("Where it is shown: a path in HQ, or an outside address such as a service's console. Empty for none."),
    ] = ""
    # The subtitle already reads as this, but a subtitle is a rendered label
    # and must never become a join key; grouping siblings needs identity.
    kind_key: Annotated[
        str,
        Describe("Its type: a record's type, or the connection family that added it. Nodes of one type are siblings."),
    ] = ""
    provider: Annotated[
        str,
        Describe(
            "The service a connection node reads, such as `tailscale`, which its readings are matched by; "
            "`subtitle` names it in words. Empty on any other node."
        ),
    ] = ""
    connection_ref: Annotated[
        str,
        Describe("A connection node's ref, unique only within the controller that reported it. Empty otherwise."),
    ] = ""
    controller_id: Annotated[
        str,
        Describe(
            "The controller that reported a connection node; with `connection_ref` it names the connection. "
            "Empty otherwise."
        ),
    ] = ""
    # "" when nothing reads it. Health describes the content of the last
    # observation and says nothing about its age, so a thing observed once
    # and never again reads healthy forever. This is the fact that
    # distinguishes the two.
    observed_at: ObservedAt | NotRead = ""
    # Applied means a reconcile already ran against this exact declaration,
    # so a difference the world still shows is the declaration being wrong
    # rather than the convergence being late.
    applied: Annotated[
        Applied | None,
        Describe(
            ended(f"Whether HQ's last change to it is applied: {listed(Applied)}; null on a node HQ applies nothing to")
        ),
    ] = None
    reason: Annotated[
        str,
        Describe(
            "The reason on its current condition, verbatim. A live read sets it, or applying HQ's copy "
            "before a read confirms it."
        ),
    ] = ""
    # A disabled declaration is not a finding: nobody asked for it to be true.
    managed: Annotated[
        bool,
        Describe("Whether HQ keeps the live system to its copy; false, a difference is no problem."),
    ] = True
    # Drift is compared only across fields present in both, so a field the
    # reading omits is unverified rather than agreed.
    unconfirmed_fields: Annotated[
        tuple[str, ...],
        Describe(
            "Fields HQ's copy sets that the last read did not report back: set, but never checked. "
            "Fields the service cannot report are left out."
        ),
    ] = ()
    # A findings rule derives from this topology and is not allowed a query of
    # its own (the suite measures that); one that reasons about more than this
    # holds is ``gathered`` and reads HQ's records itself.
    #
    # Flat and small on purpose. This is not a second copy of the inventory; it
    # is the handful of observed facts that decide something.
    facts: Annotated[
        tuple[tuple[str, str], ...],
        Describe("What a read found that HQ's copy does not carry, as `[name, value]` pairs; a name may repeat."),
    ] = ()
    # Nobody visited and nobody looked are opposite findings, and the second is
    # the one worth acting on: a target HQ reaches, and nothing measures, is a
    # site running unobserved.
    pageviews: Annotated[
        int | None,
        Describe("Pages served under this hostname over the last 7 days; null, never 0, when nothing measures it."),
    ] = None
    # A finding about a name that serves no site is no one's to act on
    # (``FindingEstate.unserved``).
    serves_site: Annotated[
        bool,
        Describe(
            "Whether a site HQ knows of is served at a service's name: false where it only redirects or has a DNS "
            "record alone, and on any other node."
        ),
    ] = False
    visits: Annotated[
        int | None,
        Describe("Visits to this hostname over the last 7 days; null when nothing measures them."),
    ] = None
    actions: Annotated[
        tuple[TopologyAction, ...],
        Describe("What the reader may do from here, each already checked against the reader's permissions."),
    ] = ()
    # What may be pressed from here, which ``topology.offered`` adds to ``actions`` for a reader.
    # Never published, so its schema is built of nothing and no document defines a press.
    presses: Annotated[
        tuple[Press, ...], GetPydanticSchema(lambda _source, _handler: core_schema.any_schema()), Field(exclude=True)
    ] = ()
    # A claim about it reaches only such a reader, wherever it is derived.
    read_capabilities: Annotated[
        tuple[str, ...],
        Describe(
            "The permissions a reader must hold to be told about it: for what a service reported, "
            "its connection family's own."
        ),
    ] = ()

    def __post_init__(self) -> None:
        # A record is a record of some kind, whose lane and words it takes.
        if self.kind == Kind.RESOURCE and not self.kind_key:
            raise ValueError(f"Record {self.id!r} names no kind it is a record of (kind_key).")

    @property
    def key(self) -> str:
        """The record's key, which a command on it names, where ``label`` may
        be the name of the real thing (a container's); "" on any other node."""

        return Kind.RESOURCE.identity_in(self.id)


@dataclass(frozen=True, slots=True)
class TopologyNode(TopologyRecord):
    """One node of the map."""

    # One real thing is one node however many providers keep a record of it.
    records: Annotated[
        tuple[TopologyRecord, ...],
        Describe(
            "Each record HQ keeps of the thing this node is, such as a machine's declaration and its "
            "tailnet device; empty on a node that is itself a record."
        ),
    ] = ()

    @property
    def held(self) -> tuple[TopologyRecord, ...]:
        """Every record this node stands for: those attached to it, or itself
        where it is a record. What a reader of HQ's records iterates."""

        return (self,) if self.kind == "resource" else self.records


@dataclass(frozen=True, slots=True)
class TopologyEdge:
    """A relationship derived from a declaration or observation."""

    id: Annotated[str, Describe("The relationship's id, stable while both ends and the relation hold.")]
    source: Annotated[str, Describe("The id of the node it reads from.")]
    target: Annotated[str, Describe("The id of the node it points to.")]
    kind: Annotated[str, Describe(f"The relation: {listed(RELATIONS)}, the last for one a reading supports.")]
    label: Annotated[str, Describe("The relation as it reads from the source, such as `Runs on`.")]
    status: Annotated[str, Describe(ended(f"How the relationship stands: {listed(Tone)}"))] = Tone.NEUTRAL
    # An edge a reading supports exists only while its reading does.
    source_kind: Annotated[
        str,
        Describe("The type of reading the relationship rests on; empty for one HQ's records state."),
    ] = ""
    detail: Annotated[str, Describe("A short description from its reading. Empty without a reading.")] = ""
    observed_at: ObservedAt | NotRead = ""
    entities: Annotated[
        tuple[EntityLink, ...],
        Describe("Links to what it is made of: the records its reading covers, or a firewall's rules."),
    ] = ()
    facet: Annotated[
        str,
        Describe(f"What its reading supplies: {listed(READING_RANKS)}; empty for an overlay that supplies none."),
    ] = ""

    @property
    def dependent(self) -> str:
        """The end that stops when the other does (``RelationKind.stops``), or ""."""

        stops = RELATIONS[self.kind].stops
        return {"source": self.source, "target": self.target, "": ""}[stops]


def edge_state(edge: TopologyEdge) -> Urgency | None:
    """How a link stands, in its tone's words, or None where it is neutral,
    since a neutral link says nothing a reader acts on."""

    return None if edge.status == Tone.NEUTRAL else Tone(edge.status).urgency


def relation_rank(edge: TopologyEdge) -> int:
    """Where an edge's relation is shown among a node's relationships."""

    if edge.kind == "reading":
        return READING_RANKS.get(edge.facet, READING_RANKS[""])
    return RELATIONS[edge.kind].rank


@dataclass(frozen=True, slots=True)
class Topology:
    """The complete permitted projection consumed by web, API, and MCP."""

    nodes: tuple[TopologyNode, ...]
    edges: tuple[TopologyEdge, ...]
    # Each kind's last successful read, as ``(kind, moment)``. A record's own
    # ``observed_at`` also moves when HQ applies or adopts it, so "when was this
    # kind last read" is answered from here, carried so a rule costs no query.
    kinds_read: tuple[tuple[str, datetime], ...] = ()

    def holding(self, node_id: str) -> str:
        """The node that draws ``node_id``: itself, or the real thing it is a record of."""

        return next((node.id for node in self.nodes for record in node.records if record.id == node_id), node_id)


@dataclass(frozen=True, slots=True)
class TopologyTrace:
    """A bounded traversal applied to an already-authorized topology."""

    focus: str
    direction: str
    depth: int
    hops: tuple[tuple[str, int], ...]


# Node kinds whose ``observed_at`` is the newest of the readings joined to
# them rather than one sweep's stamp, so siblings are not compared by it.
JOINED_KINDS = frozenset({"machine", "service", "zone", "certificate", "registry", "controller"})

# Node kinds a sweep or a reading can observe, beside a declaration or an
# ability whose kind is observed.
_OBSERVABLE_KINDS = frozenset({"connection", *JOINED_KINDS})


def ability_id(family: str, name: str) -> str:
    """The node of one ability a connection family declares."""

    return Kind.ABILITY.of(f"{family}:{name}")


def read_kind(ability: str) -> str:
    """The kind HQ reads that an ability node (``ability_id``) stands for, or ""."""

    name = Kind.ABILITY.identity_in(ability).partition(":")[2]
    return name if observed(name) else ""


def observable(node: TopologyNode) -> bool:
    """Whether anything can observe this node, so "never observed" is a gap."""

    if any(not unswept(record.kind_key) for record in node.held):
        return True
    if node.kind == "resource":
        return False
    if node.kind == "ability":
        return bool(read_kind(node.id))
    return node.kind in _OBSERVABLE_KINDS


def newest_stamp(*stamps: str) -> str:
    """The latest of several ISO 8601 instants, or ""."""

    moments = [when for stamp in stamps if (when := moment(stamp)) is not None]
    return iso(max(moments, default=None)) or ""


def derived_id(kind: Kind, *parts: str) -> str:
    """Keep composite observation ids stable and compact, not confidential."""

    digest = sha256("\0".join(parts).encode()).hexdigest()[:16]
    return kind.of(digest)


# Every reader of the topology holds it, so a gate is compared above it.
_READ_FLOOR = frozenset({"read"})


def gate_covers(holder: tuple[str, ...], gate: tuple[str, ...]) -> bool:
    """Whether a reader ``holder``'s gate admits may be told what ``gate`` guards."""

    return set(gate) - _READ_FLOOR <= set(holder) - _READ_FLOOR


def edge_between(
    source: str,
    target: str,
    kind: str,
    status: str = Tone.NEUTRAL,
    entities: tuple[EntityLink, ...] = (),
) -> TopologyEdge:
    """The edge of one relation kind from ``source`` to ``target``, with a stable id.
    ``RELATIONS`` holds its kind, and so what each end says of the other."""

    return TopologyEdge(
        id=derived_id(Kind.EDGE, source, target, kind),
        source=source,
        target=target,
        kind=kind,
        label=RELATIONS[kind].phrase,
        status=status,
        entities=entities,
    )


@dataclass(frozen=True, slots=True)
class Relationship:
    """One thing a node is related to, who says so, and when they last read it."""

    entity: EntityLink
    source: Annotated[EntityLink | None, Describe("The reading it came from; null when nothing says.")] = None
    observed_at: ObservedMoment | None = None
    stale: Annotated[bool, Describe("Whether the reading it came from is out of date.")] = False


@dataclass(frozen=True, slots=True)
class RelationGroup:
    phrase: Annotated[str, Describe("What each relationship in it says from the node, such as `runs on`.")]
    rank: Annotated[int, Describe("Where the group falls in page order, lowest first.")]
    items: Annotated[tuple[Relationship, ...], Describe("The other end of each relationship it holds.")]

    @property
    def bare(self) -> bool:
        """Whether every end is only its name: nothing says who read it or when.

        Such ends are a list, and read across on one line rather than taking a
        row apiece to say nothing beside each.
        """

        return all(
            item.source is None and item.observed_at is None and not item.stale and not item.entity.detail
            for item in self.items
        )

    @property
    def read_down(self) -> bool:
        """Whether its ends are sentences, one to a line, where names read along one."""

        said = (OBSERVATIONS.get(item.entity.kind) for item in self.items)
        return any(spec and spec.counts for spec in said)

    @property
    def shared(self) -> Relationship | None:
        """Who read every end and when, where one source read them all.

        Said once under the group, as its oldest reading, rather than beside
        each end. None where the ends have no source or more than one.
        """

        sources = {(item.source.label, item.source.url) if item.source else None for item in self.items}
        if len(sources) != 1 or None in sources:
            return None
        read = [item.observed_at for item in self.items if item.observed_at is not None]
        return Relationship(self.items[0].entity, self.items[0].source, min(read) if read else None)
