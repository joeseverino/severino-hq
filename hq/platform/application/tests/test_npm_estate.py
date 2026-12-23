"""NPM readings on the request path, the service page, the API and as findings."""

from datetime import timedelta
from ipaddress import ip_network
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.permissions import NginxProxyManager
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core.testing import READER, declare

from ..derived_reads import get_reading, serialize_path
from ..findings.derived import findings
from ..inventory import record_inventory
from ..inventory_testing import store
from ..paths import path_to
from ..projection import projection_scope
from ..relationships import relationships_for

NPM = "example-npm"
PUBLIC_RANGE = mock.patch("hq.platform.application.reach.DOCUMENTATION", (ip_network("192.0.2.0/24"),))


def in_days(days):
    return (timezone.now() + timedelta(days=days)).isoformat()


def certificate(expires_on, *serves):
    return {
        "connection_ref": NPM,
        "id": 1,
        "name": "example wildcard",
        "provider": "letsencrypt",
        "domains": ["*.example.com"],
        "expires_on": expires_on,
        "serves": list(serves),
    }


def estate():
    declare("lab-1", "machine", {"name": "lab-1", "addresses": ["100.64.0.10"]})
    declare("edge-1", "machine", {"name": "edge-1", "addresses": ["198.51.100.20"]})
    declare(
        "app-proxy",
        "npm.proxy_host",
        {
            "domain_names": ["app.example.com"],
            "forward_scheme": "http",
            "forward_host": "127.0.0.1",
            "forward_port": 8000,
        },
    )
    store(
        "adguard.rewrite",
        *(
            {"domain": name, "answer": "100.64.0.10", "connection_ref": "example-adguard"}
            for name in ("app.example.com", "www.example.com", "gone.example.com")
        ),
    )
    store(
        "cloudflare.dns_record",
        {
            "zone": "example.com",
            "name": "shop.example.com",
            "record_type": "A",
            "content": "198.51.100.20",
            "proxied": True,
            "ttl": 1,
        },
    )
    store(
        "npm.proxy_host",
        {
            "domain_names": ["app.example.com"],
            "forward_scheme": "http",
            "forward_host": "127.0.0.1",
            "forward_port": 8000,
            "connection_ref": NPM,
            "access_list_id": 7,
        },
    )
    store(
        "npm.redirect",
        {
            "connection_ref": NPM,
            "id": 20,
            "hostnames": ["www.example.com", "shop.example.com"],
            "target": "https://example.com",
            "target_host": "example.com",
            "status_code": 301,
            "enabled": True,
        },
    )
    store("npm.dead_host", {"connection_ref": NPM, "id": 30, "hostnames": ["gone.example.com"], "enabled": True})
    store(
        "npm.stream",
        {
            "connection_ref": NPM,
            "id": 40,
            "incoming_port": 2222,
            "forwarding_host": "198.51.100.20",
            "forwarding_port": 22,
            "tcp": True,
            "enabled": True,
        },
    )
    store("npm.certificate", certificate(in_days(60), "app.example.com", "www.example.com"))
    store(
        "npm.access_list",
        {
            "connection_ref": NPM,
            "id": 7,
            "name": "staff",
            "satisfy_any": True,
            "clients": [{"directive": "allow", "address": "100.64.0.0/10"}, {"directive": "deny", "address": "all"}],
            "logins": ["operator"],
            "protects": ["app.example.com"],
        },
    )


def walk(name):
    with projection_scope():
        return path_to(name)


def steps(route):
    return [(hop.step, hop.name) for hop in route.hops]


@PUBLIC_RANGE
class PathTests(TestCase):
    def setUp(self):
        estate()

    def test_an_npm_redirect_answers_at_the_ingress_with_its_certificate(self):
        path = walk("www.example.com")

        self.assertEqual(steps(path.primary)[-1], ("redirect", "example.com"))
        self.assertEqual(path.redirects_to, "example.com")
        hop = path.primary.hops[-1]
        self.assertEqual(hop.source.kind, "npm.redirect")
        self.assertEqual(
            (hop.certificate.role, hop.certificate.name, hop.certificate.issuer),
            ("Served", "example wildcard", "Let's Encrypt"),
        )

    def test_behind_the_edge_an_npm_redirect_is_the_origins_not_the_edges(self):
        path = walk("shop.example.com")

        kinds = [(hop.step, hop.source.kind if hop.source else "") for hop in path.primary.hops]
        self.assertIn(("edge", "cloudflare.dns_record"), kinds)
        self.assertEqual(kinds[-1], ("redirect", "npm.redirect"))
        self.assertEqual(path.primary.hops[-2].name, "edge-1")

    def test_a_404_host_ends_the_path(self):
        end = walk("gone.example.com").ends_at

        self.assertEqual((end.step, end.label, end.source.kind), ("origin", "Answers 404", "npm.dead_host"))

    def test_a_stream_is_another_route_into_the_ingress_of_the_npm_that_forwards_it(self):
        (stream,) = ProviderInventory.objects.get(kind="npm.stream").records
        store("npm.stream", stream, {**stream, "connection_ref": "other-npm", "id": 41, "incoming_port": 2223})

        path = walk("app.example.com")

        self.assertEqual([route.port for route in path.routes], [None, 2222])
        forward = steps(path.routes[1])
        self.assertIn(("ingress", "port 2222"), forward)
        self.assertIn(("machine", "edge-1"), forward)
        self.assertEqual(serialize_path(path)["routes"][1]["port"], 2222)


class RelationTests(TestCase):
    def setUp(self):
        estate()

    def test_what_npm_holds_joins_the_names_it_serves_and_the_machine_it_forwards_to(self):
        for subject, relation, labels in (
            ("service:app.example.com", "Served with certificate", ("example wildcard",)),
            ("service:app.example.com", "Behind access list", ("staff",)),
            ("machine:edge-1", "Receives a forward through", ("TCP 2222 to 198.51.100.20:22",)),
        ):
            with self.subTest(relation), projection_scope():
                self.assertEqual(relationships_for(subject, principal=READER).labels(relation), labels)


class CertificateFindingTests(TestCase):
    def setUp(self):
        estate()

    def test_one_a_proxy_host_also_names_is_raised_once(self):
        expires = in_days(5)
        store("npm.certificate", certificate(expires, "app.example.com"))
        store(
            "npm.proxy_host",
            {
                "domain_names": ["app.example.com"],
                "forward_scheme": "http",
                "forward_host": "127.0.0.1",
                "forward_port": 8000,
                "connection_ref": NPM,
                "certificate": {"name": "example wildcard", "expires_on": expires},
            },
        )

        (finding,) = findings(principal=READER, rule="certificate-expiring")["findings"]

        self.assertTrue(finding["title"].startswith("NPM certificate"))


class DeliveryTests(TestCase):
    def setUp(self):
        estate()

    def test_key_material_never_reaches_the_api(self):
        record_inventory(
            {
                "npm.certificate": {
                    "ok": True,
                    "records": [{**certificate(in_days(60)), "meta": {"certificate_key": "PRIVATE"}}],
                }
            }
        )

        found = get_reading("npm.certificate")

        self.assertEqual(found["requires"], list(OBSERVATIONS["npm.certificate"].requires))
        self.assertIn(NginxProxyManager.CERTIFICATES_VIEW, found["requires"])
        self.assertNotIn("PRIVATE", str(found))
        self.assertEqual(found["items"][0]["name"], "example wildcard")
