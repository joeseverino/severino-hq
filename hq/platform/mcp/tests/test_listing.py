"""What an agent finds at /api/mcp/ is read from the server's own list answers."""

import asyncio

from django.test import SimpleTestCase, override_settings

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
