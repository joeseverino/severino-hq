"""One join engine: the domain page, the services and the topology read readings through it."""

from datetime import timedelta
from functools import partial
from ipaddress import ip_network
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.certificate_authorities import authority_name
from hq.domains.control_plane.dns_lookup import LookupNotFound, LookupUnavailable
from hq.domains.control_plane.observations.public_registry import ADDRESS_KIND, DOMAIN_KIND, RDAP
from hq.domains.control_plane.permissions import Cloudflare
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_due import ReadingDue
from hq.platform.application.report_testing import certificate_served, refused_part
from hq.platform.core.testing import READER, connection, declare, operator

from ..connections.credential_sight import Standing, read_through
from ..estate import estate_reading
from ..facts import Subject, readings
from ..inventory_testing import store
from ..plugin_testing import offering
from ..relationships import relationships_for
from ..security import Capability, Principal, cli_principal
from ..services import service_catalog
from ..topology import derive_topology
from ..zone_insights import registration
from ..zones import ZONE_KIND, find_zone
from .host_only import host_only

CLOUDFLARE = "example-cloudflare"
SOON = (timezone.now() + timedelta(days=40)).isoformat()
LATER = (timezone.now() + timedelta(days=80)).isoformat()


def refused_registration(reason, refusal=""):
    """The zone sweep with its registration part refused on every zone."""

    store(
        ZONE_KIND,
        {"zone": "example.com", "connection_ref": CLOUDFLARE, "registration": {}},
        refused_parts=[refused_part("registration", refusal=refusal, reason=reason)],
    )


def proxied(name, record_type, content, zone="example.com", *, on=True):
    """A swept Cloudflare record, proxied unless ``on`` is false."""

    return {"zone": zone, "name": name, "record_type": record_type, "content": content, "proxied": on, "ttl": 1}


def declare_record(key, name, record_type, content, zone="example.com"):
    return declare(
        key,
        "cloudflare.dns_record",
        {"zone": zone, "name": name, "record_type": record_type, "content": content, "connection_ref": CLOUDFLARE},
    )


EDGE = (
    {
        "connection_ref": CLOUDFLARE,
        "zone": "example.com",
        "id": "e1",
        "hosts": ["example.com", "*.example.com"],
        "status": "active",
        "certificate_authority": "example_ca",
        "expires_on": SOON,
    },
    {
        "connection_ref": CLOUDFLARE,
        "zone": "example.com",
        "id": "e2",
        "hosts": ["www.example.com"],
        "status": "active",
        "certificate_authority": "other_ca",
        "expires_on": LATER,
    },
    {
        "connection_ref": CLOUDFLARE,
        "zone": "example.net",
        "id": "e3",
        "hosts": ["example.net"],
        "certificate_authority": "example_ca",
        "expires_on": SOON,
    },
)
WORKER = {
    "connection_ref": CLOUDFLARE,
    "name": "example-site",
    "domains": ["example.com"],
    "on_workers_dev": True,
    "subdomain": "example-account",
}
ACCESS = {
    "connection_ref": CLOUDFLARE,
    "id": "a1",
    "name": "Admin",
    "domain": "admin.example.com",
    "policies": [{"id": "p1", "name": "Operators"}],
}
TUNNEL = {
    "connection_ref": CLOUDFLARE,
    "id": "t1",
    "name": "example-tunnel",
    "ingress": [{"hostname": "app.example.com", "service": "http://localhost:8080"}],
}


