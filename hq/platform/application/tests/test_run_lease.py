"""A claimed run holds its lease only while its worker renews it, holds its
tasks so far as its worker's renewals say them, stops when HQ says stop, is
never run again blindly once the lease lapses, and lands its report as bounded
evidence on the run, never as its record's status. Every procedure here is a
synthetic ``example.*`` one."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.connection_shapes import READ_PROFILE
from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
from hq.domains.control_plane.tests import bridge_client
from hq.platform.core.audit import audited_labels
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import AGENT, declare

from ..capabilities import run_capability
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..run_outcome import Ending, ended_as
from .procedures import APP, DB, EDGE, RESTART_KEY, RESTART_RUN, Supply, approved_run, manifest, run_payload

WORKER = "example-worker"
RUNS = (("automation.operation", "run"),)
PAUSED = "hq.platform.application.agent_access.paused_interfaces"


def renew(operation_id: str, *, controller_id: str = WORKER, lease_seconds: int = 300, events=None):
    from ..controller import renew_operation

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
    retry = "never"
    privilege: str | None = None

    def setUp(self):
        self.supply = Supply(self, manifest(retry=self.retry, privilege=self.privilege))
        answer = approved_run(self, run_payload(), principal=AGENT, key="example-run")
        self.assertTrue(answer["queued"], answer)
        self.operation_id = answer["operation"]["id"]

    def claim(self, **options):
        return claim_next_operation(WORKER, capabilities=RUNS, **options)["operation"]

    def operation(self) -> OperationRequest:
        return OperationRequest.objects.get(pk=self.operation_id)

    def lapse(self) -> None:
        OperationRequest.objects.filter(pk=self.operation_id).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )

    def report(self, *, ending: str = "succeeded", events=None, **fields):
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
            controller_id=WORKER,
        )


class RenewTests(LeasedRunTestCase):
    def test_renewing_moves_the_lease_and_says_go_on(self):
        self.claim(lease_seconds=60)
        before = self.operation().lease_expires_at

        answer = renew(self.operation_id, lease_seconds=3600)

        after = self.operation().lease_expires_at
        self.assertTrue(answer["continue"], answer)
        self.assertGreater(after, before)
        self.assertEqual(answer["lease_expires_at"], after.isoformat())
        self.assertEqual(self.operation().state, OperationRequest.State.CLAIMED)

    def test_another_controller_cannot_renew_it_or_say_its_tasks(self):
        self.claim()
        before = self.operation().lease_expires_at

        with self.assertRaisesMessage(ValueError, "different controller"):
            renew(self.operation_id, controller_id="example-other", events=[event()])

        self.assertEqual(self.operation().lease_expires_at, before)
        self.assertNotIn("events", self.operation().result or {})

    def test_each_renewal_that_says_the_tasks_so_far_replaces_them_and_one_that_says_none_keeps_them(self):
        self.claim()
        started = event("started", message="")

        renew(self.operation_id, events=[started])
        under_way = self.operation().result["events"]
        renew(self.operation_id, events=[event()])
        renew(self.operation_id)

        self.assertEqual((under_way, self.operation().result["events"]), ([started], [event()]))

    def test_a_lease_that_ran_out_is_not_renewed(self):
        self.claim()
        self.lapse()

        with self.assertRaisesMessage(ValueError, "expired"):
            renew(self.operation_id)

    def test_work_nobody_claimed_is_not_renewed(self):
        with self.assertRaisesMessage(ValueError, "not claimed"):
            renew(self.operation_id)
        self.assertEqual(self.operation().state, OperationRequest.State.QUEUED)

    def test_invalid_parameters_are_refused(self):
        self.claim()
        for asked in ({"lease_seconds": 29}, {"lease_seconds": 3601}, {"controller_id": ""}):
            with self.subTest(asked=asked), self.assertRaises(ValueError):
                renew(self.operation_id, **asked)
        for operation_id in ("not-an-id", "00000000-0000-0000-0000-000000000000"):
            with self.subTest(operation_id=operation_id), self.assertRaisesMessage(ValueError, "not found"):
                renew(operation_id)

    def test_the_bridge_refuses_a_renewal_without_its_operation_or_with_a_lease_out_of_range(self):
        missing = bridge_client.request("/renew", query={"controller-id": WORKER}, app=bridge_client.worker())
        self.assertEqual(missing.status, 400, missing.body)
        self.claim()
        too_long = bridge_client.request(
            "/renew",
            query={"controller-id": WORKER, "operation": self.operation_id, "lease-seconds": 3601},
            app=bridge_client.worker(),
        )
        self.assertEqual(too_long.status, 400, too_long.body)

        answer = bridge_client.call(
            "renew", {}, app=bridge_client.worker(), controller_id=WORKER, operation=self.operation_id
        )

        self.assertTrue(answer["continue"], answer)

    def test_under_the_pause_it_is_told_to_stop_and_keeps_time_to_report(self):
        self.claim(lease_seconds=60)
        before = self.operation().lease_expires_at

        with patch(PAUSED, return_value=frozenset({"mcp"})):
            answer = renew(self.operation_id)

        self.assertFalse(answer["continue"], answer)
        self.assertEqual(answer["reason"], "Held")
        self.assertGreater(self.operation().lease_expires_at, before)
        self.report(ending="paused")
        self.assertEqual(self.operation().state, OperationRequest.State.FAILED)

    def test_a_cancelled_run_is_told_to_stop(self):
        self.claim()
        OperationRequest.objects.filter(pk=self.operation_id).update(
            state=OperationRequest.State.CANCELLED, completed_at=timezone.now(), lease_expires_at=None
        )

        answer = renew(self.operation_id)

        self.assertFalse(answer["continue"], answer)
        self.assertEqual(answer["reason"], "Cancelled")


class ClaimTests(LeasedRunTestCase):
    def test_a_claim_naming_nothing_claims_nothing(self):
        from ..controller import peek_next_operation

        self.assertIsNone(claim_next_operation(WORKER, capabilities=())["operation"])
        self.assertIsNone(peek_next_operation(capabilities=())["operation"])
        self.assertIsNone(bridge_client.call("claim", app=bridge_client.worker(), controller_id=WORKER)["operation"])
        self.assertEqual(self.operation().state, OperationRequest.State.QUEUED)

    def test_a_claim_retried_under_its_attempt_is_the_same_lease(self):
        first = self.claim(attempt="example-attempt-1")

        again = self.claim(attempt="example-attempt-1")

        self.assertEqual(again["id"], first["id"])
        self.assertEqual(self.operation().attempt_count, 1)
        self.assertIsNone(self.claim(attempt="example-attempt-2"))
        self.assertIsNone(
            claim_next_operation("example-other", capabilities=RUNS, attempt="example-attempt-1")["operation"]
        )

    def test_a_claimed_run_carries_what_it_was_asked_to_run_and_a_peek_does_not(self):
        from ..controller import peek_next_operation
        from .procedures import RESTART, REVISION

        self.assertNotIn("input", peek_next_operation(capabilities=RUNS))

        claimed = bridge_client.call(
            "claim",
            app=bridge_client.worker(),
            controller_id=WORKER,
            capability=["automation.operation:run"],
            attempt="example-attempt-1",
        )
        again = bridge_client.call(
            "claim",
            app=bridge_client.worker(),
            controller_id=WORKER,
            capability=["automation.operation:run"],
            attempt="example-attempt-1",
        )

        for answer in (claimed, again):
            self.assertEqual(answer["input"]["operation"], RESTART)
            self.assertEqual(answer["input"]["revision"], REVISION)
            self.assertEqual(answer["input"]["parameters"], {"service": "web"})
            self.assertEqual(answer["input"]["hosts"], [APP])
            self.assertEqual(answer["input"]["generation"], self.operation().input["generation"])

    def test_a_claim_of_other_work_carries_no_run_input(self):
        from ..resource_operations import enqueue

        rewrite = declare("example-dns", "adguard.rewrite", {"domain": "app.example.com", "answer": "192.0.2.10"})
        enqueue(OperationRequest.Action.RECONCILE, lambda: (rewrite, {"input": {"generation": 1}}))

        answer = claim_next_operation(WORKER, capabilities=(("adguard.rewrite", "reconcile"),))

        self.assertEqual(answer["operation"]["resource"], "example-dns")
        self.assertNotIn("input", answer)

    def test_a_claimed_try_of_the_logins_carries_the_machines_it_was_asked_to_try(self):
        from ..automation_logins import ask_logins
        from ..security import internal_principal

        # As HQ's schedule asks it.
        asked = ask_logins(internal_principal("scheduler"), asked_in="example-job")["asked"]

        claimed = bridge_client.call(
            "claim", app=bridge_client.worker(), controller_id=WORKER, capability=["automation.operation:try-logins"]
        )

        self.assertEqual(claimed["input"]["hosts"], asked[READ_PROFILE])
        self.assertEqual(asked[READ_PROFILE], [APP, DB, EDGE])

    def test_a_try_of_the_logins_says_whose_login_it_tried_and_how_many_machines_let_it_in(self):
        from ..automation_logins import ask_logins
        from ..security import internal_principal
        from ..work_runs import run_of

        ask_logins(internal_principal("scheduler"), asked_in="example-job")
        claimed = claim_next_operation(WORKER, capabilities=(("automation.operation", "try-logins"),))
        tried = [
            {"connection_ref": host, "machine": host, "profile": READ_PROFILE, "user": "example-read", "key": ""}
            | (
                {"outcome": "refused", "said": "Permission denied (publickey)."}
                if host == EDGE
                else {"outcome": "reached"}
            )
            for host in claimed["input"]["hosts"]
        ]
        report_operation(
            claimed["operation"]["id"],
            ControllerReport(success=True, observed_generation=claimed["input"]["generation"], logins=tried),
            controller_id=WORKER,
        )

        # Each profile's worker tries its own login, so its run is told apart by the login it tried.
        note = run_of(claimed["operation"]["id"])[0].note
        self.assertIn("example-read", note)
        self.assertIn("2 of 3 let in", note)

    def test_a_duplicate_report_is_refused(self):
        self.claim()
        self.report(events=[event()])

        with self.assertRaisesMessage(ValueError, "not claimed"):
            self.report(events=[event()])


class ProfileTests(LeasedRunTestCase):
    privilege = "example.service_control"

    def claim_as(self, **profile: str):
        return bridge_client.call(
            "claim",
            app=bridge_client.worker(),
            controller_id=WORKER,
            capability=["automation.operation:run"],
            **profile,
        )["operation"]

    def test_a_worker_is_offered_only_the_runs_of_the_profile_whose_logins_it_holds(self):
        # One that names no profile holds the read login's.
        self.assertIsNone(self.claim_as())
        self.assertIsNone(self.claim_as(profile="example.other"))
        self.assertEqual(self.operation().state, OperationRequest.State.QUEUED)

        self.assertEqual(self.claim_as(profile=self.privilege)["id"], self.operation_id)


class HeldApprovalTests(TestCase):
    def test_a_run_waiting_for_a_person_is_not_claimable(self):
        from ..security import mcp_principal

        Supply(self, manifest(effect="destructive"))
        answer = run_capability(
            RESTART_RUN, run_payload(), principal=mcp_principal(), idempotency_key="example-run"
        ).answer
        self.assertEqual(answer.get("status"), "awaiting_approval", answer)

        self.assertIsNone(claim_next_operation(WORKER, capabilities=RUNS)["operation"])
        self.assertEqual(ApprovalRequest.objects.get().state, ApprovalRequest.State.PENDING)


class LapsedRunTests(LeasedRunTestCase):
    def word(self) -> str:
        from ..work_runs import recent_runs

        (run,) = recent_runs(manifest().id)
        return run.word.label

    def test_a_lapsed_run_is_ended_as_its_outcome_unknown(self):
        self.claim()
        self.lapse()

        self.assertIsNone(self.claim())

        operation = self.operation()
        self.assertEqual(operation.state, OperationRequest.State.CANCELLED)
        self.assertEqual(operation.result["outcome"]["ending"], "unknown")
        self.assertEqual(operation.attempt_count, 1)
        ended = AuditLog.objects.filter(
            object_type=audited_labels()[OperationRequest], object_id=self.operation_id, operation_id=self.operation_id
        ).latest("pk")
        self.assertEqual(ended.message, "Stopped reporting")

    def test_it_reads_stopped_early_before_and_after_the_next_claim_ends_it(self):
        self.claim()
        self.lapse()
        lapsed = self.word()

        self.claim()

        self.assertEqual((lapsed, self.word()), ("Stopped early", "Stopped early"))

    def test_a_worker_that_reports_its_outcome_unknown_ends_it_as_a_lapse_does(self):
        self.claim()

        self.report(ending="unknown")

        self.assertEqual(self.operation().state, OperationRequest.State.CANCELLED)
        self.assertEqual(self.word(), "Stopped early")

    def test_a_run_called_off_reads_cancelled_never_stopped_early(self):
        self.claim()

        self.report(ending="cancelled")

        self.assertEqual(self.operation().state, OperationRequest.State.CANCELLED)
        self.assertEqual(self.word(), "Cancelled")


class ObserveFirstLapsedRunTests(LeasedRunTestCase):
    retry = "observe_first"

    def test_it_ends_as_a_never_run_does_and_is_not_run_again(self):
        self.claim()
        self.lapse()

        self.assertIsNone(self.claim())

        operation = self.operation()
        self.assertEqual(
            (operation.state, operation.result["outcome"]["ending"]), (OperationRequest.State.CANCELLED, "unknown")
        )


class SafeLapsedRunTests(LeasedRunTestCase):
    retry = "safe"

    def test_a_run_safe_to_repeat_is_queued_again(self):
        self.claim()
        self.lapse()

        again = self.claim()

        self.assertEqual(again["id"], self.operation_id)
        self.assertEqual(self.operation().attempt_count, 2)


class RunReportTests(LeasedRunTestCase):
    def setUp(self):
        super().setUp()
        self.claim()
        self.record = ManagedResource.objects.get(key=RESTART_KEY)

    def test_a_run_s_report_lands_on_the_run_and_leaves_its_record_alone(self):
        events = [event(), event("ok", host=DB, message="Already running.")]

        self.report(events=events, message="Restarted on one machine.")

        operation = self.operation()
        self.assertEqual(operation.state, OperationRequest.State.SUCCEEDED)
        self.assertEqual(operation.result["events"], events)
        record = ManagedResource.objects.get(key=RESTART_KEY)
        self.assertEqual(
            (record.status, record.conditions, record.observed_generation, record.last_observed_at),
            (self.record.status, self.record.conditions, self.record.observed_generation, self.record.last_observed_at),
        )

    def test_a_status_for_the_record_is_refused(self):
        with self.assertRaisesMessage(ValueError, "events"):
            self.report(status={"service": "web"})
        self.assertEqual(self.operation().state, OperationRequest.State.CLAIMED)

    def test_a_run_s_end_is_one_typed_row_and_never_a_change_to_its_state(self):
        before = AuditLog.objects.order_by("-pk").values_list("pk", flat=True).first()

        failed = event("failed", host=DB)
        self.report(ending="task_failed", task=failed["task"], host=DB, events=[event(), failed])

        # Its tasks are the run's record's alone: the log holds its end, which
        # says the task that failed and its machine, as the run's row does.
        (ended,) = AuditLog.objects.filter(pk__gt=before, object_id=self.operation_id)
        self.assertEqual(ended.action, AuditLog.Action.FAILED)
        self.assertIn(failed["task"], ended.message)
        self.assertIn(DB, ended.message)
        self.assertEqual(ended.operation_id, self.operation_id)
        self.assertIn("timing", ended.metadata)
        self.assertEqual(ended.metadata["failure"]["message"], ended.message)
        self.assertEqual(self.operation().state, OperationRequest.State.FAILED)

    def test_a_failed_task_is_named_as_the_playbook_names_it_apart_from_hq_s_words(self):
        from ..work_runs import run_of

        task = "Require every app to be proven"
        self.report(ending="task_failed", task=task, host=DB, events=[event("failed", host=DB)])

        note = run_of(self.operation_id)[0].note
        self.assertIn(f"“{task}”", note)
        self.assertIn(DB, note)

    def test_events_from_work_other_than_a_run_are_refused(self):
        OperationRequest.objects.filter(pk=self.operation_id).update(action=OperationRequest.Action.RECONCILE)

        with self.assertRaisesMessage(ValueError, "Only a run"):
            self.report(events=[event()])
