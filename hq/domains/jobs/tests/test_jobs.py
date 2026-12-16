"""What a job has to get right for anything to be trusted to it."""

import re
import threading
from datetime import timedelta

from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.platform.application.markup_testing import text, with_class
from hq.platform.application.record_errors import RecordConflict
from hq.platform.application.resource_operations import enqueue
from hq.platform.application.security import CONTROLLER_INTERFACE
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare, operator
from hq_sdk.testing import plain

from ..models import HEARTBEAT_GRACE, Job
from ..runner import Failed, Progress, reap, run, start


class JobRunnerTests(TransactionTestCase):
    """TransactionTestCase because the work runs on another thread.

    A `TestCase` wraps each test in a transaction that the worker thread's own
    connection cannot see, so the job would look like it had never been
    created.
    """

    def wait(self, job, seconds=10):
        deadline = timezone.now() + timedelta(seconds=seconds)
        while timezone.now() < deadline:
            job.refresh_from_db()
            if not job.is_live:
                return job
        raise AssertionError(f"job stayed {job.state}")

    def test_the_result_the_work_returns_is_what_the_job_reports(self):
        job = self.wait(start("test.ok", "Fine", lambda progress: {"rows": 7}))

        self.assertEqual(job.state, Job.State.SUCCEEDED)
        self.assertEqual(job.result, {"rows": 7})
        self.assertEqual(job.percent, 100)

    def test_a_raising_job_ends_failed_rather_than_vanishing(self):
        def explode(progress):
            raise ValueError("the archive was not where it said")

        with self.assertLogs("severino.jobs", "ERROR"):
            job = self.wait(start("test.boom", "Boom", explode))

        # An exception on a thread is otherwise printed to a stream nobody is
        # reading and the row sits at `running` forever.
        self.assertEqual(job.state, Job.State.FAILED)
        self.assertIn("ValueError", job.error)

    def test_two_of_a_kind_cannot_run_at_once(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        first = start("test.solo", "First", lambda progress: gate.wait(5) and {})

        with self.assertRaises(RecordConflict):
            start("test.solo", "Second", lambda progress: {})

        gate.set()
        self.wait(first)

    def test_a_finished_job_frees_its_kind(self):
        self.wait(start("test.serial", "First", lambda progress: {}))
        second = self.wait(start("test.serial", "Second", lambda progress: {}))

        self.assertEqual(second.state, Job.State.SUCCEEDED)

    def test_a_job_is_recorded_against_a_person_or_nobody(self):
        from django.contrib.auth.models import AnonymousUser

        person = operator()

        signed_in = self.wait(start("test.person", "Person", lambda progress: {}, requested_by=person))
        signed_out = self.wait(start("test.nobody", "Nobody", lambda progress: {}, requested_by=AnonymousUser()))

        self.assertEqual(signed_in.requested_by, person)
        self.assertIsNone(signed_out.requested_by)

    def test_a_job_started_inside_a_transaction_runs_once_it_commits(self):
        from django.db import transaction

        with transaction.atomic():
            job = start("test.later", "Later", lambda progress: {"rows": 1})
            # Not yet: its thread could not see the row.
            self.assertEqual(Job.objects.get(pk=job.pk).state, Job.State.QUEUED)

        self.assertEqual(self.wait(job).state, Job.State.SUCCEEDED)

    def test_a_thread_that_cannot_start_ends_the_job_failed(self):
        from unittest import mock

        with (
            mock.patch("hq.domains.jobs.runner.threading.Thread.start", side_effect=RuntimeError("no threads")),
            self.assertRaises(RuntimeError),
            self.assertLogs("severino.jobs", "ERROR"),
        ):
            start("test.nothread", "No thread", lambda progress: {})

        job = Job.objects.get(kind="test.nothread")
        self.assertEqual(job.state, Job.State.FAILED)
        # The kind is free again: a job that never ran does not hold it.
        self.assertEqual(self.wait(start("test.nothread", "Again", lambda progress: {})).state, Job.State.SUCCEEDED)

    def test_a_database_failure_is_not_called_a_conflict(self):
        from unittest import mock

        from django.db import IntegrityError

        with (
            mock.patch.object(Job.objects, "create", side_effect=IntegrityError("disk I/O error")),
            self.assertRaises(IntegrityError),
        ):
            start("test.broken", "Broken", lambda progress: {})

    def test_a_queued_job_whose_process_stopped_is_reaped(self):
        job = Job.objects.create(kind="test.orphan", label="Orphan")
        Job.objects.filter(pk=job.pk).update(created_at=timezone.now() - HEARTBEAT_GRACE - timedelta(seconds=1))

        self.assertEqual(reap(), 1)

        job.refresh_from_db()
        self.assertEqual(job.state, Job.State.LOST)
        # And the kind can run again.
        self.assertEqual(self.wait(start("test.orphan", "Again", lambda progress: {})).state, Job.State.SUCCEEDED)

    def test_how_it_ended_is_audited_and_attributed(self):
        user = operator()
        job = self.wait(start("test.audited", "Audited", lambda p: {"rows": 3}, requested_by=user))

        entry = AuditLog.objects.filter(action=AuditLog.Action.DONE, object_id=str(job.pk)).first()
        self.assertIsNotNone(entry, "a finished job must say so in the audit log")
        # Attributed. There is no request on a worker thread, so an audit row
        # written without being told the user records the work as having been
        # done by nobody.
        self.assertEqual(entry.user, user)


class ProgressTests(TestCase):
    def test_a_new_note_is_never_dropped(self):
        """The limit suppresses repetition, not progress.

        Every step of a long job reports once as it begins, and consecutive
        steps can begin within the same window. Rate-limiting those away makes
        the panel claim to still be doing the first thing: indistinguishable,
        from outside, from the job having hung.
        """
        job = Job.objects.create(kind="test.notes", label="Notes")
        progress = Progress(job)

        progress("fingerprinting", 2)
        progress("reading the sessions", 5)  # immediately after, and different

        job.refresh_from_db()
        self.assertEqual(job.note, "reading the sessions")
        self.assertEqual(job.percent, 5)

    def test_the_same_note_repeated_is_rate_limited(self):
        job = Job.objects.create(kind="test.repeat", label="Repeat")
        progress = Progress(job)

        progress("counting", 10)
        progress("counting", 90)  # same note, inside the window: dropped

        job.refresh_from_db()
        self.assertEqual(job.percent, 10)

    def test_force_writes_a_repeated_note_anyway(self):
        # `force` is for the caller who must know the row was touched: the
        # last report of a run, or a heartbeat during a step long enough to
        # look dead. It overrides the window; it is not how ordinary progress
        # gets through, which is why a changed note does not need it.
        job = Job.objects.create(kind="test.rate", label="Rate")
        progress = Progress(job)

        progress("counting", 10)
        progress("counting", 20)  # same note, inside the window: dropped
        job.refresh_from_db()
        self.assertEqual(job.percent, 10)

        progress("counting", 30, force=True)
        job.refresh_from_db()
        self.assertEqual(job.percent, 30)

    def test_progress_does_not_flood_the_audit_log(self):
        # Written with `update`, which fires no post_save. A job reporting
        # every few seconds for two minutes would otherwise leave sixty audit
        # rows saying nothing, and bury the ones that mean something.
        job = Job.objects.create(kind="test.quiet", label="Quiet")
        before = AuditLog.objects.count()

        for index in range(5):
            Progress(job)(f"step {index}", index * 10, force=True)

        self.assertEqual(AuditLog.objects.count(), before)


class ReapTests(TestCase):
    def test_a_job_whose_process_stopped_is_marked_lost(self):
        stale = timezone.now() - HEARTBEAT_GRACE - timedelta(minutes=1)
        job = Job.objects.create(
            kind="test.reap",
            label="Gone",
            state=Job.State.RUNNING,
            started_at=stale,
            heartbeat_at=stale,
        )

        self.assertEqual(reap(), 1)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.State.LOST)
        # And it says so. Nothing was watching when this died (that is what
        # being lost means) so the reaper writes the only record there will
        # ever be of how it ended.
        self.assertTrue(
            AuditLog.objects.filter(action=AuditLog.Action.FAILED, object_id=str(job.pk)).exists(),
            "a lost job must leave a record of having ended",
        )

    def test_a_slow_job_that_is_still_beating_is_left_alone(self):
        job = Job.objects.create(
            kind="test.slow",
            label="Working",
            state=Job.State.RUNNING,
            started_at=timezone.now() - timedelta(hours=1),
            heartbeat_at=timezone.now(),
        )

        self.assertEqual(reap(), 0)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.State.RUNNING)

    def test_a_lost_job_stops_blocking_its_kind(self):
        # The reason reap exists at all: the live-job constraint is what stops
        # two imports running, so a job that died holding it would lock the
        # kind out until somebody edited the database.
        stale = timezone.now() - HEARTBEAT_GRACE - timedelta(minutes=1)
        Job.objects.create(
            kind="test.blocked",
            label="Gone",
            state=Job.State.RUNNING,
            started_at=stale,
            heartbeat_at=stale,
        )
        reap()

        Job.objects.create(kind="test.blocked", label="Next")  # must not raise


