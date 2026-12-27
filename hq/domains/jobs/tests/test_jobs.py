"""What a job has to get right for anything to be trusted to it."""

import json
import threading
from datetime import timedelta
from functools import partial
from unittest import mock

from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.tests import bridge_client
from hq.platform.application.asks import FAILED
from hq.platform.application.cadence import ask
from hq.platform.application.markup_testing import text
from hq.platform.application.outbound_work import declared_work
from hq.platform.application.record_errors import RecordConflict
from hq.platform.application.request import context as request_context
from hq.platform.application.resource_operations import enqueue
from hq.platform.application.security import (
    CONTROLLER_INTERFACE,
    Principal,
    cli_principal,
    internal_principal,
    web_principal,
)
from hq.platform.application.work_runs import job_run, standing_of
from hq.platform.core.audit import ROUTINE_EVENTS, record_event
from hq.platform.core.bindings import operation_context
from hq.platform.core.models import AuditLog
from hq.platform.core.outbound import OutboundInRequest, serving
from hq.platform.core.testing import declare, operator

from ..models import HEARTBEAT_GRACE, Job
from ..runner import AUDIT_TYPE, SCHEDULER, Failed, Progress, reap, run, start

# The view of Runs that lists every job and operation.
EVERYTHING = {"everything": "true"}
# A value the work held when it failed, standing in for a credential.
HELD = "example-held-value-0xC0FFEE"


# Work the command line asked for, run to its end here.
ran = partial(run, principal=cli_principal())


def audited(job: Job) -> AuditLog:
    """The one row that says how ``job`` ended."""

    return AuditLog.objects.get(object_type=AUDIT_TYPE, object_id=str(job.pk))


def stopped(kind: str, **members) -> Job:
    """A running job nothing has heard from for longer than the grace."""

    stale = timezone.now() - HEARTBEAT_GRACE - timedelta(minutes=1)
    live = {"state": Job.State.RUNNING, "started_at": stale, "heartbeat_at": stale}
    return Job.objects.create(kind=kind, label="Example gone", **live, **members)


