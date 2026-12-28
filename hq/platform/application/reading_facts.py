"""What a controller's reading of its own machine says, about that machine's node.

Each stored record is one row about the controller's node, or the machine a
connection reaches (``placed``). A read that failed leaves the rows last read
standing, as of when they were read. Once out of date (``freshness``),
``stated`` withholds them from every rule and ``unjudged`` says why.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, Self

if TYPE_CHECKING:
    from hq.domains.control_plane.models import RefusedReport


from .action_links import READ_NOW_CAPABILITY, Press
from .findings.model import Finding, FindingEstate, Level, LookInto, fact_values
from .findings.steps import Advice, Remedy
from .freshness import LAST_READ, Freshness, freshness
from .labels import say
from .moments import when
from .references import Kind
from .tone import Phrase
from .topology_model import TopologyNode, derived_id
lazy from .connections.credential_sight import standing
lazy from .connections.rows import from_vault
lazy from .facts import snapshots_of
lazy from .refused_reports import READINGS_ACTION, open_refusals
lazy from .topology_estate import machine_node

# Why a reading holds no record, when the reading itself is what failed.
UNREAD = "unread"
REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class ReadingRow:
    """What one stored record of ``KIND`` says, as its rules read it.

    The subclass is a frozen dataclass whose fields all default, each named
    and typed as its kind's record has it, which ``record`` fills. A subclass whose row derives from the record
    rather than restating it reads it its own way. A row of ``reason`` alone
    says the reading itself failed, and names nothing it reads.
    """

    KIND: ClassVar[str]

    reason: str = ""
    # When its reading was taken, which ``rows`` hands every row out with.
    taken: datetime | None = None

    @classmethod
    def record(cls, record: Any, snapshot: Any) -> Self:
        named = {each.name for each in fields(cls)} - {each.name for each in fields(ReadingRow)}
        return cls(**{name: getattr(record, name) for name in named})

    @property
    def age(self) -> Freshness:
        return freshness(self.KIND, self.taken)

    @property
    def through(self) -> str:
        """The connection the row was read through, "" for its controller's own machine."""

        return ""

    @classmethod
    def rows(cls, snapshot: Any) -> Iterator[Self]:
        """What one stored reading says: a row per record last read, whether
        or not the read since failed, then a row of ``UNREAD`` where it failed
        with none held, or of ``REFUSED`` where some of its answer was."""

        for record in snapshot.loaded:
            yield replace(cls.record(record, snapshot), taken=snapshot.read_of(record))
        if standing(snapshot.kind, snapshot).read:
            if snapshot.error:
                yield cls(reason=REFUSED, taken=snapshot.observed_at)
        elif not snapshot.loaded:
            yield cls(reason=UNREAD, taken=snapshot.observed_at)


def placed(nodes: Mapping[str, TopologyNode], controller: str, through: str = "") -> TopologyNode:
    """The node what ``controller`` read stands on: for what it read
    ``through`` a connection, the machine that connection reaches, which an
    SSH transport's own name stands for; else the controller's node, or the
    machine node it folded into. Where none stands, a node of its own, so
    what it says is never dropped for want of somewhere to say it."""

    if through:
        return _reached(nodes, through)
    node_id = derived_id(Kind.CONTROLLER, controller)
    if node_id not in nodes:
        node_id = machine_node(controller) or node_id
    return nodes.get(node_id) or TopologyNode(
        id=node_id, kind="controller", label=controller or "The controller", subtitle="Controller"
    )


def _reached(nodes: Mapping[str, TopologyNode], ref: str) -> TopologyNode:
    node_id = machine_node(ref) or derived_id(Kind.TARGET, ref)
    return nodes.get(node_id) or TopologyNode(id=node_id, kind="target", label=ref, subtitle="Machine")


def stands(nodes: dict[str, TopologyNode], controller: str, through: str = "") -> None:
    """Make sure the node ``placed`` picks stands, so a finding about it has a
    node to be read through."""

    node = placed(nodes, controller, through)
    nodes.setdefault(node.id, node)


