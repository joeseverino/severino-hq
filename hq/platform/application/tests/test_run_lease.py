"""A claimed run holds its lease only while its worker renews it, holds its
tasks so far as its worker's renewals say them, stops when HQ says stop, is
never run again blindly once the lease lapses, and lands its report as bounded
evidence on the run, never as its record's status. Every procedure here is a
synthetic ``example.*`` one."""

import json
from datetime import timedelta
from itertools import count
from unittest.mock import patch

from django.db import transaction
from django.db.models import F
from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.connection_shapes import READ_PROFILE
from hq.domains.control_plane.models import ManagedResource, OperationLease, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.automation import LOGIN_KIND
from hq.domains.control_plane.observations.host import RENDER_STATUS_KIND
from hq.domains.control_plane.tests import bridge_client
from hq.domains.jobs.models import Job, JobState
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import AGENT, declare, managing_everything, run_ended

from ..automation_logins import TRY, ask_logins, next_try
from ..capabilities import execute_capability, run_capability
from ..controller import ControllerReport, claim_next_operation, renew_operation, report_operation
from ..dashboard import composed_notifications
from ..derivations import counting
from ..inventory_testing import store
from ..projection import projection_scope
from ..report_testing import bridged
from ..resource_operations import OperationCommand, enqueue, request_lifecycle, request_removal
from ..run_outcome import Ending, ended_as
from ..run_reads import get_run
from ..security import cli_principal, internal_principal
from ..sequence_reads import get_instance
from ..work_runs import CANCEL, recent_runs, run_of
from .consent import consented
from .inventory_records import A_REWRITE, a_sweep
from .procedures import APP, DB, EDGE, RESTART_KEY, Supply, approved_run, manifest, run_payload

WORKER = "example-worker"
PERSON = cli_principal()
KEYS = count()
RUNS = (("automation.operation", "run"),)
PAUSED = "hq.platform.application.agent_access.paused_interfaces"


def renew(operation_id: str, *, controller_id: str = WORKER, lease_seconds: int = 300, events=None):
    return renew_operation(operation_id, controller_id=controller_id, lease_seconds=lease_seconds, events=events)


def event(outcome: str = "changed", *, host: str = APP, message: str = "Restarted.") -> dict:
    return {
        "host": host,
        "task": "Restart the service",
        "outcome": outcome,
        "message": message,
        "warnings": [],
        "data": "",
    }


class LeasedRunTestCase(TestCase):
    privilege: str | None = None

    def setUp(self):
        self.supply = Supply(self, manifest(retry="never", privilege=self.privilege))
        self.operation_id = self.asked()

    def asked(self) -> str:
        answer = approved_run(self, run_payload(), principal=AGENT, key=f"example-{next(KEYS)}")
        self.assertTrue(answer["queued"], answer)
        return answer["operation"]["id"]

    def ask(self, **query):
        """What the bridge answers a worker's claim."""

        return bridge_client.call("claim", app=bridge_client.worker(), controller_id=WORKER, **query)

    def claim(self, **options):
        return claim_next_operation(WORKER, capabilities=RUNS, **options)["operation"]

    def operation(self) -> OperationRequest:
        return OperationRequest.objects.get(pk=self.operation_id)

    def lapse(self) -> None:
        lapsed = timezone.now() - timedelta(seconds=1)
        OperationRequest.objects.filter(pk=self.operation_id).update(claimed_at=lapsed - timedelta(minutes=5))
        OperationLease.objects.update(expires_at=lapsed)

    def report(self, *, ending: str = "succeeded", events=None, controller_id: str = WORKER, **fields):
        """The run's report that it ended as ``ending`` (``RunOutcome``, with
        its ``task``, ``host`` and ``message`` where given), after the renewal
        that says ``events``, its tasks, where given."""

        if events is not None:
            renew(self.operation_id, events=events)
        operation = self.operation()
        said = {field: fields.pop(field) for field in ("task", "host", "message") if field in fields}
        return report_operation(
            self.operation_id,
            ControllerReport(
                success=ending == "succeeded",
                observed_generation=operation.input["generation"],
                outcome=ended_as(Ending(ending), **said),
                **fields,
            ),
            controller_id=controller_id,
        )


