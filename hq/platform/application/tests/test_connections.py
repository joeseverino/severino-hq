"""The connection sweep: what HQ can reach, and everything derived from it.

Two properties hold this together. HQ never stores a credential: only the
report that one exists and what it answered. And every menu asking "which
machine" or "which domain" is derived from that report, so an estate grows by
being given a credential rather than by anything here being edited.
"""

from datetime import timedelta
from ipaddress import ip_network
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ProviderConnection
from hq.domains.control_plane.observations.host import RENDER_STATUS_KIND
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.observations.r2 import BACKUP_KIND
from hq.domains.control_plane.provider_spec import NameContext
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.application.inventory_testing import store
from hq.platform.application.markup_testing import text
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.report_testing import certificate_served
from hq.platform.core.testing import connection, declare, operator

from ..adoption import manages_through
from ..cadence import ControllerSweepCommand, request_controller_sweep
from ..connections.catalog import connection_catalog
from ..connections.context import connections_context
from ..connections.lifecycle import Lifecycle
from ..connections.reachable import connections_for, reachable_through
from ..connections.rows import from_vault
from ..derivation_testing import frozen
from ..naming import name_context
from ..outward_links import OUTSIDE, link_choices, outward_links
from ..provider_choices import container
from ..report_testing import bridged, report_connections
from ..security import cli_principal
from ..service_facets import ServiceFacet
from .sentinel import CONNECTION, SentinelMixin, plant_credentials

A_PORTAINER = {
    "connection_ref": "a-portainer",
    "provider": "portainer",
    "endpoint": "https://portainer.example",
    "reaches": ["a-docker-host", "a-cloud-host"],
    "ok": True,
    "probed": True,
    "detail": "2 of 2 environments reachable.",
}
A_CLOUDFLARE_TOKEN = {
    "connection_ref": "example-cloudflare",
    "provider": "cloudflare_api",
    "endpoint": "https://api.cloudflare.com/client/v4",
    "reaches": ["example.com", "example.net"],
    "ok": True,
    "probed": True,
    "detail": "2 zones.",
}


def sweep(*connections, controller_id="a-controller"):
    return report_connections(list(connections), controller_id=controller_id)


class RecordingTests(TestCase):
    def test_a_connection_a_report_leaves_out_is_kept_marked_and_offered_nowhere(self):
        """A credential lost from the vault looks like one never added, so HQ
        goes on saying there was one, and no menu or press acts through it."""

        kept = A_CLOUDFLARE_TOKEN["connection_ref"]
        sweep(A_PORTAINER, {**A_CLOUDFLARE_TOKEN, "manages": True})
        self.assertTrue(manages_through()("cloudflare.zone", kept))

        sweep(A_PORTAINER)

        lost = ProviderConnection.objects.get(connection_ref=kept)
        self.assertEqual((lost.unreported_at is None, lost.reachable), (False, False))
        self.assertEqual((connections_for("cloudflare_api"), reachable_through("cloudflare_api")), ((), ()))
        self.assertFalse(manages_through()("cloudflare.zone", kept))
        with self.assertRaises(ValidationError):
            request_controller_sweep(ControllerSweepCommand(connection_refs=(kept,)))

        sweep(A_PORTAINER, A_CLOUDFLARE_TOKEN)
        self.assertEqual([row.connection_ref for row in connections_for("cloudflare_api")], [kept])

    def test_a_vault_is_named_only_where_a_machine_reads_one(self):
        """A connection's item or its renderer's answer from Connect says so,
        each for its own controller, and any other machine keeps its own."""

        self.assertEqual(from_vault(), frozenset())
        sweep(A_PORTAINER, controller_id="keeps")
        self.assertEqual(from_vault(), frozenset())
        sweep(A_CLOUDFLARE_TOKEN | {"store": {"vault": "Example", "item": "example"}}, controller_id="reads")
        attempt = {"at": timezone.now().isoformat(), "outcome": "current"}
        status = {"last_attempt": attempt, "connect": {"version": "1.8.1"}}
        store(RENDER_STATUS_KIND, {"renderer": "hq", "state": "read", "status": status}, controller_id="new")
        self.assertEqual(from_vault(), frozenset({"reads", "new"}))
        # A cleared runtime directory reports none at all, which moves no credential.
        sweep(controller_id="reads")
        self.assertEqual(from_vault(), frozenset({"reads", "new"}))
        # One that keeps its own now still has the row of the item it read.
        sweep(A_PORTAINER, controller_id="reads")
        self.assertEqual(from_vault(), frozenset({"new"}))

    def test_one_controller_does_not_erase_another_and_the_two_are_told_apart(self):
        """Two controllers render two vaults, and a ref means what its own says."""

        operator(self.client)
        page = reverse("control_plane:connections")
        sweep(A_PORTAINER, controller_id="a-controller")
        self.assertNotIn("via a-controller", text(self.client.get(page)))

        sweep(A_CLOUDFLARE_TOKEN, controller_id="another-controller")

        self.assertEqual(ProviderConnection.objects.count(), 2)
        shown = text(self.client.get(page))
        self.assertIn("via a-controller", shown)
        self.assertIn("via another-controller", shown)

    def test_an_endpoint_that_could_carry_a_credential_is_never_stored(self):
        for endpoint in ("https://operator:secret@example.test/api", "https://api.example.test/v1?token=secret"):
            with self.subTest(endpoint), self.assertRaisesRegex(ValueError, "private URL parts"):
                sweep(A_PORTAINER, {**A_CLOUDFLARE_TOKEN, "endpoint": endpoint})
            self.assertEqual(ProviderConnection.objects.count(), 0)


