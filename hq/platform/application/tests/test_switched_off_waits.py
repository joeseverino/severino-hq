"""Work queued for a record before it was switched off never reaches the controller.

Switching a declaration off pauses HQ's changes to its record. A reconcile
already waiting would otherwise be handed over, and the controller would
write the record HQ was told to leave alone.
"""

from django.test import TestCase

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.platform.application.tests.consent import consented
from hq.platform.core.testing import managing_everything

from ..capabilities import execute_capability
from ..controller import ControllerReport, claim_next_operation, peek_next_operation, report_operation
from ..report_testing import bridged
from ..resource_operations import OperationCommand, request_reconcile, request_removal
from ..security import cli_principal
from .inventory_records import A_REWRITE, a_sweep

KIND = "adguard.rewrite"
RECONCILES = ((KIND, "reconcile"),)


class QueuedBeforeTheSwitchOffTests(TestCase):
    def setUp(self):
        managing_everything()
        bridged("inventory", a_sweep(**{KIND: [A_REWRITE]}))
        resource = ManagedResource.objects.get(kind=KIND)
        request_reconcile(OperationCommand(), consented=consented(cli_principal()), current_key=resource.key)
        self.resource = resource

    def switch_off(self):
        answer = execute_capability(
            "infrastructure.resource.update",
            {"enabled": False},
            principal=cli_principal(),
            target=self.resource.key,
        )
        self.assertTrue(answer["ok"], answer)

    def test_the_controller_is_handed_nothing(self):
        self.switch_off()
        self.assertIsNone(peek_next_operation(capabilities=RECONCILES)["operation"])
        self.assertIsNone(claim_next_operation("test-controller", capabilities=RECONCILES)["operation"])

    def rate_limited(self, operation):
        report_operation(
            str(operation.pk),
            ControllerReport(success=False, observed_generation=operation.input["generation"], limited=True),
            controller_id="test-controller",
        )
        operation.refresh_from_db()

    def test_a_spent_allowance_cannot_put_back_work_switched_off_during_its_claim(self):
        operation = self.resource.operations.get(action="reconcile")
        claim_next_operation("test-controller", capabilities=RECONCILES, attempt="first")
        self.switch_off()
        self.rate_limited(operation)
        self.assertEqual(operation.state, OperationRequest.State.CANCELLED)
        self.assertEqual(operation.result["reason"], "SwitchedOff")
        self.assertIsNotNone(operation.completed_at)
        self.assertIsNone(operation.lease_expires_at)
        self.assertFalse(operation.claim_attempt)
        self.assertFalse(operation.claimed_by)
        self.assertIsNone(operation.claimed_at)

        # A removal is still allowed, including a retry under the same limit.
        request_removal(OperationCommand(), consented=consented(cli_principal()), current_key=self.resource.key)
        removal = self.resource.operations.get(action="delete")
        claim_next_operation("test-controller", capabilities=((KIND, "delete"),), attempt="second")
        self.rate_limited(removal)
        self.assertEqual(removal.state, OperationRequest.State.QUEUED)
        self.assertTrue(removal.result["limited"])
