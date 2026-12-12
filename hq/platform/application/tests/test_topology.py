"""The topology HQ derives: its nodes, what carries what, and what each node measures."""

from django.test import TestCase

from hq.platform.core.testing import READER, connection, declare

from ..connections.reachable import ConnectionInstance, ConnectionLink, ConnectionSpec
from ..plugin_testing import offering
from ..security import Capability
from ..topology import derive_topology
from .sentinel import SentinelMixin


class DerivedTopologyTests(SentinelMixin, TestCase):
    def setUp(self):
        self.resource = declare(
            "example-zone", "cloudflare.zone", {"zone": "example.com", "connection_ref": "example-cloudflare"}
        )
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
        declare("example-host-device", "tailscale.device", {"name": "example-host"})
        places = {"example-npm": "npm", "example-ssh": "ssh", "example-vault": "onepassword"}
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
                {"kind": provider, "connection_ref": ref, "name": ref, "certificate_resource": "example-wildcard"},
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
