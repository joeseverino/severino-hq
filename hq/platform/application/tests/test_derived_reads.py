"""What the estate pages derive reaches the API, MCP, CLI and SDK from one registration."""

from functools import partial

from django.test import TestCase

from hq.domains.control_plane.models import ManagedResource, ProviderConnection
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core.testing import READER, declare
from hq.platform.core.tests.estate_sizes import (
    assert_cost_does_not_grow,
    assert_subject_cost_does_not_grow,
    distinct,
)

from ..resources import get_resource, list_resource
from .test_relationships import estate

# Every derived read, and one identifier its detail answers to after ``estate``.
LISTS = {
    "estate": {},
    "action_items": {},
    "machines": {},
    "domains": {},
    "readings": {},
    "credentials": {},
    "search": {"query": "example"},
    "request.path": {},
}
DETAILS = {
    "machines": "example-host-0",
    "domains": "example.com",
    "relationships": "service:s0.example.com",
    "service.paths": "s0.example.com",
    "readings": "cloudflare.worker",
    "credentials": "cloudflare_api",
}


def reset():
    ManagedResource.objects.all().delete()
    ProviderConnection.objects.all().delete()
    ProviderInventory.objects.all().delete()


class ApplicationTests(TestCase):
    def setUp(self):
        estate(2)

    def test_search_puts_the_estate_first(self):
        found = list_resource("search", {"query": "example-host-0"}, principal=READER)

        self.assertEqual(found["items"][0]["kind"], "machine")
        self.assertEqual(found["items"][0]["name"], "example-host-0")


def _records(kind):
    """How many records of ``kind`` an answer says were read, over its readings or sights."""

    def count(answer):
        items = answer.get("items", [answer])
        return sum(sight["records"] for item in items for sight in item.get("sights", [item]) if sight["kind"] == kind)

    return count


def _machines_online(answer):
    return int(next(item["value"] for item in answer["items"] if item["id"] == "hq.estate.machines"))


HOSTS, NAMES = distinct(r"example-host-\d+"), distinct(r"\bs\d+\.example\.com")
# The reads whose answer holds a row for each machine, name or gate in the estate.
COUNTED_LISTS = {
    "estate": _machines_online,
    "machines": HOSTS,
    "domains": NAMES,
    "readings": _records("cloudflare.access_app"),
    "credentials": _records("cloudflare.access_app"),
    "search": HOSTS,
}
COUNTED_DETAILS = {"domains": NAMES, "credentials": _records("cloudflare.access_app")}


class QueryBudgetTests(TestCase):
    """A read costs the same number of queries however large the estate is."""

    def arrange(self, size):
        reset()
        estate(size)

    def assert_flat(self, call, rows):
        assert_cost_does_not_grow(self, sizes=(2, 10), arrange=self.arrange, draw=lambda _size: call(), rows=rows)

    def test_lists(self):
        for name, rows in COUNTED_LISTS.items():
            with self.subTest(name):
                self.assert_flat(partial(list_resource, name, LISTS[name], principal=READER, fields=["*"]), rows)

    def test_details(self):
        for name, rows in COUNTED_DETAILS.items():
            with self.subTest(name):
                self.assert_flat(partial(get_resource, name, DETAILS[name], principal=READER), rows)

    def test_reads_of_one_subject(self):
        # These answer about one subject, or about none of the estate.
        calls = {f"list {name}": partial(list_resource, name, query, principal=READER) for name, query in LISTS.items()}
        calls |= {f"get {name}": partial(get_resource, name, key, principal=READER) for name, key in DETAILS.items()}
        counted = {f"list {name}" for name in COUNTED_LISTS} | {f"get {name}" for name in COUNTED_DETAILS}
        for name, call in calls.items():
            if name in counted:
                continue
            with self.subTest(name):
                assert_subject_cost_does_not_grow(
                    self, sizes=(2, 10), arrange=self.arrange, draw=lambda _size, call=call: call()
                )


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