def estate():
    """A zone with two edge certificates, a Worker, an Access app and a tunnel."""

    declare("example-com", ZONE_KIND, {"zone": "example.com"})
    store(ZONE_KIND, {"zone": "example.com", "connection_ref": CLOUDFLARE})
    # Proxied: an edge certificate serves a name only through a proxied record.
    store(
        "cloudflare.dns_record",
        *(
            {"zone": "example.com", "name": name, "record_type": "CNAME", "content": content, "proxied": True, "ttl": 1}
            for name, content in (
                ("example.com", "example-site.example-account.workers.dev"),
                ("admin.example.com", "example-access.example.net"),
                ("app.example.com", "example-tunnel.example.net"),
            )
        ),
    )
    declare_record("apex", "example.com", "CNAME", "example-site.example-account.workers.dev")
    declare_record("admin", "admin.example.com", "CNAME", "example-access.example.net")
    declare_record("app", "app.example.com", "CNAME", "example-tunnel.example.net")
    store("cloudflare.edge_certificate", *EDGE)
    store("cloudflare.worker", WORKER)
    store("cloudflare.access_app", ACCESS)
    store("cloudflare.tunnel", TUNNEL)


class EngineTests(TestCase):
    def setUp(self):
        estate()

    def test_a_zone_joins_every_name_under_it_and_nothing_outside(self):
        found = readings().about(Subject.of(zones=("example.com",)), facets=("certificate",))

        self.assertEqual([item.record.id for item in found], ["e1", "e2"])

    def test_a_wildcard_key_covers_one_label_below_it(self):
        found = readings().about(Subject.of(hostnames=("app.example.com",)))

        self.assertEqual(
            {(item.kind, item.relation) for item in found},
            {
                ("cloudflare.edge_certificate", "Covered by edge certificate"),
                ("cloudflare.tunnel", "Published through tunnel"),
            },
        )

    def test_a_machine_name_and_a_dns_name_spelled_alike_never_join_each_other(self):
        """A lookup of the bare name ``example-box`` is about a DNS name, and the
        Docker host ``example-box`` a machine: each joins only its own kind of subject."""

        store("adguard.query_summary", {"domain": "example-box", "queries": 3})
        store("portainer.runtime", {"host": "example-box", "container": "web"})

        machine = readings().about(Subject.of(machines=("example-box",)))
        name = readings().about(Subject.of(hostnames=("example-box",)))

        self.assertEqual([item.kind for item in machine], ["portainer.runtime"])
        self.assertEqual([item.kind for item in name], ["adguard.query_summary"])


class DomainCardTests(TestCase):
    def setUp(self):
        estate()
        self.zone = find_zone("example.com")

    def relationships(self):
        return relationships_for("zone:example.com", principal=READER)

    def services_card(self):
        return next(i for i in self.zone.insights if i.label == "Services")

    def test_a_zone_is_related_to_what_serves_and_protects_its_names(self):
        found, card = self.relationships(), self.services_card()

        self.assertEqual(
            [(label, [link.label for link in links]) for label, links in card.links], [("Served by", ["example-site"])]
        )
        self.assertEqual(
            (found.labels("Runs on Worker"), found.labels("Behind Access")), (("example-site",), ("Admin",))
        )

    def test_a_kind_refused_is_named_not_readable_and_one_not_connected_is_not_related(self):
        for connected in (True, False):
            with self.subTest(connected=connected):
                store("cloudflare.access_app", connected=connected, reachable=False, error="Forbidden.")
                found = self.relationships()
                self.assertNotIn("Behind Access", found.phrases())
                self.assertEqual("Access application" in found.unreadable, connected)


class RegistrationFallbackTests(TestCase):
    def test_the_public_registry_gives_the_expiry_and_the_card_says_why_the_registrar_did_not(self):
        read_at = timezone.now().isoformat()
        store(
            DOMAIN_KIND,
            {"domain": "example.com", "registrar": "Example Registrar", "expires_at": LATER, "read_at": read_at},
        )
        for refusal, reason, note, title in (
            ("permission", "Authentication error", Cloudflare.REGISTRAR_DOMAINS_READ, "Authentication error"),
            # No permission would answer it, so its own words are the note.
            ("credential", "Invalid API Token", "Registrar not read: Invalid API Token", ""),
        ):
            with self.subTest(refusal):
                refused_registration(reason, refusal)
                card = registration(find_zone("example.com"))
                self.assertIn("80\xa0days", str(card.value))
                self.assertIn("Example Registrar", card.detail)
                self.assertIn(note, card.note)
                self.assertEqual(bool(title), bool(card.note_title))
                self.assertIn(title, card.note_title)