class RenewTests(LeasedRunTestCase):
    def test_a_renewal_moves_the_lease_and_the_tasks_it_says_replace_those_said_before(self):
        self.claim(lease_seconds=60)
        before = self.operation().lease.expires_at
        started = event("started", message="")

        answer = renew(self.operation_id, lease_seconds=3600, events=[started])

        after = self.operation().lease.expires_at
        self.assertTrue(answer["continue"], answer)
        self.assertGreater(after, before)
        self.assertEqual(answer["lease_expires_at"], after.isoformat())
        self.assertEqual(self.operation().lease.events, [started])
        renew(self.operation_id, events=[event()])
        # One that says none keeps them.
        renew(self.operation_id)
        self.assertEqual(self.operation().lease.events, [event()])

    def test_a_run_read_again_keeps_its_lease_though_it_ends_before_that_is_asked(self):
        self.claim(lease_seconds=60)
        run = self.operation()
        run.refresh_from_db()

        self.report()

        self.assertIsNotNone(run.lease.expires_at)
        self.assertIsNone(self.operation().lease)

    def test_a_renewal_derives_no_answer_and_each_one_stored_says_the_task_under_way(self):
        def said(task: str) -> tuple[str, set[str]]:
            renew(self.operation_id, events=[event("started", message=task)])
            with counting() as (ran, _served), projection_scope():
                (row,) = [each for each in composed_notifications() if each["instance"]]
                return row["gist"], set(ran)

        self.claim()
        said("First")
        gist, ran = said("Second")

        self.assertIn("Second", gist)
        self.assertNotIn(event()["task"], gist)
        self.assertLessEqual(ran, {"runs.leased"})

    def test_a_worker_told_to_stop_keeps_time_to_report(self):
        self.claim(lease_seconds=60)
        before = self.operation().lease.expires_at

        with patch(PAUSED, return_value=frozenset({"mcp"})):
            held = renew(self.operation_id)

        self.assertEqual((held["continue"], held["reason"]), (False, "Held"))
        self.assertGreater(self.operation().lease.expires_at, before)
        OperationRequest.objects.update(state=OperationRequest.State.CANCELLED, completed_at=timezone.now(), lease=None)
        cancelled = renew(self.operation_id)
        self.assertEqual((cancelled["continue"], cancelled["reason"]), (False, "Cancelled"))


class ClaimTests(LeasedRunTestCase):
    privilege = "example.service_control"

    def test_a_worker_is_handed_only_what_it_names_of_the_profile_whose_logins_it_holds(self):
        run = ["automation.operation:run"]
        # One that names no profile holds the read login's.
        for refused in ({}, {"profile": self.privilege}, {"capability": run}, {"capability": run, "profile": "other"}):
            with self.subTest(refused):
                self.assertIsNone(self.ask(**refused)["operation"])
        # A claim of work that is no run names no input.
        rewrite = declare("example-dns", "adguard.rewrite", {"domain": "app.example.com", "answer": "192.0.2.10"})
        enqueue(OperationRequest.Action.RECONCILE, lambda: (rewrite, {"input": {"generation": 1}}))
        other = claim_next_operation("example-controller", capabilities=(("adguard.rewrite", "reconcile"),))
        self.assertEqual((other["operation"]["resource"], "input" in other), ("example-dns", False))

        claimed = self.ask(capability=run, profile=self.privilege, attempt="example-attempt-1")
        # Tried again under its attempt, it is the same lease whole; any other claim gets nothing.
        again = self.ask(capability=run, profile=self.privilege, attempt="example-attempt-1")
        for answer in (claimed, again):
            self.assertEqual((answer["operation"]["id"], answer["input"]), (self.operation_id, self.operation().input))
        self.assertEqual(self.operation().attempt_count, 1)
        self.assertIsNone(self.claim(attempt="example-attempt-2", profile=self.privilege))
        self.assertIsNone(
            claim_next_operation(
                "example-other", capabilities=RUNS, profile=self.privilege, attempt="example-attempt-1"
            )["operation"]
        )


