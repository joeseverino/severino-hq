"""A held request goes stale when what it would apply, or what its page showed,
moves; never when the controller only reads the same record again."""

from django.test import TestCase

from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.core.models import AuditLog

from ..approval_review import preview
from ..approvals import APPROVE, AUDIT_LABEL, REJECT, offers
from ..capabilities import execute_capability
from ..security import Principal, mcp_principal
from .consent import pressed
from .test_approvals import POLICY_KEY, an_operator, declare_policy, policy_document, reconcile_payload


def held_for(capability: str, payload: dict, target: str, principal: Principal = None) -> ApprovalRequest:
    answer = execute_capability(capability, payload, principal=principal or mcp_principal(), target=target)
    assert answer.get("status") == "awaiting_approval", answer
    return ApprovalRequest.objects.get(pk=answer["approval"]["id"])


def decided(held: ApprovalRequest) -> str:
    """The state a person's approval leaves it in, kept though the press that
    settled it was refused inside its retry key's transaction."""

    pressed(APPROVE, approval_id=str(held.id))
    held.refresh_from_db()
    return held.state


class LiveComparisonStalenessTests(TestCase):
    """An apply is shown against the live record, so that record counts."""

    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        self.resource = declare_policy()
        self.resource.status = {"document": policy_document("group:live")}
        self.resource.save(update_fields=("status",))
        self.held = held_for("infrastructure.resource.reconcile", reconcile_payload(), POLICY_KEY)

    def test_the_live_record_it_was_compared_against_moving_stales_it(self):
        self.assertTrue(preview(self.held).rows, "the page shows the live record")
        self.resource.status = {"document": policy_document("group:elsewhere")}
        self.resource.save(update_fields=("status",))

        self.assertEqual(decided(self.held), ApprovalRequest.State.STALE)
        said = AuditLog.objects.filter(object_type=AUDIT_LABEL, object_id=str(self.held.id))
        self.assertTrue(said.exclude(action=AuditLog.Action.CREATED).exists(), "the settle is in the audit log")

    def test_one_that_moved_draws_its_approve_refused_and_a_read_settles_nothing(self):
        operator = an_operator("reader")

        def offered() -> dict[str, str]:
            return {link.name: link.refusal for link in offers(operator, (self.held,))[self.held.pk].actions}

        self.assertEqual(offered(), {APPROVE: "", REJECT: ""})
        self.resource.status = {"document": policy_document("group:elsewhere")}
        self.resource.save(update_fields=("status",))

        refused = offered()
        self.assertTrue(refused[APPROVE], "its Approve is drawn refused, saying why")
        self.assertEqual(refused[REJECT], "")
        self.held.refresh_from_db()
        self.assertEqual(self.held.state, ApprovalRequest.State.PENDING)
        self.assertEqual(decided(self.held), ApprovalRequest.State.STALE)