class DerivationTests(TestCase):
    def test_a_menu_is_what_the_connections_reach_once_each_and_a_broken_one_is_offered_last(self):
        """A machine running nothing is still offered. A broken connection is too,
        because it is the one that already exists, and it says so."""

        sweep(
            {**A_PORTAINER, "connection_ref": "a-broken-one", "ok": False},
            {**A_PORTAINER, "connection_ref": "b-portainer", "reaches": ["a-docker-host"]},
            A_PORTAINER,
        )

        choices = container(NameContext())

        self.assertEqual([value for value, _ in choices["host"]], ["a-cloud-host", "a-docker-host"])
        refs = choices["connection_ref"]
        self.assertEqual([ref for ref, _ in refs], ["a-portainer", "b-portainer", "a-broken-one"])
        self.assertIn(f"({Lifecycle.UNREACHABLE.label.lower()})", dict(refs)["a-broken-one"])

    def test_a_reading_that_answered_through_a_connection_keeps_it_current(self):
        """An answer through a connection proves its credential worked when it
        came, so a probe long past is out of date only while nothing answers."""

        from ..connections.lifecycle import WORKING, connection_standing

        with frozen(timezone.now() - timedelta(days=30)):
            sweep(A_PORTAINER)
        row = ProviderConnection.objects.get()
        self.assertEqual(connection_standing(row), Lifecycle.STALE)

        store(CONTAINER_KIND)
        self.assertIn(connection_standing(row), WORKING)

    def test_a_connection_no_probe_reads_stands_as_its_last_use_proves(self):
        """An authority stands working once a certificate was issued through
        it, and an event socket while its channel is heard; silent past its
        cadence, the socket is not answering. Unused, each is not tested."""

        from hq.platform.core.testing import channel_heard

        from ..connections.lifecycle import connection_standing

        unprobed = {"reaches": [], "ok": True, "probed": False, "detail": "No probe for this kind of connection."}
        sweep(
            {**unprobed, "connection_ref": "example-ca", "provider": "acme", "endpoint": "https://ca.example/dir"},
            {
                **unprobed,
                "connection_ref": "example-events",
                "provider": "cloudflare_events",
                "endpoint": "wss://e.example",
            },
        )
        authority, socket = (
            ProviderConnection.objects.get(provider="acme"),
            ProviderConnection.objects.get(provider="cloudflare_events"),
        )
        self.assertEqual(connection_standing(authority), Lifecycle.UNPROBED)
        self.assertEqual(connection_standing(socket), Lifecycle.UNPROBED)

        issued = timezone.now() - timedelta(days=20)
        declare("example-certificate", "tls.certificate", status=certificate_served(not_before=issued.isoformat()))
        channel_heard()
        self.assertEqual(connection_standing(authority), Lifecycle.REACHABLE)
        self.assertEqual(connection_standing(socket), Lifecycle.REACHABLE)

        from ..connections.lifecycle import connection_use

        self.assertEqual(connection_use(authority).at, issued)

        channel_heard(silent=True)
        self.assertEqual(connection_standing(socket), Lifecycle.UNREACHABLE)


