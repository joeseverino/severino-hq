"""What an agent finds at /api/mcp/ is read from the server's own list answers."""

import asyncio
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from mcp import types
from mcp.server.lowlevel import Server

from hq.platform.application.markup_testing import elements, texts
from hq.platform.core.testing import operator

from .. import listing
from ..server import mcp

RESOURCE = "https://hq.example.com/api"


@override_settings(SEVERINO_API_RESOURCE=RESOURCE)
class EndpointTests(SimpleTestCase):
    def test_it_names_the_endpoint_its_sign_in_and_every_tool_the_server_lists(self):
        async def asked_inside_a_loop():
            return listing.endpoint()

        # A page answered inside a browser driver's handler asks from a running event loop.
        for found in (listing.endpoint(), asyncio.run(asked_inside_a_loop())):
            self.assertEqual(found.url, f"{RESOURCE}/mcp/")
            self.assertEqual(found.sign_in, "https://hq.example.com/.well-known/oauth-protected-resource/api")
            self.assertEqual(" ".join(found.told), " ".join((mcp.server.instructions or "").split()))
            (tools,) = (offer for offer in found.offers if offer.label == "Tools")
            self.assertEqual(
                {(item.name, item.title) for item in tools.items},
                {(name, tool.title) for name, tool in mcp.tools.items()},
            )
        with override_settings(SEVERINO_API_RESOURCE=""):
            self.assertIsNone(listing.endpoint())

    def test_a_list_the_server_comes_to_offer_appears_without_a_title_that_restates_its_name(self):
        async def prompts(_context, _params):
            return types.ListPromptsResult(
                prompts=[
                    types.Prompt(name="example-brief", title="Example brief", description="A brief."),
                    types.Prompt(name="example-needs", title="What needs me", description="The queue."),
                ]
            )

        with mock.patch.object(listing, "mcp", mock.Mock(server=Server("Example", on_list_prompts=prompts))):
            (offer,) = listing.endpoint().offers

        self.assertEqual(offer.label, "Prompts")
        self.assertEqual(
            [(item.name, item.title) for item in offer.items],
            [("example-brief", ""), ("example-needs", "What needs me")],
        )


class CardTests(TestCase):
    """The Agents page's card draws a description's code spans as code, in the row and beneath it."""

    def test_a_tools_code_spans_are_code_and_its_markup_is_text(self):
        tool = listing.Offered("example_tool", "", "Reads `example.read` <b>now</b>.\n\nThen `example_next`.")
        endpoint = listing.Endpoint(
            url=f"{RESOURCE}/mcp/",
            sign_in=RESOURCE,
            protocol="2026-07-28",
            instructions="Start with `hq://hq`.",
            offers=(listing.Offer("Tools", (tool,)),),
        )
        operator(self.client)

        with mock.patch("hq.platform.mcp.listing.endpoint", return_value=endpoint):
            part = self.client.get(reverse("agent_policy"), HTTP_X_FRAGMENT="mcp_endpoint")

        self.assertLessEqual({"hq://hq", "example.read", "example_next"}, set(texts(part, "code")))
        self.assertEqual(elements(part, "b"), [])
