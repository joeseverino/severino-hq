"""The topology map's example: a graph of every lane the map draws."""

from datetime import timedelta
from typing import Any

from hq.platform.core.template_parts import Example
lazy from hq.domains.control_plane.models import Applied
lazy from hq.domains.control_plane.topology_views import TopologyView
lazy from hq.platform.application.entity_links import EntityLink
lazy from hq.platform.application.topology_lenses import apply_trace
lazy from hq.platform.application.topology_model import Topology, TopologyEdge, TopologyNode, TopologyRecord
lazy from hq.platform.core.included_parts import TOPOLOGY_MAP as PARTS_MAP
lazy from hq.platform.core.part_examples.moment import DRAWN_AT


def _graph() -> Topology:
    # Every lane the map draws, a card in each standing and one whose name is
    # long enough to wrap, a lane of context nothing links to, and edges of
    # every shape a node's panel states: a verb alone, one with its reading's
    # detail and age, and one carrying the records its reading names.
    read = (DRAWN_AT - timedelta(minutes=40)).isoformat()
    nodes = (
        TopologyNode("controller:example", "controller", "example-controller", "Controller", status="good"),
        TopologyNode(
            "machine:example-host-01",
            "machine",
            "example-host-01",
            "Machine",
            status="good",
            status_label="Online",
            detail="An example line on why it stands as it does.",
            url="/example/machines/example-host-01/",
            observed_at=read,
            # Two records of one machine, agreeing on their settings, said
            # once, and the second read only and unchecked, said under it.
            records=(
                TopologyRecord(
                    "resource:example-host-01-declared",
                    "resource",
                    "example-host-01",
                    "Example machine",
                    kind_key="adguard.rewrite",
                    status="good",
                    status_label="Matches live",
                    applied=Applied.CHECKED,
                ),
                TopologyRecord(
                    "resource:example-host-01-device",
                    "resource",
                    "example-host-01",
                    "Example device",
                    kind_key="tailscale.device",
                    status="good",
                    status_label="Online",
                    managed=False,
                    applied=Applied.CHECKED,
                    unconfirmed_fields=("hostname",),
                ),
            ),
        ),
        TopologyNode(
            "machine:example-host-02",
            "machine",
            "example-host-02",
            "Machine",
            status="attention",
            status_label="Out of date",
            url="/example/machines/example-host-02/",
        ),
        TopologyNode(
            "service:app.example.com",
            "service",
            "app.example.com",
            "Service",
            status="serious",
            url="/example/services/app.example.com/",
            pageviews=1200,
            visits=310,
        ),
        TopologyNode(
            "service:example-service-with-a-long-hostname.example.com",
            "service",
            "example-service-with-a-long-hostname.example.com",
            "Service",
            url="/example/services/long/",
        ),
        TopologyNode("zone:example.com", "zone", "example.com", "Domain", url="/example/domains/example.com/"),
        TopologyNode(
            "resource:example-record",
            "resource",
            "example-record",
            "Example record",
            kind_key="adguard.rewrite",
            summary="192.0.2.10",
            url="/example/records/example-record/",
            managed=False,
            applied=Applied.BEHIND,
            unconfirmed_fields=("answer", "ttl"),
        ),
        TopologyNode("dependency:example-upstream", "dependency", "example-upstream", "Not in HQ"),
    )
    edges = (
        TopologyEdge("e1", "service:app.example.com", "machine:example-host-01", "runs_on", "Runs on", status="good"),
        TopologyEdge(
            "e2",
            "service:example-service-with-a-long-hostname.example.com",
            "machine:example-host-01",
            "runs_on",
            "Runs on",
        ),
        TopologyEdge("e3", "zone:example.com", "service:app.example.com", "contains", "Names"),
        TopologyEdge(
            "e4",
            "machine:example-host-02",
            "machine:example-host-01",
            "talks_to",
            "Shares a network with",
            status="attention",
            detail="Through an example tunnel",
            observed_at=read,
        ),
        TopologyEdge(
            "e5",
            "machine:example-host-01",
            "resource:example-record",
            "reading",
            "Answers for",
            observed_at=read,
            entities=(
                EntityLink("192.0.2.10", "/example/addresses/192.0.2.10/", kind_label="Address"),
                EntityLink("app.example.com", "/example/services/app.example.com/", kind_label="Service"),
            ),
        ),
        TopologyEdge("e6", "controller:example", "machine:example-host-01", "reaches", "Reads"),
    )
    return Topology(nodes=nodes, edges=edges)


def topology_map(focus: str = "") -> dict[str, Any]:
    """The map's page context for the example graph, traced from ``focus``."""

    topology, trace = apply_trace(_graph(), focus)
    return TopologyView.drawn(topology, trace=trace)


# The whole map, its quiet lane and unlinked card left out until asked, with
# nothing selected.
TOPOLOGY_MAP: Example = Example(context=topology_map)


def _one_lane() -> dict[str, Any]:
    # A map that holds one lane, as a new estate's does: its cards across the
    # lane's columns under its one heading.
    nodes = tuple(
        TopologyNode(f"machine:example-host-0{number}", "machine", f"example-host-0{number}", "Machine")
        for number in range(1, 4)
    )
    edges = (
        TopologyEdge("e1", "machine:example-host-01", "machine:example-host-02", "talks_to", "Shares a network with"),
        TopologyEdge("e2", "machine:example-host-02", "machine:example-host-03", "talks_to", "Shares a network with"),
    )
    return TopologyView.drawn(Topology(nodes=nodes, edges=edges))


TOPOLOGY_MAP_STATES: dict[str, Example] = {
    "one-lane": Example("{% include drawing %}", context=lambda: {**_one_lane(), "drawing": PARTS_MAP.partial})
}
