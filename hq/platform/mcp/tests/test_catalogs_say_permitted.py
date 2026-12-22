"""Each door's catalogs say, for the caller, whether each entry is permitted. MCP's capability index
states only a refusal, and it and the resource index name no permission."""

from asgiref.sync import async_to_sync
from django.test import TestCase

from hq.platform.api.tests.doors import Caller, at_the_door, each_door
from hq.platform.application.capabilities import describe_capabilities
from hq.platform.application.resources import describe_resources
from hq.platform.application.security import Capability, Principal
from hq.platform.core.testing import MCP_READER

from ..identity import set_principal
from .registry import KIND, example_kind, served, with_kind

READER = Caller("example-reader", "read")
HOLDER = Principal("example-holder", "mcp", frozenset({Capability.READ, "example_read"}))


class CatalogsSayPermittedTests(TestCase):
    def setUp(self):
        at_the_door(self)

    def test_each_entry_is_permitted_exactly_when_the_reader_holds_what_it_requires(self):
        for tool, key in (
            ("describe_capabilities", "capabilities"),
            ("describe_resources", "resources"),
            ("describe_connections", "connections"),
        ):
            for door in each_door(self, READER, tool):
                with self.subTest(tool), door:
                    entries = door(tool)[key]
                    # The capability and resource indexes name no permission; their full entries do.
                    described = entries
                    if key == "capabilities":
                        described = describe_capabilities(principal=MCP_READER)["capabilities"]
                        # A command only a person can run is not one to grant a token.
                        self.assertFalse({"certificate.upload", "receipt.upload"} & {each["name"] for each in entries})
                    elif key == "resources":
                        described = [describe_resources(name=entry["name"])["resources"][0] for entry in entries]
                    required = {entry["name"]: set(entry["required_capabilities"]) for entry in described}

                    self.assertTrue(entries)
                    # MCP's index states a refusal; the full catalogs say `permitted`. MCP leaves out false.
                    index = (door.name, key) == ("mcp", "capabilities")
                    field, held = ("refused", False) if index else ("permitted", True)
                    self.assertEqual(
                        {entry["name"]: entry.get(field, False) == held for entry in entries},
                        {entry["name"]: required[entry["name"]] <= {"read"} for entry in entries},
                    )

    def test_a_kind_a_test_serves_is_in_the_catalog_permitted_as_its_list_answers(self):
        """The catalog and the list read the one registry a test serves."""

        for principal, permitted in ((HOLDER, True), (MCP_READER, False)):
            with self.subTest(principal.actor), set_principal(principal), served(with_kind(example_kind())) as server:
                catalog = async_to_sync(server.tools["describe_resources"].call)({})
                entries = {entry["name"]: entry["permitted"] for entry in catalog["resources"]}
                self.assertEqual(entries.get(KIND), permitted)
                if permitted:
                    self.assertEqual(async_to_sync(server.tools["list_resource"].call)({"name": KIND})["items"], [])
