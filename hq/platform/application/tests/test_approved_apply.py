"""One approval of a change to a record applies it live, whatever its kind.

A kind applied only by hand has HQ's whole copy written over what is live, so
the apply is held to the change approved: it runs only over a live record read
since the approval as the copy the change replaced.
"""

from django.db import transaction
from django.test import TestCase

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.platform.core.models import AuditLog

from ..approval_review import preview
from ..approvals import APPROVE, AUDIT_LABEL, REJECT, offers
from ..capabilities import execute_capability
from ..conditions import DRIFTED, holding
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..report_testing import bridged
from ..security import mcp_principal
from .consent import decided, pressed
from .test_approvals import (
    GATED_KIND,
    POLICY_KEY,
    an_operator,
    declare_policy,
    policy_document,
    reconcile_payload,
)
from .writers import keyed

CONTROLLER = "controller-example"


class ApprovedChangeAppliesTests(TestCase):
    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        self.resource = declare_policy()
        self.live(policy_document())

    def live(self, document):
        """A sweep that reads ``document`` as the tailnet's policy."""

        bridged("inventory", {GATED_KIND: {"ok": True, "records": [{"record": "policy", "document": document}]}})

    def ask(self, document):
        answer = execute_capability(
            "infrastructure.resource.update",
            keyed({"spec": {"document": document}}),
            principal=mcp_principal(),
            target=POLICY_KEY,
        )
        self.assertEqual(answer.get("status"), "awaiting_approval", answer)
        return ApprovalRequest.objects.get()

    def approved(self, document):
        held = self.ask(document)
        pressed(APPROVE, approval_id=str(held.id), principal=an_operator())
        return held

    def claim(self):
        return claim_next_operation(CONTROLLER, capabilities=((GATED_KIND, "reconcile"),))["operation"]

    def test_an_approved_change_of_its_spec_alone_is_applied_live_without_a_second_request(self):
        wanted = policy_document("group:elsewhere")
        held = self.approved(wanted)

        operation = OperationRequest.objects.get()
        self.assertEqual(operation.action, OperationRequest.Action.RECONCILE)
        # The apply is the approved call's own: who asked, and the approval it is keyed to.
        self.assertEqual(operation.requested_interface, "mcp")
        self.assertEqual(operation.approval, held)
        # Nobody is asked a second time.
        self.assertEqual(ApprovalRequest.objects.count(), 1)
        # Held for a read made after the approval, which the controller's pass makes.
        self.assertIsNone(self.claim())
        self.live(policy_document())
        claimed = self.claim()
        self.assertEqual(claimed["id"], str(operation.id))

        report_operation(
            claimed["id"],
            ControllerReport(
                success=True,
                observed_generation=operation.input["generation"],
                status={"applied": True, "document": wanted},
                conditions=[{"type": "Ready", "status": True, "reason": "Reconciled", "message": ""}],
            ),
            controller_id=CONTROLLER,
        )
        self.live(wanted)

        self.resource.refresh_from_db()
        # Sent its spec alone, it kept every field it was not sent.
        self.assertEqual(
            (self.resource.kind, self.resource.spec["document"], self.resource.enabled), (GATED_KIND, wanted, True)
        )
        self.assertFalse(holding(self.resource.conditions, DRIFTED))
        operation.refresh_from_db()
        self.assertEqual(operation.state, OperationRequest.State.SUCCEEDED)

    def test_a_live_record_unlike_the_copy_approved_over_is_never_overwritten(self):
        """Changed at the provider since the approval, or already unlike HQ's copy as it was approved."""

        for case, read_first in (("since", policy_document()), ("already", policy_document("group:changed-live"))):
            with self.subTest(case), transaction.atomic():
                self.live(read_first)
                self.approved(policy_document("group:elsewhere"))
                self.live(policy_document("group:changed-live"))

                self.assertIsNone(self.claim())

                operation = OperationRequest.objects.get()
                self.assertEqual(
                    (operation.state, operation.result["reason"]), (OperationRequest.State.FAILED, "Drifted")
                )
                transaction.set_rollback(True)

    def test_an_apply_whose_live_record_moved_draws_its_approve_refused_and_goes_stale_when_pressed(self):
        self.resource.status = {"document": policy_document("group:live")}
        self.resource.save(update_fields=("status",))
        asked = execute_capability(
            "infrastructure.resource.reconcile", reconcile_payload(), principal=mcp_principal(), target=POLICY_KEY
        )
        self.assertEqual(asked["status"], "awaiting_approval", asked)
        held = ApprovalRequest.objects.get()
        self.assertTrue(preview(held).rows, "the page shows the live record")

        reader = an_operator("reader")

        def offered():
            return {link.name: bool(link.refusal) for link in offers(reader, (held,))[held.pk].actions}

        self.assertEqual(offered(), {APPROVE: False, REJECT: False})
        self.resource.status = {"document": policy_document("group:elsewhere")}
        self.resource.save(update_fields=("status",))

        self.assertEqual(offered(), {APPROVE: True, REJECT: False})
        held.refresh_from_db()
        self.assertEqual(held.state, ApprovalRequest.State.PENDING, "a read settles nothing")
        self.assertEqual(decided(held), ApprovalRequest.State.STALE)
        said = AuditLog.objects.filter(object_type=AUDIT_LABEL, object_id=str(held.id))
        self.assertTrue(said.exclude(action=AuditLog.Action.CREATED).exists(), "the settle is in the audit log")