class ConnectionPageTests(SentinelMixin, TestCase):
    @staticmethod
    def row(ref):
        rows = connections_context(principal=cli_principal()).rows
        return next(row for row in rows if row.instance.connection_ref == ref)

    def setUp(self):
        self.user = operator(self.client)

    def test_a_row_offers_no_command_that_deletes_what_its_connection_holds(self):
        """Deleting what a connection holds is its family's Manage page's,
        never a button at rest beside the routine read."""

        from dataclasses import replace

        from ..action_links import Press, offer

        sweep(A_PORTAINER)
        view = connection_catalog(principal=cli_principal())[0].connections[0]
        deletes = offer(Press("calendar.entry.delete", "1", name="remove"), cli_principal())
        self.assertIsNotNone(deletes)

        self.assertNotIn(deletes, replace(view, actions=(*view.actions, deletes)).row_actions)

    def test_a_row_tallies_what_a_sweep_reads_and_nothing_the_credential_only_changes(self):
        sweep(A_CLOUDFLARE_TOKEN)

        row = self.row("example-cloudflare")
        self.assertEqual(
            len([read for read in row.reads if read.sight]), sum(count for count, _state in row.sight.tally)
        )
        self.assertNotIn(PROVIDERS["tls.certificate"].label, [read.label for read in row.reads])

    def test_a_reading_no_subject_joins_shows_its_newest_record_on_its_connection(self):
        """Its records reach no other page, so the row that read them names the
        newest, by when it happened: what it is, what it holds and when."""

        sweep(
            {"connection_ref": "example-backups", "provider": "r2", "endpoint": "https://backups.example", "ok": True},
            controller_id="example-controller",
        )
        now = timezone.now()
        copy = {"connection_ref": "example-backups", "bucket": "example-backups", "size_bytes": 2048, "copies": 2}
        store(
            BACKUP_KIND,
            {**copy, "key": "examplenewer", "uploaded_at": (now - timedelta(hours=1)).isoformat()},
            {**copy, "key": "exampleolder", "uploaded_at": (now - timedelta(days=1)).isoformat()},
        )

        response = self.client.get(reverse("control_plane:connections"))

        row = self.row("example-backups")
        (read,) = [read for read in row.reads if read.sight is not None and read.sight.kind == BACKUP_KIND]
        self.assertIn("examplenewer", text(response))
        self.assertNotIn("exampleolder", text(response))
        self.assertEqual(read.newest_at, now - timedelta(hours=1))

    def test_a_read_only_backup_connection_says_how_to_let_hq_upload(self):
        """No record HQ declares is kept through it, and HQ still writes there."""

        sweep({"connection_ref": "example-backups", "provider": "r2", "endpoint": "https://b.example", "ok": True})

        page = text(self.client.get(reverse("control_plane:connections")))

        self.assertIn("connect r2 connection_ref=example-backups manages=yes", page)

    def test_the_page_never_carries_a_secret(self):
        plant_credentials()

        response = self.client.get(reverse("control_plane:connections"))

        self.assertContains(response, CONNECTION)
        self.assertNoSentinel(response.content)

    def test_a_connection_of_a_provider_hq_does_not_declare_is_not_kept(self):
        sweep(A_PORTAINER, {**A_CLOUDFLARE_TOKEN, "provider": "example_retired"})

        response = self.client.get(reverse("control_plane:connections"))

        self.assertContains(response, "a-portainer")
        self.assertNotContains(response, A_CLOUDFLARE_TOKEN["connection_ref"])


class OfferTests(TestCase):
    """What HQ offers for a name, given what it can actually reach.

    An offer that cannot work is worse than no offer, and an account nobody
    could look into is not one that holds nothing: a token expiring rules out
    no public name.
    """

    def test_public_dns_and_a_certificate_are_offered_where_a_credential_could_reach_the_zone(self):
        connection("adguard")
        connection("ssh")
        store("cloudflare.dns_record")
        elsewhere, held = "probe.invalid", "probe.example.com"
        unanswered = {**A_CLOUDFLARE_TOKEN, "reaches": []}
        for case, reported, hostname, offered in (
            ("never swept", (), held, True),
            ("in a zone it reaches", (A_CLOUDFLARE_TOKEN,), held, True),
            ("in none", (A_CLOUDFLARE_TOKEN,), elsewhere, False),
            ("the token expired", ({**unanswered, "ok": False},), held, True),
            ("not probed", ({**unanswered, "probed": False},), held, True),
        ):
            with self.subTest(case):
                ProviderConnection.objects.filter(provider="cloudflare_api").delete()
                if reported:
                    sweep(*reported)
                context = name_context(hostname)
                dns, certificate = (
                    ServiceFacet(id=facet, label=facet.title(), context=context) for facet in ("dns", "certificate")
                )
                self.assertEqual("cloudflare.dns_record" in dict(dns.declarable), offered)
                self.assertEqual("tls.certificate" in dict(certificate.declarable), offered)
                # What works is offered in its place, and why it is not is said.
                self.assertIn("adguard.rewrite", dict(dns.declarable))
                refused = dict(certificate.unavailable)
                self.assertEqual(bool(refused.get(PROVIDERS["tls.certificate"].label)), not offered)