class RunOnTheCallingThreadTests(TestCase):
    """A command a timer runs has no thread that outlives it."""

    def test_the_job_has_ended_when_run_returns(self):
        job = run("test.inline", "Inline", lambda progress: {"seen": 3}, actor="timer")

        self.assertEqual((job.state, job.result, job.percent), ("succeeded", {"seen": 3}, 100))
        ended = AuditLog.objects.filter(operation_id=str(job.pk), action=AuditLog.Action.OBSERVED).get()
        self.assertEqual(ended.metadata["counts"], {"seen": 3})

    def test_it_takes_the_same_slot_as_a_started_job(self):
        Job.objects.create(kind="test.inline", label="Already", state=Job.State.RUNNING)

        with self.assertRaises(RecordConflict):
            run("test.inline", "Inline", lambda progress: {})

    def test_a_request_may_not_run_a_job_itself(self):
        from django.test import RequestFactory

        from hq.platform.core.outbound import OutboundInRequest, serving

        ran = []
        with serving(RequestFactory().post("/example/")), self.assertRaises(OutboundInRequest):
            run("test.inline", "Inline", lambda progress: ran.append(1) or {})

        self.assertEqual((ran, Job.objects.count()), ([], 0))

    def test_a_state_is_called_the_same_by_a_control_the_list_and_a_read(self):
        from hq.platform.application.asks import DONE, FAILED, QUEUED, RUNNING, Standing
        from hq.platform.application.work_runs import job_run, standing_of

        for state in Job.State:
            job = Job(kind="test.words", label="Words", state=state, created_at=timezone.now())
            self.assertEqual(standing_of(job_run(job)).label, job.get_state_display())
        for state in (QUEUED, RUNNING, DONE, FAILED):
            self.assertIn(Standing(state).label, Job.State.labels)

    def test_failed_is_the_sentence_the_control_says(self):
        from hq.platform.application.work_runs import job_run, standing_of

        def work(progress):
            raise Failed("The registry lists nothing for it.")

        job = run("test.inline", "Inline", work)

        self.assertEqual((job.state, job.error), ("failed", "The registry lists nothing for it."))
        self.assertEqual(standing_of(job_run(job)).note, "The registry lists nothing for it.")
        failed = AuditLog.objects.filter(operation_id=str(job.pk), action=AuditLog.Action.FAILED).get()
        self.assertEqual(
            failed.metadata["failure"], {"message": "The registry lists nothing for it.", "kind": "Failed"}
        )


