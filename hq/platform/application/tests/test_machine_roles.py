"""What a machine does for the estate, as its readings say."""

from types import SimpleNamespace

from django.test import TestCase

from ..inventory_testing import store
from ..machine_roles import role_context, roles_of

RESOLVER = "100.64.0.53"


def tailnet_dns(**said) -> None:
    store("tailscale.dns", {"record": "dns", "nameservers": [], "magic_dns": True, "search_paths": [], **said})


class TailnetDnsRoleTests(TestCase):
    def roles(self, address: str) -> set[str]:
        machine = SimpleNamespace(addresses=(address,), presence=None)
        return {role.id for role in roles_of(machine, role_context())}

    def test_a_machine_a_split_domain_resolves_through_serves_the_tailnet_dns(self):
        tailnet_dns(split_dns={"example.com": [RESOLVER]})

        self.assertIn("tailnet-dns", self.roles(RESOLVER))
        self.assertNotIn("tailnet-dns", self.roles("100.64.0.54"))

    def test_a_global_nameserver_serves_the_tailnet_dns(self):
        tailnet_dns(nameservers=[RESOLVER])

        self.assertIn("tailnet-dns", self.roles(RESOLVER))