class ServiceColumnTests(TestCase):
    def setUp(self):
        estate()
        declare_record("parked", "parked.example.org", "A", "192.0.2.1", zone="example.org")
        declare_record("nowhere", "nowhere.example.org", "A", "0.0.0.0", zone="example.org")
        declare_record("hosted", "hosted.example.com", "A", "203.0.113.7")
        read = (
            ("parked.example.org", "192.0.2.1"),
            ("nowhere.example.org", "0.0.0.0"),
            ("hosted.example.com", "203.0.113.7"),
        )
        store("cloudflare.dns_record", *({**proxied(name, "A", at), "proxied": False} for name, at in read))
        store(
            ADDRESS_KIND,
            {"address": "203.0.113.7", "organization": "Example Hosting", "read_at": timezone.now().isoformat()},
        )
        self.user = operator(self.client)

    def services(self):
        return {service.hostname: service for service in service_catalog()}

    def test_what_a_service_runs_on_is_named_from_what_was_read_of_its_address(self):
        # 203.0.113.0/24 stands in for a public range here.
        with mock.patch("hq.platform.application.reach.DOCUMENTATION", (ip_network("192.0.2.0/24"),)):
            found = self.services()
            for hostname, headline in (
                ("example.com", "example-site"),
                ("parked.example.org", "Parked"),
                ("nowhere.example.org", "Parked"),
                ("hosted.example.com", "Example Hosting"),
            ):
                self.assertIn(headline, str(found[hostname].origin.headline))

    def test_the_certificate_cell_is_one_line_per_kind(self):
        declare_record("multi", "multi.example.com", "A", "192.0.2.5")
        store("cloudflare.dns_record", proxied("multi.example.com", "A", "192.0.2.5"))
        store(
            "cloudflare.edge_certificate",
            {**EDGE[0], "hosts": ["multi.example.com"], "certificate_authority": "google"},
            {**EDGE[1], "hosts": ["multi.example.com"], "certificate_authority": "lets_encrypt"},
            {**EDGE[1], "id": "e4", "hosts": ["multi.example.com"], "certificate_authority": "unknown_ca"},
        )
        facet = next(f for f in self.services()["multi.example.com"].facets if f.id == "certificate")

        (line,) = facet.reading_lines
        self.assertEqual(line.label, "Edge")
        self.assertEqual(
            line.detail, ", ".join(authority_name(code) for code in ("google", "lets_encrypt", "unknown_ca"))
        )

    def test_an_unproxied_name_never_reads_edge(self):
        declare_record("plain", "plain.example.com", "A", "192.0.2.6")
        store("cloudflare.dns_record", proxied("plain.example.com", "A", "192.0.2.6", on=False))
        store("cloudflare.edge_certificate", {**EDGE[0], "hosts": ["*.example.com"]})

        facet = next(f for f in self.services()["plain.example.com"].facets if f.id == "certificate")

        self.assertEqual(facet.readings, ())
        self.assertEqual(facet.reading_lines, ())


