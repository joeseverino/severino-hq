"""The request path: each hop from a reading, and a stated reason where none was read."""

from datetime import timedelta
from ipaddress import ip_network
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.inventory_testing import store
from hq.platform.application.report_testing import certificate_served
from hq.platform.core.testing import READER, connection, declare, operator

from ..exposure import GATED, OPEN, PRIVATE, UNKNOWN, UNROUTED, exposure_of_name, status_at
from ..findings.derived import findings
from ..paths import hq_path, path_to, reads_every_route, routed_names, why_unread
from ..projection import projection_scope
from ..published_sites import public_sites
from ..security import cli_principal
from ..service_context import part_rows
from ..tone import Tone

CLOUDFLARE = "example-cloudflare"
# 198.51.100.0/24 stands for a public address here; 192.0.2.0/24 stays parked.
PUBLIC_RANGE = mock.patch("hq.platform.application.reach.DOCUMENTATION", (ip_network("192.0.2.0/24"),))
EXPIRES = (timezone.now() + timedelta(days=60)).isoformat()


def record(name, record_type, content, *, proxied=True, zone="example.com"):
    return {
        "zone": zone,
        "name": name,
        "record_type": record_type,
        "content": content,
        "proxied": proxied,
        "ttl": 1,
        "connection_ref": "example-dns",
    }


def declare_certificate(key="example-wildcard", *, matches=True):
    """A certificate HQ installed for app.example.com, as its status records it."""

    return declare(
        key,
        "tls.certificate",
        {"certificate_name": "example", "domains": ["*.example.com"]},
        status=certificate_served(
            issuer="Example CA",
            not_after=EXPIRES,
            consumers=[
                {
                    "domain": "app.example.com",
                    "consumer_kind": "npm",
                    "fingerprint_sha256": "ab" * 32,
                    "matches_expected": matches,
                }
            ],
        ),
        last_observed_at=timezone.now(),
    )


def estate():
    """A proxied name, a tailnet name, a Pages site and a redirecting apex."""

    for key, addresses in (("edge-1", ["198.51.100.20"]), ("lab-1", ["100.64.0.10"])):
        declare(key, "machine", {"name": key, "addresses": addresses})
    store(
        "cloudflare.dns_record",
        record("shop.example.com", "A", "198.51.100.20"),
        record("example.com", "CNAME", "example-site.pages.dev"),
        record("example.net", "A", "192.0.2.1", zone="example.net"),
    )
    store(
        "adguard.rewrite", {"domain": "app.example.com", "answer": "100.64.0.10", "connection_ref": "example-adguard"}
    )
    store(
        "npm.proxy_host",
        {
            "domain_names": ["app.example.com"],
            "forward_scheme": "http",
            "forward_host": "127.0.0.1",
            "forward_port": 8000,
            "connection_ref": "example-npm",
            "certificate": {
                "name": "example wildcard",
                "domains": ["*.example.com"],
                "expires_on": EXPIRES,
                "provider": "letsencrypt",
            },
        },
    )
    store("caddy.route", {"connection_ref": "example-edge", "domain": "shop.example.com", "upstream": "shop:8080"})
    store(
        "portainer.container",
        {"host": "lab-1", "name": "app", "ports": [8000], "state": "running"},
        {"host": "edge-1", "name": "shop", "ports": [8080], "state": "running"},
    )
    store(
        "cloudflare.edge_certificate",
        {
            "connection_ref": CLOUDFLARE,
            "zone": "example.com",
            "id": "e1",
            "hosts": ["example.com", "*.example.com"],
            "certificate_authority": "lets_encrypt",
            "expires_on": EXPIRES,
        },
    )
    store(
        "cloudflare.worker",
        {
            "connection_ref": CLOUDFLARE,
            "name": "example-site",
            "domains": ["example.com"],
        },
    )
    store(
        "cloudflare.redirect",
        {
            "connection_ref": CLOUDFLARE,
            "zone": "example.net",
            "source": "rule",
            "hostnames": ["example.net"],
            "target": "https://example.com",
            "target_host": "example.com",
            "status_code": 301,
            "enabled": True,
        },
    )


