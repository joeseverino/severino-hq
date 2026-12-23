"""The same call is refused the same way on every door: the machine API's query
string or body, an MCP tool's arguments, the operator's ``hq_call`` and an
extension's call answer with one code, one sentence and one set of details,
none of which repeats a value it refused or what HQ raised."""

import json
from dataclasses import replace
from itertools import pairwise
from unittest.mock import Mock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.types import PARSE_ERROR

from hq.domains.projects.models import Project
from hq.platform.application.capabilities import capability_registry, command_spec
from hq.platform.application.integration_testing import commands_registered
from hq.platform.application.tests.host_only import host_only
from hq.platform.core.models import AuditLog
from hq.platform.core.tests import audit_rows

from ..testing import ContractClient
from .doors import API, MCP, OPERATOR, At, Caller, at_the_door, each_door, posting

READER = Caller("example-agent", "read")
# A caller that may run every change ``CALLS`` names, so what each door refuses is what the call carried.
WRITER = Caller("example-agent", "read write_projects write_expenses")
UNREAD = Caller("example-agent", "write_projects")
FOCUS = "resource:example-focus"
RUN = "execute_capability"
# Calls whose target or stale-write token is not of its kind, each to a capability that takes a target.
CALLS = (
    ("expense.update", {"target": "example-not-digits"}),
    ("project.update", {"target": ""}),
    ("project.update", {"target": "example", "expected_updated_at": "example-not-a-time"}),
    ("project.update", {"target": "example", "expected_updated_at": 1}),
    ("expense.update", {"target": True}),
)
# Each read's tool, the integer it narrows by, and values as an MCP caller
# sends them; the API's query string carries each one's JSON text.
COUNTS = (
    ("get_topology", "depth", ("abc", "2 ", "5_0", "", True, 1.0, 9, -1), {"focus": FOCUS}),
    ("get_findings", "limit", ("many", "+3", "1.0", "", False, 0, -3), {}),
)
REFUSED = (
    *(
        ("invalid_input", READER, tool, {**rest, field: value})
        for tool, field, values, rest in COUNTS
        for value in values
    ),
    # A text narrowing that names none of its choices.
    ("invalid_input", READER, "get_topology", {"lens": "example-unknown"}),
    ("invalid_input", READER, "get_topology", {"focus": FOCUS, "direction": "sideways"}),
    ("invalid_input", READER, "get_topology", {"lens": ""}),
    ("invalid_input", READER, "get_findings", {"rule": ""}),
    ("invalid_input", READER, "get_findings", {"severity": "critical"}),
    ("invalid_input", READER, "get_findings", {"severity": ""}),
    ("unknown_resource", READER, "describe_resources", {"name": "cloudflare.dns_record"}),
    ("unknown_resource", READER, "describe_resources", {"name": ""}),
    *(("invalid_input", WRITER, RUN, {"name": name, "payload": {}, **carried}) for name, carried in CALLS),
    # Asked before what the call carried, so no caller without the grant learns the shape it would have taken.
    *(("insufficient_scope", READER, RUN, {"name": name, "payload": {}, **carried}) for name, carried in CALLS),
    ("insufficient_scope", UNREAD, "get_topology", {"lens": "example-unknown"}),
    ("insufficient_scope", UNREAD, "get_findings", {"rule": "example-unknown"}),
)
SECRET = "example-secret-not-for-logs"
# A refused value in each place a call carries one, with the code it is refused
# by: a field of the wrong type, a choice none declares, a stamp a validator of
# HQ's own refuses, a target not of its kind, a read's count, a filter no list
# has, and a resource, an identifier or a findings rule naming nothing.
CREATE = {"name": "Example", "slug": "example", "status": "active", "idempotency_key": "example-key"}
SECRETS = (
    ("invalid_input", WRITER, RUN, {"name": "project.create", "payload": CREATE | {"name": [SECRET]}}),
    ("invalid_input", WRITER, RUN, {"name": "project.create", "payload": CREATE | {"status": SECRET}}),
    (
        "invalid_input",
        WRITER,
        RUN,
        {
            "name": "project.update",
            "payload": {"idempotency_key": "example-stamp"},
            "target": "example",
            "expected_updated_at": SECRET,
        },
    ),
    ("invalid_input", WRITER, RUN, {"name": "expense.update", "payload": {}, "target": SECRET}),
    ("invalid_input", READER, "list_resource", {"name": "projects", "limit": SECRET}),
    ("invalid_input", READER, "list_resource", {"name": "projects", "filters": {"example_unknown": SECRET}}),
    ("unknown_resource", READER, "list_resource", {"name": SECRET}),
    *(
        ("not_found", READER, "get_resource", {"name": name, "identifier": SECRET})
        for name in ("projects", "assets", "machines", "infrastructure")
    ),
    ("not_found", READER, "get_findings", {"rule": SECRET}),
)


