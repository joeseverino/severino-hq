"""The estate on the surfaces an operator opens first: search, dashboard, Notifications."""

from datetime import timedelta
from ipaddress import ip_network
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.platform.application.markup_testing import text
from hq.platform.application.report_testing import certificate_served
from hq.platform.application.security import cli_principal
from hq.platform.core.audit import record_event
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare, operator

from .. import tailnet
from ..estate import estate_reading
from ..inventory_testing import store
from ..projection import projection_scope
from ..public_registry import wanted_addresses
from ..resources import get_resource
from ..security import Capability, Principal
from .host_only import host_only

READ = Principal("test", "read", frozenset({Capability.READ}))
# 203.0.113.0/24 stands in for a public range here.
PUBLIC_RANGE = mock.patch("hq.platform.application.reach.DOCUMENTATION", (ip_network("192.0.2.0/24"),))


def device(name, **fields):
    return {"name": name, "online": True, "tags": [], **fields}


def devices(*records, nameservers=()):
    store("tailscale.device", *records)
    store("tailscale.dns", {"record": "dns", "nameservers": list(nameservers)})


def declared(key, kind, spec, *, status=None):
    return declare(
        key,
        kind,
        spec,
        status=status or {},
        conditions=[{"type": "Ready", "status": True}],
        observed_generation=1,
        last_observed_at=timezone.now(),
    )


def declare_record(key, name, content):
    return declared(
        key,
        "cloudflare.dns_record",
        {
            "zone": "example.com",
            "name": name,
            "record_type": "A",
            "content": content,
            "connection_ref": "example-dns",
        },
    )


class AuditSearchTitleTests(TestCase):
    def test_an_audit_hit_is_titled_by_the_object_label_not_its_id(self):
        operator(self.client)
        resource = declare("example-host", "machine")
        record_event(action=AuditLog.Action.UPDATED, obj=resource, type_label="Managed resource")
        event = AuditLog.objects.filter(object_id=str(resource.pk), action=AuditLog.Action.UPDATED).latest("created_at")

        self.assertNotIn(str(resource.pk), str(event))

        response = self.client.get(reverse("search"), {"q": "example-host"})

        self.assertIn("Updated example-host", text(response))
        self.assertNotContains(response, f"#{resource.pk}")


def in_days(days):
    return (timezone.now() + timedelta(days=days, hours=1)).isoformat()


class CertificateListTests(TestCase):
    """Every certificate a person must see to: each HQ renews, and each edge one its issuer missed, soonest first."""

    def setUp(self):
        store("cloudflare.zone", {"zone": "example.com", "connection_ref": "example-dns"})

    def edge(self, *certificates):
        store(
            "cloudflare.edge_certificate",
            *(
                {
                    "connection_ref": "example-dns",
                    "zone": "example.com",
                    "id": f"e{index}",
                    "hosts": [host],
                    "status": "active",
                    **({"expires_on": expires} if expires else {}),
                }
                for index, (host, expires) in enumerate(certificates)
            ),
        )

    def certificates(self):
        with projection_scope():
            return estate_reading().operator_certificates

    def test_only_a_certificate_that_says_when_it_expires_is_listed_soonest_first(self):
        self.edge(("example.com", in_days(10)), ("www.example.com", None), ("cdn.example.com", in_days(40)))
        declared(
            "example-cert",
            "tls.certificate",
            {"certificate_name": "example-cert", "domains": ["app.example.com"]},
            status=certificate_served(not_after=in_days(50)),
        )
        declared(
            "api-cert",
            "tls.certificate",
            {"certificate_name": "api-cert", "domains": ["api.example.com"]},
            status=certificate_served(not_after=in_days(20)),
        )
        declared("pending-cert", "tls.certificate", {"certificate_name": "pending", "domains": ["new.example.com"]})
        declare_record("app-record", "app.example.com", "100.64.0.5")

        found = self.certificates()

        # Each HQ issues by its declared name; an edge one its issuer has time to renew is not listed.
        self.assertEqual([item.subject for item in found], ["example.com", "api-cert", "example-cert"])


class PublicAddressTests(TestCase):
    def test_a_machine_s_public_address_comes_from_its_endpoints_and_names_its_holder(self):
        """A private address no other device shares is the provider's network, not a LAN."""

        endpoints = ("10.0.0.20", "100.64.0.10", "192.0.2.4", "203.0.113.7", "[fe80::1]")
        devices(
            device(
                "example-vps",
                addresses=["100.64.0.10"],
                tags=["tag:server"],
                endpoints=[f"{address}:41641" for address in endpoints],
            )
        )
        read_at = timezone.now().isoformat()
        store("registry.address", {"address": "203.0.113.7", "organization": "Example Hosting", "read_at": read_at})

        with PUBLIC_RANGE:
            self.assertEqual(tailnet.devices()["example-vps"].public_addresses, ("203.0.113.7",))
            self.assertIn("203.0.113.7", wanted_addresses())
            shown = get_resource("machines", "example-vps", principal=READ)["header_addresses"]
        self.assertEqual(
            [(item["label"], item["address"], item["holder"]) for item in shown],
            [("Tailnet", "100.64.0.10", ""), ("Internet", "203.0.113.7", "Example Hosting")],
        )


class ContainerVisibilityTests(TestCase):
    def setUp(self):
        devices(device("example-host", addresses=["100.64.0.20"]))

    def read(self):
        return get_resource("machines", "example-host", principal=READ)

    def test_no_connection_reads_containers_so_none_are_not_visible(self):
        self.assertFalse(self.read()["containers_visible"])
        self.assertFalse(self.read()["containers"])


class EstateCardTests(TestCase):
    def machines_card(self):
        from ..estate import cards

        with host_only():
            return next(card for card in cards(principal=cli_principal()) if card["id"] == "hq.infrastructure.machines")

    def test_what_there_is_none_of_has_no_figure(self):
        from ..estate import cards

        devices(device("example-01", tags=["tag:server"]))
        with host_only():
            shown = {card["id"] for card in cards(principal=cli_principal())}
        self.assertIn("hq.infrastructure.machines", shown)
        self.assertNotIn("hq.infrastructure.domains", shown)

    def test_the_machines_line_names_only_the_machines_that_need_a_reader(self):
        server = {"tags": ["tag:server"]}
        devices(device("example-01", **server), device("example-laptop", online=False))
        quiet = self.machines_card()
        self.assertNotIn("detail", quiet)
        self.assertNotIn("status", quiet)

        devices(
            device("example-01", **server),
            device("example-02", online=False, **server),
            device("example-laptop", online=False),
        )
        self.assertEqual(self.machines_card()["detail"], "1 offline")