def steps(path):
    return [(hop.step, hop.name) for hop in path.primary.hops]


@PUBLIC_RANGE
class PathTests(TestCase):
    def setUp(self):
        estate()

    def walk(self, hostname):
        with projection_scope():
            return path_to(hostname)

    def test_a_proxied_public_name_meets_the_edge_then_its_origin(self):
        path = self.walk("shop.example.com")

        self.assertEqual(
            steps(path),
            [
                ("dns", "198.51.100.20"),
                ("edge", "Cloudflare API"),
                ("network", "198.51.100.20"),
                ("machine", "edge-1"),
                ("ingress", "example-edge"),
                ("upstream", "shop:8080"),
                ("machine", "edge-1"),
                ("container", "shop"),
            ],
        )
        edge = path.primary.hops[1].certificate
        self.assertEqual((edge.role, edge.issuer), ("Edge", "Let's Encrypt"))
        origin = path.primary.hops[4].certificate
        self.assertEqual(origin.role, "Origin")
        self.assertTrue(origin.unread)
        self.assertEqual(path.primary.hops[1].source.kind, "cloudflare.dns_record")
        self.assertEqual(path.primary.hops[4].source.connection, "example-edge")

    def test_a_tailnet_name_is_served_with_the_proxy_certificate(self):
        path = self.walk("app.example.com")

        self.assertEqual(
            steps(path),
            [
                ("dns", "100.64.0.10"),
                ("network", "100.64.0.10"),
                ("machine", "lab-1"),
                ("ingress", "example-npm"),
                ("upstream", "127.0.0.1:8000"),
                ("machine", "lab-1"),
                ("container", "app"),
            ],
        )
        self.assertEqual(path.primary.via, "Internal DNS")
        self.assertEqual(path.primary.hops[1].label, "Tailnet")
        certificate = path.certificate
        self.assertEqual((certificate.role, certificate.name), ("Served", "example wildcard"))
        self.assertEqual(certificate.issuer, "Let's Encrypt")

    def test_a_declared_certificate_is_shown_as_hq_knows_it_and_attested(self):
        # NPM names HQ's upload by its own label with no authority; HQ knows better.
        declare_certificate()

        certificate = self.walk("app.example.com").certificate

        self.assertEqual(
            (certificate.name, certificate.issuer, certificate.record),
            ("example", "Example CA", "example-wildcard"),
        )
        self.assertEqual(certificate.link.url, reverse("control_plane:detail", args=["example-wildcard"]))
        self.assertTrue(certificate.attestation)
        # The fingerprint is the evidence, not the words.
        self.assertNotIn("abababababab", certificate.attestation)

    def test_a_name_serving_another_certificate_is_not_shown_as_the_declared_one(self):
        declare_certificate(matches=False)

        certificate = self.walk("app.example.com").certificate

        self.assertEqual((certificate.name, certificate.attestation), ("", ""))
        self.assertIn("other than example", certificate.line)

    def reading(self, **record):
        """What a container hop says of ``record``, a container its machine's sweep listed."""

        from types import SimpleNamespace

        from hq.domains.control_plane.observations.portainer import ContainerRecord

        from ..containers.running import Running
        from ..paths import _container_reading

        listed = {"connection_ref": "portainer", "host": "example-host", "name": "app", "state": "running", **record}
        running = Running.of(ContainerRecord.model_validate(listed), timezone.now(), {})
        machine = SimpleNamespace(name="example-host", aliases=(), declaration="", containers=[running])
        with (
            mock.patch("hq.platform.application.machines.machine_catalog", return_value=(machine,)),
            projection_scope(),
        ):
            return _container_reading("app", "example-host")[1]

    def test_a_container_hop_says_how_long_it_is_up_as_the_machine_page_does_and_the_commit_it_runs(self):
        """Docker's phrase is fixed when it is read and rounds its own way, so
        where its start time is known both pages count from that."""

        from hq.domains.control_plane.observations.portainer import RUNTIME_KIND

        from ..containers.running import up_for
        from ..labels import dotted

        started = timezone.now() - timedelta(days=12)
        store(RUNTIME_KIND, {"host": "example-host", "container": "app", "started_at": started.isoformat()})

        said = self.reading(status="Up 12 days (healthy)", revision="0123456789abcdef")

        # The uptime alone: the health check is the verdict's evidence, said
        # once in the band.
        self.assertEqual(said, dotted(up_for("Up 12 days (healthy)", started, running=True), "0123456"))

    def test_only_the_certificate_the_ingress_names_serves_the_name(self):
        from ..services import certificates_serving

        declare_certificate("example-wildcard")
        declare_certificate("example-other")
        declare(
            "app-proxy",
            "npm.proxy_host",
            {
                "domain_names": ["app.example.com"],
                "forward_scheme": "http",
                "forward_host": "127.0.0.1",
                "forward_port": 8000,
                "certificate_resource": "example-other",
            },
        )

        self.assertEqual(certificates_serving("app.example.com"), ("example-other",))

    def test_a_name_served_elsewhere_is_not_served_with_a_certificate_of_hq_s(self):
        """A CNAME to a hosted page is served with that host's certificate,
        though HQ's wildcard covers the name."""

        from ..services import certificate_use, certificates_serving, find_service

        declare_certificate()
        declare(
            "status-record",
            "cloudflare.dns_record",
            {**record("status.example.com", "CNAME", "example-status.pages.example.net", proxied=False)},
        )

        with projection_scope():
            service = find_service("status.example.com")
            (certificate,) = [facet for facet in service.facets if facet.id == "certificate"]

            self.assertTrue(service.origin.external)
            self.assertEqual(certificate.claims, ())
            self.assertEqual(certificates_serving("status.example.com"), ())
            self.assertNotIn("status.example.com", certificate_use("example-wildcard", ("*.example.com",)).used_by)

        # Nothing HQ could add would be what the hosted page serves it with, so none is offered.
        operator(self.client)
        response = self.client.get(reverse("control_plane:service", args=["status.example.com"]))
        parts = next(each for each in response.context["sections"] if getattr(each, "id", "") == "parts")
        self.assertNotIn("Certificate", [fact.label for fact in parts.body.facts])

    def test_a_caddy_route_names_the_certificate_it_serves_or_why_it_does_not(self):
        route = {"connection_ref": "example-edge", "domain": "shop.example.com", "upstream": "shop:8080"}
        held = {"name": "example.com", "provider": "Example CA", "expires_on": EXPIRES, "domains": ["*.example.com"]}
        for said, name, unread in (
            ({"certificate": held}, "example.com", ""),
            ({"certificate_unread": "the edge target does not report it"}, "", "the edge target does not report it"),
        ):
            store("caddy.route", {**route, **said})
            (ingress,) = [hop for hop in self.walk("shop.example.com").primary.hops if hop.step == "ingress"]
            self.assertEqual(ingress.certificate.name, name)
            self.assertIn(unread, ingress.certificate.unread)
            self.assertEqual(bool(ingress.certificate.unread), bool(unread))

    def test_a_name_the_edge_answers_itself_ends_there(self):
        site = self.walk("example.com")
        self.assertEqual(
            steps(site), [("dns", "example-site.pages.dev"), ("edge", "Cloudflare API"), ("served", "example-site")]
        )
        self.assertEqual(site.certificate.role, "Edge")

        apex = self.walk("example.net")
        self.assertEqual((apex.primary.hops[-1].step, apex.redirects_to), ("redirect", "example.com"))
        self.assertIn("example.com", apex.line)

    def test_a_declaration_stands_in_for_a_kind_nothing_reads_and_says_so(self):
        ProviderInventory.objects.filter(kind="adguard.rewrite").delete()
        declare("app-dns", "adguard.rewrite", {"domain": "app.example.com", "answer": "100.64.0.10"})

        path = self.walk("app.example.com")

        self.assertEqual(path.primary.hops[0].source.declared, "app-dns")
        self.assertIn("app-dns", path.primary.hops[0].source.phrase)

    def test_a_step_nothing_read_is_named_with_its_reason_and_never_guessed(self):
        store("cloudflare.redirect", reachable=False, error="Authentication error.")
        ProviderInventory.objects.filter(kind="npm.proxy_host").delete()
        refused, missing, unresolved = (
            self.walk(name) for name in ("example.net", "app.example.com", "nothing.example.org")
        )

        self.assertEqual(why_unread("cloudflare.redirect"), "not read: Redirect, because Authentication error")
        self.assertEqual(refused.primary.hops[-1].step, "origin")
        self.assertIn(why_unread("cloudflare.redirect"), refused.gaps)
        last = missing.primary.hops[-1]
        self.assertEqual((last.step, last.unread), ("ingress", why_unread("npm.proxy_host")))
        self.assertEqual((unresolved.routes, len(unresolved.gaps)), ((), 1))


