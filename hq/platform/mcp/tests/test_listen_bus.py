"""HQ's bus over the SDK's: a caller the brakes refuse is held back what it
is owed until it may act, and any other hears it at once.

The door's own tests are in ``test_listen``.
"""

import asyncio
from dataclasses import replace

from django.test import TransactionTestCase
from mcp.server.subscriptions import ToolsListChanged

from hq.platform.application import roles
from hq.platform.application.agent_access import SET_AGENT_ACCESS, SET_AGENT_BLOCK
from hq.platform.application.agent_devices import APPROVE_AGENT_DEVICE
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.security import Capability, Principal, web_principal
from hq.platform.application.tests.writers import keyed
from hq.platform.core.models import AgentDevice, AgentIdentity
from hq.platform.core.outside_requests import connections_of_its_own
from hq.platform.core.testing import operator

from ..identity import set_principal
from ..listen import STREAMS

AGENT = Principal("example-agent", "mcp", frozenset({Capability.READ}))
OTHER = Principal("example-other", "mcp", frozenset({Capability.READ}))
# Only how long a broken path takes to show it: a working one hears at once.
PATIENCE = 20


class HeldBackTests(TransactionTestCase):
    """Each brake lifted through the capability a person runs. TransactionTestCase
    because the brakes are asked on a pooled thread and lifted on another, as in production."""

    def setUp(self):
        self.person = operator()
        roles.give_operator(self.person)

    def sets(self, capability, target=None, **command):
        with connections_of_its_own():
            answer = execute_capability(capability, keyed(command), principal=web_principal(self.person), target=target)
        self.assertTrue(answer["ok"], answer)

    async def heard(self, agent, brake, lift):
        """What ``agent`` and another agent heard while ``agent``'s brake held, and what ``agent`` had once it was lifted."""

        heard, others, arrived = [], [], asyncio.Event()

        def listener(event):
            heard.append(event)
            arrived.set()

        with set_principal(agent):
            close = STREAMS.subscribe(listener)
        with set_principal(OTHER):
            leave = STREAMS.subscribe(others.append)
        try:
            await asyncio.to_thread(brake)
            await STREAMS.publish(ToolsListChanged())
            held_back, at_once = list(heard), list(others)
            await asyncio.to_thread(lift)
            await asyncio.wait_for(arrived.wait(), PATIENCE)
        finally:
            close()
            leave()
        return held_back, at_once, heard

    def test_a_stream_held_back_hears_once_the_brake_on_its_agent_is_lifted(self):
        identity = AgentIdentity.objects.create(client_id=AGENT.actor, interfaces=["mcp"])
        device = AgentDevice.objects.create(identity=identity, node_id="nEXAMPLECNTRL")
        pause = lambda paused: lambda: self.sets(SET_AGENT_ACCESS, paused=paused)  # noqa: E731
        block = lambda blocked: lambda: self.sets(SET_AGENT_BLOCK, AGENT.actor, blocked=blocked)  # noqa: E731
        approve = lambda approved: lambda: self.sets(APPROVE_AGENT_DEVICE, device.pk, approved=approved)  # noqa: E731
        for case, agent, brake, lift, others_hear in (
            ("agents paused", AGENT, pause(True), pause(False), 0),
            ("blocked", AGENT, block(True), block(False), 1),
            (
                "on a device not approved",
                replace(AGENT, device=device.node_id),
                approve(False),
                approve(True),
                1,
            ),
        ):
            with self.subTest(case):
                held_back, at_once, heard = asyncio.run(self.heard(agent, brake, lift))

                self.assertEqual((held_back, at_once), ([], [ToolsListChanged()] * others_hear))
                self.assertEqual(heard, [ToolsListChanged()])
