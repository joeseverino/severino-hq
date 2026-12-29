"""The edge, the tailnet's policy and the host's firewall, each judged as it is read."""

from django.test import TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory

from ..checks import Standing
from ..connections.security import estate_readings, tailnet_policy_reading

HOST = "hq.example.test"


def read(kind, **record):
    ProviderInventory.objects.update_or_create(
        kind=kind, defaults={"observed_at": timezone.now(), "records": [record], "reachable": True}
    )


@override_settings(SEVERINO_ENFORCE_TRUSTED_NETWORK=True, ALLOWED_HOSTS=[HOST])
class JudgedReadingTests(TestCase):
    def test_a_caddy_route_not_read_is_neither_open_nor_closed(self):
        for standing, admits in (
            (Standing.MET, ["100.64.0.0/10", "127.0.0.0/8"]),
            (Standing.UNMET, ["0.0.0.0/0", "::/0"]),
            (Standing.UNMET, ["100.64.0.0/10", "192.168.0.0/16"]),
            (Standing.UNAVAILABLE, None),
        ):
            with self.subTest(admits=admits):
                read("caddy.route", connection_ref="example-server", domain=HOST, admits=admits)
                self.assertEqual(estate_readings(HOST)[0].standing, standing)

    def test_an_allow_all_tailnet_rule_is_unmet_although_read(self):
        read("tailscale.policy", record="policy", grants=[{"src": ["*"], "dst": ["*"], "ip": ["*"]}])

        self.assertEqual(tailnet_policy_reading().standing, Standing.UNMET)

    def test_the_firewall_is_met_only_where_the_kernel_requires_the_interface(self):
        """An address on the tailnet is a field the sender writes, so admitting
        on it alone is unmet, and accepting without a drop says so."""

        said = set()
        for requires, drops, standing in (
            (True, True, Standing.MET),
            (True, False, Standing.MET),
            (False, False, Standing.UNMET),
        ):
            with self.subTest(requires=requires, drops=drops):
                read(
                    "host.firewall",
                    record="interface-binding",
                    interface="tailscale0",
                    accept_requires_interface=requires,
                    foreign_interface_dropped=drops,
                )
                _edge, firewall = estate_readings(HOST)
                self.assertEqual(firewall.standing, standing)
                said.add(firewall.detail)
        self.assertEqual(len(said), 3)
