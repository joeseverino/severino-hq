"""``hq_call``: what it refuses to read, and ``--agent``, a development server's
agent door: there only with DEBUG on a server loopback alone reaches, holding
the grant named and no more, and meeting the admission, brakes, authorization
and approval an agent meets over /api/mcp/."""

import json
from contextlib import nullcontext
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.platform.core.attribution import command_operation, from_the_shell
from hq.platform.core.management.commands.hq_call import agent_door
from hq.platform.core.models import AgentAccess, AgentIdentity
from hq.platform.core.tests import audit_rows

from .procedures import RESTART_RUN, Supply, manifest, run_payload

AGENT = "example-agent"
LOGS = "example.service_logs"
READ = json.dumps({"tool": "describe_resources"})


def _called(request: str, *arguments: str):
    """What the command wrote for ``request``, and whether it exited with an
    error, in a shell bound as ``manage.py`` binds every command."""

    output, failed = StringIO(), False
    with (
        mock.patch("sys.stdin", StringIO(request)),
        from_the_shell(command_operation(["manage.py", "hq_call"])),
    ):
        try:
            call_command("hq_call", *arguments, stdout=output)
        except CommandError:
            failed = True
    return json.loads(output.getvalue()) if output.getvalue() else None, failed


def _as_agent(request: str, *grants: str):
    return _called(request, "--agent", AGENT, *(word for grant in grants for word in ("--grant", grant)))


@override_settings(DEBUG=True, ALLOWED_HOSTS=["127.0.0.1", "localhost", "[::1]"])
class HqCallTests(TestCase):
    def test_a_request_that_names_no_call_exits_with_an_error(self):
        for raw in (
            "not json",
            "[]",
            '{"tool": 3}',
            '{"tool": "example"}',
            '{"tool": "get_topology", "arguments": []}',
        ):
            with self.subTest(raw):
                self.assertTrue(_called(raw)[1])

    def test_no_agent_door_opens_past_loopback_without_debug_or_for_a_grant_no_agent_carries(self):
        here = nullcontext()
        for case, settings, arguments in (
            ("no debug", override_settings(DEBUG=False), ("--agent", AGENT, "--grant", "read")),
            *(
                (hosts, override_settings(ALLOWED_HOSTS=hosts), ("--agent", AGENT, "--grant", "read"))
                for hosts in (["127.0.0.1", "hq.example.com"], ["192.0.2.7"], ["*"], [".localhost.example.com"], [])
            ),
            ("unknown", here, ("--agent", AGENT, "--grant", "read", "--grant", "example_unknown")),
            ("held only at a person's own interfaces", here, ("--agent", AGENT, "--grant", "adopt_playbooks")),
            ("blank", here, ("--agent", AGENT, "--grant", " , ")),
            ("none", here, ("--agent", AGENT)),
            ("a grant and no agent", here, ("--grant", "read")),
        ):
            with self.subTest(case), settings:
                self.assertEqual(_called(READ, *arguments), (None, True))
        self.assertFalse(AgentIdentity.objects.exists())
        self.assertEqual(
            agent_door(AGENT, ["read,manage_infrastructure"]).capabilities, {"read", "manage_infrastructure"}
        )

    def test_a_call_meets_what_an_agents_does_over_mcp(self):
        Supply(self, manifest(), manifest(id=LOGS, effect="read", retry="safe"))

        def ask(name, **fields):
            arguments = {"name": name, "payload": run_payload(**fields)}
            return json.dumps({"tool": "execute_capability", "arguments": arguments})

        read = ask(f"automation.{LOGS}.run")
        change = ask(RESTART_RUN, idempotency_key="example-ask")

        refused, failed = _as_agent(change, "read")
        self.assertEqual((refused["ok"], failed), (False, True))
        self.assertFalse(ApprovalRequest.objects.exists() or OperationRequest.objects.exists())

        before = audit_rows.mark()
        held, failed = _as_agent(change, "read", "manage_infrastructure")
        self.assertEqual((held["status"], failed), ("awaiting_approval", False))
        request = ApprovalRequest.objects.get()
        self.assertEqual((request.requested_actor, request.requested_interface), (AGENT, "mcp"))
        self.assertFalse(OperationRequest.objects.exists())
        self.assertEqual(
            set(audit_rows.since(before).values_list("actor", "interface")), {(AGENT, "mcp")}, "written as the shell"
        )

        ran, failed = _as_agent(read, "read")
        self.assertEqual((ran["queued"], failed), (True, False))
        queued = OperationRequest.objects.get()
        self.assertEqual((queued.requested_actor, queued.requested_interface), (AGENT, "mcp"))

        AgentAccess.objects.create(pk=1, paused=True)
        paused, failed = _as_agent(read, "read")
        self.assertEqual((paused["error"]["code"], failed), ("agents_paused", True))
        self.assertEqual(OperationRequest.objects.count(), 1)
