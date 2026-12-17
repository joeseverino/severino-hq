"""get_findings names the rules and severities a model may narrow by, from the
rule registry, its listed outputSchema names every field it answers, and every
action a finding carries is a tool call an agent can make, never a web path."""

from dataclasses import replace
from datetime import timedelta
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone
from mcp import Client

from hq.platform.application.action_links import read_link
from hq.platform.application.capabilities import command_spec
from hq.platform.application.findings.derived import derive_findings
from hq.platform.application.findings.model import Finding
from hq.platform.application.findings.rules import RULES
from hq.platform.application.findings.steps import Press
from hq.platform.application.security import Capability, Principal
from hq.platform.application.tests.inventory_records import kind_read
from hq.platform.application.tests.links import example_command
from hq.platform.application.topology_model import Topology, TopologyEdge, TopologyNode
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import declare

from ..finding_actions import FIRST_FINDINGS
from ..identity import set_principal
from ..server import mcp

REWRITE = "adguard.rewrite"
READER = Principal("example-reader", "mcp", frozenset(Capability))
RAISED = Finding(
    rule=RULES[0].name,
    subject="example-subject",
    claim="Example",
    severity="attention",
    gist="Example.",
    evidence=(("Seen", "example"),),
    # As resolution leaves it: its remedy the press that runs it.
    steps=(
        Press(
            example_command(
                "remedy",
                "Reconcile",
                "remote_write",
                "/commands/infrastructure.resource.reconcile/",
                capability="infrastructure.resource.reconcile",
                target="example-subject",
            )
        ),
        # A press that opens its subject's page, where each of its commands is offered.
        Press(read_link("open", "Open example", "/example/")),
    ),
)


def press_shape(item):
    """The schema of a step HQ runs, among the kinds a finding's steps take."""

    steps = item["properties"]["steps"]["items"]
    return next(
        shape
        for shape in steps.get("anyOf") or steps.get("oneOf") or (steps,)
        if shape["properties"]["kind"].get("const") == "press"
    )


def session(*asked):
    """The tool list and each call's result, every success checked against its outputSchema by the client."""

    async def run():
        async with Client(mcp.server) as client:
            listed = {tool.name: tool for tool in (await client.list_tools()).tools}
            answered = [await client.call_tool(name, arguments) for name, arguments in asked]
            return listed, answered

    with set_principal(READER):
        return async_to_sync(run)()


class FindingsChoicesTests(TestCase):
    def test_the_answer_carries_no_field_its_schema_does_not_name(self):
        with mock.patch("hq.platform.application.findings.derived.estate_findings", return_value=(RAISED,)):
            listed, (answer,) = session(("get_findings", {"rule": RAISED.rule}))

        self.assertFalse(answer.is_error)
        (finding,) = answer.structured_content["findings"]
        # The page it opens is read as its subject's record, never handed out as a path.
        self.assertEqual([call["arguments"]["identifier"] for call in finding["offers"]], [RAISED.subject])
        self.assertEqual(list(paths(answer.structured_content)), [])
        # Every object the schema names closes over its fields, so the client's check
        # above refused any field it does not name; each named here was read.
        success = listed["get_findings"].output_schema["anyOf"][0]
        item = success["properties"]["findings"]["items"]
        # A field left out is one whose default the schema states.
        for held, shape in (
            (answer.structured_content, success),
            (finding, item),
            (finding["steps"][0], press_shape(item)),
        ):
            with self.subTest(held=sorted(held)):
                self.assertLessEqual(set(held), set(shape["properties"]))
                left_out = set(shape["properties"]) - set(held)
                self.assertEqual({name for name in left_out if "default" not in shape["properties"][name]}, set())
        self.assertFalse(item["additionalProperties"])


