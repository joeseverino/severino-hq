"""A held change belongs to the caller that asked it.

Two callers asking the same change hold two requests, each read and approved
as its own asker; the change still applies once, because the second approval
finds what it was measured against already moved. A credential reads only its
own held requests, wherever they are listed to it; a person reads every one.
"""

import json
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule, OperationRequest, WorkflowInstance
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core import seeds
from hq.platform.core.example_estate import doors
from hq.platform.core.example_estate.agents import CLAIMS, ruled
from hq.platform.core.example_estate.automation import MACHINE
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import operator

from ..approval_review import asked
from ..approvals import APPROVE, REJECT, lapse_expired
from ..automation_runs import capability_name
from ..capabilities import IDEMPOTENCY_FIELD, run_capability
from ..dashboard import readable_queue
from ..instance_rows import close_ended
from ..record_errors import RecordNotFound
from ..resources import list_resource
from ..security import DEVICE_INTERFACE, MCP_INTERFACE, Capability, Principal, web_principal
from ..sequence_reads import get_sequence, list_sequences
from ..tokens import token_principal
from .consent import pressed
from .test_approvals import POLICY_KEY, declare_policy, reconcile_payload

GRANT = frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE})
FIRST = Principal("example-agent", "mcp", GRANT)


def ask_reconcile(principal: Principal, instance: str | None = None) -> dict:
    asked = "infrastructure.resource.reconcile", reconcile_payload()
    return run_capability(*asked, principal=principal, target=POLICY_KEY, instance=instance).answer


class HoldsBelongToTheirAskerTests(TestCase):
    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        declare_policy()

    def test_a_same_caller_ask_written_between_the_read_and_the_write_answers_the_existing_request(self):
        written = []

        def the_other_ask_commits_first(held, *args, **kwargs):
            # The identical ask from the same caller, landing after this one
            # looked and found nothing, and before it inserts.
            if not written:
                twin = ApprovalRequest(
                    **{
                        field.attname: getattr(held, field.attname)
                        for field in ApprovalRequest._meta.concrete_fields
                        if not field.primary_key
                    }
                )
                twin.save(force_insert=True)
                written.append(twin)
            return asked(held, *args, **kwargs)

        with patch("hq.platform.application.approvals.asked", side_effect=the_other_ask_commits_first):
            answered = ask_reconcile(FIRST)

        self.assertTrue(answered["ok"])
        self.assertTrue(answered["repeated"])
        self.assertEqual(answered["approval"]["id"], str(written[0].pk))
        self.assertEqual(ApprovalRequest.objects.count(), 1)

    def test_a_credential_lists_only_what_it_asked_for_and_a_persons_device_every_hold(self):
        other = Principal("other-agent", "mcp", GRANT)
        device = Principal("example-phone", DEVICE_INTERFACE, frozenset({Capability.READ, Capability.READ_AUDIT_LOG}))
        for asker in (FIRST, other):
            ask_reconcile(asker)
        for reader, askers in ((other, {other.actor}), (device, {FIRST.actor, other.actor})):
            with self.subTest(reader.actor):
                listed = list_resource("approvals", {}, principal=reader)["items"]
                self.assertEqual({item["requested_actor"] for item in listed}, askers)

    def test_who_asked_reads_alike_on_every_surface_that_lists_the_hold(self):
        from hq.platform.core.models import AuditLog, LinkedAccount
        from hq.platform.core.testing import operator

        from ..attention import rows as queued_rows
        from ..held_reads import list_held
        from ..instances import stands

        LinkedAccount.objects.create(user=operator(), provider=LinkedAccount.Provider.SIGN_IN, login="example-key")
        agent = Principal("example-agent", "mcp", GRANT, person_key="example-key")
        answered = ask_reconcile(agent)
        self.assertEqual(answered["status"], "awaiting_approval")
        # Asked again from the row it stands on, it is the same request.
        again = ask_reconcile(agent, f"change:{answered['approval']['id']}")
        self.assertEqual(again.get("approval"), answered["approval"], again)

        (listed,) = list_held(principal=agent)["items"]
        (card,) = queued_rows()
        record = AuditLog.objects.get(object_id=answered["approval"]["id"])
        for said in (listed["asks"], record.message):
            with self.subTest(said=said):
                self.assertTrue(said.startswith("operator, through example-agent, wants to "))
        # The card names the one that asked beside what is asked, which its title says
        # alone; whose authority it asked under is the request's own words above.
        self.assertEqual(stands(card).asked_by, "example-agent")

    def test_another_credential_learns_nothing_of_a_request_in_an_instance_before_its_work_or_after(self):
        other, person = Principal("other-agent", "mcp", GRANT), web_principal(operator())
        held = ask_reconcile(FIRST)["approval"]["id"]
        row = ApprovalRequest.objects.get(pk=held).instance

        def told(reader: Principal) -> str:
            try:
                return json.dumps([get_sequence(str(row.pk), principal=reader), list_sequences(principal=reader)])
            except RecordNotFound:
                return json.dumps(list_sequences(principal=reader))

        self.assertIn(str(row.pk), told(FIRST))
        self.assertNotIn(held, told(other))
        self.assertNotIn(str(row.pk), told(other))
        # Refused, it ended with no work, and is still the asker's alone.
        pressed(REJECT, approval_id=held, note="Not on a Friday.", principal=person)
        row.refresh_from_db()
        self.assertIsNotNone(row.ended_at)
        self.assertIn("Not on a Friday.", told(FIRST))
        self.assertNotIn(str(row.pk), told(other))

        # Approved, its run is every reader's, and what was decided is not.
        ask_reconcile(FIRST)
        held = str(ApprovalRequest.objects.get(state="pending").pk)
        row = ApprovalRequest.objects.get(pk=held).instance
        pressed(APPROVE, approval_id=held, principal=person)
        for stands in ("running", "ended"):
            with self.subTest(stands):
                self.assertIn('"Approved"', told(FIRST))
                self.assertIn('"Approval"', told(other))
                self.assertNotIn('"Approved"', told(other))
                self.assertNotIn("/approvals/", told(other))
            OperationRequest.objects.update(state="succeeded", completed_at=timezone.now())
            close_ended()