class StartedJobTests(TransactionTestCase):
    """The work runs on a thread whose own connection sees only what is committed."""

    def wait(self, job: Job) -> Job:
        deadline = timezone.now() + timedelta(seconds=10)
        while timezone.now() < deadline:
            job.refresh_from_db()
            if not job.is_live:
                return job
        raise AssertionError(f"job stayed {job.state}")

    def test_it_starts_once_its_request_commits_and_ends_as_its_work_did(self):
        person = operator()
        with transaction.atomic():
            job = start("example.later", "Later", lambda progress: {"rows": 7}, principal=web_principal(person))
            # Its thread could not see the row yet.
            self.assertEqual(Job.objects.get(pk=job.pk).state, Job.State.QUEUED)
        self.wait(job)

        self.assertEqual((job.state, job.result, job.percent), (Job.State.SUCCEEDED, {"rows": 7}, 100))
        # A worker thread has no request, so the row must be told whose work it was.
        self.assertEqual((job.requested_by, audited(job).user), (person, person))
        nobody = start("example.nobody", "Nobody", lambda progress: {}, principal=internal_principal(SCHEDULER))
        self.assertIsNone(self.wait(nobody).requested_by)

    def test_two_of_a_kind_never_run_at_once(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        first = start(
            "example.solo", "First", lambda progress: gate.wait(5) and {}, principal=internal_principal(SCHEDULER)
        )
        with self.assertRaises(RecordConflict):
            ran("example.solo", "Second", lambda progress: {})
        gate.set()
        self.wait(first)
        self.assertEqual(ran("example.solo", "Third", lambda progress: {}).state, Job.State.SUCCEEDED)

    def test_one_that_says_nothing_still_beats_and_one_found_lost_stays_lost(self):
        def silent(progress):
            job = Job.objects.filter(pk=progress.job_id)
            began = job.get().heartbeat_at
            beaten = threading.Event()
            deadline = timezone.now() + timedelta(seconds=10)
            while job.get().heartbeat_at == began and timezone.now() < deadline:
                beaten.wait(0.01)
            self.assertGreater(job.get().heartbeat_at, began)
            job.update(state=Job.State.LOST, finished_at=timezone.now())
            return {}

        with mock.patch("hq.domains.jobs.runner.BEAT_SECONDS", 0.01):
            self.assertEqual(ran("example.silent", "Silent", silent).state, Job.State.LOST)

    def test_a_thread_that_cannot_start_ends_the_job_and_frees_its_kind(self):
        with (
            mock.patch("hq.domains.jobs.runner.threading.Thread.start", side_effect=RuntimeError(HELD)),
            self.assertRaises(RuntimeError),
            self.assertLogs("severino.jobs", "ERROR") as logged,
        ):
            start("example.unstarted", "Unstarted", lambda progress: {}, principal=internal_principal(SCHEDULER))

        job = Job.objects.get()
        self.assertEqual(job.state, Job.State.FAILED)
        self.assertTrue(job.error)
        self.assertNotIn(HELD, job.error + json.dumps(audited(job).metadata))
        self.assertIn(HELD, "\n".join(logged.output))
        self.assertEqual(ran("example.unstarted", "Again", lambda progress: {}).state, Job.State.SUCCEEDED)


class EndTests(TestCase):
    def test_a_fault_is_recorded_by_its_kind_and_its_text_kept_to_the_log(self):
        """The fault's text can carry anything the work held, and the record is
        what a page, an API answer and the audit log show."""

        def work(progress):
            raise ConnectionError(f"https://user:{HELD}@example.com refused")

        with self.assertLogs("severino.jobs", "ERROR") as logged:
            job = ran("example.fault", "Fault", work)

        self.assertEqual(job.state, Job.State.FAILED)
        self.assertIn("ConnectionError", job.error)
        self.assertEqual(audited(job).metadata["failure"]["kind"], "ConnectionError")
        self.assertNotIn(HELD, job.error + json.dumps(audited(job).metadata))
        self.assertIn(HELD, "\n".join(logged.output))

    def test_an_outcome_the_work_states_is_its_own_sentence(self):
        said = "The registry lists nothing for it."

        def work(progress):
            raise Failed(said)

        job = ran("example.said", "Said", work)

        self.assertEqual((job.state, job.error, standing_of(job_run(job)).note), (Job.State.FAILED, said, said))
        self.assertEqual(audited(job).metadata["failure"]["message"], said)

    def test_its_audit_row_says_who_asked_and_whether_it_did_anything(self):
        def nothing(progress):
            return {"seen": 4}

        def noted(progress):
            progress("Read 4 pages.")
            return {}

        def counted(progress):
            return {"created": 3, "seen": 5, "source": "example.csv"}

        def changed(progress):
            record_event(action=AuditLog.Action.UPDATED, type_label="example.record", message="Changed one")
            return {}

        def asking(progress):
            ask(reads=(REPOSITORY_KIND,))
            return {}

        person = operator()
        schedule = internal_principal(SCHEDULER)
        for work, asker, user, routine in (
            (nothing, schedule, None, True),
            (noted, schedule, None, True),
            (asking, schedule, None, True),
            (counted, schedule, None, False),
            (changed, schedule, None, False),
            (nothing, web_principal(person), person, False),
            (nothing, Principal("example-agent", "api", frozenset()), None, False),
        ):
            with self.subTest(work=work.__name__, who=asker.actor):
                job = run("example.work", "Work", work, principal=asker)
                row = audited(job)
                self.assertEqual((row.actor_label, row.user), (asker.actor, user))
                self.assertEqual((row.action, row.object_type) in ROUTINE_EVENTS, routine)
                # Runs leaves out by the same answer (``NOT_ROUTINE``).
                self.assertEqual(job.routine, routine)
                if work is changed:
                    self.assertTrue(
                        AuditLog.objects.filter(object_type="example.record", operation_id=row.operation_id).exists()
                    )
                if work is counted:
                    # The counts are their facet's, and the rest of the result sits beside them.
                    self.assertEqual(row.metadata["counts"], {"created": 3, "seen": 5})
                    self.assertEqual(row.metadata["source"], "example.csv")
                    self.assertFalse({"created", "seen"} & set(row.metadata))

    def test_a_database_failure_is_not_called_a_conflict(self):
        with (
            mock.patch.object(Job.objects, "create", side_effect=IntegrityError("disk I/O error")),
            self.assertRaises(IntegrityError),
        ):
            ran("example.broken", "Broken", lambda progress: {})

    def test_a_request_may_not_run_a_job_itself(self):
        reached = []
        with serving(RequestFactory().post("/example/")), self.assertRaises(OutboundInRequest):
            ran("example.inline", "Inline", lambda progress: reached.append(1) or {})
        self.assertEqual((reached, Job.objects.count()), ([], 0))

    def test_every_new_note_is_kept_and_one_repeated_only_when_forced(self):
        """A step can begin within the window the last was said in, and
        dropping its note would read as a job that hung."""

        job = Job.objects.create(kind="example.notes", label="Notes")
        before = AuditLog.objects.count()
        progress = Progress(job)
        for note, percent, force, kept in (
            ("counting", 2, False, 2),
            ("reading", 5, False, 5),
            ("reading", 20, False, 5),
            ("reading", 30, True, 30),
        ):
            progress(note, percent, force=force)
            job.refresh_from_db()
            self.assertEqual((job.note, job.percent), (note, kept))
        self.assertEqual(AuditLog.objects.count(), before, "progress is not an event")


class StoppedJobTests(TestCase):
    """A job whose process stopped holds up nothing, and only a write marks it."""

    def test_a_page_shows_it_stopped_and_writes_nothing(self):
        operator(self.client)
        job = stopped("example.gone")
        before = AuditLog.objects.count()

        page = self.client.get(reverse("jobs:list"))
        standing = standing_of(job_run(job))

        (notice,) = page.context["view"].parts
        self.assertEqual(
            (notice.title, [link.label for link in notice.presses]), (Job.State.LOST.label, ["Example gone"])
        )
        self.assertEqual((standing.state, standing.live, standing.label), (FAILED, False, Job.State.LOST.label))
        job.refresh_from_db()
        self.assertEqual((job.state, AuditLog.objects.count()), (Job.State.RUNNING, before))

    def test_the_next_of_its_kind_ends_it_as_its_requesters_and_runs(self):
        asker = operator(username="asker")
        queued = Job.objects.create(kind="example.queued", label="Never started")
        Job.objects.filter(pk=queued.pk).update(created_at=timezone.now() - HEARTBEAT_GRACE - timedelta(seconds=1))
        passer = RequestFactory().get("/")
        passer.user = operator(username="passer")

        for job in (stopped("example.work", requested_by=asker, actor="asker"), queued):
            with (
                self.subTest(kind=job.kind),
                request_context.bind(passer),
                operation_context(interface="web", actor="passer", operation="example"),
            ):
                self.assertEqual(ran(job.kind, "Next", lambda progress: {}).state, Job.State.SUCCEEDED)
                job.refresh_from_db()
                self.assertEqual((job.state, audited(job).user), (Job.State.LOST, job.requested_by))

    def test_a_slow_one_still_beating_is_left_alone(self):
        hour_ago = timezone.now() - timedelta(hours=1)
        live = {"state": Job.State.RUNNING, "started_at": hour_ago, "heartbeat_at": timezone.now()}
        Job.objects.create(kind="example.slow", label="Working", **live)
        self.assertEqual(reap(), 0)


class JobsPageTests(TestCase):
    def setUp(self):
        operator(self.client, "owner", email="owner@example.test")

    def asked(self, key: str, interface: str, conditions=()) -> OperationRequest:
        """An apply of a new record, asked through ``interface``."""

        spec = {"domain": f"{key}.example.com", "answer": "192.0.2.10"}
        record = declare(key, "adguard.rewrite", spec, conditions=list(conditions))
        asked = {"requested_actor": "example", "requested_interface": interface, "input": {"generation": 1}}
        with operation_context(interface=interface, actor="example", operation="example.ask"):
            operation, _created = enqueue(OperationRequest.Action.RECONCILE, lambda: (record, asked))
        return operation

    def applied(self, key: str, interface: str, *, changed: bool, conditions=()) -> str:
        """One applied well by a worker, which said whether it ``changed`` anything, as its id."""

        operation = self.asked(key, interface)
        worker = {"controller_id": "example-controller"}
        bridge_client.call("claim", capability=["adguard.rewrite:reconcile"], **worker)
        said = {"status": {}, "conditions": list(conditions), "message": "Applied.", "changed": changed}
        report = {"success": True, "observed_generation": 1, **said}
        bridge_client.call("report", report, operation=str(operation.pk), **worker)
        return str(operation.pk)

    def test_what_failed_last_is_named_until_it_goes_well(self):
        now = timezone.now()
        for kind, state, hours_ago in (
            ("sync", Job.State.FAILED, 5),
            ("sync", Job.State.SUCCEEDED, 1),
            ("read", Job.State.FAILED, 3),
        ):
            job = Job.objects.create(kind=f"example.{kind}", label=kind, state=state)
            # Dated after the insert: the column stamps itself on create.
            Job.objects.filter(pk=job.pk).update(created_at=now - timedelta(hours=hours_ago))

        def failing() -> tuple[str, ...]:
            (notice,) = self.client.get(reverse("jobs:list")).context["view"].parts
            return tuple(link.label for link in notice.presses)

        def failed_apply(key: str, ready_hours_ago: int) -> None:
            since = (now - timedelta(hours=ready_hours_ago)).isoformat()
            ready = {"type": "Ready", "status": True, "reason": "Observed", "message": "", "since": since}
            failed = {"state": OperationRequest.State.FAILED, "completed_at": now - timedelta(hours=2)}
            OperationRequest.objects.filter(pk=self.asked(key, "web", [ready]).pk).update(**failed)

        # A record that has read ready since its apply failed says it went well.
        failed_apply("example-mended", ready_hours_ago=1)
        self.assertEqual(failing(), ("read",))
        failed_apply("example-unmended", ready_hours_ago=3)
        self.assertEqual(len(failing()), 2)
        self.assertIn("read", failing())

    def test_only_an_operation_that_ended_well_unasked_and_changing_nothing_is_routine(self):
        """Routine work is left off Runs until asked for (the list walk holds that), and nothing else is."""

        degraded = {"type": "Degraded", "status": True, "reason": "Disabled", "message": "Switched off."}
        self.applied("example-unchanged", CONTROLLER_INTERFACE, changed=False)
        stays = {
            self.applied("example-changed", CONTROLLER_INTERFACE, changed=True),
            self.applied("example-problem", CONTROLLER_INTERFACE, changed=False, conditions=[degraded]),
            self.applied("example-asked", "web", changed=False),
        }

        listed = {row["id"] for row in self.client.get(reverse("jobs:list"), EVERYTHING).context["object_list"]}

        self.assertEqual(listed, stays)

    def test_a_run_hq_asked_itself_for_names_who_asked_and_lists_how_it_ended(self):
        # Its ask leaves no audit row, so the page has both from the run itself.
        run = self.applied("example-own", CONTROLLER_INTERFACE, changed=True)

        page = text(self.client.get(reverse("jobs:run", kwargs={"pk": run})))

        self.assertRegex(page, r"Asked by\s+example")
        self.assertRegex(page, r"Audit entries.*Applied")

    def test_a_job_is_named_as_declared_and_never_by_its_kind(self):
        Job.objects.create(kind="sessions.clear", label="sessions.clear", state=Job.State.SUCCEEDED)
        # Work no longer declared keeps the name its run stored.
        Job.objects.create(kind="example.gone", label="Example work", state=Job.State.SUCCEEDED)

        page = text(self.client.get(reverse("jobs:list"), EVERYTHING))

        for named, kind in (
            (declared_work()["sessions.clear"].label, "sessions.clear"),
            ("Example work", "example.gone"),
        ):
            self.assertIn(named, page)
            self.assertNotIn(kind, page)
