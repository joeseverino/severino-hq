"""What a person reaches through an agent's client besides tools: prompts,
resources and the completion of a record's address, read through the SDK's own
client as a client receives them, each answered as the caller may read it."""

import json
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp import Client, types
from mcp.shared.exceptions import MCPError
from mcp.shared.uri_template import UriTemplate

from hq.platform.application.action_links import Press
from hq.platform.application.dashboard_reads import ACTION_ITEMS_PAGE
from hq.platform.application.findings.model import Finding
from hq.platform.application.findings.rules import RULES
from hq.platform.application.findings.steps import Do
from hq.platform.application.integration_specs import DetailRead, ListRead, ResourceSpec
from hq.platform.application.plugin_testing import installed, raising, sibling
from hq.platform.application.projection import page_of
from hq.platform.application.resources import BoundedQuery, EmptyQuery, list_resource
from hq.platform.application.security import Capability, Principal
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import AGENT, MCP_READER

from ..identity import set_principal
from ..server import mcp
from .registry import KIND, ExampleRecord, served, with_kind

PAUSED = "hq.platform.application.agent_access.paused_interfaces"
OPERATOR = Principal("example-operator", "mcp", frozenset(Capability))
HOLDER = Principal("example-holder", "mcp", frozenset({Capability.READ, "example_read"}))
# More records than one completion offers.
NAMES = [f"example-{number:03}" for number in range(150)]
# An example's page, whatever a door's own is.
LIST_PAGE = BoundedQuery.model_fields["limit"].default


def _session(principal, steps, server=mcp):
    """``steps(client)`` on an in-process client of ``server`` whose every request ``principal`` makes."""

    async def run():
        async with Client(server.server) as client:
            return await steps(client)

    with set_principal(principal):
        return async_to_sync(run)()


def _kind():
    """A kind the host does not name, read under a capability a plain reader does not hold."""

    return ResourceSpec(
        KIND,
        "Example records",
        "Records an extension declares.",
        "example_read",
        listing=ListRead(lambda: page_of([{"name": name} for name in NAMES]), EmptyQuery, ExampleRecord),
        detail=DetailRead(lambda name: {"name": name, "state": "ok"}),
        identifier="name",
    )


def _said(prompt):
    """What HQ answered in ``prompt``'s one message: JSON on the line after the ask."""

    (message,) = prompt.messages
    return json.loads(message.content.text.partition("\n")[2])


class PromptTests(TestCase):
    def test_each_prompt_is_one_message_of_what_hq_answers_the_caller(self):
        async def steps(client):
            return {each.name: await client.get_prompt(each.name) for each in (await client.list_prompts()).prompts}

        answered = _session(MCP_READER, steps)

        self.assertEqual(set(answered), {"needs-me", "status-brief", "held-requests"})
        for name, prompt in answered.items():
            with self.subTest(prompt=name):
                self.assertIsInstance(_said(prompt), dict)

    def test_the_status_brief_carries_each_problems_actions_as_tool_calls(self):
        # As resolution leaves it: its remedy the press that runs it.
        press = Press("infrastructure.resource.reconcile", "example-subject")
        raised = Finding(RULES[0].name, "example-subject", "Example", "serious", "Example.", steps=(press,))

        with mock.patch("hq.platform.application.findings.derived.raised_findings", return_value=(raised,)):
            brief = _session(AGENT, lambda client: client.get_prompt("status-brief"))

        ((step,),) = (problem["steps"] for problem in _said(brief)["problems"]["findings"])
        self.assertEqual(
            (step["call"]["tool"], step["call"]["arguments"]["name"]),
            ("execute_capability", "infrastructure.resource.reconcile"),
        )


