"""The topology workspace and the drill-in for one node."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, override

from django.core.exceptions import ImproperlyConfigured
from django.http import Http404
from django.views.generic import TemplateView

from hq.platform.application.action_links import Press, topology_url
from hq.platform.application.domains import HOST_TRAFFIC_DAYS
from hq.platform.application.drawings import LegendKey
from hq.platform.application.entity_links import NODE_KINDS, node_link
from hq.platform.application.labels import Listed, capfirst, dotted, lower_first, restates
from hq.platform.application.moments import moment, the_last
from hq.platform.application.page_body import Choice, Section, Switch
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.references import Kind
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.status_pill import tone_class
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Piece, Row, Said, codes, facts
from hq.platform.application.tone import Tally, Tone
from hq.platform.application.topology import derive_topology
from hq.platform.application.topology_lenses import (
    QUIET_KINDS,
    apply_lens,
    apply_trace,
    kept_on_the_map,
    lens_for,
    topology_lenses,
)
from hq.platform.application.topology_model import (
    NODE_KIND_ORDER,
    RELATIONS,
    Topology,
    TopologyRecord,
    TopologyTrace,
    edge_state,
    observable,
    relation_rank,
)
from hq.platform.application.ui import counted
from hq.platform.application.url_query import with_query

from .providers import PROVIDERS

# What a lane of the map is called, and what one card in it is counted as,
# where the node kind registry's words are not what the map says.
_LANE_NOUNS: dict[str, tuple[str, str, str]] = {
    "ability": ("What HQ can read", "thing HQ can read", "things HQ can read"),
    "dependency": ("Not in HQ", "thing not in HQ", "things not in HQ"),
}

# A lane is one declared kind, so every card stands under the heading of what
# it is: each node kind's, and in place of "record" a record's own kind, or
# the kind of thing a record of it stands for (a tailnet device is a machine,
# whether or not HQ's machines name it). A kind with no lane, or two lanes
# under one heading, fail here, as the module loads.
_RECORD_LANES: dict[str, str] = {
    kind: spec.stands_for("", {})[0] if spec.stands_for else Kind.RESOURCE.of(kind) for kind, spec in PROVIDERS.items()
}
_LANES: dict[str, tuple[str, str, str]] = {
    **{
        kind: _LANE_NOUNS.get(kind)
        or (capfirst(NODE_KINDS[kind].plural), NODE_KINDS[kind].noun, NODE_KINDS[kind].plural)
        for kind in NODE_KIND_ORDER
        if kind != Kind.RESOURCE
    },
    **{
        Kind.RESOURCE.of(kind): (capfirst(spec.many), lower_first(spec.label), lower_first(spec.many))
        for kind, spec in PROVIDERS.items()
        if not spec.stands_for
    },
}
if repeated := [heading for heading, count in Counter(nouns[0] for nouns in _LANES.values()).items() if count > 1]:
    raise ImproperlyConfigured(f"Map lanes share a heading: {', '.join(repeated)}. Name each kind apart.")


# How one record of a node stands, each said only where it says something.
_STANDING = (
    Field[TopologyRecord](
        "Changes", lambda r: None if r.managed else Cell("Read only", lines=(Cell("HQ does not change it"),))
    ),
    Field[TopologyRecord]("Settings", lambda r: r.applied),
    Field[TopologyRecord]("HQ could not check", lambda r: codes(r.unconfirmed_fields)),
)


def said_once(records: tuple[TopologyRecord, ...]) -> tuple[tuple[Fact, ...], tuple[tuple[Fact, ...], ...]]:
    """What every record of a thing agrees on, said once for the thing, and
    what each says apart from that, said under its own name."""

    each = [facts(record, *_STANDING) for record in records]
    agreed = {at for at, said in enumerate(zip(*each, strict=True)) if all(fact == said[0] for fact in said)}
    apart = (tuple(fact for at, fact in enumerate(said) if at not in agreed) for said in each)
    return tuple(each[0][at] for at in sorted(agreed)), tuple(apart)


def lane_of(node) -> str:
    """The lane a node's card stands in."""

    return _RECORD_LANES[node.kind_key] if node.kind == Kind.RESOURCE else node.kind


# The view that draws every card, the main lanes' context too; and each view
# the map's select offers, by the value it sends as `lens`.
EVERYTHING = "everything"


def _views() -> tuple[tuple[str, str], ...]:
    return (("", "Main lanes"), (EVERYTHING, "Everything"), *((lens.name, lens.label) for lens in topology_lenses()))


# The ways to follow links from one card, by the direction in the URL.
_TRACE_DIRECTIONS = (
    ("inbound", "Dependents"),
    ("outbound", "Dependencies"),
    ("both", "Both"),
)