@PUBLIC_RANGE
@override_settings(SEVERINO_SITE_HOST="app.example.com", ALLOWED_HOSTS=["app.example.com", "testserver"])
class HqPathTests(TestCase):
    def setUp(self):
        estate()

    def test_hq_path_ends_at_hq(self):
        with projection_scope():
            path = hq_path()

        hops = path.primary.hops
        self.assertEqual(hops[-1].step, "hq")
        self.assertEqual([hop.step for hop in hops][:3], ["dns", "network", "machine"])


@PUBLIC_RANGE
@override_settings(SEVERINO_SITE_HOST="app.example.com", ALLOWED_HOSTS=["app.example.com", "testserver"])
class ListedServiceTests(TestCase):
    """HQ's name and observed names are rows of the one services list."""

    def setUp(self):
        estate()
        declare("example-com-zone", "cloudflare.zone", {"zone": "example.com"})
        declare("example-net-zone", "cloudflare.zone", {"zone": "example.net"})
        store(
            "cloudflare.access_app",
            {"connection_ref": CLOUDFLARE, "id": "a1", "name": "Admin", "domain": "admin.example.com"},
        )
        operator(self.client)

    def listed(self):
        from ..service_list import listed_services

        with projection_scope():
            return {service.hostname: service for service in listed_services()}

    def test_hq_and_the_names_readings_serve_are_rows_of_their_own(self):
        found = self.listed()

        for name in ("admin.example.com", "example.net"):
            self.assertTrue(found[name].is_observed, name)
            self.assertEqual(found[name].status, "unknown", name)
        self.assertEqual(found["example.net"].health.detail, found["example.net"].path.observed_line)
        self.assertIn("example.com", str(found["example.net"].path.observed_line))
        self.assertTrue(found["app.example.com"].is_hq)
        # A certificate's names are not services, nor is one outside every known domain.
        self.assertFalse({"*.example.com", "example-site.pages.dev"} & set(found))

    def test_the_redirect_is_a_relation_between_services(self):
        from ..topology import derive_topology

        with projection_scope():
            edges = derive_topology(principal=READER).edges
        self.assertIn(
            ("service:example.net", "service:example.com", "redirects_to"),
            {(edge.source, edge.target, edge.kind) for edge in edges},
        )


