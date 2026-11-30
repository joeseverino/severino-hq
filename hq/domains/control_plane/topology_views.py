"""The topology workspace and the drill-in for one node."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, override

from django.http import Http404
from django.views.generic import TemplateView

from hq.platform.application.action_links import topology_url
from hq.platform.application.domains import HOST_TRAFFIC_DAYS
from hq.platform.application.entity_links import NODE_KINDS, node_link
from hq.platform.application.moments import moment
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import Cell, DataTable, Row, TableColumn
from hq.platform.application.tone import Tone
from hq.platform.application.topology import derive_topology
from hq.platform.application.topology_lenses import (
    QUIET_KINDS,
    apply_lens,
    apply_trace,
    kept_on_the_map,
    lens_for,
    topology_lenses,
)
from hq.platform.application.topology_model import RELATIONS, TopologyTrace, observable, relation_rank
from hq.platform.application.ui import counted
from hq.platform.application.url_query import with_query

# What a lane of the map is called, and what one card in it is counted as. A
# node kind with no entry here takes its noun from the node kind registry.
_LANE_NOUNS: dict[str, tuple[str, str, str]] = {
    "ability": ("What HQ can read", "thing HQ can read", "things HQ can read"),
    "resource": ("Records", "record", "records"),
    "registry": ("Lookups", "lookup", "lookups"),
    "target": ("Accounts and items", "account or item", "accounts and items"),
    "dependency": ("Not in HQ", "thing not in HQ", "things not in HQ"),
}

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


def _lane_nouns(kind: str) -> tuple[str, str, str]:
    """A lane's heading, and the singular and plural its cards are counted in."""

    if kind in _LANE_NOUNS:
        return _LANE_NOUNS[kind]
    known = NODE_KINDS[kind]
    return known.plural.capitalize(), known.noun, known.plural


