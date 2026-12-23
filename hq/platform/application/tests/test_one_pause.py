"""A brake on an agent holds what it already asked for as firmly as what it
calls: nothing of the agent's is approved or claimed by a worker until it is
lifted, and what anyone else asked for goes on."""

from dataclasses import replace

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.platform.core.models import AgentAccess, AgentDevice, AgentIdentity
from hq.platform.core.testing import AGENT, managing_everything

from ..approvals import APPROVE
from ..capabilities import execute_capability
from ..controller import claim_next_operation
from ..security import Principal
from .consent import pressed
from .test_approvals import GATED_KIND, POLICY_KEY, an_operator, declare_policy, reconcile_payload

LAPTOP = replace(AGENT, device="nLAPTOP1CNTRL")
DESKTOP = replace(AGENT, device="nDESKTOP1CNTRL")
OTHER = replace(AGENT, actor="example-other")


class HeldByABrakeTests(TestCase):
    def setUp(self):
        managing_everything()
        declare_policy()
        self.operator = an_operator()
        agent = AgentIdentity.objects.create(client_id=AGENT.actor)
        device = AgentDevice.objects.create(identity=agent, node_id=LAPTOP.device)
        paused = AgentAccess.objects.create(pk=1)
        # Each brake, and who asks beside the agent it stops.
        self.brakes = (
            (paused, {"paused": True}, {"paused": False}, self.operator),
            (agent, {"blocked_at": timezone.now()}, {"blocked_at": None}, OTHER),
            (device, {"blocked_at": timezone.now()}, {"blocked_at": None}, DESKTOP),
        )

    def ask(self, principal: Principal) -> str:
        answer = execute_capability(
            "infrastructure.resource.reconcile", reconcile_payload(), principal=principal, target=POLICY_KEY
        )
        self.assertTrue(answer["ok"], answer)
        return answer.get("approval", {}).get("id", "")

    def approve(self, held: str) -> str | None:
        answer = pressed(APPROVE, approval_id=held, principal=self.operator)
        return None if answer["ok"] else answer["error"]["code"]

    def claimed(self) -> bool:
        return (
            claim_next_operation("example-worker", capabilities=((GATED_KIND, "reconcile"),))["operation"] is not None
        )

    def test_what_a_stopped_agent_asked_for_waits_until_its_brake_is_lifted(self):
        for row, on, off, beside in self.brakes:

            def brake(state, row=row):
                type(row).objects.filter(pk=row.pk).update(**state)

            with self.subTest(brake=type(row).__name__), transaction.atomic():
                held = self.ask(LAPTOP)
                brake(on)
                self.assertEqual(self.approve(held), "precondition")
                self.assertEqual(ApprovalRequest.objects.get(pk=held).state, ApprovalRequest.State.PENDING)
                brake(off)
                self.assertIsNone(self.approve(held))
                brake(on)
                self.assertFalse(self.claimed())
                self.assertEqual(OperationRequest.objects.get().state, OperationRequest.State.QUEUED)
                brake(off)
                self.assertTrue(self.claimed())
                transaction.set_rollback(True)

            with self.subTest(beside=beside.actor), transaction.atomic():
                brake(on)
                if theirs := self.ask(beside):
                    self.assertIsNone(self.approve(theirs))
                self.assertTrue(self.claimed())
                transaction.set_rollback(True)