def _lane(kind: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """One lane of the map, named by its heading."""

    return {"kind": kind, "label": _LANES[kind][0], "items": items}


@dataclass(frozen=True, slots=True)
class _Lanes:
    """The map's cards by lane, what was held back by lane, and the focused one."""

    groups: tuple[dict[str, Any], ...]
    shown: int
    left_out: int
    # Each lane's held-back cards, counted in its nouns: a quiet lane whole,
    # and in any other only the cards nothing links to.
    held: tuple[str, ...]
    # The focused node's body, drawn once in the panel below the lanes rather
    # than inside its card.
    detail: dict[str, Any] | None

    @classmethod
    def of(cls, items: list[dict[str, Any]], *, everything: bool, focus: str) -> _Lanes:
        drawn: list[dict[str, Any]] = []
        held: Counter[str] = Counter()
        for item in items:
            if everything or kept_on_the_map(item["node"].kind, item["degree"]):
                drawn.append(item)
            else:
                held[item["lane"]] += 1
        by_lane: dict[str, list[dict[str, Any]]] = {}
        for item in sorted(drawn, key=lambda item: (NODE_KIND_ORDER[item["node"].kind], _LANES[item["lane"]][0])):
            by_lane.setdefault(item["lane"], []).append(item)
        return cls(
            groups=tuple(_lane(lane, cards) for lane, cards in by_lane.items()),
            shown=len(drawn),
            left_out=held.total(),
            held=tuple(_held(kind, count) for kind, count in held.items()),
            detail=next((item for item in drawn if focus and item["node"].id == focus), None),
        )


@dataclass(frozen=True, slots=True)
class _Legend:
    """What each card's edge color says, for ``partials/_chart_legend.html``:
    a key for each tone the drawn cards stand in, most severe first, in the
    words that tone is said in everywhere."""

    legend_keys: tuple[LegendKey, ...]

    @classmethod
    def of(cls, groups: tuple[dict[str, Any], ...]) -> _Legend:
        tally = Tally(item["node"].status for group in groups for item in group["items"])
        return cls(
            tuple(
                LegendKey(mark=f"swatch-key {tone_class(tone)}", label=Tone(tone).urgency.label) for tone in tally.tones
            )
        )


def _held(lane: str, count: int) -> str:
    """A lane's held-back cards, counted: a quiet lane's every card, another's
    unlinked ones."""

    _, noun, plural = _LANES[lane]
    if lane in QUIET_KINDS:
        return counted(count, noun, plural)
    return counted(count, f"{noun} with no links", f"{plural} with no links")


def _reset_url(lens_name: str) -> str:
    """The map with no trace, keeping the view it was seen through."""

    return with_query(reverse("control_plane:topology"), {"lens": lens_name} if lens_name else None, fragment="map")


def _focus(topology: Topology, trace: TopologyTrace) -> str:
    """What a trace follows, by its name."""

    return next((node_link(node).label for node in topology.nodes if node.id == trace.focus), trace.focus)


def _links(topology: Topology) -> DataTable:
    by_id = {node.id: node for node in topology.nodes}
    return DataTable(
        "Links shown",
        (
            Field("From", kind="identifier"),
            Field("Link", drop=3),
            Field("To", kind="identifier", drop=2),
            Field("State", kind="status"),
        ),
        tuple(_link_row(edge, by_id[edge.source], by_id[edge.target]) for edge in topology.edges),
        region={"pane": True},
    )


class TopologyView(PageMixin, TemplateView):
    """The live, actionable graph derived by the application layer."""

    page_title = "Map"

    @override
    def get_page_actions(self):
        return (
            PageAction.of(Press("infrastructure.resource.create"), primary=True),
            PageAction("All records", reverse("control_plane:list")),
            PageAction("Connections", reverse("control_plane:connections")),
        )

    @override
    def body(self):
        asked = self.request.GET
        view = asked.get("lens", "").strip()
        active_lens = lens_for(view)
        topology = derive_topology(principal=web_principal(self.request.user))
        if active_lens is not None:
            topology = apply_lens(topology, active_lens)
        topology, trace = apply_trace(
            topology,
            asked.get("focus", "").strip(),
            direction=asked.get("direction", "both").strip(),
            # One step, the links a card selected on the page shows.
            depth=asked.get("depth", "1").strip(),
        )
        drawn = self.drawn(topology, active_lens=active_lens, trace=trace, everything=view == EVERYTHING)
        return (
            Cell(active_lens.summary, muted=True) if active_lens else None,
            self._trace(topology, trace, drawn["topology_view"]) if trace else None,
            Piece(Partial.TOPOLOGY_MAP, drawn, "Map"),
            # The ledger restates every edge the node bodies already state
            # from both ends, so it is drawn for a bounded trace only.
            Section("Links shown", _links(topology), id="topology-relations") if trace else None,
        )

    @classmethod
    def drawn(
        cls, topology, *, active_lens=None, trace: TopologyTrace | None = None, everything: bool = False
    ) -> dict[str, Any]:
        """What the page draws of a topology already narrowed by its view and
        its trace, which the component catalog draws the map from too."""

        view = active_lens.name if active_lens else EVERYTHING if everything else ""
        # The main lanes hold the quiet lanes and unlinked cards back until
        # asked. A lens or a trace is already a question, and shows its answer.
        lanes = _Lanes.of(
            cls.node_items(topology, view, trace),
            everything=bool(active_lens or trace or everything),
            focus=trace.focus if trace else "",
        )
        return {
            "topology_groups": lanes.groups,
            # The map's kind filter: a toggle for each lane, every one shown.
            "topology_kinds": tuple(
                {"value": group["kind"], "label": group["label"], "checked": True} for group in lanes.groups
            ),
            "topology_detail": lanes.detail,
            "topology_legend": _Legend.of(lanes.groups),
            # The cards drawn, out of every card the view holds, those held
            # back too, and what is held back.
            "topology_shown": lanes.shown,
            "topology_total": lanes.left_out + lanes.shown,
            "topology_held": lanes.held,
            "topology_more": with_query(reverse("control_plane:topology"), {"lens": EVERYTHING}, fragment="map"),
            "topology_views": _views(),
            "topology_view": view,
            "active_lens": active_lens,
            "focus_node": trace.focus if trace else "",
            "topology_trace_focus": _focus(topology, trace) if trace else "",
        }

    @classmethod
    def _trace(cls, topology: Topology, trace: TopologyTrace, lens_name: str) -> Section:
        """What a trace shows, and the switches that follow it another way or
        to another depth; every link from a trace lands here."""

        said = dotted(dict(_TRACE_DIRECTIONS).get(trace.direction, ""), counted(trace.depth, "step"))
        return Section(
            f"Showing {_focus(topology, trace)}",
            (
                Switch(
                    "Direction",
                    tuple(
                        Choice(
                            label, cls._trace_url(trace.focus, name, lens_name, trace.depth), name == trace.direction
                        )
                        for name, label in _TRACE_DIRECTIONS
                    ),
                ),
                Switch(
                    "Steps",
                    tuple(
                        Choice(
                            counted(depth, "step"),
                            cls._trace_url(trace.focus, trace.direction, lens_name, depth),
                            depth == trace.depth,
                        )
                        for depth in range(1, 6)
                    ),
                ),
            ),
            id="trace",
            aside=said,
            presses=(PageAction("Clear", _reset_url(lens_name)),),
        )

    @classmethod
    def node_items(
        cls,
        topology,
        lens_name: str = "",
        trace=None,
        *,
        only: str = "",
    ) -> list[dict[str, Any]]:
        """What the page states about each node, in projection order.

        ``only`` narrows to one node: its relations still come from every edge,
        so a node body fetched on its own says exactly what the page would.
        """

        by_id = {node.id: node for node in topology.nodes}
        hops = dict(trace.hops) if trace else {}
        neighbors: dict[str, set[str]] = {node.id: set() for node in topology.nodes}
        # Collapsing an edge to an undirected neighbor set answers "is this
        # related" and throws away "how" and which end depends on which, the
        # only part an operator is actually reading. Both ends get a row, so a
        # node states its relationships from where it stands.
        relations: dict[str, list[dict[str, Any]]] = {node.id: [] for node in topology.nodes}
        for edge in topology.edges:
            if edge.source not in neighbors or edge.target not in neighbors:
                continue
            neighbors[edge.source].add(edge.target)
            neighbors[edge.target].add(edge.source)
            evidence = {
                "detail": "" if edge.entities else edge.detail,
                "entities": edge.entities,
                "observed_age": cls._observed_age(edge.observed_at),
                "observed_at": edge.observed_at,
                "state": edge_state(edge),
            }
            relation = RELATIONS.get(edge.kind)
            relations[edge.source].append(
                {
                    "direction": _toward(edge, edge.target),
                    "rank": relation_rank(edge),
                    "label": edge.label,
                    "other": by_id[edge.target],
                    "other_link": node_link(by_id[edge.target]),
                    "url": cls._focus_link(edge.target, lens_name),
                    **evidence,
                }
            )
            relations[edge.target].append(
                {
                    "direction": _toward(edge, edge.source),
                    "rank": relation_rank(edge),
                    # Said from where this node stands: a machine "Serves" a
                    # service that "Runs on" it.
                    "label": relation.inverse if relation and relation.phrase else edge.label,
                    "other": by_id[edge.source],
                    "other_link": node_link(by_id[edge.source]),
                    "url": cls._focus_link(edge.source, lens_name),
                    **evidence,
                }
            )
        items = []
        for node in topology.nodes:
            if only and node.id != only:
                continue
            rows = sorted(
                relations[node.id],
                key=lambda row: (
                    ("in", "out", "").index(row["direction"]),
                    row["rank"],
                    row["label"],
                    row["other"].label.casefold(),
                ),
            )
            link = node_link(node)
            lane = lane_of(node)
            standing, apart = said_once(node.held)
            items.append(
                {
                    "node": node,
                    "link": link,
                    "lane": lane,
                    # A subtitle that repeats the name, or the kind its lane's
                    # heading names, says nothing under it.
                    "subtitle": (
                        ""
                        if any(restates(node.subtitle, said) for said in (str(link.label), _LANES[lane][1]))
                        else node.subtitle
                    ),
                    "neighbors": " ".join(sorted(neighbors[node.id])),
                    "degree": len(rows),
                    "relations": rows,
                    "facts": (_traffic(node), *standing, _reading(node)),
                    # What each other record of it says apart, under its name.
                    "records": tuple(
                        {"heading": _record_named(record), "facts": own}
                        for record, own in zip(node.held, apart, strict=True)
                        if record.id != node.id
                    ),
                    "hop": hops.get(node.id),
                    "focus_url": cls._focus_link(node.id, lens_name),
                    "body_url": (
                        with_query(
                            reverse("control_plane:topology_node"),
                            {"node": node.id, **({"lens": lens_name} if lens_name else {})},
                        )
                    ),
                    "inbound_url": cls._trace_url(node.id, "inbound", lens_name),
                    "outbound_url": cls._trace_url(node.id, "outbound", lens_name),
                }
            )
        return items

    @staticmethod
    def _observed_age(observed_at: str) -> datetime | None:
        """The observation instant as a datetime, so a template can age it.

        A node carries the instant as ISO 8601 text because the projection is
        serialized to JSON as often as it is rendered, and `timesince` needs
        the object back. Unparsable text ages to nothing rather than raising:
        the reading is a fact about the world, not an invariant of ours.
        """

        return moment(observed_at, naive="keep")

    @staticmethod
    def _focus_link(node_id: str, lens: str = "") -> str:
        """Focus one node, keeping the active lens and letting depth default."""

        return topology_url(node_id, lens=lens)

    @staticmethod
    def _trace_url(focus: str, direction: str, lens: str = "", depth: int = 3) -> str:
        return topology_url(focus, direction=direction, depth=depth, lens=lens)


class TopologyNodeView(TemplateView):
    """One node's body, for the page to fetch when the node is opened.

    The page draws every node's summary and leaves the bodies to this, so
    its weight follows how many nodes there are rather than how much each
    one says.
    """

    template_name = "control_plane/_topology_node_body.html"

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        topology = derive_topology(principal=web_principal(self.request.user))
        active_lens = lens_for(self.request.GET.get("lens", "").strip())
        if active_lens is not None:
            topology = apply_lens(topology, active_lens)
        items = TopologyView.node_items(
            topology,
            active_lens.name if active_lens else "",
            only=self.request.GET.get("node", "").strip(),
        )
        if not items:
            raise Http404("No such node.")
        context.update(item=items[0])
        return context


def _toward(edge, other: str) -> str:
    """How ``edge`` stands to its ``other`` end: "in" from one that depends on
    this end, "out" to one this end depends on, "" where neither does."""

    return {"": "", other: "in"}.get(edge.dependent, "out")


def _traffic(node) -> Fact:
    if node.pageviews is None:
        return Fact("Traffic")
    views, visits = counted(node.pageviews, "pageview"), counted(node.visits, "visit")
    return Fact("Traffic", f"{views} from {visits}", f"in {the_last(timedelta(days=HOST_TRAFFIC_DAYS))}")


def _reading(node) -> Fact:
    """When it was last read, and by what."""

    if not observable(node):
        return Fact("Reading", "None", "HQ does not read this")
    by = f"Reported by the controller on {node.controller_id}" if node.controller_id else ()
    return Fact("Reading", Cell.reading(at=moment(node.observed_at, naive="keep")), by)


def _record_named(record) -> Said:
    """A record of a node by its name, its kind and how it stands."""

    link = node_link(record)
    state = Cell.toned(record.status_label, record.status) if record.status_label else None
    return Listed(link, Cell(link.kind_label, muted=True), state, join="spaced")


def _link_row(edge, source, target) -> Row:
    """One link a trace shows, from one end to the other, which the map finds by its ends."""

    return Row(
        (_end(source), Cell(edge.label), _end(target), Cell.state(state) if (state := edge_state(edge)) else Cell()),
        data={"topology-edge": f"{edge.source} {edge.target}"},
    )


def _end(node) -> Cell:
    """A link's end by its entity, with what kind of thing it is beneath."""

    link = node_link(node)
    return replace(Cell.of(link), lines=(Cell(link.kind_label, muted=True),))