def add_readers(nodes: dict[str, TopologyNode], rows: Iterable[type[ReadingRow]]) -> None:
    """The node each stored row of ``rows``, and each open refusal, is about,
    where none stands yet."""

    for row in rows:
        for snapshot in snapshots_of(row.KIND):
            for item in row.rows(snapshot):
                stands(nodes, snapshot.controller_id, item.through)
    for refusal in open_refusals():
        stands(nodes, refusal.controller_id)


def by_node[T](estate: FindingEstate, items: Iterable[tuple[str, str, T]]) -> tuple[tuple[TopologyNode, list[T]], ...]:
    """Each ``(controller, through, item)`` on the node ``placed`` puts it on,
    by node in the projection's order."""

    nodes = {node.id: node for node in estate.nodes()}
    found: dict[str, tuple[TopologyNode, list[T]]] = {}
    for controller, through, item in items:
        node = placed(nodes, controller, through)
        found.setdefault(node.id, (node, []))[1].append(item)
    order = {node_id: index for index, node_id in enumerate(nodes)}
    return tuple(found[node_id] for node_id in sorted(found, key=lambda node_id: order.get(node_id, len(order))))


def vault_nodes(estate: FindingEstate) -> frozenset[str]:
    """The node of each controller whose machine reads its credentials from a vault (``from_vault``)."""

    return frozenset(node.id for node, _ in by_node(estate, ((each, "", None) for each in from_vault())))


def refusals(estate: FindingEstate) -> tuple[tuple[TopologyNode, tuple[RefusedReport, ...]], ...]:
    """Each open refusal (``refused_reports``), by the node of the controller it refused."""

    found = by_node(estate, ((refusal.controller_id, "", refusal) for refusal in open_refusals()))
    return tuple((node, tuple(items)) for node, items in found)


@dataclass(frozen=True, slots=True)
class Read[R: ReadingRow]:
    """The rows of one kind about one node, and when the newest reading of them was taken."""

    node: TopologyNode
    rows: tuple[R, ...]

    @property
    def age(self) -> Freshness:
        newest = max((row.taken for row in self.rows if row.taken), default=None)
        return freshness(self.rows[0].KIND, newest)


def read[R: ReadingRow](estate: FindingEstate, row: type[R]) -> tuple[Read[R], ...]:
    """Each node the stored rows of ``row.KIND`` are about, in the projection's order."""

    found = by_node(
        estate,
        (
            (snapshot.controller_id, item.through, item)
            for snapshot in snapshots_of(row.KIND)
            for item in row.rows(snapshot)
        ),
    )
    return tuple(Read(node, tuple(items)) for node, items in found)


def fresh[R: ReadingRow](estate: FindingEstate, row: type[R]) -> Iterator[Read[R]]:
    """What ``read`` holds while its reading is young enough to judge."""

    for found in read(estate, row):
        if not found.age.stale:
            yield found


def stated[R: ReadingRow](estate: FindingEstate, row: type[R]) -> Iterator[tuple[TopologyNode, tuple[R, ...]]]:
    """Each node rows of one kind are about, with the rows, while its reading
    is young enough to judge."""

    for found in fresh(estate, row):
        yield found.node, found.rows


@dataclass(frozen=True, slots=True)
class OnEachMachine[R: ReadingRow]:
    """A detector that says one thing per machine about the rows of its reading
    it picks: one finding, with each picked row's evidence and steps in turn,
    and what a playbook that investigates it looks into where it picks one."""

    row: type[R]
    picked: Callable[[R], bool]
    claim: Callable[[tuple[R, ...]], str]
    gist: Callable[[tuple[R, ...]], str]
    evidence: Callable[[R], Iterable[tuple[str, str]]]
    fixes: Callable[[TopologyNode, R], Iterable[Advice]] = field(default=lambda _node, _row: ())
    look_into: Callable[[R], LookInto] | None = None
    # Which of its rule's levels its rows stand at, where the rule has several.
    crossed: Callable[[tuple[R, ...]], Level | None] = field(default=lambda _rows: None)
    # How its finding is settled where its rows say otherwise than its rule's remedy; None for the rule's.
    remedy: Callable[[tuple[R, ...]], Remedy | None] = field(default=lambda _rows: None)
    # When its rows settle on their own (``Finding.until``); None while they wait on someone.
    until: Callable[[tuple[R, ...]], datetime | None] = field(default=lambda _rows: None)

    def __call__(self, estate: FindingEstate) -> tuple[Finding, ...]:
        found = []
        for reading in fresh(estate, self.row):
            node = reading.node
            picked = tuple(row for row in reading.rows if self.picked(row))
            if not picked:
                continue
            found.append(
                Finding(
                    subject=node.id,
                    scope=self.row.KIND,
                    claim=self.claim(picked),
                    crossed=self.crossed(picked),
                    gist=self.gist(picked),
                    evidence=tuple(item for row in picked for item in self.evidence(row)),
                    steps=tuple(step for row in picked for step in self.fixes(node, row)),
                    observed_at=reading.age.observed_at,
                    reads=self.row.KIND,
                    look_into=self.look_into(picked[0]) if self.look_into and len(picked) == 1 else LookInto(),
                    remedy=self.remedy(picked),
                    until=self.until(picked),
                )
            )
        return tuple(found)


