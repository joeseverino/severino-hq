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
    def test_a_widened_proxy_policy_is_unmet(self):
        read(
            "npm.proxy_host",
            domain_names=[HOST],
            forward_scheme="http",
            forward_host="192.0.2.10",
            forward_port=8000,
            access_list_id=7,
            access_policy={
                "name": "Too broad",
                "satisfy_any": False,
                "pass_auth": False,
                "authorization_count": 0,
                "clients": [{"directive": "allow", "address": "0.0.0.0/0"}],
            },
        )
        edge, _firewall = estate_readings(HOST)

        self.assertEqual(edge.standing, Standing.UNMET)

    def test_an_allow_all_tailnet_rule_is_unmet_although_read(self):
        read("tailscale.policy", record="policy", grants=[{"src": ["*"], "dst": ["*"], "ip": ["*"]}])

        self.assertEqual(tailnet_policy_reading().standing, Standing.UNMET)

    def test_the_firewall_is_met_only_where_the_kernel_requires_the_interface(self):
        """An address on the tailnet is a field the sender writes, so admitting
        on it alone is unmet, and accepting without a drop says so."""

        for requires, drops, standing, said in (
            (True, True, Standing.MET, ""),
            (True, False, Standing.MET, "has no rule that drops"),
            (False, False, Standing.UNMET, ""),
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
                self.assertIn(said, firewall.detail)
