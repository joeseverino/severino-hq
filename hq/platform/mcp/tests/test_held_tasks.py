"""A held change, and a run a call queued, as a task of the MCP tasks extension, through the SDK's own client.

The client waits on the task while a person decides in HQ and HQ does the
work: it reads working, saying what it holds and where it is decided, then the
call's answer once the work ends, or a refusal once an operator rejects it or
it fails. Nothing in the extension approves or rejects it; a cancel is its
asker withdrawing it, or cancelling the run until that starts, and a task
answers only the caller that asked.
"""

from contextlib import contextmanager
from datetime import timedelta
from itertools import product
from typing import Any, Literal

from asgiref.sync import async_to_sync
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from mcp import Client, types
from mcp.client.extension import ClientExtension, ResultClaim
from mcp.shared.exceptions import MCPError
from pydantic import Field, TypeAdapter

from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule, OperationRequest
from hq.platform.application.approval_review import asked
from hq.platform.application.approvals import APPROVE, REJECT
from hq.platform.application.controller import ControllerReport, claim_next_operation, report_operation
from hq.platform.application.routes import reverse
from hq.platform.application.security import Principal, mcp_principal, web_principal
from hq.platform.application.site import site_url
from hq.platform.application.tests.consent import pressed
from hq.platform.application.tests.procedures import RESTART_RUN, Supply, manifest, run_payload
from hq.platform.core.models import AgentIdentity
from hq.platform.core.testing import declare, managing_everything, operator, run_ended

from ..identity import set_principal
from ..server import mcp

POLICY_KEY = "access-policy"
LOGS = "example.service_logs"
WORKER = "example-worker"
ANSWER = TypeAdapter(dict[str, Any])
KEY = {"idempotency_key": "example-once"}
# A change the controller applies and one the automation worker runs, each
# held for a person, and a run nothing holds.
CHANGE = {
    "name": "infrastructure.resource.reconcile",
    "payload": KEY | {"reason": "Stated reason for the change."},
    "target": POLICY_KEY,
}
RESTART = {"name": RESTART_RUN, "payload": run_payload() | KEY}
READ = {"name": f"automation.{LOGS}.run", "payload": run_payload()}
WORK = {"a controller's change": CHANGE, "a playbook's change": RESTART, "a playbook's read": READ}
PROJECT = {"name": "project.create", "payload": KEY | {"name": "Held project"}}


class CreatedTask(types.Result):
    """The extension's CreateTaskResult, as its specification shapes it."""

    result_type: Literal["task"] = Field(alias="resultType")
    task_id: str
    status: str
    created_at: str
    last_updated_at: str
    ttl_ms: int | None
    poll_interval_ms: int | None = None
    status_message: str | None = None


async def _unresolved(_result, _context):
    raise AssertionError("These tests read the task themselves.")


class Tasks(ClientExtension):
    identifier = "io.modelcontextprotocol/tasks"

    def claims(self):
        return (ResultClaim(result_type="task", model=CreatedTask, resolve=_unresolved),)


class TaskRequest(types.Request[types.GetTaskRequestParams, str]):
    name_param = "taskId"


def _claim(work):
    """The controller's or the automation worker's claim of the operation ``work`` queued."""

    kind = ("tailscale.policy", "reconcile") if work is CHANGE else ("automation.operation", "run")
    claimed = claim_next_operation(WORKER, capabilities=(kind,))
    return OperationRequest.objects.get(pk=claimed["operation"]["id"])


def _end(work, operation, *, success):
    if work is CHANGE:
        report = ControllerReport(
            success=success, observed_generation=operation.input.get("generation"), message="As it went."
        )
        report_operation(str(operation.pk), report, controller_id=WORKER)
    else:
        run_ended(str(operation.pk), WORKER, ending="succeeded" if success else "errored", message="As it went.")