def _failing(name, raised, *, answers=None):
    """The registry with ``name``'s handler replaced by one that raises ``raised``, or that answers ``answers``."""

    failing = replace(command_spec(name), handler=Mock(side_effect=raised, return_value=answers))
    return commands_registered(*(failing if spec.name == name else spec for spec in capability_registry()))


class OneRefusalEachDoorTests(TestCase):
    def setUp(self):
        at_the_door(self)

    def test_a_call_is_refused_alike_on_every_door(self):
        self.enterContext(host_only())
        for code, caller, tool, arguments in REFUSED:
            with self.subTest(tool=tool, arguments=arguments):
                # The operator holds every grant, so only a caller lacking one is refused for it,
                # in a sentence that names the door it was refused at.
                ungranted = code == "insufficient_scope"
                refusal = At(self, API, caller)(tool, **arguments)["error"]
                self.assertEqual(refusal["code"], code)
                for asker in (caller,) if ungranted else (caller, OPERATOR):
                    for door in each_door(self, asker, tool):
                        with door:
                            answer = door(tool, **arguments)

                            self.assertFalse(answer["ok"])
                            if ungranted:
                                refusal["message"] = answer["error"]["message"]
                            self.assertEqual(answer["error"], refusal)

    def test_a_refusal_repeats_nothing_it_was_sent(self):
        """Neither message nor details carry a refused value: a payload can hold a
        secret, and a refusal travels further than the request did."""

        self.enterContext(host_only())
        for code, caller, tool, arguments in SECRETS:
            for asker in (caller, OPERATOR):
                for door in each_door(self, asker, tool):
                    with door:
                        answer = door(tool, **arguments)

                        self.assertEqual(answer["error"]["code"], code, answer)
                        self.assertNotIn(SECRET, json.dumps(answer))

    def test_what_hq_raises_is_answered_as_operation_failed_and_only_logged(self):
        run = {"name": "project.create", "payload": CREATE}
        for caller in (WRITER, OPERATOR):
            for door in each_door(self, caller, RUN):
                with (
                    door,
                    _failing("project.create", RuntimeError(SECRET)),
                    self.assertLogs("severino.capabilities", "ERROR") as logged,
                ):
                    answer = door(RUN, **run)

                    self.assertEqual(answer["error"]["code"], "operation_failed")
                    self.assertNotIn(SECRET, json.dumps(answer))
                    self.assertIsNotNone(logged.records[0].exc_info)
        # A handler's refusal in a code the contract holds no status for is answered as the contract answers it.
        raw = {"ok": False, "error": {"code": "example_unlisted", "message": SECRET, "details": SECRET}}
        for door in each_door(self, WRITER, RUN, doors=(API, MCP)):
            with (
                door,
                _failing("project.create", None, answers=raw),
                self.assertLogs("severino.capabilities", "ERROR") as logged,
            ):
                answer = door(RUN, **run)

                self.assertEqual(answer["error"]["code"], "operation_failed")
                self.assertNotIn(SECRET, json.dumps(answer))
                self.assertIn("example_unlisted", "\n".join(logged.output))
        for door, read in ((API, "hq.platform.api.views"), (MCP, "hq.platform.mcp.services")):
            with (
                At(self, door, READER) as asked,
                patch(f"{read}.list_application_resource", side_effect=RuntimeError(SECRET)),
                self.assertLogs("severino.capabilities", "ERROR"),
            ):
                answer = asked("list_resource", name="projects")

                self.assertEqual(answer["error"]["code"], "operation_failed")
                self.assertNotIn(SECRET, json.dumps(answer))

    def test_a_denied_call_leaves_one_denied_row_naming_the_caller(self):
        for caller, tool, arguments in (
            (READER, "list_resource", {"name": "audit"}),
            (UNREAD, "get_topology", {}),
            (READER, RUN, {"name": "project.create", "payload": {}}),
        ):
            for door in each_door(self, caller, tool, doors=(API, MCP)):
                with door:
                    before = audit_rows.mark()

                    self.assertFalse(door(tool, **arguments)["ok"])

                    row = audit_rows.since(before).get(action=AuditLog.Action.DENIED)
                    self.assertEqual((row.metadata["interface"], row.metadata["actor"]), (door.name, caller.client))