class ResourceTests(TestCase):
    def test_the_fixed_views_are_listed_and_each_reads_as_json(self):
        async def steps(client):
            listed = [str(view.uri) for view in (await client.list_resources()).resources]
            return {uri: await client.read_resource(uri) for uri in listed}

        read = _session(MCP_READER, steps)

        self.assertEqual(set(read), {"hq://action_items", "hq://approvals", "hq://hq"})
        for uri, result in read.items():
            with self.subTest(uri=uri):
                (contents,) = result.contents
                self.assertEqual(contents.mime_type, "application/json")
                self.assertIsInstance(json.loads(contents.text)["items"], list)

    def test_a_queue_longer_than_a_page_is_attached_whole_as_its_list_reads_it(self):
        raised = tuple(
            Finding(
                "alpha",
                "",
                f"Example {n} needs you",
                "serious",
                "Body.",
                part=str(n),
                steps=(Do("Look.", label="Look"),),
            )
            for n in range(max(LIST_PAGE, ACTION_ITEMS_PAGE) + 2)
        )
        with installed(sibling(findings=(raising("alpha", *raised),))):
            (contents,) = _session(OPERATOR, lambda client: client.read_resource("hq://action_items")).contents
            first = list_resource("action_items", None, principal=OPERATOR)

        attached = json.loads(contents.text)
        self.assertTrue(first["truncated"])
        self.assertEqual((attached["count"], attached["truncated"]), (first["total"], False))
        self.assertEqual(attached["items"][: first["count"]], json.loads(json.dumps(first["items"], default=str)))
        # The machine API's page of the queue is its own, larger than the MCP tools'.
        self.assertGreater(LIST_PAGE, ACTION_ITEMS_PAGE)

    def test_an_extension_kind_is_a_template_that_reads_any_identifier_as_itself(self):
        identifier = "a b/c?d#e&f,g%h+i:j;k=é"

        async def steps(client):
            offered = {each.name: each for each in (await client.list_resource_templates()).resource_templates}
            self.assertTrue(offered[KIND].description)
            return await client.read_resource(
                UriTemplate.parse(offered[KIND].uri_template).expand({"name": identifier})
            )

        with served(with_kind(_kind())) as server:
            (contents,) = _session(HOLDER, steps, server).contents

        self.assertEqual(json.loads(contents.text), {"name": identifier, "state": "ok"})

    def test_an_identifier_completes_from_what_the_caller_lists_a_bounded_page_at_once(self):
        async def steps(client):
            ref = types.ResourceTemplateReference(uri=f"hq://{KIND}/{{name}}")
            return [
                (await client.complete(ref, {"name": "name", "value": typed})).completion
                for typed in ("example-01", "")
            ]

        with served(with_kind(_kind())) as server:
            some, every = _session(HOLDER, steps, server)
            none = _session(MCP_READER, steps, server)

        self.assertEqual(some.values, [name for name in NAMES if name.startswith("example-01")])
        self.assertEqual((every.values, every.has_more), (NAMES[: len(every.values)], True))
        self.assertLessEqual(len(every.values), 100)
        self.assertEqual([each.values for each in none], [[], []])

    def test_what_cannot_be_read_is_a_protocol_error_and_a_denied_view_is_recorded_as_a_call_is(self):
        async def refused(client, method, asked):
            with self.assertRaises(MCPError) as raised:
                await getattr(client, method)(asked)
            return raised.exception.error

        def on(server, method, asked):
            return _session(MCP_READER, lambda client: refused(client, method, asked), server)

        for uri in ("hq://example.missing", "hq://example.missing/one", "https://example.com/hq", "hq://hq?x=1"):
            with self.subTest(uri=uri):
                self.assertEqual(on(mcp, "read_resource", uri).code, types.INVALID_PARAMS)
        with mock.patch(PAUSED, return_value=frozenset({"mcp"})):
            for method, asked in (("get_prompt", "needs-me"), ("read_resource", "hq://hq")):
                self.assertEqual(on(mcp, method, asked).data, {"code": "agents_paused"})
        with served(with_kind(_kind())) as server:
            self.assertEqual(on(server, "read_resource", f"hq://{KIND}/one").data, {"code": "forbidden"})
        denied = AuditLog.objects.filter(action=AuditLog.Action.DENIED).latest("id").metadata
        self.assertEqual(
            (denied["interface"], denied["actor"], denied["reason"], denied["authenticated"]),
            ("mcp", MCP_READER.actor, "forbidden", True),
        )
