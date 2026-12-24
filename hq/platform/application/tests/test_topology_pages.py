"""The topology pages: the whole map, one node in focus, its actions and its lenses."""

from datetime import datetime, timedelta

from django.db import connection as database_connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.r2 import BACKUP_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.derivation_testing import uncached
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import READER, connection, declare, operator

from ..connections.catalog import CONTROLLER_CONNECTIONS
from ..connections.reachable import ConnectionAbility, ConnectionInstance, ConnectionSpec
from ..plugin_testing import offering
from ..references import Kind
from ..security import Capability
from ..topology import derive_topology, topology as serialized_topology
from ..topology_lenses import apply_lens, lens_for, topology_lenses
from ..topology_model import observable
from .host_only import host_only
from .topology_principals import MANAGE


class TopologyPageTests(TestCase):
    def setUp(self):
        self.user = operator(self.client)
        declare("internal-name", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})

    def test_only_a_node_the_projection_holds_is_opened_or_focused(self):
        self.assertEqual(self.body("resource:not-declared").status_code, 404)
        self.assertEqual(self.page(focus="not-a-node").context["focus_node"], "")

    def page(self, **params):
        with host_only():
            return self.client.get(reverse("control_plane:topology"), params)

    def body(self, node_id):
        with host_only():
            return self.client.get(reverse("control_plane:topology_node"), {"node": node_id})

    def test_a_node_states_each_edge_from_where_it_stands(self):
        """Which end depends on which is the half of an edge a neighbor list throws away."""

        response = self.page(lens="everything")

        ability_id = "ability:infrastructure.controllers:adguard.rewrite"
        relations = {
            item["node"].id: item["relations"]
            for group in response.context["topology_groups"]
            for item in group["items"]
        }
        self.assertEqual(
            [(row["direction"], row["other"].id) for row in relations["resource:internal-name"]],
            [("in", "service:app.example.test"), ("", ability_id)],
        )
        self.assertEqual(
            [(row["direction"], row["other"].id) for row in relations[ability_id]],
            [("", "resource:internal-name")],
        )

    def test_only_a_kind_no_sweep_reads_is_never_observed(self):
        """A kind a sweep reads is not observed yet, and a reading ability is read when its kind was."""

        declare(
            "disabled-name", "adguard.rewrite", {"domain": "off.example.test", "answer": "192.0.2.12"}, enabled=False
        )
        declare("example-authority", "pki.authority", {"name": "Example Root"})
        backup = {"connection_ref": "example-backups", "bucket": "example", "key": "example.tar.gz", "size_bytes": 1}
        store(BACKUP_KIND, {**backup, "uploaded_at": "2030-01-01T00:00:00Z", "copies": 1}, age=timedelta(hours=3))
        with host_only():
            nodes = {node.id: node for node in derive_topology(principal=READER).nodes}

        self.assertTrue(observable(nodes["resource:disabled-name"]))
        self.assertFalse(observable(nodes["resource:example-authority"]))
        ability = nodes[Kind.ABILITY.of(f"{CONTROLLER_CONNECTIONS}:{BACKUP_KIND}")]
        self.assertTrue(observable(ability))
        self.assertTrue(ability.observed_at)

    def test_each_record_stands_in_the_lane_of_its_own_kind(self):
        """Records of two kinds are two lanes, each headed by its kind, never one lane of records."""

        declare("example-authority", "pki.authority", {"name": "Example Root"})

        lanes = {
            item["node"].id: group["label"]
            for group in self.page(lens="everything").context["topology_groups"]
            for item in group["items"]
        }

        self.assertEqual(lanes["resource:internal-name"], "Internal DNS records")
        self.assertEqual(lanes["resource:example-authority"], "Certificate authorities")

    def test_the_whole_map_leaves_out_quiet_lanes_and_unlinked_cards_until_asked(self):
        from ..topology_lenses import QUIET_KINDS

        shown = self.page()
        everything = self.page(lens="everything")

        def cards(response):
            return [item for group in response.context["topology_groups"] for item in group["items"]]

        self.assertTrue(all(item["degree"] and item["node"].kind not in QUIET_KINDS for item in cards(shown)))
        self.assertTrue(shown.context["topology_held"])
        # "N of M shown" is out of every card, the ones held back included.
        self.assertLess(len(cards(shown)), len(cards(everything)))
        self.assertEqual(shown.context["topology_total"], len(cards(everything)))
        self.assertEqual(shown.context["topology_shown"], len(cards(shown)))


class FocusedPageTests(TestCase):
    """A focused node's details."""

    def setUp(self):
        from .test_relationships import estate, login

        estate(2)
        login(self.client)

    def page(self, focus):
        with host_only():
            return self.client.get(reverse("control_plane:topology"), {"focus": focus})

    def test_a_focused_node_s_relations_are_ordered_by_importance(self):
        response = self.page("zone:example.com")
        detail = response.context["topology_detail"]
        for direction in ("in", "out"):
            ranks = [row["rank"] for row in detail["relations"] if row["direction"] == direction]
            self.assertEqual(ranks, sorted(ranks))

    def test_a_domain_is_observed_when_its_zone_reading_is(self):
        from hq.domains.control_plane.provider_inventory import ProviderInventory

        ProviderInventory.objects.exclude(kind="cloudflare.zone").delete()
        read = timezone.now() - timedelta(hours=2)
        ProviderInventory.objects.filter(kind="cloudflare.zone").update(observed_at=read)

        node = next(node for node in self.project().nodes if node.id == "zone:example.com")
        self.assertEqual(datetime.fromisoformat(node.observed_at), read)

    def project(self):
        with host_only():
            return derive_topology(principal=READER)


