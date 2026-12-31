"""A service's state says what was checked, and what answers behind its proxy."""

from datetime import timedelta
from ipaddress import ip_network
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import declare

from .. import readings
from ..projection import projection_scope
from ..service_context import missing_facets, walked
from ..service_declarations import _aliases
from ..service_list import listed_service
from ..services import find_service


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
        route = {"connection_ref": "lab-1", "domain": "app.example.com", "upstream": f"198.51.100.10:{port}"}
        store("caddy.route", route)

    def test_a_state_says_what_was_checked_and_never_that_a_service_is_healthy(self):
        def says(label, state):
            with projection_scope():
                health = find_service("app.example.com").health
            with self.subTest(label):
                self.assertEqual((health.state, health.label), (state, label))

        def running(name, port, **reading):
            store(
                "portainer.container", {"host": "lab-1", "name": name, "ports": [port], "state": "running", **reading}
            )

        # No connection read the machine's proxy, so what answers there is unknown.
        says("Not checked", None)
        site = {"connection_ref": "lab-1", "upstream": "198.51.100.10:9000", "domain": "other.example.com"}
        store("caddy.route", site)
        says("No proxy host", "attention")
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
            says("Not checked", None)
        ProviderInventory.objects.all().delete()
        self.proxy()
        # Configured is not healthy: nothing behind the proxy was read running.
        says("Not checked", None)
        running("other", 9000)
        says("No container", "attention")
        running("app", 8080)
        says("Up", "good")
        # HQ, which nothing declares or read, answered this.
        with override_settings(SEVERINO_SITE_HOST="hq.example.com"), projection_scope():
            own = listed_service("hq.example.com")
            self.assertEqual((own.is_hq, own.health.label), (True, "Up"))

    def test_a_name_only_a_route_hq_reads_serves_is_a_service_on_its_container(self):
        """Its route is in a server's own files, so no declaration of HQ's names it."""

        route = {"connection_ref": "lab-1", "upstream": "198.51.100.10:8080", "domain": "git.example.com"}
        store("caddy.route", dict(route, to_requested_host=False))
        store("portainer.container", {"host": "lab-1", "name": "app", "ports": [8080], "state": "running"})
        with projection_scope():
            service = find_service("git.example.com")
        self.assertEqual((service.origin.container, service.container.name), ("app", "app"))

    def test_a_site_stands_as_it_answered_when_its_route_was_read(self):
        """Never as its server's last publish found it, however its name is led to it."""

        site = {"name": "app.example.com", "answers": True}
        readings.record(f"{readings.SITES_ANSWERED}lab-1", {"at": timezone.now().isoformat(), "sites": [site]})
        container = {"host": "lab-1", "name": "app", "ports": [8080], "state": "running"}
        checked = {**container, "status": "Up 2 hours (healthy)"}
        now, old = timezone.now(), timezone.now() - timedelta(days=30)
        for answers, at, behind, label, state in (
            (None, now, None, "Not checked", None),
            (True, now, None, "Up", "good"),
            (False, now, None, "Did not answer", None),
            (True, old, None, "Out of date", "attention"),
            (False, old, None, "Out of date", "attention"),
            (True, now, container, "Up", "good"),
            (False, now, container, "Did not answer", None),
            (False, now, checked, "Up", "good"),
        ):
            route = {"connection_ref": "lab-1", "domain": "app.example.com", "upstream": "198.51.100.10:8080"}
            store("caddy.route", {**route, "answers": answers}, observed_at=at)
            if behind:
                store("portainer.container", behind)
            with self.subTest(answers=answers, at=at, behind=behind), projection_scope():
                health = find_service("app.example.com").health
                self.assertEqual((health.label, health.state), (label, state))

    def test_a_sites_answer_is_as_old_as_its_own_reading(self):
        """Where only a server's last publish says where the name led, that publish may be long ago."""

        ManagedResource.objects.filter(key="app-dns").delete()
        route = {"connection_ref": "lab-1", "domain": "app.example.com", "upstream": "198.51.100.10:8080"}
        store("caddy.route", {**route, "answers": True})
        old = timezone.now() - timedelta(days=30)
        site = {"name": "app.example.com", "answers": True, "address": "198.51.100.10"}
        readings.record(f"{readings.SITES_ANSWERED}lab-1", {"at": old.isoformat(), "sites": [site]}, observed_at=old)
        with projection_scope():
            health = find_service("app.example.com").health
        self.assertEqual((health.label, health.state), ("Up", "good"))

    def test_a_site_no_dns_record_hq_reads_names_is_reached_where_its_server_found_it_led(self):
        ManagedResource.objects.filter(key="app-dns").delete()
        self.proxy()
        declare("example-app", "caddy.route", {"connection_ref": "lab-1", "domain": "app.example.com"})
        site = {"name": "app.example.com", "answers": True, "address": "198.51.100.10"}
        with projection_scope():
            self.assertIn("dns", [facet.id for facet in missing_facets(find_service("app.example.com"))])
        readings.record(f"{readings.SITES_ANSWERED}lab-1", {"at": timezone.now().isoformat(), "sites": [site]})
        with projection_scope():
            service = find_service("app.example.com")
            self.assertEqual(
                [hop.step for hop in service.path.primary.hops][:4], ["dns", "network", "machine", "ingress"]
            )
            self.assertEqual(service.path.machine, "lab-1")
            self.assertNotIn("dns", [facet.id for facet in missing_facets(service)])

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
            steps = {hop.label: hop.states for hop in walked(service, service.path.primary).hops}

        self.assertEqual((health.state, health.label), (None, "Not read"))
        self.assertTrue(health.detail.startswith("Running when last read"), health.detail)
        self.assertEqual([(str(said), said.tone) for said in steps["Container"]], [("Not read", "neutral")])


class NameTests(SimpleTestCase):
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
