"""The topology HQ derives: its nodes, what carries what, and what each node measures."""

from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from hq.platform.application.inventory_testing import store
from hq.platform.application.report_testing import certificate_served
from hq.platform.core.testing import READER, connection, declare

from ..connections.reachable import ConnectionInstance, ConnectionLink, ConnectionSpec
from ..plugin_testing import offering
from ..security import Capability
from ..topology import derive_topology
from ..topology_facts import add_observed_facts
from ..topology_lenses import apply_trace
from ..topology_model import Topology, TopologyEdge, TopologyNode
from .sentinel import SentinelMixin


class DerivedTopologyTests(SentinelMixin, TestCase):
    def setUp(self):
        self.resource = declare("example-zone", "cloudflare.zone", {"zone": "example.com"})
        connection(
            "cloudflare_api",
            "example-cloudflare",
            endpoint="https://api.example.test/client/v4",
            reaches=["example.com"],
        )

    def test_dependency_label_cannot_impersonate_a_resource_key(self):
        spec = ConnectionSpec(
            "example.collision",
            "Collision check",
            "A synthetic connection with an ambiguous rendered label.",
            Capability.READ,
            lambda: (
                ConnectionInstance(
                    "one",
                    "One",
                    "example",
                    "good",
                    "Healthy",
                    dependencies=(ConnectionLink("example-zone", "https://example.test/elsewhere"),),
                    credential_model="none",
                ),
            ),
        )
        with offering(spec, alone=True):
            topology = derive_topology(principal=READER)

        holder = next(node.id for node in topology.nodes if "resource:example-zone" in {r.id for r in node.held})
        self.assertNotIn(
            ("connection:example.collision:one", holder, "used_by"),
            {(edge.source, edge.target, edge.kind) for edge in topology.edges},
        )


class OneNodePerThingTests(TestCase):
    def test_each_real_thing_is_one_node_holding_every_record_of_it(self):
        declare("example-host", "machine", {"name": "example-host", "addresses": ["192.0.2.10"]})
        declare("example-host-device", "tailscale.device", {"node_id": "example-host", "name": "example-host"})
        places = {"example-ssh": "ssh", "example-vault": "onepassword"}
        declare(
            "example-wildcard",
            "tls.certificate",
            {"certificate_name": "example", "domains": ["*.example.com"], "install_on": list(places)},
        )
        for ref, provider in places.items():
            connection(provider, ref)
            declare(
                f"{ref}-target",
                "tls.delivery_target",
                {
                    "kind": {"ssh": "caddy"}.get(provider, provider),
                    "connection_ref": ref,
                    "name": ref,
                    "certificate_resource": "example-wildcard",
                },
            )

        topology = derive_topology(principal=READER)

        nodes = {node.id: node for node in topology.nodes}
        self.assertNotIn("resource:example-host-device", nodes)
        held = {record.id: node.id for node in topology.nodes for record in node.held}
        self.assertEqual(held["resource:example-host"], "machine:example-host")
        self.assertEqual(held["resource:example-host-device"], "machine:example-host")
        self.assertEqual(
            {key for key, node in held.items() if node == "certificate:example-wildcard"},
            {"resource:example-wildcard", *(f"resource:{ref}-target" for ref in places)},
        )
        self.assertFalse({record for record, node in held.items() if node != record} & nodes.keys())
        installs = {edge.target for edge in topology.edges if edge.kind == "installs"}
        self.assertEqual(
            installs,
            {node.id for node in nodes.values() if node.kind == "connection" and node.connection_ref in places},
        )
        self.assertEqual(len(installs), len(places))
        # The install is the one edge between a certificate and each connection.
        between = {
            e.kind for e in topology.edges if {e.source, e.target} - installs == {"certificate:example-wildcard"}
        }
        self.assertEqual(between, {"installs"})


class PolicyVerdictTests(TestCase):
    def test_a_path_the_policy_admits_or_cannot_judge_is_not_said_to_be_denied(self):
        # HQ's machine, which took the reading, and an edge that admits it on 80 alone.
        store(
            "tailscale.device",
            {"name": "a-controller", "user": "someone@example.test", "addresses": ["100.64.0.1"], "self": True},
            {
                "name": "an-edge",
                "addresses": ["100.64.0.2"],
                "reach": [
                    {"port": 80, "who": ["someone@example.test"], "rules": []},
                    {"port": 443, "who": ["tag:admin"], "rules": []},
                ],
            },
        )
        for denied, where in (
            (True, {"endpoint": "100.64.0.2", "port": "443"}),
            (False, {"endpoint": "100.64.0.2", "port": "80"}),
            (False, {"endpoint": "100.64.0.2", "port": "8443"}),
            (False, {"endpoint": "100.64.0.2", "port": "https"}),
            (False, {"endpoint": "100.64.0.2"}),
            (False, {"endpoint": "192.0.2.9", "port": "443"}),
        ):
            with self.subTest(**where):
                status = certificate_served(unreachable=[{"domain": "app.example.com", **where}])
                resource = SimpleNamespace(
                    key="a-certificate", kind="tls.certificate", spec={}, status=status, conditions=[]
                )
                found = dict(add_observed_facts((resource,))["resource:a-certificate"])
                self.assertEqual(found["unreachable"], "app.example.com")
                self.assertEqual("path-denied" in found, denied)


class TopologyTraceTests(SimpleTestCase):
    def test_a_trace_follows_the_hops_asked_and_shows_only_the_links_it_took(self):
        def edge(source, target):
            return TopologyEdge(f"{source}-{target}", source, target, "runs_on", "Runs on")

        graph = Topology(
            nodes=tuple(
                TopologyNode(key, "resource", key.upper(), "Example", kind_key="example.record")
                for key in ("a", "b", "c", "d", "aside")
            ),
            edges=(edge("a", "b"), edge("b", "c"), edge("c", "d"), edge("aside", "a"), edge("aside", "b")),
        )
        for direction, depth, followed, taken in (
            # Not a number follows two hops, and one below one follows one.
            ("outbound", "many", {"a": 0, "b": 1, "c": 2}, {"a-b", "b-c"}),
            ("outbound", 0, {"a": 0, "b": 1}, {"a-b"}),
            # The link between two neighbors is none the trace took.
            ("both", 1, {"a": 0, "b": 1, "aside": 1}, {"a-b", "aside-a"}),
        ):
            with self.subTest(direction=direction, depth=depth):
                traced, trace = apply_trace(graph, "a", direction=direction, depth=depth)
                self.assertEqual(dict(trace.hops), followed)
                self.assertEqual({found.id for found in traced.edges}, taken)