@override_settings(SEVERINO_SITE_HOST="hq.example.com")
class TaskTests(TestCase):
    def setUp(self):
        managing_everything()
        declare(POLICY_KEY, "tailscale.policy", {"document": "{}"})
        Supply(self, manifest(), manifest(id=LOGS, effect="read", retry="safe"))
        self.agent = Principal("example-agent", "mcp", mcp_principal().capabilities | {"write_projects"})
        self.other = Principal("example-other-agent", "mcp", self.agent.capabilities)
        self.person = web_principal(operator())
        # The grant its token showed as it called, as admission keeps it.
        AgentIdentity.objects.create(client_id=self.agent.actor, granted=sorted(self.agent.capabilities))

    def _session(self, steps, principal, *, tasks=True):
        async def run():
            async with Client(mcp.server, extensions=[Tasks()] if tasks else None) as client:
                return await steps(client)

        with set_principal(principal or self.agent):
            return async_to_sync(run)()

    def _ask(self, work, principal=None, *, tasks=True):
        async def steps(client):
            answer = await client.session.call_tool("execute_capability", work, allow_claimed=True)
            self.assertEqual(isinstance(answer, CreatedTask), tasks, answer)
            return answer

        return self._session(steps, principal, tasks=tasks)

    def _task(self, task_id, method="get", principal=None, *, tasks=True, **fields):
        """The task method's answer, or the protocol error it was refused with."""

        async def steps(client):
            params = types.GetTaskRequestParams(task_id=task_id).model_copy(update=fields)
            request = TaskRequest(method=f"tasks/{method}", params=params)
            try:
                return await client.session.send_request(request, ANSWER)
            except MCPError as refused:
                return refused.error

        return self._session(steps, principal, tasks=tasks)

    def _decide(self, task, decision=APPROVE, **said):
        return pressed(decision, approval_id=task.task_id, principal=self.person, **said)

    def _ended(self, task, *, principal=None):
        """What a completed task holds: the call's own result."""

        read = self._task(task.task_id, principal=principal)
        self.assertEqual(read["status"], "completed")
        self.assertIn("statusMessage", read)
        return types.CallToolResult.model_validate(read["result"])

    @contextmanager
    def _apart(self, **case):
        """A subtest whose rows are gone when it ends."""

        with self.subTest(**case), transaction.atomic():
            yield
            transaction.set_rollback(True)

    def test_work_is_a_task_that_waits_for_its_person_and_its_end_then_answers_as_the_call_would(self):
        for case, work in WORK.items():
            with self._apart(work=case):
                created = self._ask(work)
                reads, held = [self._task(created.task_id)], ApprovalRequest.objects.first()
                if held is not None:
                    self.assertEqual((created.task_id, OperationRequest.objects.count()), (str(held.pk), 0))
                    link = site_url(reverse("approvals:request", kwargs={"approval_id": held.pk}))
                    for said in (created.status_message, reads[0]["statusMessage"]):
                        # The sentence the decision card and the audit log say it by, and where it is decided.
                        self.assertIn(str(asked(held)), said)
                        self.assertIn(link, said)
                    self._decide(created)
                    reads.append(self._task(created.task_id))
                    # Read again sooner than a person answers, and never lapsed while it applies.
                    self.assertLess(reads[1]["pollIntervalMs"], created.poll_interval_ms)
                    self.assertIsNone(reads[1].get("ttlMs"))
                operation = _claim(work)
                for read in (*reads, self._task(created.task_id)):
                    self.assertEqual(read["status"], "working")
                    self.assertNotIn("result", read)
                    # Within what Claude Code honors.
                    self.assertTrue(250 <= read["pollIntervalMs"] <= 30_000, read)

                _end(work, operation, success=True)

                result = self._ended(created)
                self.assertFalse(result.is_error)
                ran = result.structured_content["operation"]
                self.assertEqual((ran["id"], ran["state"]), (str(operation.pk), "succeeded"))

    def test_work_that_fails_completes_as_a_tool_error(self):
        for case, work in WORK.items():
            with self._apart(work=case):
                created = self._ask(work)
                if work is not READ:
                    self._decide(created)
                _end(work, _claim(work), success=False)

                # The call failed, not the protocol.
                result = self._ended(created)
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content["error"]["details"]["operation"]["state"], "failed")

    def test_a_change_that_queues_nothing_completes_once_a_person_approves(self):
        CapabilityRule.objects.create(subject=self.agent.actor, capability="project.create", rule="approve")
        created = self._ask(PROJECT)
        approved = self._decide(created)

        self.assertEqual(self._ended(created).structured_content, approved["result"])

    def test_a_hold_rejected_or_never_decided_completes_as_its_refusal(self):
        for code, words in (("operator_rejected", "Not this week."), ("expired", "")):
            with self._apart(code=code):
                created = self._ask(CHANGE)
                if code == "expired":
                    ApprovalRequest.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
                else:
                    self._decide(created, REJECT, note=words)

                result = self._ended(created)
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content["error"]["code"], code)
                self.assertIn(words, result.structured_content["error"]["message"])
                self.assertFalse(OperationRequest.objects.exists())

    def test_a_task_is_its_askers_alone(self):
        """Another agent is told no more than of an id nothing holds, and asking the same is a task of its own."""

        absent = self._task("00000000-0000-4000-8000-000000000000", principal=self.other)
        for case, work in WORK.items():
            with self._apart(work=case):
                created = self._ask(work)
                for method in ("get", "cancel"):
                    refused = self._task(created.task_id, method, self.other)
                    self.assertEqual((refused.code, refused.message), (types.INVALID_PARAMS, absent.message))
                self.assertEqual(self._task(created.task_id)["status"], "working")
        mine, theirs = self._ask(CHANGE), self._ask(CHANGE, self.other)
        self.assertNotEqual(theirs.task_id, mine.task_id)
        self.assertEqual(ApprovalRequest.objects.get(pk=theirs.task_id).requested_actor, self.other.actor)

    def test_a_cancel_withdraws_a_hold_or_cancels_its_work_until_that_starts(self):
        for (case, work), (stage, status, left) in product(
            WORK.items(),
            (("held", "cancelled", []), ("approved", "cancelled", ["cancelled"]), ("started", "working", ["claimed"])),
        ):
            if work is READ and stage == "held":
                continue
            with self._apart(work=case, stage=stage):
                created = self._ask(work)
                if work is not READ and stage != "held":
                    self._decide(created)
                if stage == "started":
                    _claim(work)

                cancelled = self._task(created.task_id, "cancel")

                read = self._task(created.task_id)
                # Acknowledged with the empty result the extension requires.
                self.assertEqual(cancelled.keys() - {"resultType", "_meta"}, set())
                self.assertEqual(read["status"], status)
                self.assertNotIn("result", read)
                self.assertEqual(list(OperationRequest.objects.values_list("state", flat=True)), left)
                if stage == "held":
                    self.assertEqual(ApprovalRequest.objects.get().state, "withdrawn")

    def test_an_update_decides_nothing(self):
        created = self._ask(CHANGE)

        self._task(created.task_id, "update", input_responses={"approve": {"ok": True}})

        self.assertEqual(self._task(created.task_id)["status"], "working")
        self.assertEqual(ApprovalRequest.objects.get().state, ApprovalRequest.State.PENDING)

    def test_a_client_without_the_extension_keeps_the_answer(self):
        held, queued = self._ask(CHANGE, tasks=False), self._ask(READ, tasks=False)

        self.assertEqual(held.structured_content["status"], "awaiting_approval")
        self.assertIn("operation", queued.structured_content)
        self.assertEqual(self._task(held.structured_content["approval"]["id"], tasks=False).code, -32021)