class SeedTests(TestCase):
    """A form opens knowing the name and which zone holds it."""

    def test_a_form_opens_on_the_name_and_the_zone_that_holds_it(self):
        sweep({**A_CLOUDFLARE_TOKEN, "reaches": ["dev.example.com"]})

        def seeded(kind, hostname):
            return PROVIDERS[kind].seed(name_context(hostname))

        self.assertEqual(seeded("adguard.rewrite", "probe.invalid")["domain"], "probe.invalid")
        # The zone the credential holds, never a guess at the last two labels.
        self.assertEqual(seeded("cloudflare.dns_record", "probe.dev.example.com")["zone"], "dev.example.com")


class OutwardLinkChoiceTests(TestCase):
    def test_the_panel_shows_everything_until_a_person_chooses_and_each_choice_replaces_the_last(self):
        user = operator(self.client)
        sweep(A_PORTAINER, A_CLOUDFLARE_TOKEN)

        offered, curated = outward_links(user)
        self.assertFalse(curated)
        self.assertIn("https://portainer.example", [item["href"] for item in offered])
        self.assertEqual([item for item, _chosen in link_choices(user)], list(offered))

        for chosen in ("https://portainer.example", "/health/ready/"):
            self.client.post(reverse("dashboard_links"), form_keyed({"keys": chosen}))
            offered, curated = outward_links(user)
            self.assertEqual(([item["href"] for item in offered], curated), ([chosen], True))

    def test_a_site_is_offered_where_something_answers_a_browser_and_once(self):
        """A private service was offered nowhere, and a name nothing opens at was."""

        operator(self.client)
        sweep(
            {**A_PORTAINER, "endpoint": "https://portainer.example.com:443"},
            {**A_PORTAINER, "connection_ref": "a-loopback", "endpoint": "http://127.0.0.1:81"},
            {**A_PORTAINER, "connection_ref": "an-inbox", "endpoint": "wss://events.example.com/socket"},
        )
        for name, address in (("www", "198.51.100.7"), ("events", "100::"), ("parked", "192.0.2.1")):
            record = {"zone": "example.com", "record_type": "AAAA" if ":" in address else "A", "ttl": 1}
            declare(
                f"record-{name}", "cloudflare.dns_record", {**record, "name": f"{name}.example.com", "content": address}
            )
        read = {"connection_ref": "an-edge", "upstream": "a-container:3001"}
        store(
            "caddy.route",
            *({**read, "domain": f"{name}.example.com"} for name in ("status", "portainer", "*.apps")),
            {"connection_ref": "an-edge", "domain": "health.example.com"},
        )

        with mock.patch("hq.platform.application.reach.DOCUMENTATION", (ip_network("192.0.2.0/24"),)):
            offered = [item["href"] for item in outward_links()[0] if item["where"] == OUTSIDE]

        self.assertCountEqual(
            offered,
            [
                "https://portainer.example.com:443",
                "https://status.example.com",
                "https://www.example.com",
            ],
        )


class StepFailureRecordingTests(TestCase):
    def test_a_pass_says_what_it_could_not_finish_on_the_connection_that_carried_it(self):
        sweep(A_PORTAINER, controller_id="a-host")
        failed = {"subject": "a-portainer", "step": "SSH routes for a-portainer", "reason": "exit 126"}
        for case, steps, failing in (
            ("another connection's", {**failed, "subject": "not-a-connection"}, ()),
            ("its own", failed, ("SSH routes for a-portainer (exit 126)",)),
            # A pass that finished everything clears the last one.
            ("none", None, ()),
        ):
            with self.subTest(case):
                bridged("steps", [steps] if steps else [], controller_id="a-host")
                found = connection_catalog(principal=cli_principal())[0].connections[0]
                # The probe still says the credential works: the two disagree.
                said = tuple(fact.value for fact in found.instance.facts if fact.label == "Could not finish")
                self.assertEqual((said, found.instance.status), (failing, "good"))


class DependsOnceTests(TestCase):
    def test_a_declaration_that_is_the_same_thing_as_a_target_is_listed_once_by_name(self):
        for name in ("example.com", "example.net"):
            declare(name.replace(".", "-"), "cloudflare.zone", {"zone": name})
        declare(
            "www-record",
            "cloudflare.dns_record",
            {
                "zone": "example.com",
                "name": "www.example.com",
                "record_type": "CNAME",
                "content": "example.com",
                "connection_ref": "example-cloudflare",
            },
        )
        sweep(A_CLOUDFLARE_TOKEN)

        instances = [
            item.instance for group in connection_catalog(principal=cli_principal()) for item in group.connections
        ]

        (found,) = [instance for instance in instances if instance.label == "example-cloudflare"]
        self.assertEqual([link.label for link in found.dependencies], ["www.example.com at example.com"])
