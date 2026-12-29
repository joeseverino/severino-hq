"""A held change belongs to the caller that asked it.

Two callers asking the same change hold two requests, each read and approved
as its own asker; the change still applies once, because the second approval
finds what it was measured against already moved. A credential reads only its
own held requests, wherever they are listed to it; a person reads every one.
"""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.host import HEALTH_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core import seeds
from hq.platform.core.example_estate import doors
from hq.platform.core.example_estate.agents import CLAIMS, ruled
from hq.platform.core.example_estate.automation import MACHINE
from hq.platform.core.example_estate.infra import HEALTHY
from hq.platform.core.example_estate.names import EDGE
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import operator

from ..approval_review import asked
from ..approvals import lapse_expired
from ..asks import DONE, RUNNING
from ..automation_runs import capability_name
from ..capabilities import IDEMPOTENCY_FIELD, enveloped, run_capability
from ..dashboard import readable_notifications
from ..decisions import decision
from ..derivation_testing import frozen
from ..finding_flow import FINDING_RUN, FindingRun
from ..findings.derived import finding_key, raised_findings
from ..first_seen import note_open
from ..instances import opened
from ..inventory import keep
from ..inventory_testing import asked_kinds, nothing_asked
from ..machines import Machine
from ..projection import projection_scope
from ..resource_operations import follow
from ..resources import list_resource
from ..security import DEVICE_INTERFACE, MCP_INTERFACE, Capability, Principal, cli_principal, web_principal
from ..sequence_steps import INSTANCE
from ..tokens import token_principal
from .procedures import Supply, manifest
from .test_approvals import POLICY_KEY, declare_policy, reconcile_payload

GRANT = frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE})
FIRST = Principal("example-agent", "mcp", GRANT)


def ask_reconcile(principal: Principal, instance: str | None = None) -> dict:
    asked = "infrastructure.resource.reconcile", reconcile_payload()
    return enveloped(run_capability(*asked, principal=principal, target=POLICY_KEY, instance=instance))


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

        from ..held_reads import list_held

        LinkedAccount.objects.create(user=operator(), provider=LinkedAccount.Provider.SIGN_IN, login="example-key")
        agent = Principal("example-agent", "mcp", GRANT, person_key="example-key")
        answered = ask_reconcile(agent)
        self.assertEqual(answered["status"], "awaiting_approval")
        # Asked again from the row it stands on, it is the same request.
        again = ask_reconcile(agent, f"change:{answered['approval']['id']}")
        self.assertEqual(again.get("approval"), answered["approval"], again)

        (listed,) = list_held(principal=agent)["items"]
        record = AuditLog.objects.get(object_id=answered["approval"]["id"])
        for said in (listed["asks"], record.message):
            with self.subTest(said=said):
                self.assertTrue(said.startswith("operator, through example-agent, wants to "))