class JobIdTests(TestCase):
    def test_ids_sort_in_the_order_jobs_were_made(self):
        """So each insert lands at the end of the primary key's index."""

        made = [Job.objects.create(kind=f"example.work-{n}", label="Example work").pk for n in range(20)]
        self.assertEqual(sorted(made), made)


class EndedBadlyTests(TestCase):
    """What failed on its last run is named above the list."""

    def setUp(self):
        operator(self.client, "owner", email="owner@example.test")
        now = timezone.now()

        def ran(kind, label, state, hours_ago):
            job = Job.objects.create(kind=kind, label=label, state=state)
            # Dated after the insert: the column stamps itself on create.
            Job.objects.filter(pk=job.pk).update(created_at=now - timedelta(hours=hours_ago))
            return job

        ran("example.sync", "Sync the example", Job.State.FAILED, 5)
        ran("example.sync", "Sync the example", Job.State.SUCCEEDED, 1)
        ran("example.read", "Read the example", Job.State.FAILED, 3)
        ran("example.index", "Index the example", Job.State.LOST, 4)

    def test_each_is_named_under_the_state_it_reads_in(self):
        page = self.client.get(reverse("jobs:list"))

        # No count says it again.
        self.assertIn(f"{Job.State.FAILED.label}: Read the example", text(page.content))
        self.assertIn(f"{Job.State.LOST.label}: Index the example", text(page.content))
        self.assertNotIn("1 job", plain(page.content))

    def test_one_state_says_its_word_once(self):
        """With only failures, the notice's title says Failed and its body
        only the jobs, so the word is not said twice."""

        Job.objects.filter(state=Job.State.LOST).delete()

        (notice,) = with_class(self.client.get(reverse("jobs:list")).content, "notice-error")

        said = re.findall(rf"\b{Job.State.FAILED.label}\b", notice.words, re.IGNORECASE)
        self.assertEqual(len(said), 1)
        self.assertIn("Read the example", notice.words)

    def test_the_banner_is_in_the_tone_of_the_worst_run_it_names(self):
        page = self.client.get(reverse("jobs:list")).content
        self.assertEqual(len(with_class(page, "notice-error")), 1)

        Job.objects.filter(state=Job.State.FAILED).delete()

        page = self.client.get(reverse("jobs:list")).content
        self.assertEqual(len(with_class(page, "notice-warning")), 1)

    def test_a_failed_apply_fails_no_more_once_its_record_has_read_ready_since(self):
        from hq.domains.control_plane.models import OperationRequest
        from hq.platform.core.testing import declare

        now = timezone.now()

        def applied(key, *, ready_hours_ago):
            since = (now - timedelta(hours=ready_hours_ago)).isoformat()
            record = declare(
                key,
                "adguard.rewrite",
                {"domain": f"{key}.example.com", "answer": "192.0.2.10"},
                conditions=[{"type": "Ready", "status": True, "reason": "Observed", "message": "", "since": since}],
            )
            OperationRequest.objects.create(
                resource=record,
                action=OperationRequest.Action.RECONCILE,
                state=OperationRequest.State.FAILED,
                requested_actor="example",
                requested_interface="web",
                idempotency_key=f"example-{key}",
                completed_at=now - timedelta(hours=2),
            )

        def failing():
            ended = self.client.get(reverse("jobs:list")).context["ended_badly"]
            return {title for _state, titles in ended for title in titles}

        applied("example-mended", ready_hours_ago=1)
        self.assertEqual(failing(), {"Read the example", "Index the example"})

        # Ready since before it failed: nothing has happened since.
        applied("example-unmended", ready_hours_ago=3)
        self.assertEqual(len(failing()), 3)

    def test_nothing_is_said_when_nothing_failed_last(self):
        Job.objects.exclude(state=Job.State.SUCCEEDED).delete()

        self.assertNotContains(self.client.get(reverse("jobs:list")), "on its last run")