@dataclass(frozen=True, slots=True)
class OnEachConnection:
    """A detector that says one thing per connection whose reading stated
    ``fact`` of it (``ObservationSpec.facts``, ``topology_facts``): the fact
    was judged as it was read, so a rule on it only words the values."""

    fact: str
    # The label each value is a line of evidence under; "" where the fact says no more than its claim.
    shown_as: str = ""
    # What it says of a connection with these values, where its rule's ``claim`` does not.
    claim: Callable[[tuple[str, ...]], str] = field(default=lambda _values: "")
    gist: Callable[[tuple[str, ...]], str] = field(default=lambda _values: "")
    # A value as a person says it, where the reading states a machine's word for it.
    words: Mapping[str, str] = field(default_factory=dict)
    look_into: Callable[[FindingEstate, TopologyNode], LookInto] = field(default=lambda _estate, _node: LookInto())
    offers: Callable[[], tuple[Press, ...]] = tuple

    def __call__(self, estate: FindingEstate) -> tuple[Finding, ...]:
        stated = (
            (node, tuple(self.words.get(value, value) for value in dict.fromkeys(fact_values(node, self.fact))))
            for node in estate.nodes()
            if node.kind == "connection"
        )
        found = (
            Finding(
                subject=node.id,
                claim=self.claim(values),
                gist=self.gist(values),
                evidence=tuple((self.shown_as, value) for value in values if self.shown_as),
                look_into=self.look_into(estate, node),
                offers=self.offers(),
            )
            for node, values in stated
            if values
        )
        return tuple(sorted(found, key=lambda finding: finding.said))


@dataclass(frozen=True, slots=True)
class Unjudged:
    """A node's reading too old to judge: when it was taken and what it is
    said with, the refused report that kept it from being replaced included."""

    node: TopologyNode
    taken: datetime
    refusal: RefusedReport | None

    @property
    def gist(self) -> str:
        """When it was last read, and what refused it since, where something did."""

        return say(
            t"{LAST_READ} {when(self.taken)}"
            t"{t'; HQ refuses its reports: {Phrase(self.refusal.detail)}' if self.refusal else ''}."
        )

    @property
    def evidence(self) -> tuple[tuple[str, str], ...]:
        return (
            (LAST_READ, when(self.taken)),
            *((("Reason", self.refusal.detail),) if self.refusal else ()),
        )

    def finding(self, scope: str) -> Finding:
        """The reading as its rule's finding that it is not read. Reading again is offered unless
        HQ refuses the report, which another reading would not get past."""

        return Finding(
            subject=self.node.id,
            scope=scope,
            gist=self.gist,
            evidence=self.evidence,
            steps=() if self.refusal else (Press(READ_NOW_CAPABILITY),),
        )


def unjudged(estate: FindingEstate, row: type[ReadingRow]) -> Iterator[Unjudged]:
    """Each node whose reading of ``row.KIND`` is too old to judge."""

    refused = {node.id: held for node, held in refusals(estate)}
    for found in read(estate, row):
        if (age := found.age).stale and age.observed_at is not None:
            refusal = next((item for item in refused.get(found.node.id, ()) if item.action == READINGS_ACTION), None)
            yield Unjudged(found.node, age.observed_at, refusal)