class EndedRunTests(LeasedRunTestCase):
    def test_a_try_of_the_logins_carries_its_machines_and_says_whose_login_it_tried_and_how_many_let_it_in(self):
        # As HQ's schedule asks it.
        asked = ask_logins(internal_principal("scheduler"), asked_in="example-job")["asked"]
        # Its playbook is adopted anew while it waits.
        ManagedResource.objects.filter(kind="automation.operation").update(generation=F("generation") + 1)
        claimed = self.ask(capability=["automation.operation:try-logins"])
        self.assertEqual(claimed["input"]["hosts"], asked[READ_PROFILE])
        self.assertEqual(asked[READ_PROFILE], [APP, DB, EDGE])
        login = {"profile": READ_PROFILE, "user": "example-read", "key": ""}
        refused = {"outcome": "refused", "said": "Permission denied (publickey)."}
        tried = [
            {"connection_ref": host, "machine": host, **login, **(refused if host == EDGE else {"outcome": "reached"})}
            for host in claimed["input"]["hosts"]
        ]

        report_operation(
            claimed["operation"]["id"],
            ControllerReport(success=True, observed_generation=claimed["resource"]["generation"], logins=tried),
            controller_id=WORKER,
        )

        note = run_of(claimed["operation"]["id"])[0].note
        self.assertIn("example-read", note)
        self.assertIn("2 of 3 let in", note)

    def test_the_logins_are_tried_daily_once_let_in_hourly_until_then_and_at_once_when_a_connection_moves(self):
        def found(edge: str) -> None:
            tries = [(host, edge if host == EDGE else "reached") for host in (APP, DB, EDGE)]
            store(
                LOGIN_KIND,
                *(
                    {"connection_ref": host, "machine": host, "profile": READ_PROFILE, "outcome": how}
                    for host, how in tries
                ),
            )

        def due() -> timedelta:
            return timedelta(minutes=round((next_try() - timezone.now()) / timedelta(minutes=1)))

        now, minutes = timezone.now(), timedelta(minutes=5)
        found("reached")
        self.assertEqual(due(), timedelta(0), "never tried")
        ago = now - timedelta(minutes=30)
        Job.objects.create(kind=TRY, label="Check logins", state=JobState.SUCCEEDED, finished_at=ago)
        Job.objects.update(created_at=ago)
        self.assertEqual(due(), timedelta(hours=23, minutes=30))
        for how in ("refused", "unanswered"):
            found(how)
            self.assertEqual(due(), timedelta(minutes=30), how)
        found("reached")
        rendered = {"at": now.isoformat(), "rendered_at": (now - minutes).isoformat()}
        attempt = {"at": now.isoformat(), "outcome": "rendered"}
        status = {"last_attempt": attempt, "last_success": rendered}
        store(RENDER_STATUS_KIND, {"renderer": "hq", "state": "read", "status": status})
        self.assertEqual(due(), timedelta(0))

    def test_a_run_that_changes_a_machine_has_the_logins_tried_once_it_ends_and_a_read_does_not(self):
        self.claim()
        job = Job.objects.create(kind=TRY, label="Check logins", state=JobState.SUCCEEDED, finished_at=timezone.now())
        self.assertGreater(next_try(), timezone.now(), "it has not ended")

        self.report()

        self.assertLessEqual(next_try(), timezone.now())
        self.supply(manifest(retry="never", effect="read"))
        self.assertGreater(next_try(), timezone.now(), "it only read")
        self.supply(manifest(retry="never"))
        Job.objects.filter(pk=job.pk).update(created_at=timezone.now())
        self.assertGreater(next_try(), timezone.now(), "tried since")

    def word(self) -> str:
        (run,) = recent_runs(manifest().id)
        return run.word.label

    def test_a_run_whose_lease_lapsed_is_run_again_only_where_repeating_it_is_safe(self):
        for retry, repeated in (("never", False), ("observe_first", False), ("safe", True)):
            with self.subTest(retry), transaction.atomic():
                self.supply(manifest(retry=retry))
                OperationRequest.objects.all().delete()
                self.operation_id = self.asked()
                self.claim()
                self.lapse()
                lapsed = self.word()
                following = self.asked() if repeated else None
                # It worked until its lease ran out, wherever that is said, whether or not HQ has ended it.
                self.assertEqual(get_run(self.operation_id)["duration_seconds"], 300)

                # Put back, it waits behind the run asked after it, on the same machines.
                again = self.claim()
                self.assertEqual(again and again["id"], following)
                if following:
                    run_ended(following, WORKER)
                    self.assertEqual(self.claim()["id"], self.operation_id)

                operation = self.operation()
                self.assertEqual(operation.attempt_count, 1 + repeated)
                if not repeated:
                    self.assertEqual(operation.state, OperationRequest.State.CANCELLED)
                    self.assertEqual(operation.result["outcome"]["ending"], "unknown")
                    self.assertEqual((lapsed, self.word()), ("Stopped early", "Stopped early"))
                    ended = AuditLog.objects.filter(object_id=self.operation_id).latest("pk")
                    self.assertEqual(ended.message, "Stopped reporting")
                transaction.set_rollback(True)

    def test_a_workflow_worked_as_long_as_its_run_never_as_long_as_it_waited_for_a_person(self):
        self.claim()
        self.report()
        run = OperationRequest.objects.filter(pk=self.operation_id)
        run.update(claimed_at=F("completed_at") - timedelta(seconds=5))
        instance = self.operation().instance
        WorkflowInstance.objects.filter(pk=instance.pk).update(opened_at=F("ended_at") - timedelta(hours=1))

        self.assertEqual(get_instance(str(instance.pk), principal=PERSON)["duration_seconds"], 5)

    def test_cancelling_a_run_its_lapse_ended_answers_that_ending_and_keeps_it(self):
        self.claim()
        self.lapse()

        answer = run_capability(CANCEL, {"operation_id": self.operation_id}, principal=PERSON).answer

        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["operation"]["state_label"], "Stopped early")
        self.assertEqual(self.operation().result["outcome"]["ending"], "unknown")

    def test_a_worker_s_unknown_end_reads_as_a_lapse_and_a_run_called_off_as_cancelled(self):
        for ending, word in (("unknown", "Stopped early"), ("cancelled", "Cancelled")):
            with self.subTest(ending), transaction.atomic():
                self.claim()
                self.report(ending=ending)
                self.assertEqual((self.operation().state, self.word()), (OperationRequest.State.CANCELLED, word))
                transaction.set_rollback(True)

    def test_a_run_whose_report_hq_refuses_reads_as_a_lapse_that_says_why_and_awaits_no_other(self):
        self.claim()
        said = {"success": True, "observed_generation": self.operation().input["generation"]}
        said |= {"outcome": ended_as(Ending.SUCCEEDED), "stated": {"readings": {"other.example.com": {}}}}
        named = {"controller-id": WORKER, "operation": self.operation_id}

        answer = bridge_client.request(
            "/report", app=bridge_client.worker(), query=named, body=json.dumps(said).encode()
        )

        self.assertEqual(answer.status, 400, answer.body)
        run = self.operation()
        self.assertEqual((run.state, run.result["outcome"]["ending"]), (OperationRequest.State.CANCELLED, "unknown"))
        self.assertIn("on the machines it was run on", run.result["outcome"]["message"])
        self.assertEqual((self.word(), run.claim_attempt), ("Stopped early", ""))

    def test_a_run_s_report_lands_on_the_run_and_leaves_its_record_alone(self):
        self.claim()
        record = ManagedResource.objects.filter(key=RESTART_KEY).values()
        before = record.get()
        with self.assertRaisesMessage(ValueError, "events"):
            self.report(status={"service": "web"})
        self.assertEqual(self.operation().state, OperationRequest.State.CLAIMED)
        events = [event(), event("ok", host=DB, message="Already running.")]

        self.report(events=events, message="Restarted on one machine.")

        self.assertEqual(
            (self.operation().state, self.operation().result["events"]), (OperationRequest.State.SUCCEEDED, events)
        )
        self.assertEqual(record.get(), before)

    def test_only_a_run_reports_its_tasks_its_end_or_what_a_playbook_stated(self):
        self.claim()
        OperationRequest.objects.filter(pk=self.operation_id).update(action=OperationRequest.Action.RECONCILE)

        with self.assertRaisesMessage(ValueError, "Only a run"):
            renew(self.operation_id, events=[event()])
        generation = self.operation().input["generation"]
        for said in ({"outcome": ended_as(Ending.SUCCEEDED)}, {"stated": {"readings": {}}}, {"preview": {}}):
            with self.subTest(said), self.assertRaisesMessage(ValueError, "Only a run"):
                report = ControllerReport(success=True, observed_generation=generation, **said)
                report_operation(self.operation_id, report, controller_id=WORKER)
        self.assertEqual(self.operation().state, OperationRequest.State.CLAIMED)

    def test_a_run_s_end_is_one_typed_row_that_says_the_task_that_failed(self):
        self.claim()
        before = AuditLog.objects.order_by("-pk").values_list("pk", flat=True).first()
        failed = event("failed", host=DB)

        self.report(ending="task_failed", task=failed["task"], host=DB, events=[event(), failed])

        # Its tasks are the run's record's alone: the log holds its end.
        (ended,) = AuditLog.objects.filter(pk__gt=before, object_id=self.operation_id)
        self.assertEqual((ended.action, ended.operation_id), (AuditLog.Action.FAILED, self.operation_id))
        self.assertIn(failed["task"], ended.message)
        self.assertIn(DB, ended.message)
        self.assertEqual(ended.metadata["failure"]["message"], ended.message)
        self.assertEqual(self.operation().state, OperationRequest.State.FAILED)