class RoutineWorkTests(TestCase):
    """HQ's own bookkeeping that did nothing worth saying is left off Runs
    until asked for (the list walk holds that), and nothing else is."""

    def setUp(self):
        operator(self.client, "owner", email="owner@example.test")
        scheduled = {"actor": "timer", "state": Job.State.SUCCEEDED}
        Job.objects.create(kind="example.tidy", label="Tidy the example", **scheduled)
        self.stays = {
            str(job.pk)
            for job in (
                Job.objects.create(kind="example.sync", label="Sync the example", note="Synced 3 pages.", **scheduled),
                Job.objects.create(
                    kind="example.read", label="Read the example", actor="timer", state=Job.State.FAILED
                ),
                Job.objects.create(kind="example.index", label="Index the example", state=Job.State.SUCCEEDED),
            )
        }
        degraded = {"type": "Degraded", "status": True, "reason": "Disabled", "message": "Switched off."}
        self.applied("example-unchanged", CONTROLLER_INTERFACE, changed=False)
        self.stays |= {
            self.applied("example-changed", CONTROLLER_INTERFACE, changed=True),
            self.applied("example-problem", CONTROLLER_INTERFACE, changed=False, conditions=[degraded]),
            self.applied("example-asked", "web", changed=False),
        }

    def applied(self, key, interface, *, changed, conditions=()):
        """An apply of a new record asked through ``interface``, ended well, as its id."""

        record = declare(key, "adguard.rewrite", {"domain": f"{key}.example.com", "answer": "192.0.2.10"})
        asked = {"requested_actor": "example", "requested_interface": interface, "input": {"generation": 1}}
        operation, _created = enqueue(OperationRequest.Action.RECONCILE, lambda: (record, asked))
        result = {"message": "", "changed": changed, "conditions": list(conditions)}
        OperationRequest.objects.filter(pk=operation.pk).update(
            state=OperationRequest.State.SUCCEEDED, completed_at=timezone.now(), result=result
        )
        return str(operation.pk)

    def test_only_work_that_ended_well_unasked_and_changing_nothing_is_routine(self):
        # One that says what it did or changed something, one that failed or found a problem, and one a person
        # asked for stay.
        listed = {row["id"] for row in self.client.get(reverse("jobs:list")).context["object_list"]}
        self.assertEqual(listed, self.stays)