@PUBLIC_RANGE
class ServicePageTests(TestCase):
    """Summary first, then the path hop by hop, then what it depends on."""

    def setUp(self):
        estate()
        operator(self.client)

    def test_a_home_network_step_names_its_address_and_claims_no_reading(self):
        """The address is the step's value; the machine's tailnet device says
        nothing of its home-network link, so no state is read from it."""

        declare("home-1", "machine", {"name": "home-1", "addresses": ["10.0.0.5"]})
        store(
            "adguard.rewrite",
            {"domain": "app.example.com", "answer": "100.64.0.10", "connection_ref": "example-adguard"},
            {"domain": "home.example.com", "answer": "10.0.0.5", "connection_ref": "example-adguard"},
        )
        store("tailscale.device", {"name": "home-1", "addresses": ["100.64.0.30"], "online": True})

        response = self.client.get(reverse("control_plane:service", args=["home.example.com"]))

        parts = part_rows(service := response.context["view"].service, service.path.primary)
        (network,) = [part for part in parts if part.hop is not None and part.hop.step == "network"]
        self.assertEqual(network.hop.name, "10.0.0.5")
        self.assertIsNone(network.health)
        self.assertIsNone(network.read_from)


@PUBLIC_RANGE
class ObservedNameTests(TestCase):
    """A name only a reading names starts its path from what observed it."""

    def setUp(self):
        estate()
        declare("example-com-zone", "cloudflare.zone", {"zone": "example.com"})
        store(
            "cloudflare.access_app",
            {"connection_ref": CLOUDFLARE, "id": "a1", "name": "Admin", "domain": "admin.example.com"},
        )
        # No connection reads internal DNS.
        ProviderInventory.objects.filter(kind="adguard.rewrite").delete()
        operator(self.client)

    def walk(self, hostname):
        with projection_scope():
            return path_to(hostname)

    def test_what_was_read_comes_before_what_was_not(self):
        path = self.walk("admin.example.com")

        missing, unread = path.gaps
        self.assertTrue(missing)
        self.assertEqual(unread, why_unread("adguard.rewrite"))
        (hop,) = path.observed
        self.assertEqual((hop.step, hop.label, hop.name), ("observed", "Behind Access", "Admin"))
        self.assertEqual(hop.source.connection, CLOUDFLARE)
        self.assertEqual(str(path.observed_line), hop.label)

    def test_the_record_that_would_reach_the_name_is_offered_first(self):
        public, internal = "cloudflare.dns_record", "adguard.rewrite"
        connection("adguard")
        store(public)
        for hostname, order in (("admin.example.com", [public, internal]), ("box.example.test", [internal, public])):
            page = self.client.get(reverse("control_plane:service", args=[hostname])).content.decode()
            self.assertEqual(sorted(order, key=lambda kind: page.index(f"kind={kind}")), order, hostname)

    def test_a_name_nothing_serves_reads_as_a_prospect_and_is_not_listed(self):
        from ..service_list import get_service, list_services
        from ..services import PROSPECT

        found = get_service("New.Example.com")

        self.assertEqual((found["hostname"], found["listing"]), ("new.example.com", PROSPECT))
        self.assertNotIn("new.example.com", [item["hostname"] for item in list_services()["items"]])


