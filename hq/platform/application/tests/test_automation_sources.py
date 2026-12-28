"""A push to the automation source's repository makes its scan due, and HQ
asks for one itself; the worker claims it over the bridge and reports what
the repository declares; HQ keeps that as a proposal, and nothing of it
becomes runnable.

The catalog the worker reports is the one it records scanning the example
project (``hq_runner/tests/recorded_scan.json``), so the two sides meet on one
fixture.
"""

import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import call, patch

from django.test import TestCase, tag
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationLease, OperationRequest
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.reading_due import ReadingDue
from hq.domains.control_plane.tests import bridge_client
from hq.domains.projects.models import Project
from hq.platform.application.doors import is_hq
from hq.platform.application.inventory_testing import asked_kinds, nothing_asked
from hq.platform.core.audit import audited_labels, last_set
from hq.platform.core.models import AuditLog

from ..controller import ControllerReport, report_operation
from ..derivation_testing import frozen
from ..report_testing import bridged
from .procedures import SOURCE, catalog, procedure

RECORDED = Path(__file__).resolve().parents[4] / "hq_runner" / "tests" / "recorded_scan.json"
WORKER = "example-worker"
SCANS = ["automation.source:scan"]
# The file touch every doorbell rings through, which says which doorbell.
DOORBELL = "hq.platform.application.cadence._ring"
# The commit a scan reads.
CATALOG = catalog(procedure("check"), revision="0" * 40, reaches=[])

# As the Worker forwards GitHub's push delivery: the X-GitHub-Event header,
# the payload's repository.full_name and the X-GitHub-Delivery GUID GitHub's
# docs show.
PUSH = {
    "provider": "github_app",
    "event": "push",
    "subject": SOURCE,
    "delivery_id": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
    "received_at": "2026-01-15T12:00:00Z",
    "about": "1" * 40,
    "said_at": "2026-01-15T12:00:00Z",
    "fact": {"ref": "refs/heads/main", "default_branch": "main", "pushed_at": "2026-01-15T12:00:00Z"},
}


def proposals() -> type:
    from hq.domains.control_plane.playbook_models import SourceProposal

    return SourceProposal


def scans() -> list[OperationRequest]:
    return list(OperationRequest.objects.filter(action=OperationRequest.Action.SCAN).order_by("created_at"))


class ScanTestCase(TestCase):
    def setUp(self):
        # The worker arrives and finds nothing, so a scan HQ asks for is taken.
        self.claim()

    def read(self, head: str, repository: str = SOURCE, number: int = 0) -> None:
        """The controller's reading of the repositories the GitHub App reads:
        ``repository``, ``number`` to GitHub, with its default branch at ``head``."""

        record = {
            "connection_ref": "example-github",
            "repository": repository,
            "id": number,
            "url": f"https://github.com/{repository}",
            "default_branch": "main",
            "head": {"sha": head},
        }
        with patch(DOORBELL) as self.rung, self.captureOnCommitCallbacks(execute=True):
            bridged("inventory", {REPOSITORY_KIND: {"ok": True, "records": [record]}}, controller_id="controller")

    def claim(self) -> dict:
        return bridge_client.call(
            "claim", app=bridge_client.worker(), controller_id=WORKER, lease_seconds=300, capability=SCANS
        )

    def report(self, operation_id: str, generation: int, **fields) -> bridge_client.Answer:
        return bridge_client.request(
            "/report",
            query={"controller-id": WORKER, "operation": operation_id},
            body=json.dumps({"observed_generation": generation, **fields}).encode(),
            app=bridge_client.worker(),
        )

    def scanned(self, catalog: dict) -> OperationRequest:
        """The reading of the source at ``catalog``'s commit, the scan HQ asks
        for, its claim, and the worker's report of ``catalog``."""

        self.read(catalog["revision"])
        claimed = self.claim()
        operation = claimed["operation"]
        answer = self.report(
            operation["id"],
            claimed["resource"]["generation"],
            success=True,
            message="Found the procedures.",
            catalog=catalog,
        )
        self.assertEqual(answer.status, 200, answer.body)
        return OperationRequest.objects.get(pk=operation["id"])