class JobNameTests(TestCase):
    """A job is called what its declaration calls it; its kind is an identifier
    nobody reading the list is shown."""

    def setUp(self):
        operator(self.client, "owner", email="owner@example.test")

    def test_a_declared_job_reads_by_its_declared_name_whatever_its_run_stored(self):
        from hq.platform.application.outbound_work import declared_work

        Job.objects.create(kind="sessions.clear", label="sessions.clear", state=Job.State.SUCCEEDED, actor="timer")

        page = text(self.client.get(reverse("jobs:list")))

        self.assertIn(declared_work()["sessions.clear"].label, page)
        self.assertNotIn("sessions.clear", page)

    def test_work_no_longer_declared_keeps_the_name_its_run_stored(self):
        Job.objects.create(kind="example.gone", label="Example work", state=Job.State.SUCCEEDED, actor="timer")

        page = text(self.client.get(reverse("jobs:list")))

        self.assertIn("Example work", page)
        self.assertNotIn("example.gone", page)

    def test_jobs_and_the_audit_log_link_to_each_other(self):
        jobs = self.client.get(reverse("jobs:list"))
        audit = self.client.get(reverse("core:audit_list"))

        # In the page's own head, not only the navigation.
        self.assertIn(reverse("core:audit_list"), [action.url for action in jobs.context["page"].actions])
        self.assertIn(reverse("jobs:list"), [action.url for action in audit.context["page"].actions])