@PUBLIC_RANGE
@override_settings(SEVERINO_SITE_HOST="hq.example.com", ALLOWED_HOSTS=["hq.example.com", "testserver"])
class HqHealthTests(TestCase):
    """HQ's health is what HQ knows about itself, never its mode."""

    def setUp(self):
        estate()
        operator(self.client)

    def test_hq_answering_this_request_is_up(self):
        response = self.client.get(reverse("control_plane:service", args=["hq.example.com"]))
        (health,) = [item for item in response.context["view"].record["summary"] if item["label"] == "Health"]
        self.assertEqual(health["tone"], "good")


class RoutedNamesTests(TestCase):
    """The names HQ knows a record for, and whether it knows them all."""

    def test_a_declared_name_the_last_read_missed_is_known_and_all_are_only_once_every_routing_kind_answered(self):
        estate()
        declare("declared-rewrite", "adguard.rewrite", {"domain": "declared.example.com", "answer": "100.64.0.10"})
        with projection_scope():
            self.assertLessEqual({"declared.example.com", "app.example.com"}, set(routed_names()))
            self.assertTrue(reads_every_route())
        ProviderInventory.objects.filter(kind="caddy.route").delete()
        with projection_scope():
            self.assertFalse(reads_every_route())


class RouteLadderTests(TestCase):
    def test_a_stop_leaves_out_an_address_a_stop_before_it_says(self):
        from ..entity_links import entity_link
        from ..labels import dotted
        from ..path_model import Hop, Route

        route = Route(
            "Internal DNS record",
            (
                Hop("dns", "Internal DNS", "192.0.2.1"),
                Hop("network", "Tailnet", "Direct", detail=dotted("192.0.2.1", "handshake 1 minute ago")),
                Hop("machine", "Machine", "example-01", entity_link("machine", "example-01"), detail="192.0.2.1"),
            ),
        )

        self.assertEqual([line for _hop, line in route.ladder], ["", "handshake 1 minute ago", ""])


