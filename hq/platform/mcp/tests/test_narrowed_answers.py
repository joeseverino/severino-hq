"""MCP answers fit a client: the capability catalog narrows."""

from asgiref.sync import async_to_sync
from django.test import TestCase
from pydantic import ValidationError

from hq.platform.application.capabilities import InvalidCapabilityQuery
from hq.platform.application.security import mcp_principal

from ..identity import set_principal
from ..server import mcp


def call(tool: str, **arguments):
    return async_to_sync(mcp.tools.get(tool).call)(arguments)


class CapabilityCatalogNarrowsTests(TestCase):
    def setUp(self):
        self.enterContext(set_principal(mcp_principal()))

    def test_a_name_keeps_the_capabilities_under_it(self):
        everything = {item["name"] for item in call("describe_capabilities")["capabilities"]}
        narrowed = {item["name"] for item in call("describe_capabilities", name="infrastructure")["capabilities"]}

        self.assertIn("infrastructure.resource.reconcile", narrowed)
        self.assertEqual(narrowed, {name for name in everything if name.startswith("infrastructure.")})
        self.assertLess(len(narrowed), len(everything))

    def test_a_name_matches_whole_segments_only(self):
        self.assertEqual(call("describe_capabilities", name="infra")["capabilities"], [])

    def test_a_resource_keeps_the_capabilities_that_act_on_it(self):
        narrowed = call("describe_capabilities", resource="infrastructure")["capabilities"]

        self.assertIn("infrastructure.resource.update", [item["name"] for item in narrowed])
        self.assertEqual({item["resource"] for item in narrowed}, {"infrastructure"})

    def test_input_that_names_nothing_is_refused(self):
        for arguments in ({"name": "Infrastructure!"}, {"resource": "example.nothing"}):
            with self.subTest(arguments=arguments), self.assertRaises(InvalidCapabilityQuery):
                call("describe_capabilities", **arguments)
        with self.assertRaises(ValidationError):
            call("describe_capabilities", name=5)