class TopologyEstateTests(TestCase):
    def setUp(self):
        estate()
        declare("example-host", "machine", {"name": "example-host", "addresses": ["100.64.0.53"]})
        store("tailscale.dns", {"record": "dns", "nameservers": ["100.64.0.53"]})
        for ref, provider in ((CLOUDFLARE, "cloudflare_api"), ("example-tailnet", "tailscale")):
            connection(provider, ref, endpoint="https://api.example.test", reaches=["example.com"])
        self.finance = ConnectionSpecFixture.spec()

    def project(self):
        with offering(self.finance, alone=True):
            topology = derive_topology(principal=READER)
        return (
            {node.id: node for node in topology.nodes},
            {(edge.source, edge.target, edge.label): edge for edge in topology.edges},
        )

    def test_a_domain_specific_target_stays_a_target(self):
        nodes, _ = self.project()

        account = next(node for node in nodes.values() if node.label == "Example checking")
        self.assertEqual(account.kind, "target")
        self.assertNotIn("example.com", {n.label for n in nodes.values() if n.kind == "target"})

    def test_readings_are_edges_from_the_connection_that_read_them(self):
        _, edges = self.project()
        cloudflare = f"connection:infrastructure.controllers:example-controller:{CLOUDFLARE}"
        tailnet = "connection:infrastructure.controllers:example-controller:example-tailnet"

        for source, target, label in (
            (cloudflare, "service:admin.example.com", "Behind Access"),
            (cloudflare, "service:app.example.com", "Published through tunnel"),
            (cloudflare, "service:app.example.com", "Covered by edge certificate"),
            (tailnet, "machine:example-host", "Tailnet DNS settings"),
        ):
            edge = edges[(source, target, label)]
            self.assertEqual(edge.kind, "reading")
            self.assertTrue(edge.observed_at)
            self.assertTrue(edge.source_kind)

    def test_an_edge_exists_only_while_its_reading_does(self):
        store("cloudflare.access_app")
        store("cloudflare.tunnel", TUNNEL, connected=False)

        _, edges = self.project()

        labels = {label for _, _, label in edges}
        self.assertNotIn("Behind Access", labels)
        self.assertNotIn("Published through tunnel", labels)

    def test_a_stale_reading_is_an_edge_that_says_so(self):
        store("cloudflare.access_app", ACCESS, age=timedelta(days=30))

        _, edges = self.project()

        edge = next(e for (_, _, label), e in edges.items() if label == "Behind Access")
        self.assertEqual(edge.status, "attention")


class RegistrationSourceTests(TestCase):
    def test_a_date_names_the_registrar_or_the_public_registry_it_was_read_from(self):
        declare("example-com", ZONE_KIND, {"zone": "example.com"})
        for source, read in (
            ("Example Registrar", {"expires_at": LATER, "registrar": "Example Registrar"}),
            ("the public registry", {}),
        ):
            with self.subTest(source=source):
                store(ZONE_KIND, {"zone": "example.com", "connection_ref": CLOUDFLARE, "registration": read})
                store(DOMAIN_KIND, {"domain": "example.com", "expires_at": LATER})

                self.assertEqual([one.source for one in estate_reading().registrations], [source])


class ZoneFactsTests(TestCase):
    def test_a_registration_does_not_drop_another_resources_facts(self):
        declare("example-com", ZONE_KIND, {"zone": "example.com"})
        store(
            ZONE_KIND,
            {
                "zone": "example.com",
                "connection_ref": CLOUDFLARE,
                "registration": {"expires_at": LATER, "auto_renew": True},
            },
        )
        declare(
            "example-certificate",
            "tls.certificate",
            {"domains": ["example.com"]},
            status=certificate_served(unreachable=[{"domain": "app.example.com"}]),
        )
        with host_only():
            records = {record.id: record for node in derive_topology(principal=READER).nodes for record in node.held}

        self.assertIn(("unreachable", "app.example.com"), records["resource:example-certificate"].facts)
        self.assertIn(("domain", "example.com"), records["resource:example-com"].facts)


class ConnectionSpecFixture:
    @staticmethod
    def spec():
        from ..connections.reachable import ConnectionInstance, ConnectionLink, ConnectionSpec

        return ConnectionSpec(
            "example.finance",
            "Accounts",
            "A synthetic account connection.",
            Capability.READ,
            lambda: (
                ConnectionInstance(
                    "bank",
                    "Example bank",
                    "example_bank",
                    "good",
                    "Healthy",
                    targets=(ConnectionLink("Example checking"),),
                    credential_model="none",
                ),
            ),
        )