def _lane(kind: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """One lane of the map, named by its heading."""

    heading, _noun, _plural = _lane_nouns(kind)
    return {"kind": kind, "label": heading, "items": items}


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
                held[item["node"].kind] += 1
        by_kind: dict[str, list[dict[str, Any]]] = {}
        for item in drawn:
            by_kind.setdefault(item["node"].kind, []).append(item)
        return cls(
            groups=tuple(_lane(kind, cards) for kind, cards in by_kind.items()),
            shown=len(drawn),
            left_out=held.total(),
            held=tuple(_held(kind, count) for kind, count in held.items()),
            detail=next((item for item in drawn if focus and item["node"].id == focus), None),
        )


def _held(kind: str, count: int) -> str:
    """A lane's held-back cards, counted: a quiet lane's every card, another's
    unlinked ones."""

    _, noun, plural = _lane_nouns(kind)
    if kind in QUIET_KINDS:
        return counted(count, noun, plural)
    return counted(count, f"{noun} with no links", f"{plural} with no links")


def _reset_url(lens_name: str) -> str:
    """The map with no trace, keeping the view it was seen through."""

    return with_query(reverse("control_plane:topology"), {"lens": lens_name} if lens_name else None, fragment="map")


class TopologyView(PageMixin, TemplateView):
    """The live, actionable graph derived by the application layer."""

    template_name = "control_plane/topology.html"
    page_title = "Map"

    @override
    def get_page_actions(self):
        return (
            PageAction.command("infrastructure.resource.create", primary=True),
            PageAction("All records", reverse("control_plane:list")),
            PageAction("Connections", reverse("control_plane:connections")),
        )

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        asked = self.request.GET
        view = asked.get("lens", "").strip()
        active_lens = lens_for(view)
        topology = derive_topology(principal=web_principal(self.request.user), request=self.request)
        if active_lens is not None:
            topology = apply_lens(topology, active_lens)
        topology, trace = apply_trace(
            topology,
            asked.get("focus", "").strip(),
            direction=asked.get("direction", "both").strip(),
            depth=asked.get("depth", "2").strip(),
        )
        context.update(
            topology=topology,
            **self.drawn(topology, active_lens=active_lens, trace=trace, everything=view == EVERYTHING),
        )
        return context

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
        return dict(
            topology_groups=lanes.groups,
            # The map's kind filter: a toggle for each lane, every one shown.
            topology_kinds=tuple(
                {"value": group["kind"], "label": group["label"], "checked": True} for group in lanes.groups
            ),
            # Passed rather than written into the template: the window is one
            # number, and a page that restates it drifts from the query that
            # produced the figures the moment either changes.
            traffic_window_days=HOST_TRAFFIC_DAYS,
            topology_detail=lanes.detail,
            # The cards drawn, out of every card the view holds, those held
            # back too, and what is held back.
            topology_shown=lanes.shown,
            topology_total=lanes.left_out + lanes.shown,
            topology_held=lanes.held,
            topology_more=with_query(reverse("control_plane:topology"), {"lens": EVERYTHING}, fragment="map"),
            topology_views=_views(),
            topology_view=view,
            active_lens=active_lens,
            trace_reset_url=_reset_url(view),
            **cls._trace_context(topology, trace, view),
        )

    @classmethod
    def _trace_context(cls, topology, trace: TopologyTrace | None, lens_name: str) -> dict[str, Any]:
        """What the page says about a trace: its ledger, its focus, and the
        links that follow it another way or to another depth."""

        if trace is None:
            return {
                "topology_trace": None,
                "topology_links": None,
                "focus_node": "",
                "topology_trace_focus": None,
                "topology_trace_label": "",
                "trace_direction_links": (),
                "trace_depth_links": (),
            }
        by_id = {node.id: node for node in topology.nodes}
        return {
            "topology_trace": trace,
            # The ledger restates every edge the node bodies already state
            # from both ends, so it is drawn for a bounded trace only.
            "topology_links": DataTable(
                "Links shown",
                (
                    TableColumn("From", kind="identifier"),
                    TableColumn("Link", drop=3),
                    TableColumn("To", kind="identifier", drop=2),
                    TableColumn("State", kind="status"),
                ),
                tuple(_link_row(edge, by_id[edge.source], by_id[edge.target]) for edge in topology.edges),
                region={"pane": True},
            ),
            "focus_node": trace.focus,
            "topology_trace_focus": node_link(by_id[trace.focus]) if trace.focus in by_id else None,
            "topology_trace_label": dict(_TRACE_DIRECTIONS).get(trace.direction, ""),
            "trace_direction_links": tuple(
                {
                    "label": label,
                    "url": cls._trace_url(trace.focus, name, lens_name, trace.depth),
                    "current": name == trace.direction,
                }
                for name, label in _TRACE_DIRECTIONS
            ),
            "trace_depth_links": tuple(
                {
                    "depth": depth,
                    "url": cls._trace_url(trace.focus, trace.direction, lens_name, depth),
                    "current": depth == trace.depth,
                }
                for depth in range(1, 6)
            ),
        }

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
        # An edge is a verb with a direction. Collapsing it to an undirected
        # neighbor set answers "is this related" and throws away "how" and
        # "which way", which is the only part an operator is actually reading.
        # Both ends get a row so a node can state its relationships from where
        # it stands, without the reader re-deriving the arrow.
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
            }
            relation = RELATIONS.get(edge.kind)
            relations[edge.source].append(
                {
                    "direction": "out",
                    "rank": relation_rank(edge),
                    "label": edge.label,
                    "other": by_id[edge.target],
                    "other_link": node_link(by_id[edge.target]),
                    "status": edge.status,
                    "url": cls._focus_link(edge.target, lens_name),
                    **evidence,
                }
            )
            relations[edge.target].append(
                {
                    "direction": "in",
                    "rank": relation_rank(edge),
                    # Said from where this node stands: a machine "Serves" a
                    # service that "Runs on" it.
                    "label": relation.inverse if relation and relation.phrase else edge.label,
                    "other": by_id[edge.source],
                    "other_link": node_link(by_id[edge.source]),
                    "status": edge.status,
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
                    row["direction"],
                    row["rank"],
                    row["label"],
                    row["other"].label.casefold(),
                ),
            )
            link = node_link(node)
            items.append(
                {
                    "node": node,
                    "link": link,
                    # A subtitle that repeats the name says nothing under it.
                    "subtitle": "" if node.subtitle.casefold() == str(link.label).casefold() else node.subtitle,
                    "neighbors": " ".join(sorted(neighbors[node.id])),
                    "degree": len(rows),
                    "relations": rows,
                    "observed_age": cls._observed_age(node.observed_at),
                    "observable": observable(node),
                    # Each record HQ keeps of it, the node itself where it is one.
                    "records": tuple({"node": record, "link": node_link(record)} for record in node.held),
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
        topology = derive_topology(principal=web_principal(self.request.user), request=self.request)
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
        context.update(item=items[0], traffic_window_days=HOST_TRAFFIC_DAYS)
        return context


def _link_row(edge, source, target) -> Row:
    """One link a trace shows, from one end to the other, which the map finds by its ends."""

    return Row(
        (_end(source), Cell(edge.label), _end(target), Cell.state(Tone(edge.status).urgency)),
        data={"topology-edge": f"{edge.source} {edge.target}"},
    )


def _end(node) -> Cell:
    """A link's end by its entity, with what kind of thing it is beneath."""

    link = node_link(node)
    return replace(Cell.of(link), lines=(Cell(link.kind_label, muted=True),))