class AFindingsAskTests(TestCase):
    """An ask from a finding waits for as long as the finding does."""

    @classmethod
    def setUpTestData(cls):
        cls.enterClassContext(throwaway_media())
        cls.estate = cls.enterClassContext(seeds.shared("fix-from-finding"))

    def test_the_end_of_a_fix_asks_for_what_its_finding_rests_on(self):
        with self.estate.holding("fix-from-finding"):
            run = OperationRequest.objects.filter(instance__workflow="finding_run").latest("created_at")
            nothing_asked()
            for ended, reads in ((None, []), (timezone.now(), ["host.filesystem"])):
                run.completed_at = ended
                follow(run)
                self.assertEqual(asked_kinds(), reads)

    def test_another_machines_reading_never_settles_a_finding(self):
        key = f"finding:security-upgrades-waiting:machine:{MACHINE}"
        with self.estate.holding("fix-from-finding"):
            run = OperationRequest.objects.filter(instance__workflow="finding_run").latest("created_at")
            # A run of no adopted playbook is the finding's own press.
            run.input = {}
            before, since = (run.completed_at + timedelta(minutes=minutes) for minutes in (-1, 1))
            for machine, read_at, state in ((MACHINE, before, RUNNING), (EDGE, since, RUNNING), (MACHINE, since, DONE)):
                keep(HEALTH_KIND, "machine", {**HEALTHY, "machine": machine}, read_at=read_at)
                self.assertEqual(
                    FINDING_RUN.of(FindingRun(key, run), key).steps[-1].standing.state, state, (machine, read_at)
                )

    def test_a_fix_pressed_for_two_machines_is_resolved_once_both_are_however_the_one_left_is_worded(self):
        """One row says it of both, and its claim counts what waits on each."""

        def read(machine, waiting):
            said = {**HEALTHY, "machine": machine, "security_upgrades": waiting, "upgrades_waiting": waiting}
            for at in (timezone.now() - timedelta(days=2), timezone.now()):
                keep(HEALTH_KIND, "machine", said, read_at=at)
            with projection_scope():
                raised = raised_findings(principal=cli_principal())
            note_open(map(finding_key, raised))

        def rows():
            items = [each for each in readable_notifications(person) if each["rule"] == "security-upgrades-waiting"]
            presses = [link for each in items for link in decision(each)["actions"] if link.capability == update]
            return [(each["standing"] or {}).get("label") for each in items], presses

        update = capability_name("example.update")
        with self.estate.holding("fix-from-finding") as owner, frozen() as clock:
            person = web_principal(owner)
            hosts = (MACHINE, EDGE)
            fixes = ("security-upgrades-waiting",)
            Supply(self, manifest(id="example.update", inputs={}, fixes=fixes, hosts=hosts)).know(*map(Machine, hosts))
            for machine in hosts:
                read(machine, 3)
            said, (press,) = rows()
            self.assertEqual(said, [None])
            instance = parse_qs(urlsplit(press.url).query)[INSTANCE][0]
            payload = {**opened(instance, update, person), IDEMPOTENCY_FIELD: "example-both"}
            with doors.page("command", name=update):
                answer = enveloped(run_capability(update, payload, principal=person, instance=instance))
            self.assertTrue(answer["ok"], answer)
            self.assertEqual(rows(), (["Queued"], []))

            clock.shift(timedelta(minutes=1))
            run = OperationRequest.objects.filter(pk=answer["operation"]["id"])
            run.update(state=OperationRequest.State.SUCCEEDED, completed_at=timezone.now())
            for machine, waiting, stands in (
                (MACHINE, 0, "Checking…"),
                (EDGE, 2, "Not resolved"),
                (EDGE, 0, "Resolved"),
            ):
                clock.shift(timedelta(minutes=1))
                read(machine, waiting)
                way = FINDING_RUN.live(run.get().instance)
                self.assertEqual(way.steps[-1].standing.label, stands, (machine, waiting))

    def test_only_a_reading_that_says_it_cleared_settles_it_and_only_its_reader_is_told_where_it_stands(self):
        cleared = (
            ("finding-asked", "restart", "restart", "host.reboot", {"pending": False}),
            ("fix-from-finding", "finding_run", "disk_cleanup", "host.filesystem", {"free_bytes": 20 * 2**30}),
        )
        for seed, workflow, playbook, kind, change in cleared:
            with self.subTest(workflow), self.estate.holding(seed) as owner:
                capability = capability_name(f"homelab.{playbook}")
                ruled(owner, capability, CapabilityRule.Rule.APPROVE)
                agent = token_principal(CLAIMS, MCP_INTERFACE)
                row = WorkflowInstance.objects.filter(workflow=workflow).latest("opened_at")
                payload = {"hosts": [MACHINE], "correlation": ""}

                def ask(principal, sent, instance=row.name, capability=capability, payload=payload, **more):
                    fields = {**payload, **more, IDEMPOTENCY_FIELD: sent}
                    return enveloped(run_capability(capability, fields, principal=principal, instance=instance))

                with doors.mcp():
                    first, again = (ask(agent, sent)["approval"]["id"] for sent in ("example-first", "example-again"))
                self.assertEqual(first, again)
                held = ApprovalRequest.objects.get(pk=first)
                with doors.page("command", name=capability):
                    previewed = ask(web_principal(owner), "example-preview", check=True)
                self.assertTrue(previewed["ok"], previewed)

                with transaction.atomic():
                    # Of the instance the ask is in, only the ask is left.
                    held.instance.operations.update(instance=None)
                    # A restart's finding opens a workflow of its own, which every reader is told.
                    stranger = Principal("other-agent", "mcp", GRANT)
                    for reader, told in ((web_principal(owner), True), (stranger, workflow == "restart")):
                        named = [item["instance"] for item in readable_notifications(reader)]
                        self.assertEqual(row.name in named, told, reader.actor)
                    transaction.set_rollback(True)

                readings = ProviderInventory.objects.filter(kind=kind)
                read = readings.get().records
                readings.update(records=[], reachable=False)
                self.assertEqual(lapse_expired(), 0, "a reading that failed settled it")
                held.refresh_from_db()
                self.assertEqual(held.state, "pending", "a preview settled it")
                readings.update(records=[{**record, **change} for record in read], reachable=True)
                lapse_expired()
                held.refresh_from_db()
                self.assertEqual(held.state, "stale")
