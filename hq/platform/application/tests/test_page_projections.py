"""What the tailnet and connections pages draw, and what their registered reads return."""

from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.permissions import Tailscale
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.markup_testing import select, text
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import READER, connection, operator

from ..connections.context import connections_context
from ..field_masks import WHOLE_RECORD
from ..resources import (
    list_resource,
)
from ..security import cli_principal

NOW = timezone.now()


def store(kind, records, **extra):
    ProviderInventory.objects.update_or_create(
        kind=kind,
        defaults={
            "records": records,
            "reachable": True,
            "connected": True,
            "observed_at": NOW,
            "controller_id": "example-controller",
            **extra,
        },
    )


DEVICE = {
    "name": "example-host",
    "user": "someone@example.com",
    "tags": ["tag:server"],
    "addresses": ["100.64.0.5"],
    "online": True,
    "public_key": "example-public-key",
    "direct_endpoint": "198.51.100.7:41641",
    "last_handshake": (NOW - timedelta(minutes=1)).isoformat(),
    "rx_bytes": 2048,
    "tx_bytes": 1024,
}


def populate():
    store("tailscale.policy", [{"record": "policy"}])
    store("tailscale.device", [DEVICE])
    store("tailscale.dns", [{"record": "dns", "nameservers": ["100.64.0.5"]}])
    store("host.tailnet_lock", [{"record": "lock", "enabled": False}])
    # The credential reads devices but was refused users: a missing permission.
    store("tailscale.user", [], reachable=False, refusal="permission", error="Forbidden")
    connection("tailscale", "example-tailnet", endpoint="https://api.example.com", observed_at=NOW)
    connection("ssh", "example-host", endpoint="100.64.0.5:22", observed_at=NOW)


@override_settings(SEVERINO_SITE_HOST="hq.example.com")
class ConnectionProjectionTests(TestCase):
    def setUp(self):
        populate()
        operator(self.client)

    def test_how_hq_reaches_each_connection(self):
        rows = {
            item["connection_ref"]: item
            for item in list_resource("connections", principal=cli_principal(), fields=[WHOLE_RECORD])["items"]
        }

        ssh = rows["example-host"]["reach"]
        self.assertEqual(ssh["network"], "tailnet")
        self.assertEqual(ssh["machine"]["name"], "example-host")
        self.assertEqual(ssh["peer_path"], "direct")
        self.assertEqual(ssh["direct_endpoint"], "198.51.100.7:41641")
        self.assertEqual(ssh["summary"], "Tailnet at example-host")
        api = rows["example-tailnet"]["reach"]
        self.assertEqual(api["network"], "public")
        self.assertEqual(api["summary"], "Internet")
        self.assertIsNone(api["peer_path"])

    def test_a_controller_that_is_the_machine_reached_is_said_once(self):
        connection("ssh", "example-host-shell", endpoint="100.64.0.5:22", controller_id="Example-Host")

        said = text(self.client.get(reverse("control_plane:connections")))

        self.assertIn("example-controller", said)
        self.assertNotIn("Example-Host", said)

    def test_what_more_scope_would_show(self):
        rows = {
            item["connection_ref"]: item
            for item in list_resource("connections", principal=cli_principal(), fields=[WHOLE_RECORD])["items"]
        }

        self.assertEqual(
            rows["example-tailnet"]["would_also_see"],
            [f"Would also see Tailnet user with {Tailscale.USERS_READ}"],
        )
        sights = {read["sight"]["kind"]: read["sight"] for read in rows["example-tailnet"]["reads"] if read["sight"]}
        self.assertEqual(sights["tailscale.device"]["freshness"], "current")

    def test_a_connection_that_only_changes_says_what_it_changes_under_changes(self):
        """A write-only credential (a vault certificates are published to) is
        Working with nothing to read: what it changes is said under Changes,
        as on every row, never inside what it reads."""

        from ..entity_links import connection_anchor

        connection("onepassword", "example-vault", endpoint="https://vault.example.com", observed_at=NOW)

        response = self.client.get(reverse("control_plane:connections"))

        rows = connections_context(principal=cli_principal()).rows
        (row,) = [row for row in rows if row.instance.connection_ref == "example-vault"]
        self.assertEqual(row.reads, ())
        self.assertTrue(row.changes)
        (drawn,) = select(response, "id", connection_anchor("example-vault"))
        changes = " ".join(block.words for block in select(response, "data-label", "Changes"))
        for state in row.changes:
            self.assertIn(state.ability.label, changes)
            self.assertNotIn(state.ability.label, drawn.words)
        self.assertNotIn("Last read", drawn.words)

    def test_a_read_asked_for_shows_on_its_row(self):
        self.client.post(reverse("control_plane:read_now"), form_keyed({"connection_ref": "example-tailnet"}))

        rows = {
            item["connection_ref"]: item
            for item in list_resource("connections", principal=cli_principal(), fields=[WHOLE_RECORD])["items"]
        }
        self.assertIsNotNone(rows["example-tailnet"]["read_requested_at"])
        self.assertIsNone(rows["example-host"]["read_requested_at"])
        self.assertContains(self.client.get(reverse("control_plane:connections")), "Refresh requested")

    def test_a_reader_sees_no_read_now(self):
        reader = READER

        found = connections_context(principal=reader)

        self.assertIsNone(found.read_all)
        self.assertTrue(all(row.read_now is None for row in found.rows))
