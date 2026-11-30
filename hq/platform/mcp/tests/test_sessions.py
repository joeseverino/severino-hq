"""A session outlives no change to the tool list its client was told.

A client holds each answer to the tool list it read at ``initialize``, so one
connected across a release that changed a tool's shape would refuse every
answer. The id it was given is unknown to the new release, and the spec has the
client initialize again on that 404, listing the new release's tools.
"""

import dataclasses
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase

from hq.platform.application.security import Capability, Principal

from ..security import MCPBoundary, TailnetGate
from ..server import ToolServer, composed_tools, mcp
from .test_mcp import admitting

TOOL = "hq.platform.mcp.services.describe_application_connections"
AGENT = Principal("example-agent", "mcp", frozenset({Capability.READ}))
HEADERS = {"Authorization": "Bearer header.payload.signature", "Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "example", "version": "1"}},
}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
CALL = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "describe_connections", "arguments": {}}}


def _posted(server, *steps):
    """Each ``(body, session)`` posted in turn to ``server``, the session id
    sent as a client sends it; their answers."""

    import httpx2
    from starlette.applications import Starlette
    from starlette.routing import Mount

    served = server.served()
    gate = TailnetGate(allowed_hosts=("testserver",), allowed_networks=("100.64.0.0/10",))
    door = MCPBoundary(served.application, gate=gate, admit=admitting(lambda _: AGENT))
    application = Starlette(routes=[Mount("/api/mcp", app=door)])

    async def run():
        transport = httpx2.ASGITransport(app=application, client=("100.64.0.10", 50000))
        async with (
            served.sessions.run(),
            httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client,
        ):
            answers = []
            for body, session in steps:
                headers = HEADERS | ({"Mcp-Session-Id": session} if session else {})
                answers.append(await client.post("/api/mcp/", headers=headers, json=body))
            return answers

    return async_to_sync(run)()


def _released():
    """The next release's tools: one tool's answer has changed its shape."""

    tools = dict(composed_tools())
    changed = tools["describe_connections"]
    tools[changed.name] = dataclasses.replace(changed, output_schema={"type": "object", "properties": {}})
    return ToolServer(tools)


class SessionsTests(TestCase):
    def test_a_session_minted_by_one_release_is_unknown_to_the_next(self):
        with mock.patch(TOOL, return_value={"connections": []}):
            (initialized,) = _posted(mcp, (INITIALIZE, None))
            session = initialized.headers.get("mcp-session-id")
            self.assertTrue(session, "initialize names a session")
            listed, called = _posted(mcp, (LIST, session), (CALL, session))
            stale, renewed = _posted(_released(), (CALL, session), (INITIALIZE, None))
            fresh = renewed.headers.get("mcp-session-id")
            (again,) = _posted(_released(), (CALL, fresh))

        self.assertEqual((listed.status_code, called.status_code), (200, 200), "the release that minted it knows it")
        self.assertFalse(called.json()["result"]["isError"], called.text)
        self.assertEqual(stale.status_code, 404, stale.text)
        self.assertIn("error", stale.json())
        self.assertTrue(fresh and fresh != session, "initializing again names a session of the new release")
        self.assertEqual(again.status_code, 200, "the same release, served again, knows its own sessions")
