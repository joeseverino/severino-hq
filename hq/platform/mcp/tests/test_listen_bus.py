"""HQ's bus over the SDK's: a caller the brakes refuse is held back what it
is owed until it may act, and any other hears it at once.

The door's own tests are in ``test_listen``.
"""

import asyncio
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase, TransactionTestCase
from mcp.server.subscriptions import ToolsListChanged

from hq.platform.application import roles
from hq.platform.application.agent_access import SET_AGENT_ACCESS
from hq.platform.application.agent_devices import DeviceStanding
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.security import Capability, Principal, web_principal
from hq.platform.application.tests.writers import keyed
from hq.platform.core.outside_requests import connections_of_its_own
from hq.platform.core.testing import operator

from ..identity import set_principal
from ..listen import STREAMS, Streams

BLOCKED = "hq.platform.application.agent_access.blocked"
STANDING = "hq.platform.application.agent_devices.standing"
AGENT = Principal("example-agent", "mcp", frozenset({Capability.READ}))
OTHER = Principal("example-other", "mcp", frozenset({Capability.READ}))
# Only how long a broken path takes to show it: a working one hears at once.
PATIENCE = 20


class HeldBackTests(TestCase):
    """The bus itself, whose listener is called as an event is published, so what each heard is read at once."""

    def test_a_blocked_agent_or_one_on_an_unapproved_device_hears_once_it_may_act(self):
        def stopped(principal):
            return principal.actor == AGENT.actor

        blocked = mock.patch(BLOCKED, side_effect=stopped)
        awaiting = mock.patch(STANDING, return_value=DeviceStanding.AWAITING)

        async def steps(brake, others_hear):
            streams, heard, others = Streams(), [], []
            for principal, into in ((AGENT, heard), (OTHER, others)):
                with set_principal(principal):
                    streams.subscribe(into.append)
            with brake:
                await streams.publish(ToolsListChanged())
                await streams.settle_owed()
                self.assertEqual((heard, others), ([], [ToolsListChanged()] * others_hear))
            await streams.settle_owed()
            self.assertEqual((heard, others), ([ToolsListChanged()], [ToolsListChanged()]))

        for case, brake, others_hear in (("blocked", blocked, 1), ("on an unapproved device", awaiting, 0)):
            with self.subTest(case):
                async_to_sync(steps)(brake, others_hear)


class ResumeTests(TransactionTestCase):
    """The brake lifted through the capability a person runs. TransactionTestCase
    because the brakes are asked on a pooled thread and lifted on another, as in production."""

    def test_a_stream_held_back_while_agents_are_paused_hears_once_they_resume(self):
        person = operator()
        roles.give_operator(person)

        def pausing(paused):
            with connections_of_its_own():
                answer = execute_capability(
                    SET_AGENT_ACCESS, keyed({"paused": paused}), principal=web_principal(person)
                )
            self.assertTrue(answer["ok"], answer)

        async def run():
            heard, arrived = [], asyncio.Event()

            def listener(event):
                heard.append(event)
                arrived.set()

            with set_principal(AGENT):
                close = STREAMS.subscribe(listener)
            try:
                await asyncio.to_thread(pausing, paused=True)
                await STREAMS.publish(ToolsListChanged())
                held_back = list(heard)
                await asyncio.to_thread(pausing, paused=False)
                await asyncio.wait_for(arrived.wait(), PATIENCE)
            finally:
                close()
            return held_back, heard

        held_back, heard = asyncio.run(run())

        self.assertEqual(held_back, [])
        self.assertEqual(heard, [ToolsListChanged()])