class ScanDueTests(ScanTestCase):
    def test_a_push_to_the_source_is_scanned_as_it_is_told_and_no_reading_of_it_asks_again(self):
        self.scanned(CATALOG)
        nothing_asked()
        with patch(DOORBELL, return_value=True) as rung, self.captureOnCommitCallbacks(execute=True):
            bridged("events", {"source": "worker", "events": [PUSH]})
        self.assertIn(REPOSITORY_KIND, asked_kinds())

        self.read("1" * 40)

        _, scan = scans()
        self.assertEqual(scan.state, OperationRequest.State.QUEUED)
        self.assertEqual((scan.requested_interface, scan.requested_actor), ("internal", "controller"))
        self.assertEqual(rung.call_args_list.count(call("automation")), 1)

        # One told while that scan is claimed is answered with it, and scanned once it ends, on a tip it may not hold.
        claimed = self.claim()
        at = timezone.now().isoformat()
        later = {"delivery_id": "later", "about": "2" * 40, "received_at": at, "said_at": at}
        bridged("events", {"source": "worker", "events": [PUSH | later]})
        self.assertEqual(len(scans()), 2)
        read = {"success": True, "message": "Found.", "catalog": CATALOG | {"revision": "1" * 40}}
        self.report(claimed["operation"]["id"], claimed["resource"]["generation"], **read)
        *_, again = scans()
        self.assertEqual((len(scans()), again.state), (3, OperationRequest.State.QUEUED))
        self.assertEqual((again.requested_interface, again.requested_actor), ("internal", "controller"))

        # One that fails asks for none, since the head was asked for that day.
        claimed = self.claim()
        self.report(claimed["operation"]["id"], claimed["resource"]["generation"], success=False, message="Unread.")
        self.assertEqual(len(scans()), 3)

    def test_a_scan_that_ends_while_hq_merges_asks_for_no_other(self):
        self.scanned(CATALOG)
        self.read("1" * 40)
        claimed = self.claim()
        at = timezone.now().isoformat()
        later = {"about": "2" * 40, "received_at": at, "said_at": at}
        bridged("events", {"source": "worker", "events": [PUSH | later]})
        lease = OperationLease.objects.create(expires_at=timezone.now() + timedelta(minutes=5))
        merging = {"action": OperationRequest.Action.MERGE, "state": OperationRequest.State.CLAIMED}
        OperationRequest.objects.create(lease=lease, claimed_by="controller", **merging)
        read = {"success": True, "message": "Found.", "catalog": CATALOG | {"revision": "1" * 40}}
        self.report(claimed["operation"]["id"], claimed["resource"]["generation"], **read)
        self.assertEqual([scan.state for scan in scans()], [OperationRequest.State.SUCCEEDED] * 2)

    def test_a_head_is_asked_for_once_while_its_scan_waits_and_once_a_day_after_it_failed(self):
        self.scanned(CATALOG)
        # The commit scanned already, and another repository's head, ask for none.
        self.read(CATALOG["revision"])
        self.read("1" * 40, repository="example/other")
        self.assertEqual(len(scans()), 1)
        self.read("1" * 40)
        self.read("1" * 40)
        self.assertEqual(len(scans()), 2)
        claimed = self.claim()
        self.report(claimed["operation"]["id"], claimed["resource"]["generation"], success=False, message="Unread.")

        self.read("1" * 40)
        self.assertEqual(len(scans()), 2)

        with frozen(scans()[-1].created_at + timedelta(days=1)):
            # The worker still arrives each pass, so what is asked of it is taken.
            self.claim()
            self.read("1" * 40)
        self.assertEqual(len(scans()), 3)

    def test_the_first_reading_asks_for_the_first_scan_once_a_worker_would_take_it(self):
        from hq.platform.core.models import UpstreamReading

        UpstreamReading.objects.all().delete()
        self.read("1" * 40, repository="example/other")
        self.assertEqual(scans(), [])

        self.claim()
        self.read("1" * 40, repository="example/other")
        (scan,) = scans()
        self.assertEqual((scan.resource.kind, scan.resource.spec), ("automation.source", {"named_by": "host"}))

    def test_a_source_renamed_on_github_is_the_same_project_and_is_still_scanned(self):
        self.read(CATALOG["revision"], number=7)
        self.scanned(CATALOG)
        project = Project.objects.get()
        project.dependency_updates = True
        project.save()
        nothing_asked()

        self.read("1" * 40, repository="example/servers", number=7)

        moved = Project.objects.get()
        self.assertEqual(
            (moved.pk, moved.slug, moved.repository_url, moved.dependency_updates),
            (project.pk, project.slug, "https://github.com/example/servers", True),
        )
        event = last_set(moved, "repository_url")
        self.assertTrue(is_hq(event.actor, event.interface))
        _, scan = scans()
        self.assertEqual(scan.state, OperationRequest.State.QUEUED)
        # What is read only of a repository opted in is read under its new name.
        self.assertTrue(ReadingDue.objects.filter(subject="example/servers", asked_at__isnull=False).exists())


