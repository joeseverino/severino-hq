"""What the estate pages derive reaches the API, MCP, CLI and SDK from one registration."""

from django.test import TestCase

from hq.platform.core.testing import READER, declare

from ..resources import get_resource, list_resource
from .test_relationships import estate


class ApplicationTests(TestCase):
    def setUp(self):
        estate(2)

    def test_search_puts_what_is_named_first(self):
        found = list_resource("search", {"query": "example-host-0"}, principal=READER)

        self.assertEqual(found["items"][0]["kind"], "machine")
        self.assertEqual(found["items"][0]["name"], "example-host-0")


class OneDomainListTests(TestCase):
    """The API, the estate count and the domains page list the same domains."""

    def setUp(self):
        declare("example-com", "cloudflare.zone", {"zone": "example.com"}, enabled=True)
        # A record in a zone nothing declares or sweeps.
        declare(
            "www-example-org",
            "cloudflare.dns_record",
            {
                "zone": "example.org",
                "name": "www.example.org",
                "record_type": "A",
                "content": "192.0.2.10",
                "proxied": False,
                "ttl": 1,
            },
            enabled=True,
        )

    def test_a_zone_known_only_by_its_records_is_listed_everywhere(self):
        from ..estate import estate_reading
        from ..projection import projection_scope
        from ..zones import zone_catalog

        api = [item["name"] for item in list_resource("domains", {}, principal=READER)["items"]]
        with projection_scope():
            counted = list(estate_reading().domains)
        page = [zone.zone for zone in zone_catalog()]

        self.assertEqual(api, ["example.com", "example.org"])
        self.assertEqual(counted, api)
        self.assertEqual(page, api)

    def test_a_domain_detail_carries_its_records_and_connection(self):
        found = get_resource("domains", "example.org", principal=READER)

        self.assertEqual([record["name"] for record in found["records"]], ["www.example.org"])
        self.assertEqual(found["records"][0]["declaration"], "www-example-org")
        self.assertIn("reachable", found)
        self.assertIsInstance(found["insights"], list)

    def test_a_domain_is_served_by_the_connection_that_read_it(self):
        from ..inventory_testing import store

        store("cloudflare.zone", {"zone": "example.com", "connection_ref": "cf"})

        self.assertEqual(get_resource("domains", "example.com", principal=READER)["connection_ref"], "cf")