@PUBLIC_RANGE
class ExposureTests(TestCase):
    """What the internet reaches of a name, and how much that says of a problem on it."""

    def test_a_gate_on_one_path_leaves_the_name_open_and_says_where(self):
        estate()
        app = {"id": "a1", "name": "Shop admin", "domain": "shop.example.com/admin*", "type": "self_hosted"}
        store("cloudflare.access_app", {"connection_ref": CLOUDFLARE, **app})

        with projection_scope():
            exposure = exposure_of_name("shop.example.com")

        self.assertEqual(exposure.level, OPEN)
        self.assertEqual((exposure.worst.gates, exposure.worst.path_gates), ((), ("/admin*",)))

    def test_exposure_only_ever_lowers_urgency_and_never_where_it_is_unknown(self):
        for tone, levels in (
            (Tone.SERIOUS, ("serious", "serious", "attention", "attention", "neutral")),
            (Tone.ATTENTION, ("attention", "attention", "attention", "attention", "neutral")),
        ):
            self.assertEqual([status_at(tone, each) for each in (OPEN, UNKNOWN, GATED, PRIVATE, UNROUTED)], [*levels])


@PUBLIC_RANGE
class RequestedHostRouteTests(TestCase):
    """A route forwarding to whichever host was asked for names no origin to find."""

    def test_it_raises_what_a_route_caddy_answers_itself_raises_and_no_more(self):
        declare("edge-1", "machine", {"name": "edge-1", "addresses": ["198.51.100.20"]})
        names = ("example.dev", "*.example.dev")
        store(
            "cloudflare.dns_record",
            *(record(name, "A", "198.51.100.20", proxied=False, zone="example.dev") for name in names),
        )

        def raised(upstream, **extra):
            store(
                "caddy.route",
                *({"connection_ref": "example-edge", "domain": name, "upstream": upstream, **extra} for name in names),
            )
            with projection_scope():
                return findings(principal=cli_principal())["findings"]

        answered, passed = raised(""), raised("{http.request.host}:443", to_requested_host=True)

        about = [sorted((item["rule"], item["subject"]) for item in found) for found in (answered, passed)]
        self.assertEqual(about[0], about[1])
        self.assertNotIn("http.request.host", str(passed))


class PublicSiteTests(TestCase):
    def test_a_record_its_provider_cannot_read_publishes_nothing_and_stops_nothing(self):
        site = record("app.example.com", "A", "203.0.113.10", proxied=False)
        declare("record-app", "cloudflare.dns_record", site)
        broken = {**site, "name": "broken.example.com"}
        del broken["record_type"]
        declare("record-broken", "cloudflare.dns_record", broken)

        self.assertEqual([hostname for hostname, _, _ in public_sites()], ["app.example.com"])