class ProposalTests(ScanTestCase):
    def test_what_a_scan_reports_is_kept_as_a_proposal_and_nothing_of_it_runs(self):
        operation = self.scanned(CATALOG)

        self.assertEqual(operation.state, OperationRequest.State.SUCCEEDED)
        proposal = proposals().objects.get(operation=operation)
        self.assertEqual(operation.result["proposal"], proposal.pk)
        self.assertEqual(
            (proposal.repository, proposal.revision, proposal.verified, proposal.author),
            (SOURCE, "0" * 40, True, CATALOG["verification"]["author"]),
        )
        ((check,),) = [proposal.procedures]
        self.assertEqual(check["problems"], [])
        self.assertFalse(ManagedResource.objects.filter(kind="automation.operation").exists())
        row = AuditLog.objects.get(object_type=audited_labels()[proposals()], action=AuditLog.Action.CREATED)
        self.assertEqual(row.metadata.get("subject", row.object_repr), operation.resource.key)

    def test_only_a_scan_that_succeeded_with_a_catalog_keeps_a_proposal(self):
        self.read("1" * 40)
        claimed = self.claim()
        operation, generation = claimed["operation"]["id"], claimed["resource"]["generation"]
        work = OperationRequest.objects.filter(pk=operation)
        work.update(action=OperationRequest.Action.RECONCILE)
        with self.assertRaisesMessage(ValueError, "Only a scan"):
            report = ControllerReport(success=True, observed_generation=generation, catalog=CATALOG)
            report_operation(operation, report, controller_id=WORKER)
        self.assertEqual(work.get().state, OperationRequest.State.CLAIMED)
        work.update(action=OperationRequest.Action.SCAN)
        self.assertNotEqual(self.report(operation, generation, success=True).status, 200)
        self.assertFalse(proposals().objects.exists())

    def test_the_logins_the_newest_scan_reports_are_the_ones_a_run_is_held_to(self):
        from ..playbook_reach import runner_reaches

        first = {**CATALOG, "reaches": [{"machine": "app.example.com", "profile": "read"}]}
        self.scanned(first)
        self.assertEqual(runner_reaches(), {("app.example.com", "read")})

        later = {
            **CATALOG,
            "revision": "1" * 40,
            "reaches": [{"machine": "DB.example.com", "profile": "example.service_control"}],
        }
        self.scanned(later)
        self.assertEqual(runner_reaches(), {("db.example.com", "example.service_control")})


@tag("source")
class ExampleProjectTests(ScanTestCase):
    def test_a_scan_of_the_example_project_is_judged_whole(self):
        from ..automation_adoption import judged

        recorded = json.loads(RECORDED.read_text(encoding="utf-8"))

        proposal = proposals().objects.get(operation=self.scanned(recorded))

        self.assertEqual((proposal.branch, proposal.revision), (recorded["branch"], recorded["revision"]))
        plan = judged(proposal.pk)
        self.assertEqual(set(plan.procedures), {"example.host_health"})
        refused = {change.key: " ".join(change.problems) for change in plan.changes if change.problems}
        self.assertIn("needs preconditions", refused["example.service_restart"])
        for missing in ("playbook", "id", "effect"):
            self.assertIn(missing, refused["playbooks/unfinished.hq.yml"])
        self.assertEqual(
            {(found["path"], found["kind"]) for found in proposal.unpinned},
            {
                ("ansible.cfg", "config"),
                ("callback_plugins", "plugins"),
                ("collections", "plugins"),
                ("roles/service/library", "plugins"),
                ("group_vars", "variables"),
            },
        )
        self.assertEqual(proposal.files, recorded["files"])
