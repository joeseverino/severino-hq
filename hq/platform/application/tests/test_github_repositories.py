"""HQ's plan for the GitHub repository reading: the fingerprint each held
record was read under, and which repositories are due a full read."""

from datetime import UTC, datetime, timedelta
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.domains.control_plane.observations.github import (
    FULL_READ_EVERY,
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
    WORKFLOW_RUN_KIND,
)
from hq.domains.control_plane.provider_inventory import ProviderInventory

from ..deploy_outcomes import AWAITING, standings
from ..github_repositories import due, plan
from ..inventory import record_inventory
from ..report_testing import refused_part

READ_AT = datetime(2030, 1, 2, 12, 0, tzinfo=UTC)


def read(name, *, fingerprint="f1", sha="abc", read_at=READ_AT):
    return {
        "connection_ref": "github",
        "repository": name,
        "default_branch": "main",
        "head": {"sha": sha},
        "fingerprint": fingerprint,
        "read_at": read_at.isoformat(),
        "carried": False,
    }


def sweep(*records, **report):
    record_inventory({REPOSITORY_KIND: {"ok": True, "records": list(records), **report}})
    return {record["repository"]: record for record in ProviderInventory.objects.get(kind=REPOSITORY_KIND).records}


class PlanTests(TestCase):
    def test_the_plan_hands_back_what_a_read_need_not_ask_again(self):
        failure = {"step": "Test", "error": "exit 1", "log": [], "job": 61}
        check = {"name": "test", "status": "completed", "conclusion": "failure"}
        release = {"environment": "production", "sha": "abc", "url": "https://github.com/example/alpha/actions/runs/9"}
        release |= {"approved_by": "octo", "subject": "Ship it", "pull_request": {"number": 7, "title": "Ship it"}}
        layout = {
            "compose": ["compose/web/compose.yml"],
            "updater": "hq-example[bot]",
            "compose_images": [],
            "history": [],
        }
        # A release still waiting is sent no approver, one that left waiting with none an empty one.
        waiting = {**release, "sha": "def", "approved_by": "", **standings()[AWAITING]}
        unreviewed = {**release, "sha": "fed", "approved_by": "", "state": "success"}
        releases = [release, waiting, unreviewed, {"environment": "preview", "sha": "abc"}]
        sweep({**read("example/alpha"), "deployments": releases, **layout})
        run = {"connection_ref": "github", "repository": "example/alpha", "id": 9, "status": "completed"}
        run |= {"updated_at": "2030-01-02T11:00:00+00:00", "jobs": [check]}
        record_inventory(
            {
                WORKFLOW_RUN_KIND: {
                    "ok": True,
                    "records": [
                        {
                            "connection_ref": "github",
                            "repository": "example/alpha",
                            "failures": {"test": failure, "lint": {"error": "no workflow's", "job": 0}},
                        },
                        {**run, "failures": {"test": failure}},
                        {**run, "id": 10, "status": "in_progress"},
                        # GitHub says this one was cancelled, so its jobs are read again.
                        {**run, "id": 11, "conclusion": "timed_out"},
                    ],
                },
                PULL_REQUEST_KIND: {
                    "ok": True,
                    "records": [
                        {
                            "connection_ref": "github",
                            "repository": "example/alpha",
                            "number": 5,
                            "head": "bbbb",
                            "check_runs": [check],
                            "failures": {"test": failure},
                            "alerts": {"code_scanning": {"high": 1}},
                        },
                        {"connection_ref": "github", "repository": "example/alpha", "number": 6, "head": "eeee"},
                    ],
                },
            }
        )

        (held,) = plan(READ_AT + timedelta(minutes=1))["held"]

        self.assertEqual(held["fingerprint"], "f1")
        self.assertEqual([failure["job"] for failure in held["failures"]], [61])
        self.assertEqual(
            held["pulls"], [{"number": 5, "head": "bbbb", "check_runs": [check], "code_scanning": {"high": 1}}]
        )
        self.assertEqual(held["runs"], [{"id": 9, "updated_at": "2030-01-02T11:00:00+00:00"}])
        self.assertEqual(
            [(kept["sha"], kept["approved_by"], kept["subject"]) for kept in held["releases"]],
            [("abc", "octo", "Ship it"), ("def", None, "Ship it"), ("fed", "", "Ship it")],
        )
        self.assertEqual((held["apps"]["head"], held["apps"]["compose"]), ("abc", layout["compose"]))

    def test_a_run_read_as_kept_is_stored_whole_from_the_record_hq_holds(self):
        failure = {"step": "Test", "error": "exit 1", "log": [], "job": 61}
        run = {"connection_ref": "github", "repository": "example/alpha", "id": 9, "status": "completed"}
        run |= {"updated_at": "2030-01-02T11:00:00+00:00"}
        whole = {**run, "jobs": [{"name": "test", "status": "completed", "conclusion": "failure"}]}
        whole["failures"] = {"test": failure}

        def stored(*records):
            record_inventory({WORKFLOW_RUN_KIND: {"ok": True, "records": list(records)}})
            return ProviderInventory.objects.get(kind=WORKFLOW_RUN_KIND).records

        stored(whole)
        # The same instant in GitHub's spelling, and a run HQ holds at no instant the read saw.
        (kept,) = stored(
            {**run, "updated_at": "2030-01-02T11:00:00Z", "jobs": [], "kept": True},
            {**run, "id": 10, "jobs": [], "kept": True},
        )

        self.assertEqual((kept["id"], kept["jobs"], kept["failures"]), (9, whole["jobs"], whole["failures"]))
        self.assertNotIn("kept", kept)

    def test_a_code_scanning_alert_event_leaves_the_alerts_it_told_of_to_read_afresh(self):
        from .. import cadence
        from ..report_testing import bridged

        read_at = timezone.now() - timedelta(minutes=1)
        sweep(read("example/alpha", read_at=read_at))
        scanned = {"connection_ref": "github", "repository": "example/alpha", "head": "bbbb"}
        scanned["alerts"] = {"code_scanning": {"high": 1}}
        record_inventory(
            {PULL_REQUEST_KIND: {"ok": True, "records": [{**scanned, "number": 5}, {**scanned, "number": 6}]}}
        )

        def told(action, state, ref):
            # As the Worker forwards a code_scanning_alert delivery: its body's
            # top-level ref, which GitHub's webhook payload docs say is empty
            # when a person closed or reopened the alert, and its alert's state.
            arrived = {
                "provider": "github_app",
                "event": f"code_scanning_alert.{action}",
                "subject": "example/alpha",
                "delivery_id": action,
                "received_at": "2026-01-15T12:00:00Z",
                "about": ref,
                "said_at": "2026-01-15T12:00:00Z",
                "fact": {"state": state, "url": "https://github.com/example/alpha/security/code-scanning/10"},
            }
            with mock.patch.object(cadence, "_ring", return_value=True), self.captureOnCommitCallbacks(execute=True):
                bridged("events", {"source": "worker", "events": [arrived]})

        def held():
            (repository,) = plan()["held"]
            return [pull["number"] for pull in repository["pulls"]]

        told("fixed", "fixed", "refs/pull/5/merge")
        self.assertEqual(held(), [6])

        told("closed_by_user", "dismissed", "")
        self.assertEqual(held(), [])

        sweep(read("example/alpha", read_at=timezone.now() + timedelta(seconds=1)))
        self.assertEqual(held(), [5, 6])

    def test_a_carried_repository_keeps_the_parts_github_would_not_answer(self):
        def off():
            (part,) = ProviderInventory.objects.get(kind=REPOSITORY_KIND).refused_parts or (None,)
            return part and part["part"]

        alpha = read("example/alpha")
        sweep(alpha, refused_parts=[refused_part("code_scanning", scope="example/alpha", refusal="unoffered")])
        sweep({**alpha, "carried": True})
        self.assertEqual(off(), "code_scanning")
        # A read that got to the part again before it failed holds it once.
        sweep(
            {**alpha, "carried": True},
            refused_parts=[refused_part("code_scanning", scope="example/alpha", refusal="unoffered")],
        )
        self.assertEqual(off(), "code_scanning")
        sweep(alpha)
        self.assertIsNone(off(), "a read that asked again says what it was answered")

    def test_a_held_record_the_schema_now_refuses_is_never_carried(self):
        # Stored under an older contract, as a record the bridge struck to text.
        ProviderInventory.objects.create(
            kind=REPOSITORY_KIND,
            records=[
                {**read("example/alpha"), "alerts": {"leaked_credentials": {"leaked": "[redacted]"}}},
                {**read("example/beta"), "alerts": {"leaked_credentials": {"leaked": 1}}},
            ],
            reachable=True,
            observed_at=READ_AT,
        )

        held = {entry["repository"]: entry["due"] for entry in plan(READ_AT + timedelta(seconds=1))["held"]}

        self.assertEqual(held, {"example/beta": False})


class FullReadClockTests(SimpleTestCase):
    def test_one_never_read_is_due_and_those_read_together_fall_due_within_the_clock_in_different_sweeps(self):
        self.assertTrue(due("example/alpha", None, READ_AT))
        self.assertFalse(due("example/alpha", READ_AT, READ_AT))
        self.assertTrue(due("example/alpha", READ_AT, READ_AT + 30 * FULL_READ_EVERY))
        names = [f"example/repo-{index}" for index in range(12)]
        sweep_every = timedelta(minutes=5)

        def first_due(name):
            moment = READ_AT
            while not due(name, READ_AT, moment):
                moment += sweep_every
            return moment

        moments = {first_due(name) for name in names}

        self.assertGreater(len(moments), len(names) // 2)
        self.assertTrue(all(moment - READ_AT <= FULL_READ_EVERY for moment in moments))