def actions(finding):
    """Every action ``finding`` carries, by where it sits."""

    # A list left out holds its default, none.
    yield from (("steps", step["call"]) for step in finding.get("steps", ()) if step["kind"] == "press")
    yield from (("check", call) for call in finding.get("check", ()))
    yield from (("offers", call) for call in finding.get("offers", ()))
    yield from (("investigations", call) for call in finding.get("investigations", ()))


def keyed(arguments, index):
    """``arguments`` with a retry key of its own in its payload."""

    return {**arguments, "payload": {**arguments.get("payload", {}), "idempotency_key": f"example-{index}"}}


def paths(value, where="answer"):
    """Where ``value`` holds a web path: a key a link is followed by, or a value that is an HQ path or a URL."""

    if isinstance(value, dict):
        for key, inner in value.items():
            if key in ("url", "method", "href"):
                yield f"{where}.{key}"
            yield from paths(inner, f"{where}.{key}")
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            yield from paths(inner, f"{where}[{index}]")
    elif isinstance(value, str) and value.startswith(("/", "http://", "https://")):
        yield where


class FindingActionsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # The estate the showcase serves, and a record its sweep skipped, whose remedy is a command.
        with throwaway_media(), seeds.built("showcase"):
            pass
        now = timezone.now()
        for key, when in (("example-skipped", now - timedelta(hours=9)), ("example-swept", now)):
            spec = {"domain": f"{key}.example.test", "answer": "192.0.2.10"}
            declare(
                key,
                REWRITE,
                spec,
                last_observed_at=when,
                generation=1,
                observed_generation=1,
                status=spec,
                conditions=[{"type": "Ready", "status": True, "reason": "Observed", "message": ""}],
            )
            kind_read(REWRITE, when)

    def test_every_action_on_a_seeded_finding_is_a_tool_call_and_no_answer_holds_a_path(self):
        listed, (answer,) = session(("get_findings", {"severity": "serious", "limit": 100}))

        self.assertFalse(answer.is_error)
        found = answer.structured_content["findings"]
        carried = [(where, call) for finding in found for where, call in actions(finding)]
        # Each place an action sits was read: a press, an offer, an investigation and a check.
        self.assertLessEqual(
            {"steps", "offers", "investigations", "check"},
            {where for where, _ in carried},
            [(finding["rule"], finding.get("subject")) for finding in found],
        )
        for where, call in carried:
            with self.subTest(where=where, call=call):
                self.assertIn(call["tool"], listed)
                self.assertIsInstance(call["arguments"], dict)
        self.assertEqual(list(paths(answer.structured_content)), [], [finding["rule"] for finding in found])

    def test_each_read_a_finding_offers_answers_and_each_command_is_addressed_as_it_takes(self):
        _, (answer,) = session(("get_findings", {}))
        carried = [call for finding in answer.structured_content["findings"] for _, call in actions(finding)]
        commands = [call for call in carried if call["tool"] == "execute_capability"]
        # Followed as an agent would, a key added where the call's effect is
        # not a read, as the tool's description says: each read answers, and
        # no command is refused for its key, missing or one a read does not take.
        sent = [
            (call["tool"], call["arguments"])
            if call.get("effect", "read") == "read"
            else (call["tool"], keyed(call["arguments"], index))
            for index, call in enumerate(carried)
        ]
        _, answered = session(*sent)
        for call, result in zip(carried, answered, strict=True):
            with self.subTest(call=call):
                if call["tool"] != "execute_capability":
                    self.assertFalse(result.is_error, result.structured_content)
                elif result.is_error:
                    refused = result.structured_content["error"]
                    self.assertNotEqual(refused["code"], "idempotency_key_required")
                    self.assertNotIn("idempotency_key", str(refused.get("details", "")))
        self.assertIn("read_request", {call["effect"] for call in commands})
        for call in commands:
            with self.subTest(command=call["arguments"]):
                spec = command_spec(call["arguments"]["name"])
                # A target exactly where the command takes one, or execute_capability refuses it.
                self.assertEqual(call["arguments"].get("target") is not None, bool(spec.target_kind))

    def test_the_listed_shape_closes_every_action_over_its_tool_and_arguments(self):
        listed, _ = session()
        item = listed["get_findings"].output_schema["anyOf"][0]["properties"]["findings"]["items"]

        def shapes(schema):
            yield from schema.get("anyOf") or (schema,)

        lists = {name: item["properties"][name]["items"] for name in ("check", "offers", "investigations")}
        lists["steps"] = press_shape(item)["properties"]["call"]
        for name, schema in lists.items():
            for shape in shapes(schema):
                with self.subTest(actions=name, tool=shape["properties"]["tool"]):
                    self.assertFalse(shape["additionalProperties"])
                    self.assertIn(shape["properties"]["tool"]["const"], listed)
                    self.assertFalse(shape["properties"]["arguments"]["additionalProperties"])