class SwitchedOffTests(TestCase):
    """Work queued for a record before it was switched off never reaches the
    controller, which would write the record HQ was told to leave alone."""

    REWRITE = "adguard.rewrite"

    def setUp(self):
        managing_everything()
        bridged("inventory", a_sweep(**{self.REWRITE: [A_REWRITE]}))
        resource = ManagedResource.objects.get(kind=self.REWRITE)
        request_lifecycle(
            OperationCommand(),
            consented=consented(cli_principal()),
            current=resource,
            action=OperationRequest.Action.RECONCILE,
        )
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
        self.assertIsNone(claim_next_operation(WORKER, capabilities=((self.REWRITE, "reconcile"),))["operation"])

    def rate_limited(self, operation):
        report_operation(
            str(operation.pk),
            ControllerReport(success=False, observed_generation=operation.input["generation"], limited=True),
            controller_id=WORKER,
        )
        operation.refresh_from_db()

    def test_a_spent_allowance_puts_back_a_removal_of_a_record_switched_off(self):
        self.switch_off()
        request_removal(OperationCommand(), consented=consented(cli_principal()), current=self.resource)
        removal = self.resource.operations.get(action="delete")
        claim_next_operation(WORKER, capabilities=((self.REWRITE, "delete"),), attempt="second")
        self.rate_limited(removal)
        self.assertEqual(removal.state, OperationRequest.State.QUEUED)
        self.assertTrue(removal.result["limited"])