class ReadStrictlyTests(TestCase):
    """What each door's own encoding could blur is refused before anything runs."""

    def setUp(self):
        at_the_door(self)

    def test_a_body_repeating_a_field_or_holding_a_constant_is_no_json_whole_or_in_pieces(self):
        for payload in (
            '{"name":"Example","name":"Other"}',
            '{"name":"Example","notes":NaN}',
            '{"name":"Example","notes":-Infinity}',
        ):
            api = self.client.post(
                "/api/v2/capabilities/project.create/",
                f'{{"payload":{payload}}}',
                content_type="application/json",
                headers=WRITER.bearer() | {"Idempotency-Key": "a"},
            )
            call = (
                '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"execute_capability",'
                f'"arguments":{{"name":"project.create","payload":{payload}}}}}}}'
            ).encode()
            # Cut inside the second name and the constant, so no piece shows the fault.
            cuts = (0, call.rindex(b'"name"') + 3, len(call) - 6, len(call))

            async def pieces(call=call, cuts=cuts):
                for start, end in pairwise(cuts):
                    yield call[start:end]

            async def steps(post, call=call, pieces=pieces):
                return [await post(WRITER, body) for body in (call, pieces())]

            with self.subTest(payload):
                self.assertEqual((api.status_code, api.json()["error"]["code"]), (400, "invalid_json"))
                for mcp in async_to_sync(posting)(steps):
                    self.assertEqual((mcp.status_code, mcp.json()["error"]["code"]), (400, PARSE_ERROR), mcp.text)
        self.assertFalse(Project.objects.exists())

    def test_a_query_sends_each_parameter_and_each_member_once(self):
        records = "resources/reading.records/?kind=github.workflow_run"
        for asked in (
            "topology/?depth=1&depth=2",
            "topology/?lens=unobserved-resources&lens=unobserved-resources",
            "resources/projects/?fields=slug&fields=name",
            "resources/projects/example/?fields=slug&fields=name",
            f"{records}&where=main&where[branch]=main",
            f"{records}&where[branch]=main&where=main",
            f"{records}&where[branch]=main&where[branch]=dev",
        ):
            with self.subTest(asked):
                response = ContractClient().get(f"/api/v2/{asked}", headers=READER.bearer())
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_input"))

    def test_the_api_takes_a_retry_key_only_in_its_header(self):
        for header in ({}, {"Idempotency-Key": "example-key"}):
            with self.subTest(header):
                response = ContractClient().post(
                    "/api/v2/capabilities/project.create/",
                    json.dumps({"payload": CREATE}),
                    content_type="application/json",
                    headers=WRITER.bearer() | header,
                )
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(Project.objects.exists())