STALE = "2000-01-01T00:00:00+00:00"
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
                    "command",
                    "Refresh",
                    "infrastructure_change",
                    "/commands/infrastructure.controller.refresh/",
                    capability="infrastructure.controller.refresh",
                ),
            ),
        ),
        TopologyNode("connection:one", "connection", "Provider", "Connection"),
        TopologyNode("ability:a", "ability", "Read A", "Ability"),
        TopologyNode("ability:b", "ability", "Read B", "Ability"),
        TopologyNode("resource:a", "resource", "A", "Resource", kind_key="example.a", observed_at=STALE),
        TopologyNode("resource:b", "resource", "B", "Resource", kind_key="example.b", observed_at=STALE),
    ),
    edges=(
        TopologyEdge("carries", "controller:one", "connection:one", "carries", "Carries"),
        TopologyEdge("enables-a", "connection:one", "ability:a", "enables", "Enables"),
        TopologyEdge("enables-b", "connection:one", "ability:b", "enables", "Enables"),
        TopologyEdge("governs-a", "ability:a", "resource:a", "governs", "Governs"),
        TopologyEdge("governs-b", "ability:b", "resource:b", "governs", "Governs"),
    ),
)


class FindingPlanTests(TestCase):
    def test_a_plan_acts_through_its_command_and_checks_by_reading_again_then_asking_again(self):
        raised = derive_findings(CONTROLLER_STALE, principal=READER)
        with mock.patch("hq.platform.application.findings.derived.estate_findings", return_value=raised):
            _, (answer,) = session(("get_findings", {}))

        (finding,) = answer.structured_content["findings"]
        (act,) = [step for step in finding["steps"] if step["kind"] == "press"]
        refresh = "infrastructure.controller.refresh"
        self.assertEqual(
            [(act["call"]["tool"], act["call"]["arguments"])],
            # A null target and an empty payload are left out, as the call takes them.
            [("execute_capability", {"name": refresh})],
        )
        # The read the check asks for is its payload, then the check itself is this read again.
        self.assertEqual(
            [(call["tool"], call["arguments"]) for call in finding["check"]],
            [
                ("execute_capability", {"name": refresh, "payload": {"every_connection": True}}),
                ("get_findings", {"rule": finding["rule"]}),
            ],
        )
        self.assertEqual(list(paths(answer.structured_content)), [])


class FindingsPageTests(TestCase):
    def test_an_estate_raising_more_than_the_first_few_is_answered_those_and_counted_whole(self):
        raised = tuple(replace(RAISED, subject=f"example-{n}") for n in range(FIRST_FINDINGS + 3))
        with mock.patch("hq.platform.application.findings.derived.estate_findings", return_value=raised):
            _, (first, every) = session(("get_findings", {}), ("get_findings", {"limit": len(raised)}))

        self.assertEqual(len(first.structured_content["findings"]), FIRST_FINDINGS)
        self.assertEqual(
            (first.structured_content["summary"]["findings"], first.structured_content["summary"]["truncated"]),
            (len(raised), True),
        )
        self.assertEqual(len(every.structured_content["findings"]), len(raised))
