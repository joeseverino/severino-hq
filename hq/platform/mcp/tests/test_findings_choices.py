"""Every action a finding carries is a tool call an agent can make, never a web
path. Its shape is held with every other tool's (``test_output_shapes``)."""

import re
from dataclasses import replace
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp import Client

from hq.platform.application.capabilities import command_spec
from hq.platform.application.findings.derived import derive_findings
from hq.platform.application.findings.model import Finding
from hq.platform.application.findings.rules import RULES
from hq.platform.application.security import Capability, Principal
from hq.platform.application.tests.links import example_command
from hq.platform.application.topology_model import Topology, TopologyEdge, TopologyNode
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media

from ..finding_actions import FIRST_FINDINGS
from ..identity import set_principal
from ..server import mcp

RAISED = "hq.platform.application.findings.derived.raised_findings"
READER = Principal("example-reader", "mcp", frozenset(Capability))


def _called(*asked):
    """Each call's result, every success checked against its outputSchema by the client."""

    async def run():
        async with Client(mcp.server) as client:
            return [await client.call_tool(name, arguments) for name, arguments in asked]

    with set_principal(READER):
        return async_to_sync(run)()


def _actions(finding):
    """Every action ``finding`` carries, by where it sits. A list left out holds its default, none."""

    yield from (("steps", step["call"]) for step in finding.get("steps", ()) if step["kind"] == "press")
    for place in ("check", "offers", "investigations"):
        yield from ((place, call) for call in finding.get(place, ()))


def _keyed(arguments, index):
    """``arguments`` with a retry key of its own in its payload."""

    return {**arguments, "payload": {**arguments.get("payload", {}), "idempotency_key": f"example-{index}"}}


def _paths(value, where="answer"):
    """Where ``value`` holds a web path: a key a link is followed by, or a value that is an HQ path."""

    if isinstance(value, dict):
        for key, inner in value.items():
            if key in ("url", "method", "href"):
                yield f"{where}.{key}"
            yield from _paths(inner, f"{where}.{key}")
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            yield from _paths(inner, f"{where}[{index}]")
    elif isinstance(value, str) and re.fullmatch(r"/\S+", value):
        yield f"{where}: {value}"


STALE = "2000-01-01T00:00:00+00:00"
REFRESH = "infrastructure.controller.refresh"
# A controller whose sweep went stale over two kinds: its remedy is a command
# on its node, so its plan acts and then checks, reading every connection again.
CONTROLLER_STALE = Topology(
    nodes=(
        TopologyNode(
            "controller:one",
            "controller",
            "Example",
            "Controller",
            actions=(
                example_command(
                    "command", "Refresh", "infrastructure_change", f"/commands/{REFRESH}/", capability=REFRESH
                ),
            ),
        ),
        TopologyNode("connection:one", "connection", "Provider", "Connection"),
        *(TopologyNode(f"ability:{each}", "ability", f"Read {each}", "Ability") for each in "ab"),
        *(
            TopologyNode(
                f"resource:{each}", "resource", each, "Resource", kind_key=f"example.{each}", observed_at=STALE
            )
            for each in "ab"
        ),
    ),
    edges=(
        TopologyEdge("carries", "controller:one", "connection:one", "carries", "Carries"),
        *(TopologyEdge(f"enables-{each}", "connection:one", f"ability:{each}", "enables", "Enables") for each in "ab"),
        *(
            TopologyEdge(f"governs-{each}", f"ability:{each}", f"resource:{each}", "governs", "Governs")
            for each in "ab"
        ),
    ),
)


class FindingActionsTests(TestCase):
    def test_every_action_on_the_showcases_findings_is_a_call_an_agent_can_make(self):
        self.enterContext(throwaway_media())
        self.enterContext(seeds.built("showcase"))
        (answer,) = _called(("get_findings", {"limit": 100}))
        carried = [call for finding in answer.structured_content["findings"] for call in _actions(finding)]

        # Each place an action sits was read.
        self.assertEqual({"steps", "offers", "investigations", "check"}, {where for where, _ in carried})
        self.assertIn("read_request", {call.get("effect") for _, call in carried})
        self.assertEqual(list(_paths(answer.structured_content)), [])
        # Followed as an agent would, a key added where the call's effect is
        # not a read, as the tool's description says: each read answers, and
        # no command is refused for its key, missing or one a read does not take.
        sent = [
            (call["tool"], call["arguments"])
            if call.get("effect", "read") == "read"
            else (call["tool"], _keyed(call["arguments"], index))
            for index, (_, call) in enumerate(carried)
        ]
        for (where, call), result in zip(carried, _called(*sent), strict=True):
            with self.subTest(where, call=call):
                refused = result.structured_content["error"] if result.is_error else {}
                if call["tool"] != "execute_capability":
                    self.assertFalse(refused)
                    continue
                self.assertNotEqual(refused.get("code"), "idempotency_key_required")
                self.assertNotIn("idempotency_key", str(refused.get("details", "")))
                # A target exactly where the command takes one, or execute_capability refuses it.
                spec = command_spec(call["arguments"]["name"])
                self.assertEqual(call["arguments"].get("target") is not None, bool(spec.target))

    def test_a_plan_acts_through_its_command_and_checks_by_reading_again_then_asking_again(self):
        with mock.patch(RAISED, return_value=derive_findings(CONTROLLER_STALE, principal=READER)):
            (answer,) = _called(("get_findings", {}))

        (finding,) = answer.structured_content["findings"]
        self.assertEqual(
            [(where, call["tool"], call["arguments"]) for where, call in _actions(finding) if where != "offers"][:3],
            [
                # A null target and an empty payload are left out, as the call takes them.
                ("steps", "execute_capability", {"name": REFRESH}),
                # The read the check asks for is its payload, then the check itself is this read again.
                ("check", "execute_capability", {"name": REFRESH, "payload": {"every_connection": True}}),
                ("check", "get_findings", {"rule": finding["rule"]}),
            ],
        )

    def test_an_estate_raising_more_than_the_first_few_is_answered_those_and_counted_whole(self):
        one = Finding(
            rule=RULES[0].name, subject="example", claim="Example", severity="attention", gist="Example.", evidence=()
        )
        raised = tuple(replace(one, subject=f"example-{n}") for n in range(FIRST_FINDINGS + 3))
        with mock.patch(RAISED, return_value=raised):
            first, every = (
                each.structured_content
                for each in _called(("get_findings", {}), ("get_findings", {"limit": len(raised)}))
            )

        self.assertEqual((len(first["findings"]), len(every["findings"])), (FIRST_FINDINGS, len(raised)))
        self.assertEqual((first["summary"]["findings"], first["summary"]["truncated"]), (len(raised), True))
