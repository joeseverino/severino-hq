"""What the MCP door does with a session and with calls that overlap.

Served as production serves it: an event loop with no synchronous caller above
it, so each request's synchronous work goes where the door sends it.
"""

import asyncio
import dataclasses
import threading
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase, TransactionTestCase, override_settings
from pydantic import create_model

from hq.platform.api.tests.doors import Caller, at_the_door, posting, rpc
from hq.platform.application import agent_limits
from hq.platform.application.record_errors import HostRefusal
from hq.platform.core.bindings import audit_operation
from hq.platform.core.bound_operation import OPERATION

from .. import binding
from ..identity import current_principal, set_principal
from ..server import ToolServer, composed_tools

TOOL = "hq.platform.mcp.services.describe_application_connections"
AGENT = Caller("example-agent", "read")
OTHER = Caller("example-other", "read")
CALL = rpc("tools/call", name="describe_connections", arguments={})
INITIALIZE = rpc(
    "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "example", "version": "1"}
)
# Only how long a broken door takes to show it: a working one releases the slow call at once.
PATIENCE = 20


class SessionsTests(TestCase):
    """A client holds each answer to the tool list it read at ``initialize``, so one
    connected across a release that changed a tool's shape would refuse every
    answer. The spec has it initialize again when its session is unknown."""

    def test_a_session_minted_by_one_release_is_unknown_to_the_next(self):
        at_the_door(self)
        tools = dict(composed_tools())
        changed = tools["describe_connections"]
        tools[changed.name] = dataclasses.replace(changed, output_schema={"type": "object", "properties": {}})

        def posted(body, session=None, *, tools=None):
            """The status of ``body``'s answer from a new process of the release serving ``tools``, and its session."""

            async def steps(post):
                return await post(AGENT, body, **({"Mcp_Session_Id": session} if session else {}))

            answer = async_to_sync(posting)(steps, *([ToolServer(tools)] if tools else []))
            return answer.status_code, answer.headers.get("mcp-session-id")

        with mock.patch(TOOL, return_value={"connections": []}):
            _, session = posted(INITIALIZE)
            self.assertTrue(session, "initialize names a session")
            self.assertEqual(posted(CALL, session)[0], 200, "the release that minted it knows it in any process")
            self.assertEqual(posted(CALL, session, tools=tools)[0], 404)
            _, renewed = posted(INITIALIZE, tools=tools)
            self.assertNotEqual(renewed, session)
            self.assertEqual(posted(CALL, renewed, tools=tools)[0], 200)


class OverlappingCallsTests(TransactionTestCase):
    def setUp(self):
        at_the_door(self)

    def test_a_slow_call_holds_up_no_other_agent(self):
        reached, released = threading.Event(), threading.Event()
        released_in_time = []

        def handler(**_):
            if current_principal().actor == AGENT.client:
                reached.set()
                released_in_time.append(released.wait(PATIENCE))
            return {"connections": []}

        async def steps(post):
            slow = asyncio.create_task(post(AGENT, CALL))
            await asyncio.to_thread(reached.wait, PATIENCE)
            # The other agent's whole call: its admission, its brake, its tool and its answer.
            quick = await post(OTHER, CALL)
            released.set()
            return quick, await slow

        with mock.patch(TOOL, side_effect=handler):
            answers = asyncio.run(posting(steps))

        self.assertEqual(released_in_time, [True], "the quick call answered while the slow one still ran")
        for answer in answers:
            self.assertFalse(answer.json()["result"]["isError"], answer.text)

    @override_settings(SEVERINO_AGENT_CALL_TIMEOUT_SECONDS=0)
    def test_a_call_that_runs_too_long_is_answered_logged_and_binds_no_call_after_it(self):
        logged = threading.Event()

        def slow():
            # Held until the timeout has been answered and logged, however late it started.
            with audit_operation(operation="example.slow", principal=current_principal()):
                logged.wait(PATIENCE)

        def quick():
            with audit_operation(operation="example.quick", principal=current_principal()):
                return OPERATION.get().actor

        def called(caller, handler):
            tool = binding.Tool(handler.__name__, "", {}, {}, create_model("NoArguments"), handler)

            async def run():
                with set_principal(caller.principal()):
                    return await tool.call({})

            return run()

        async def calls():
            with self.assertRaises(HostRefusal) as raised:
                await called(AGENT, slow)
            with override_settings(SEVERINO_AGENT_CALL_TIMEOUT_SECONDS=PATIENCE):
                return raised.exception.refused.code, await called(OTHER, quick)

        with mock.patch.object(binding.logger, "warning", side_effect=lambda *_, **__: logged.set()) as warned:
            self.assertEqual(async_to_sync(calls)(), ("call_timed_out", OTHER.client))
        warned.assert_called()
        self.assertEqual(agent_limits.limits().held(), 0, "the call is given back once its thread ends")
