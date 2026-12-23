"""A service's state says what was checked, and what answers behind its proxy."""

from datetime import timedelta
from ipaddress import ip_network
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import declare

from ..projection import projection_scope
from ..service_context import part_rows
from ..service_declarations import _aliases
from ..services import _points_nowhere, find_service
from ..whereabouts import Origin


def in_place(key: str, kind: str, spec: dict) -> ManagedResource:
    """A record HQ set and the last reading found as set."""

    return declare(
        key,
        kind,
        spec,
        generation=1,
        observed_generation=1,
        last_observed_at=timezone.now(),
        conditions=[{"type": "Ready", "status": True, "reason": "Observed", "message": ""}],
    )


# 198.51.100.0/24 stands for an address in use; 192.0.2.0/24 stays parked.
IN_USE = mock.patch("hq.platform.application.reach.DOCUMENTATION", (ip_network("192.0.2.0/24"),))


@IN_USE
class ServiceHealthTests(TestCase):
    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        declare("lab-1", "machine", {"name": "lab-1", "addresses": ["198.51.100.10"]})
        in_place("app-dns", "adguard.rewrite", {"domain": "app.example.com", "answer": "198.51.100.10"})

    def proxy(self, port: int = 8080) -> None:
        in_place(
            "example-wildcard",
            "tls.certificate",
            {"certificate_name": "example", "domains": ["*.example.com"]},
        )
        in_place(
            "app-proxy",
            "npm.proxy_host",
            {
                "domain_names": ["app.example.com"],
                "forward_scheme": "http",
                "forward_host": "198.51.100.10",
                "forward_port": port,
            },
        )

    def test_a_state_says_what_was_checked_and_never_that_a_service_is_healthy(self):
        def says(label, state, *details):
            with projection_scope():
                health = find_service("app.example.com").health
            with self.subTest(label, details=details):
                self.assertEqual((health.state, health.label), (state, label))
                for detail in details:
                    self.assertIn(detail, health.detail)

        def running(name, port, **reading):
            store(
                "portainer.container", {"host": "lab-1", "name": name, "ports": [port], "state": "running", **reading}
            )

        unread = "HQ does not read what runs there"
        says("DNS record only", None)
        # Behind a proxy HQ only reads, on a machine it knows and one it does not.
        for upstream in ("198.51.100.10:8080", "203.0.113.9:8080"):
            store(
                "caddy.route",
                {
                    "connection_ref": "lab-1",
                    "upstream": upstream,
                    "domain": "app.example.com",
                    "to_requested_host": False,
                },
            )
            says("In place", None, upstream, unread)
        ProviderInventory.objects.all().delete()
        self.proxy()
        # Configured is not healthy: nothing behind the proxy was read running.
        says("In place", None, "DNS record and proxy are in place", unread)
        running("other", 9000)
        says(
            "Nothing on that port",
            "attention",
            "forwards to 198.51.100.10:8080",
            "no container on lab-1 publishes that port",
        )
        running("app", 8080)
        says("Running", "good", "forward to app on lab-1")
        running("app", 8080, status="Up 2 hours (healthy)")
        says("Health check passing", "good")

    def test_a_health_read_from_an_out_of_date_reading_says_so_and_asserts_nothing_live(self):
        self.proxy(8080)
        store(
            "portainer.container",
            {"host": "lab-1", "name": "app", "ports": [8080], "state": "running", "status": "Up 2 hours (healthy)"},
            observed_at=timezone.now() - timedelta(days=30),
        )

        with projection_scope():
            service = find_service("app.example.com")
            health = service.health
            steps = {row.label: row.health for row in part_rows(service, service.path.primary) if row.hop}

        self.assertEqual((health.state, health.label), ("attention", "Out of date"))
        self.assertTrue(health.detail.startswith("Health check passing when last read"), health.detail)
        self.assertEqual(steps["Container"], ("Running when last read", "neutral"))


class NameTests(SimpleTestCase):
    def test_an_address_reserved_for_documentation_or_none_at_all_is_a_wiring_fault(self):
        """A record that exists is not a name that answers: a parked one is declared and in place too."""
        for address, parked in (
            ("192.0.2.1", True),
            ("203.0.113.9:443", True),
            ("0.0.0.0", True),
            ("10.0.0.9:8000", False),
            ("example.pages.dev", False),
        ):
            with self.subTest(address):
                self.assertEqual(bool(_points_nowhere(Origin(address=address))), parked)
        self.assertEqual(_points_nowhere(None), "")

    def test_only_www_at_the_apexs_own_address_folds_into_it(self):
        """Every other name sharing an address is another service on one host, and two addresses are two places."""
        apex = {"example.com": "203.0.113.9"}
        for origins, folded in (
            ({**apex, "www.example.com": "203.0.113.9"}, {"www.example.com": "example.com"}),
            ({**apex, "www.example.com": "203.0.113.10"}, {}),
            ({**apex, "mail.example.com": "203.0.113.9"}, {}),
            ({"www.example.com": "203.0.113.9"}, {}),
        ):
            with self.subTest(origins):
                self.assertEqual(_aliases(set(origins), origins), folded)
