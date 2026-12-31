"""Entity pages read one relation graph, and every name links one way."""

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.application.markup_testing import hrefs
from hq.platform.core import testing
from hq.platform.core.testing import declare, operator

from ..connections.context import connections_context
from ..entity_links import entity_link
from ..security import cli_principal
from ..tailnet import TAILNET_KIND
from .host_only import host_only

CONTROLLER = "example-controller"
ACCOUNT = "0123456789abcdef"


def store(kind, *records, reachable=True, connected=True, error=""):
    ProviderInventory.objects.update_or_create(
        kind=kind,
        defaults={
            "records": list(records),
            "reachable": reachable,
            "connected": connected,
            "error": error,
            "controller_id": CONTROLLER,
            "observed_at": timezone.now(),
        },
    )


def dns(name, content, *, proxied, record_type="A"):
    return {
        "zone": "example.com",
        "name": name,
        "record_type": record_type,
        "content": content,
        "proxied": proxied,
        "ttl": 1,
    }


def login(client, name="relations-op"):
    operator(client, name)


EDGE = {
    "connection_ref": "example-cloudflare",
    "account_id": ACCOUNT,
    "zone": "example.com",
    "id": "e1",
    "hosts": ["example.com", "*.example.com"],
    "status": "active",
    "certificate_authority": "google",
    "expires_on": "2099-01-01T00:00:00+00:00",
}


def estate(size):
    """``size`` machines on the tailnet, each serving one name in one domain."""

    testing.connection(PROVIDERS[TAILNET_KIND].connection_providers[0], "example-tailnet")
    testing.connection("cloudflare_api", "example-cloudflare")
    declare("example-com", "cloudflare.zone", {"zone": "example.com"})
    store("cloudflare.zone", {"zone": "example.com", "connection_ref": "example-cloudflare", "account_id": ACCOUNT})
    devices, records, apps = [], [], []
    for index in range(size):
        name, address = f"example-host-{index}", f"100.64.0.{index + 1}"
        declare(name, "machine", {"name": name, "addresses": [address]})
        declare(f"s{index}-dns", "adguard.rewrite", {"domain": f"s{index}.example.com", "answer": address})
        devices.append({"name": name, "addresses": [address], "dns_name": f"{name}.example.ts.net", "online": True})
        records.append(dns(f"s{index}.example.com", address, proxied=True))
        apps.append(
            {
                "connection_ref": "example-cloudflare",
                "account_id": ACCOUNT,
                "id": f"a{index}",
                "name": f"example-gate-{index}",
                "domain": f"s{index}.example.com",
            }
        )
    store(TAILNET_KIND, *devices)
    store("cloudflare.dns_record", *records)
    store("cloudflare.access_app", *apps)
    store("cloudflare.edge_certificate", EDGE)
    store(
        "cloudflare.worker",
        {
            "connection_ref": "example-cloudflare",
            "account_id": ACCOUNT,
            "name": "example-site",
            "domains": ["example.com"],
        },
    )


class ConnectionProblemTests(TestCase):
    def test_a_connection_with_an_open_problem_counts_it_and_links_to_it(self):
        estate(1)
        testing.connection("cloudflare_api", "example-broken", reachable=False)
        operator(self.client, "owner", email="owner@example.test")

        with host_only():
            rows = connections_context(principal=cli_principal()).rows
            row = next(row for row in rows if row.instance.connection_ref == "example-broken")
            notified = self.client.get(row.problems_url)
            page = self.client.get(reverse("control_plane:connections"))

        self.assertGreaterEqual(row.problems, 1)
        self.assertEqual(
            {item["subject"]["url"] for group in notified.context["view"].groups for item in group["items"]},
            {entity_link("connection", row.instance.label).url},
        )
        self.assertIn(row.problems_url, hrefs(page))