class AFindingsAskTests(TestCase):
    """An ask from a finding waits for as long as the finding does."""

    def test_only_a_reading_that_says_it_cleared_settles_it_and_only_its_reader_is_told_where_it_stands(self):
        cleared = (
            ("finding-asked", "restart", "restart", "host.reboot", {"pending": False}),
            ("fix-from-finding", "finding_run", "disk_cleanup", "host.filesystem", {"free_bytes": 20 * 2**30}),
        )
        for seed, workflow, playbook, kind, change in cleared:
            with self.subTest(workflow), transaction.atomic(), throwaway_media(), seeds.built(seed) as owner:
                capability = capability_name(f"homelab.{playbook}")
                ruled(owner, capability, CapabilityRule.Rule.APPROVE)
                agent = token_principal(CLAIMS, MCP_INTERFACE)
                row = WorkflowInstance.objects.filter(workflow=workflow).latest("opened_at")
                payload = {"hosts": [MACHINE], "correlation": ""}

                def ask(principal, sent, instance=row.name, capability=capability, payload=payload, **more):
                    fields = {**payload, **more, IDEMPOTENCY_FIELD: sent}
                    return run_capability(capability, fields, principal=principal, instance=instance).answer

                with doors.mcp():
                    first, again = (ask(agent, sent)["approval"]["id"] for sent in ("example-first", "example-again"))
                self.assertEqual(first, again)
                held = ApprovalRequest.objects.get(pk=first)
                with doors.page("command", name=capability):
                    previewed = ask(web_principal(owner), "example-preview", check=True)
                self.assertTrue(previewed["ok"], previewed)

                with transaction.atomic():
                    # Of the instance's work, only the ask is left.
                    row.operations.update(instance=None)
                    # A restart's finding opens a workflow of its own, which every reader is told.
                    stranger = Principal("other-agent", "mcp", GRANT)
                    for reader, told in ((web_principal(owner), True), (stranger, workflow == "restart")):
                        named = [item["instance"] for item in readable_queue(reader)]
                        self.assertEqual(row.name in named, told, reader.actor)
                    transaction.set_rollback(True)

                # The edge's own reading is of the same machine, and says the same.
                readings = ProviderInventory.objects.filter(kind__in=(kind, "host.edge_reboot"))
                read = {row.kind: row.records for row in readings}
                readings.update(records=[], reachable=False)
                self.assertEqual(lapse_expired(), 0, "a reading that failed settled it")
                held.refresh_from_db()
                self.assertEqual(held.state, "pending", "a preview settled it")
                for each, records in read.items():
                    now = [{**record, **change} for record in records]
                    readings.filter(kind=each).update(records=now, reachable=True)
                lapse_expired()
                held.refresh_from_db()
                self.assertEqual(held.state, "stale")
                transaction.set_rollback(True)