class ConnectionActionTests(TestCase):
    """A connection offers what its own spec declared, resolved generically."""

    def spec(self, **overrides) -> ConnectionSpec:
        return ConnectionSpec(
            "example.declared",
            "Declared routes",
            "A synthetic connection family that declares where it can be reached.",
            Capability.READ,
            lambda: (ConnectionInstance("one", "One", "example", "good", "Healthy", credential_model="none"),),
            **overrides,
        )

    def project(self, spec, principal=READER):
        with offering(spec, alone=True):
            return derive_topology(principal=principal)

    def node(self, spec):
        return next(n for n in self.project(spec).nodes if n.id == "connection:example.declared:one")

    def test_every_declared_route_becomes_its_own_action(self):
        node = self.node(
            self.spec(
                management_route="control_plane:list",
                setup_route="control_plane:create",
                documentation_url="https://docs.example.test/connections",
            )
        )
        self.assertEqual(
            [(a.name, a.url) for a in node.actions],
            [
                ("open", reverse("control_plane:connections")),
                ("manage", reverse("control_plane:list")),
                ("set_up", reverse("control_plane:create")),
                ("documentation", "https://docs.example.test/connections"),
            ],
        )

    def test_a_page_of_its_own_replaces_the_default_and_the_same_route_twice_is_offered_once(self):
        node = self.node(self.spec(web_route="control_plane:list", management_route="control_plane:list"))
        self.assertEqual([(a.name, a.url) for a in node.actions], [("open", reverse("control_plane:list"))])

    def test_an_ability_never_advertises_a_command_the_principal_cannot_run(self):
        spec = self.spec(
            abilities=(
                ConnectionAbility(
                    "example.rotate",
                    "Rotate",
                    "Rotate the credential this connection carries.",
                    grant="coarse",
                    effect="infrastructure_change",
                    capability="infrastructure.resource.reconcile",
                ),
            )
        )
        for principal, offered in ((READER, {"focus"}), (MANAGE, {"focus", "command"})):
            nodes = self.project(spec, principal).nodes
            ability = next(n for n in nodes if n.id == "ability:example.declared:example.rotate")
            self.assertEqual({a.name for a in ability.actions}, offered)


class TopologyLensTests(TestCase):
    """A lens narrows the one projection; it never derives a second one."""

    def setUp(self):
        declare("observed-zone", "cloudflare.zone", {"zone": "example.com"})
        self.unobserved = declare(
            "lonely-record", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"}
        )
        connection(
            "cloudflare_api",
            "example-cloudflare",
            endpoint="https://api.example.test/client/v4",
            reaches=["example.com"],
        )

    def project(self):
        with host_only():
            return derive_topology(principal=READER)

    def narrowed(self, name):
        lens = lens_for(name)
        self.assertIsNotNone(lens, f"{name} is not a declared lens")
        return apply_lens(self.project(), lens)

    def test_a_lens_selects_resources_no_connection_reports(self):
        selected = {n.id for n in self.narrowed("unobserved-resources").nodes}
        self.assertIn(f"resource:{self.unobserved.key}", selected)
        self.assertNotIn("resource:observed-zone", selected)

    def test_a_lens_selects_resources_no_ability_governs(self):
        declare("unclaimed-kind", "example.unclaimed")
        selected = {n.id for n in self.narrowed("ungoverned-resources").nodes}
        self.assertIn("resource:unclaimed-kind", selected)
        self.assertNotIn("resource:observed-zone", selected)

    def test_a_lens_finds_what_a_sweep_skipped_while_confirming_siblings(self):
        """Health describes the last observation's content, never its age."""
        now = timezone.now()
        fresh = declare("swept-record", "adguard.rewrite", {"domain": "fresh.example.test", "answer": "192.0.2.20"})
        skipped = declare(
            "skipped-record", "adguard.rewrite", {"domain": "skipped.example.test", "answer": "192.0.2.21"}
        )
        ManagedResource.objects.filter(pk=fresh.pk).update(last_observed_at=now)
        ManagedResource.objects.filter(pk=skipped.pk).update(last_observed_at=now - timedelta(days=4))
        ProviderInventory.objects.create(kind="adguard.rewrite", observed_at=now)
        selected = {n.id for n in self.narrowed("stale-observations").nodes}
        self.assertIn("resource:skipped-record", selected)
        self.assertNotIn("resource:swept-record", selected)

    def test_a_lens_only_narrows_and_never_keeps_a_half_present_edge(self):
        whole = self.project()
        for lens in topology_lenses():
            with self.subTest(lens=lens.name):
                narrowed = apply_lens(whole, lens)
                ids = {n.id for n in narrowed.nodes}
                self.assertLessEqual(ids, {n.id for n in whole.nodes})
                for edge in narrowed.edges:
                    self.assertIn(edge.source, ids)
                    self.assertIn(edge.target, ids)

    def test_a_lens_costs_no_extra_query(self):
        with (
            host_only(),
            uncached(),
        ):
            with CaptureQueriesContext(database_connection) as whole:
                serialized_topology(principal=READER)
            with CaptureQueriesContext(database_connection) as narrowed:
                applied = serialized_topology(principal=READER, lens="unobserved-resources")
        self.assertEqual(applied["lens"], "unobserved-resources")
        self.assertEqual(len(narrowed), len(whole))
