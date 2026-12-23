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
from ..record_errors import RecordNotFound
from ..resources import (
    get_resource,
    list_resource,
)
from ..security import cli_principal
from ..tailnet_context import TailnetContext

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


POLICY = {
    "record": "policy",
    "settings": {"devicesApprovalOn": False, "devicesKeyDurationDays": 90},
    "dns": {"dns": ["100.64.0.5"], "magicDNS": True},
    "hosts": {"example-host": "100.64.0.5"},
    "groups": [
        {"name": "group:admins", "members": ["someone@example.com"]},
        {"name": "group:empty", "members": []},
    ],
    "tags": [{"name": "tag:server", "owners": ["group:admins"]}],
    "grants": [
        {"src": ["group:admins"], "dst": ["example-host"], "ip": ["tcp:22"]},
        {"src": ["group:empty"], "dst": ["tag:server"], "ip": ["tcp:443"]},
    ],
    "tests": [{"src": "group:admins", "accept": ["example-host:22"]}],
    "ssh_rules": [{"src": ["group:admins"], "dst": ["tag:server"], "users": ["root"], "action": "check"}],
    "app_connectors": [{"name": "example-connector", "connectors": ["tag:server"], "domains": ["example.org"]}],
}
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
    store("tailscale.policy", [POLICY])
    store("tailscale.device", [DEVICE])
    store("tailscale.dns", [{"record": "dns", "nameservers": ["100.64.0.5"]}])
    store("host.tailnet_lock", [{"record": "lock", "enabled": False}])
    # The credential reads devices but was refused users: a missing permission.
    store("tailscale.user", [], reachable=False, refusal="permission", error="Forbidden")
    connection("tailscale", "example-tailnet", endpoint="https://api.example.com", observed_at=NOW)
    connection("ssh", "example-host", endpoint="100.64.0.5:22", observed_at=NOW)


class TailnetProjectionTests(TestCase):
    def setUp(self):
        populate()
        operator(self.client)

    def test_the_page_and_the_read_are_one_projection(self):
        response = self.client.get(reverse("control_plane:tailnet"))

        found = response.context["view"].tailnet
        self.assertIsInstance(found, TailnetContext)
        read = list_resource("tailnet", principal=cli_principal())
        self.assertEqual(read["count"], 1)
        self.assertEqual(found.as_dict(cli_principal()), read["items"][0])

    def test_the_read_carries_what_the_page_shows_and_what_it_does_not(self):
        (tailnet,) = list_resource("tailnet", principal=cli_principal())["items"]

        self.assertTrue(tailnet["known"])
        self.assertEqual(tailnet["counts"], {"grants": 2, "groups": 2, "tags": 1, "tests": 1})
        settings = {item["label"]: item for item in tailnet["settings"]}
        self.assertEqual(settings["New devices"]["value"], "Join without approval")
        self.assertEqual(settings["Resolves through"]["machines"][0]["link"]["label"], "example-host (100.64.0.5)")
        self.assertEqual(tailnet["grants"][0]["ports"], [{"entry": "tcp:22", "name": "SSH"}])
        self.assertEqual(tailnet["grants"][0]["destinations"][0]["link"]["label"], "example-host")
        self.assertEqual(tailnet["ssh_rules"][0]["action"], "check")
        self.assertEqual(tailnet["tags"][0]["machines"][0]["label"], "example-host")
        self.assertEqual(tailnet["app_connectors"][0]["domains"], ["example.org"])
        self.assertEqual(tailnet["tests"][0]["accept"], ["example-host:22"])
        rules = {finding["rule"] for finding in tailnet["findings"]}
        self.assertIn("devices-join-without-approval", rules)
        self.assertIn("empty-group-granted", rules)
        (unread,) = [item for item in tailnet["unread"] if item["kind"] == "tailscale.user"]
        self.assertEqual(unread["refusal"], "permission")
        self.assertEqual(unread["remedy"], "Add users:read to see Tailnet user")

    def test_nothing_read_is_said_as_not_read(self):
        ProviderInventory.objects.filter(kind="tailscale.policy").delete()

        (tailnet,) = list_resource("tailnet", principal=cli_principal())["items"]
        response = self.client.get(reverse("control_plane:tailnet"))

        self.assertFalse(tailnet["known"])
        self.assertIn("tailscale.policy", {item["kind"] for item in tailnet["unread"]})
        self.assertContains(response, "Tailnet policy not read yet.")


@override_settings(SEVERINO_SITE_HOST="hq.example.com")
class ConnectionProjectionTests(TestCase):
    def setUp(self):
        populate()
        operator(self.client)

    def test_one_connection_reads_as_its_row(self):
        read = list_resource("connections", principal=cli_principal(), fields=[WHOLE_RECORD])
        row = get_resource("connections", "example-host", principal=cli_principal())

        self.assertEqual(row, next(item for item in read["items"] if item["connection_ref"] == "example-host"))
        with self.assertRaises(RecordNotFound):
            get_resource("connections", "no-such-connection", principal=cli_principal())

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
        self.assertEqual(ssh["summary"], "Reached over the tailnet at example-host")
        api = rows["example-tailnet"]["reach"]
        self.assertEqual(api["network"], "public")
        self.assertEqual(api["summary"], "Reached over the internet")
        self.assertIsNone(api["peer_path"])

    def test_a_controller_that_is_the_machine_reached_is_said_once(self):
        connection("ssh", "example-host-shell", endpoint="100.64.0.5:22", controller_id="Example-Host")

        said = text(self.client.get(reverse("control_plane:connections")))

        self.assertIn("via example-controller", said)
        self.assertNotIn("via Example-Host", said)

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
        self.assertContains(self.client.get(reverse("control_plane:connections")), "Read asked")

    def test_a_reader_sees_no_read_now(self):
        reader = READER

        found = connections_context(principal=reader)

        self.assertIsNone(found.read_all)
        self.assertTrue(all(row.read_now is None for row in found.rows))
