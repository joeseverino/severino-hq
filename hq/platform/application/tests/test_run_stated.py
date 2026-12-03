"""What a run's playbook stated beside its result (``RunStated``) is kept on
the run, struck of secrets, only when it keeps to the bridge contract's bounds
and names only the run's own machines; the run's row and its read carry
each reading it stated with its records. Every procedure here is a synthetic
``example.*`` one."""

import json
from datetime import UTC, datetime, timedelta
from unittest import mock

from pydantic import MISSING

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory

from ..controller import ControllerReport, claim_next_operation, report_operation
from ..inventory import keep_stated
from ..moments import moment
from ..run_outcome import Ending, ended_as
from .procedures import APP
from .test_work_runs import WORKER, WorkRunsTestCase

FILESYSTEM = {"mount": "/", "free_bytes": 1024, "total_bytes": 4096, "read_at": "2026-11-13T12:00:00Z"}
STATED = {
    "readings": {APP: {"host.filesystem": [FILESYSTEM], "host.reboot": [{"required": False}]}},
    "preview": {APP: ["would write /etc/example.conf"]},
}
HEALTH = {
    "journal_errors": 2,
    "journal_errors_by_unit": {"example-agent.service": 2},
    "units_failed": ["example-agent.service"],
    "upgrades_waiting": 4,
    "security_upgrades": 1,
    "sources_disabled": ["example-agent.sources.disabled"],
    "clock_synchronized": True,
    "ntp_enabled": True,
    "uptime_seconds": 86400,
}


class RunStatedTestCase(WorkRunsTestCase):
    def report(self, run: OperationRequest, stated, **fields) -> dict:
        return report_operation(
            str(run.pk),
            ControllerReport(
                success=True,
                observed_generation=run.input["generation"],
                stated=stated,
                outcome=ended_as(Ending.SUCCEEDED),
                **fields,
            ),
            controller_id=WORKER,
        )

    def refused(self, stated, *hosts) -> None:
        """A claimed run on ``hosts`` whose report stating ``stated`` HQ refuses, leaving it claimed."""

        run = self.claimed(self.run_of(*(hosts or (APP,))))
        with self.assertRaises(ValueError):
            self.report(run, stated)
        run.refresh_from_db()
        self.assertEqual(run.state, OperationRequest.State.CLAIMED)
        self.assertNotIn("stated", run.result or {})
        # Ended, so the next case's run is not held behind it.
        self.report(run, MISSING)


class BoundsTests(RunStatedTestCase):
    """Each bound of ``RunStated`` refuses the report whole: nothing is cut down."""

    def test_each_bound_and_each_shape_is_refused(self):
        long = "x" * 501
        cases = {
            "more records of one kind than the bound": {"readings": {APP: {"host.filesystem": [FILESYSTEM] * 201}}},
            "a value longer than a text": {"readings": {APP: {"host.filesystem": [{**FILESYSTEM, "mount": long}]}}},
            "a nested value longer than a text": {"readings": {APP: {"host.reboot": [{"packages": [long]}]}}},
            "a member name longer than a text": {"readings": {APP: {"host.filesystem": [{long: 1}]}}},
            "more preview lines than the bound": {"preview": {APP: ["line"] * 201}},
            "a preview line longer than a text": {"preview": {APP: [long]}},
            "a kind longer than its bound": {"readings": {APP: {"host." + "x" * 96: [FILESYSTEM]}}},
            "a record that is not an object": {"readings": {APP: {"host.filesystem": ["/"]}}},
            "a preview line that is not text": {"preview": {APP: [1]}},
            "a stat the contract does not name": {"readings": {}, "extra": {APP: "x"}},
            "more bytes in all than the bound": {
                "readings": {
                    APP: {f"host.part{index}": [{"text": "x" * 400} for _ in range(10)] for index in range(20)}
                }
            },
        }
        for case, stated in cases.items():
            with self.subTest(case):
                self.refused(stated)


class NotARunTests(RunStatedTestCase):
    def test_only_a_run_reports_what_its_playbook_stated(self):
        from ..automation_sources import queue_scan
        from ..security import internal_principal

        with mock.patch("hq.platform.application.cadence._ring"), self.captureOnCommitCallbacks(execute=True):
            scan = queue_scan(principal=internal_principal("controller"), once="example-scan")
        claim = claim_next_operation(WORKER, capabilities=(("automation.source", "scan"),))["operation"]
        self.assertEqual(claim["id"], str(scan.pk))
        scan.refresh_from_db()

        with self.assertRaises(ValueError):
            report_operation(
                str(scan.pk),
                ControllerReport(success=False, observed_generation=scan.input["generation"], stated=STATED),
                controller_id=WORKER,
            )


class HeadlineTests(RunStatedTestCase):
    def test_a_run_that_stated_a_release_names_no_app_it_left_alone(self):
        run = self.claimed(self.run_of(APP))
        released = {"project": "example-app", "result": "ok", "health": "healthy", "changed": True}
        left = {"project": "example-app-left-alone", "result": "ok", "health": "healthy", "changed": False}

        self.report(run, {"readings": {APP: {"apps.pull": [released, left]}}})

        (found,) = [row for row in self.listed() if row.id == str(run.pk)]
        self.assertNotIn("example-app-left-alone", found.note)


class KeptTests(RunStatedTestCase):
    """A reading whose kind a run reads is kept in the readings store, one
    record per machine by its name in the run; any other stays on the run."""

    def test_a_reading_a_run_reads_is_kept_by_its_machine_and_no_other_kind_is(self):
        run = self.claimed(self.run_of(APP))

        self.report(run, {"readings": {APP: {"host.health": [HEALTH], "host.filesystem": [FILESYSTEM]}}})

        (record,) = ProviderInventory.objects.get(kind="host.health").records
        self.assertEqual(record["machine"], APP)
        self.assertEqual(record["units_failed"], ["example-agent.service"])
        self.assertFalse(ProviderInventory.objects.filter(kind="host.filesystem").exists())
        run.refresh_from_db()
        # As JSON, so a whole number read back as a float is caught.
        self.assertEqual(json.dumps(run.result["stated"]["readings"][APP]["host.filesystem"]), json.dumps([FILESYSTEM]))

    def test_security_upgrades_are_dated_from_the_first_reading_still_stating_them(self):
        def kept(upgrades: int, at: datetime) -> dict:
            keep_stated({APP: {"host.health": [{**HEALTH, "security_upgrades": upgrades}]}}, read_at=at)
            return ProviderInventory.objects.get(kind="host.health").records[0]

        first = datetime(2026, 11, 12, 12, tzinfo=UTC)
        kept(1, first)
        self.assertEqual(moment(kept(2, first + timedelta(days=1))["security_since"]), first)
        self.assertIsNone(kept(0, first + timedelta(days=2)).get("security_since"))

    def test_a_record_short_of_a_field_is_left_out_never_read_as_zero(self):
        run = self.claimed(self.run_of(APP))
        short = {name: value for name, value in HEALTH.items() if name != "security_upgrades"}

        self.report(run, {"readings": {APP: {"host.health": [short]}}})

        run.refresh_from_db()
        self.assertEqual(run.state, OperationRequest.State.SUCCEEDED)
        self.assertFalse(ProviderInventory.objects.filter(kind="host.health").exists())