@override_settings(SEVERINO_RDAP_ENDPOINT="https://rdap.example.test")
class PublicRegistryRefreshTests(TestCase):
    def refresh(self, *, addresses=(), domains=(), allocations=None, registrations=None, force=False, principal=None):
        from .. import public_registry as here

        with (
            # The documentation addresses a test names stand for public ones.
            mock.patch.object(here, "public_address", side_effect=str),
            mock.patch.object(here, "declared_machines", return_value=[{"addresses": addresses}]),
            mock.patch.object(here.zones, "zone_names", return_value=domains),
            mock.patch.object(here, "read_address", partial(here.read_address, allocations=allocations)),
            mock.patch.object(here, "read_domain", partial(here.read_domain, registrations=registrations)),
        ):
            return here.refresh(principal=principal or cli_principal(), force=force)

    def allocation(self, address):
        return {
            "name": "EXAMPLE-NET",
            "handle": "NET-1",
            "country": "ZZ",
            "entities": [{"roles": ["registrant"], "vcardArray": ["vcard", [["fn", {}, "text", "Example Hosting"]]]}],
        }

    def registration(self, domain):
        return {
            "events": [{"eventAction": "expiration", "eventDate": LATER}],
            "entities": [{"roles": ["registrar"], "vcardArray": ["vcard", [["fn", {}, "text", "Example Registrar"]]]}],
        }

    def test_a_refresh_stores_readings_the_engine_joins(self):
        self.refresh(
            addresses=("203.0.113.7",),
            domains=("example.com",),
            allocations=self.allocation,
            registrations=self.registration,
        )

        found = readings().about(Subject.of(addresses=("203.0.113.7",), hostnames=("example.com",)))
        self.assertEqual(
            {(item.relation, item.title) for item in found},
            {("On the network of", "Example Hosting"), ("Registered through", "Example Registrar")},
        )

    def test_an_address_keeps_its_answer_when_its_registry_refuses_the_next_read(self):
        def look(answers):
            self.refresh(addresses=("203.0.113.7",), allocations=answers, force=True)
            return ProviderInventory.objects.get(kind=ADDRESS_KIND).records[0]

        def works():
            return [Standing.of(seen).failed for seen in read_through(RDAP, "").sights if seen.kind == ADDRESS_KIND]

        answered = look(self.allocation)
        self.assertEqual(works(), [False])
        refused = look(mock.Mock(side_effect=LookupUnavailable("Too many requests.")))
        self.assertEqual(works(), [True], "a connection stands as its last read went")
        again = mock.Mock(side_effect=AssertionError("asked again at once"))

        self.assertEqual({**refused, "refused_at": None}, {**answered, "refused_at": None})
        look(again)

    def test_a_registry_that_did_not_answer_is_told_from_one_with_no_record_and_from_none_configured(self):
        for endpoint, error, reachable, connected, unread in (
            ("https://rdap.example.test", LookupNotFound("No record of that."), True, True, "No record of that."),
            ("https://rdap.example.test", LookupUnavailable("Could not be reached."), False, True, ""),
            ("", AssertionError("looked up"), None, False, ""),
        ):
            with self.subTest(endpoint=endpoint, error=error), override_settings(SEVERINO_RDAP_ENDPOINT=endpoint):
                ProviderInventory.objects.all().delete()
                ReadingDue.objects.all().delete()
                self.refresh(addresses=("203.0.113.7",), allocations=mock.Mock(side_effect=error))
                stored = ProviderInventory.objects.get(kind=ADDRESS_KIND)
                self.assertEqual(stored.connected, connected)
                if reachable is not None:
                    self.assertEqual(stored.reachable, reachable)
                if reachable is False:
                    self.assertIn(str(error), stored.error)
                self.assertEqual(
                    [record["unread"] for record in stored.records if record.get("unread")], [unread] if unread else []
                )

    def test_a_principal_who_may_only_look_up_stores_nothing(self):
        from ..security import AuthorizationError

        looker = Principal("looker", "test", frozenset({Capability.READ, Capability.LOOK_UP_PUBLIC_RECORDS}))
        asked = mock.Mock(side_effect=AssertionError("looked up"))

        with self.assertRaises(AuthorizationError):
            self.refresh(principal=looker, addresses=("203.0.113.7",), allocations=asked)
        self.assertFalse(ProviderInventory.objects.exists())