class JobsListRunsTests(TestCase):
    """Jobs lists every automation run beside HQ's own jobs, each said in a
    job's words and tone, its evidence under its row."""

    @classmethod
    def setUpTestData(cls):
        from hq.platform.core import seeds
        from hq.platform.core.example_estate.testing import throwaway_media

        with throwaway_media(), seeds.built("showcase") as owner:
            cls.owner = owner

    def setUp(self):
        self.client.force_login(self.owner)

    def runs(self, **lookups):
        from hq.domains.control_plane.models import OperationRequest

        return OperationRequest.objects.filter(action=OperationRequest.Action.RUN, **lookups)

    def scans(self):
        from hq.domains.control_plane.models import OperationRequest

        return OperationRequest.objects.filter(action=OperationRequest.Action.SCAN)

    def listed(self, **query):
        return self.client.get(reverse("jobs:list"), query)

    def test_every_run_and_scan_is_listed_beside_the_jobs(self):
        from hq.domains.control_plane.models import OperationRequest
        from hq.platform.application.cadence import AUTOMATION_WORK
        from hq.platform.application.resources import every_item
        from hq.platform.application.security import web_principal
        from hq.platform.application.work_runs import seen_as_runs

        rows = every_item("work", principal=web_principal(self.owner))

        self.assertEqual(
            {row["id"] for row in rows if row["source"] == "run"},
            {
                str(pk)
                for pk in OperationRequest.objects.filter(action__in=AUTOMATION_WORK).values_list("pk", flat=True)
            },
        )
        self.assertTrue(self.scans().exists())
        self.assertTrue(any(row["source"] == "job" for row in rows))
        # Each run is shown and sorted by its record's title, a preview told apart from a run.
        shown = {row["id"]: row["title"] for row in rows}
        sorted_by = dict(seen_as_runs(self.runs()).values_list("pk", "title"))
        for asked in self.runs():
            with self.subTest(run=str(asked)):
                self.assertEqual((shown[str(asked.pk)], sorted_by[asked.pk]), (str(asked), str(asked)))
        previews = {asked.input["operation"]: str(asked) for asked in self.runs(input__check=True)}
        self.assertTrue(previews)
        for asked in self.runs(input__operation__in=previews).exclude(input__check=True):
            self.assertNotEqual(str(asked), previews[asked.input["operation"]])

    def test_a_state_is_drawn_as_a_status_in_its_tone(self):
        page = self.listed(state=Job.State.RUNNING)
        found = [row for row in page.context["object_list"] if row["source"] == "run"]

        self.assertTrue(found)
        self.assertContains(page, f"tone-{Job.State.RUNNING.tone}")

    def test_a_machine_s_runs_are_listed_by_its_name(self):
        from hq.platform.core.example_estate.names import MACHINE

        page = self.listed(host=MACHINE)

        self.assertEqual(
            {row["id"] for row in page.context["object_list"]},
            {str(pk) for pk in self.runs(hosts__host=MACHINE).values_list("pk", flat=True)},
        )
        self.assertContains(page, reverse("control_plane:machine", kwargs={"name": MACHINE}))

    def test_a_run_s_evidence_is_in_its_row_s_open_line(self):
        from hq.domains.control_plane.models import OperationRequest
        from hq.platform.application.history import asked_by
        from hq.platform.core.example_estate.automation import CORRELATION, WORKER

        page = self.listed(sort="-created_at")
        body = page.content.decode()
        approved = self.runs().filter(approval__isnull=False).first()
        approver = asked_by(OperationRequest, (approved,))[str(approved.pk)].approved_by
        task = next(event["task"] for run in self.runs(state="failed") for event in run.result.get("events", ()))

        for label in ("Machines", "Correlation", "Claimed by", "Tasks"):
            with self.subTest(label=label):
                self.assertIn(f'data-label="{label}"', body)
        for said in (CORRELATION, WORKER, approver, task):
            with self.subTest(said=said):
                self.assertIn(said, text(page))
