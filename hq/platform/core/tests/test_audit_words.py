"""Every audit update says what someone changed, a secret field only that it
did, and none of what HQ keeps for its own use; and one record's rows are one address."""

import re
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.tests import bridge_client
from hq.domains.expenses.models import Expense
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.markup_testing import text
from hq.platform.application.projection import projection_scope
from hq.platform.application.security import cli_principal
from hq.platform.core import audit
from hq.platform.core.audit import audited_labels, register_audit
from hq.platform.core.audit_words import called, message_of
from hq.platform.core.bindings import operation_context
from hq.platform.core.models import AgentDevice, AgentIdentity, AuditLog
from hq.platform.core.testing import declare, managing_everything, operator

KEY = "example-rewrite"
REWRITE = {"domain": "app.example.com", "answer": "192.0.2.10"}
# What HQ derives of a record or its work: a digest, a clock's stamp of a lease.
DIGEST = re.compile(r"[0-9a-f]{32,}")


def claim_and_report() -> None:
    """The controller claims the queued request and reports it done, through the bridge."""

    operation = bridge_client.call(
        "claim", controller_id="example-controller", capability=["adguard.rewrite:reconcile", "adguard.rewrite:delete"]
    )
    operation = operation["operation"]
    generation = OperationRequest.objects.get(pk=operation["id"]).input["generation"]
    bridge_client.call(
        "report",
        {"success": True, "observed_generation": generation, "status": {}, "conditions": [], "message": "Applied."},
        controller_id="example-controller",
        operation=operation["id"],
    )


class UpdateMessageTests(TestCase):
    def an_expense(self) -> Expense:
        return Expense.objects.create(
            date=date(2026, 1, 2), vendor="Example Hosting", item="Server", total_cost=Decimal("10.00")
        )

    def updated(self, expense: Expense) -> AuditLog:
        return AuditLog.objects.filter(
            action=AuditLog.Action.UPDATED, object_type=audited_labels()[Expense], object_id=str(expense.pk)
        ).latest("pk")

    def test_a_redacted_field_s_update_says_only_that_it_changed(self):
        with audit.withdrawn(Expense) as labels:
            register_audit(Expense, labels[Expense], redact=("vendor",))
            expense = Expense.objects.get(pk=self.an_expense().pk)
            expense.vendor = "Example Secret Vendor"
            expense.save()

            row = self.updated(expense)
        self.assertTrue(row.message)
        self.assertNotIn("Example", row.message)

    def test_each_update_in_a_record_s_life_says_what_moved_and_nothing_hq_derived(self):
        managing_everything()
        first = AuditLog.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
        created = execute_capability(
            "infrastructure.resource.create",
            {"key": KEY, "kind": "adguard.rewrite", "spec": dict(REWRITE)},
            principal=cli_principal(),
        )
        self.assertTrue(created["ok"], created)
        claim_and_report()
        changed = execute_capability(
            "infrastructure.resource.update",
            {"spec": {**REWRITE, "answer": "192.0.2.11"}},
            principal=cli_principal(),
            target=KEY,
        )
        self.assertTrue(changed["ok"], changed)
        claim_and_report()
        removed = execute_capability(
            "infrastructure.resource.remove", {"idempotency_key": "remove-once"}, principal=cli_principal(), target=KEY
        )
        self.assertTrue(removed["ok"], removed)
        claim_and_report()

        updates = AuditLog.objects.filter(pk__gt=first, action=AuditLog.Action.UPDATED)
        self.assertTrue(updates.filter(object_type=audited_labels()[ManagedResource]).exists())
        for row in updates:
            with self.subTest(row=f"{row.object_type} {row.object_repr}"):
                self.assertTrue(row.message, row.metadata.get("changes"))
                self.assertNotRegex(f"{row.message} {row.metadata.get('changes')}", DIGEST)

    def test_a_persons_act_on_an_agent_names_the_agent_and_its_device(self):
        """The id a client was registered by may be any word, and a device's is Tailscale's own."""

        client, node = "example-registered", "nExample9CNTRL"
        identity = AgentIdentity.objects.create(client_id=client)
        device = AgentDevice.objects.create(identity=identity, node_id=node)
        rows = [
            AuditLog.objects.filter(object_type=audited_labels()[type(each)]).latest("pk")
            for each in (identity, device)
        ]
        AgentDevice.objects.update(name="example-laptop")
        rows[1].message = f"Approved {device}"

        with (
            mock.patch("hq.platform.application.doors.client_names", return_value={client: "Example Agent"}),
            projection_scope(),
        ):
            self.assertEqual([called(row) for row in rows], ["Example Agent", "Example Agent from example-laptop"])
            self.assertEqual(message_of(rows[1]), "Approved Example Agent from example-laptop")

    def test_an_instance_read_with_no_capture_claims_no_change(self):
        expense = Expense.objects.get(pk=self.an_expense().pk)
        del expense.__dict__["_audit_snapshot"]
        for vendor in ("Unknown before", "Known before"):
            expense.vendor = vendor
            expense.save()

        rows = AuditLog.objects.filter(object_type=audited_labels()[Expense], object_id=str(expense.pk))
        self.assertEqual(list(rows.values_list("action", flat=True)), [AuditLog.Action.CREATED])

    def test_about_a_record_shows_its_rows_and_no_other_records(self):
        operator(self.client, "owner")
        with operation_context(interface="cli", actor="op", operation="example.one"):
            declare("example-mine", "example.record")
            declare("example-other", "example.record")

        shown = text(self.client.get(reverse("core:audit_list"), {"about": "example-mine"}))

        self.assertIn("example-mine", shown)
        self.assertNotIn("example-other", shown)
