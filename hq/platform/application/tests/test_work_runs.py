"""HQ's jobs and its automation runs are one list: filtered, ordered and paged
in the database, each row said in the words and tones a job is. Every
procedure here is a synthetic ``example.*`` one."""

import json
from datetime import UTC, datetime, timedelta
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from pydantic import MISSING

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.inventory_testing import nothing_asked, rows_swept
from hq.platform.core.models import UpstreamReading
from hq.platform.core.testing import AGENT, declare
from hq.platform.mcp.tasks import state as task_state

from .. import cadence
from ..action_links import Press, offer
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..controller_page import controller_page
from ..inventory import keep_stated
from ..inventory_testing import store
from ..moments import moment
from ..pages import PageAction
from ..resource_operations import end
from ..resources import list_resource
from ..run_evidence import RunEvidence
from ..run_outcome import PREVIEW_BYTES, Ending, ended_as
from ..run_reads import get_run
from ..security import Principal, cli_principal, operator_capabilities
from ..work_runs import (
    NEWEST,
    hydrated,
    runs_on,
    standing,
    work,
)
from .procedures import APP, RESTART, RESTART_RUN, Supply, approved_run, manifest, run_payload

LOGS = "example.service_logs"
WORKER = "example-worker"
CLAIMS = (("automation.operation", "run"),)
READER = Principal("example-reader", "test", operator_capabilities())

FILESYSTEM = {"mount": "/", "free_bytes": 1024, "total_bytes": 4096, "read_at": "2026-11-13T12:00:00Z"}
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


class ToldTests(SimpleTestCase):
    """A run's one line: what it did, or what is wrong, never each record."""

    def told(self, kind: str, **machines) -> str:
        return RunEvidence(
            stated=tuple({"host": host, "kind": kind, "records": records} for host, records in machines.items())
        ).told

    def test_a_check_says_healthy_or_what_is_wrong_and_where(self):
        well = {**HEALTH, "units_failed": [], "sources_disabled": []}

        self.assertEqual(self.told("host.health", a=[well], b=[well]), "Healthy")
        wrong = self.told("host.health", a=[well], b=[HEALTH])
        self.assertNotIn("Healthy", wrong)
        for part in ("example-agent.service", "1 package source", "on b"):
            self.assertIn(part, wrong)

    def test_a_release_counts_its_apps_and_names_only_one_that_is_not_well(self):
        def app(name, result="ok", **said):
            where = "healthy, HTTP 200 from http://127.0.0.1:8080/health"
            return {"project": name, "service": name, "result": result, "changed": True, "health": where, **said}

        apps = [app("example-a"), app("example-a", service="example-sidecar"), app("example-b")]

        self.assertEqual(self.told("apps.pull", host=apps), "Released 2 apps on host")
        wrong = self.told("apps.pull", host=[*apps, app("example-c", "failed"), app("example-d", health="unhealthy")])
        self.assertIn("Released 3 apps", wrong)
        self.assertIn("example-c", wrong)
        self.assertIn("example-d is unhealthy", wrong)
        self.assertNotIn("http", wrong)


class WorkRunsTestCase(TestCase):
    def setUp(self):
        self.supply = Supply(self, manifest(), manifest(id=LOGS))
        self.keys = iter(range(1000))

    def run_of(self, *hosts, name=RESTART_RUN, **fields):
        answer = approved_run(
            self, run_payload(*hosts, **fields), principal=AGENT, key=f"example-{next(self.keys)}", name=name
        )
        self.assertTrue(answer["ok"], answer)
        return OperationRequest.objects.get(pk=answer["operation"]["id"])

    def claimed(self, run):
        claim = claim_next_operation(WORKER, capabilities=CLAIMS)["operation"]
        self.assertEqual(claim["id"], str(run.pk))
        run.refresh_from_db()
        return run

    def listed(self):
        return hydrated(work().kept().order_by(*NEWEST))

    def read(self, **query):
        """What the list read answers for ``query``, newest first."""

        asked = {"sort": "-created_at", "limit": 100, **query}
        return list_resource("work", asked, principal=READER, fields=["*"])["items"]


class OrderTests(WorkRunsTestCase):
    def ago(self, record, hours):
        type(record).objects.filter(pk=record.pk).update(created_at=timezone.now() - timedelta(hours=hours))
        return record

    def test_a_run_keeps_the_title_its_playbook_had_when_asked_and_is_found_by_it(self):
        titles = "hq.platform.application.automation_adoption.playbook_titles"
        with mock.patch(titles, return_value={RESTART: "Restart a service"}):
            restarted = self.run_of(APP)
        # Renamed since, or no longer adopted, it is still the run that was asked.
        with mock.patch(titles, return_value={RESTART: "Example renamed"}):
            (row,) = self.listed()
            (found,) = self.read(query="restart a serv")
            (machine_row,) = runs_on(APP)
        self.assertEqual((row.id, row.title, found["id"]), (str(restarted.pk), "Restart a service", str(restarted.pk)))
        self.assertEqual(machine_row.title, "Restart a service")

    def test_a_run_of_some_parts_of_its_playbook_is_titled_by_them_and_not_as_the_whole(self):
        """A setup that played one machine's firewall alone read as one of everything."""

        recap = {"host": APP, "ok": 1, "changed": 0, "unreachable": 0, "failed": 0}
        said = {
            None: "",
            ("Firewall",): ": Firewall",
            ("Firewall", "Alarm"): ": Firewall and Alarm",
            ("Firewall", "Alarm", "Logs"): ": 3 parts",
            (): ": No part",
        }
        for plays, words in said.items():
            with self.subTest(plays=plays):
                run = self.run_of(APP)
                asked = run.title
                recaps = [recap if plays is None else recap | {"plays": [*plays]}]
                end(run, run.State.SUCCEEDED, {"stated": {"readings": {APP: {"host.recap": recaps}}}})
                run.refresh_from_db()
                self.assertEqual(run.title, asked + words)


class AbsentWorkerTests(WorkRunsTestCase):
    def test_a_run_no_worker_is_there_to_take_waits_to_its_agents_task_and_to_its_own_read(self):
        run = self.run_of(APP)
        UpstreamReading.objects.filter(key__startswith="automation.").delete()

        task, answer = task_state(str(run.pk), AGENT)
        stands = standing(run)

        self.assertEqual(get_run(str(run.pk))["state_label"], "Not started")
        self.assertEqual((stands.live, stands.label), (True, "Not started"))
        self.assertEqual((task["status"], answer), ("working", None))


class KindFilterTests(WorkRunsTestCase):
    def test_kinds_called_alike_are_offered_once_and_filter_together(self):
        """The Run filter offers each title once, and choosing it keeps the
        work of every kind called so: a job and the work it files, to a reader."""

        from hq.domains.jobs.models import Job

        from ..work_runs import work_kinds

        files, filed = (
            Job.objects.create(kind=kind, label="Example work", state=Job.State.SUCCEEDED)
            for kind in ("example.files", "example.filed")
        )
        other = Job.objects.create(kind="example.other", label="Other work", state=Job.State.SUCCEEDED)

        offered = [found for found in work_kinds() if found.title == "Example work"]
        (entry,) = offered
        kept = {item["id"] for item in self.read(kind=entry.kind)}

        self.assertEqual(kept, {str(files.pk), str(filed.pk)})
        self.assertNotIn(str(other.pk), kept)


class StatedTests(WorkRunsTestCase):
    """What a run's playbook stated beside its result (``RunStated``), and what
    it wrote of each machine's changes (``RunPreview``), is kept on the run,
    struck of secrets, only when it keeps to the bridge contract's bounds and
    names only the run's own machines."""

    def report(self, run: OperationRequest, stated=MISSING, **fields) -> None:
        report_operation(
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
        run.refresh_from_db()

    def test_a_report_past_a_bound_or_about_another_machine_is_refused_whole(self):
        parts = {f"host.part{index}": [{"text": "x" * 400} for _ in range(10)] for index in range(20)}
        cases = {
            "a stat the contract does not name": {"stated": {"readings": {}, "extra": {APP: "x"}}},
            "more bytes in all than the bound": {"stated": {"readings": {APP: parts}}},
            "a reading of another machine": {
                "stated": {"readings": {"elsewhere.example.com": {"host.filesystem": [FILESYSTEM]}}}
            },
            "a preview of another machine": {"preview": {APP: "mine", "elsewhere.example.com": "theirs"}},
            "a preview past its bytes": {"preview": {APP: "\u00e9" * (PREVIEW_BYTES // 2 + 1)}},
        }
        run = self.claimed(self.run_of(APP))
        for case, fields in cases.items():
            with self.subTest(case):
                with self.assertRaises(ValueError):
                    self.report(run, **fields)
                run.refresh_from_db()
                self.assertEqual((run.state, run.result), (OperationRequest.State.CLAIMED, {}))

    def test_a_machine_s_preview_is_kept_whole_but_for_its_secrets(self):
        lines = [f"TASK [Example {n}] ***" if n % 3 == 0 else f"  + line {n}" for n in range(600)]
        lines += ["x" * 800, "token tskey-auth-exampleexample0123456789"]
        run = self.claimed(self.run_of(APP))

        self.report(run, preview={APP: "\n".join(lines) + "\n"})

        (read,) = get_run(str(run.pk))["preview"]
        self.assertEqual((read["host"], read["lines"][:-1]), (APP, lines[:-1]))
        self.assertNotIn("tskey-auth", read["lines"][-1])

    def test_a_reading_a_run_reads_is_kept_by_its_machine_and_any_other_stays_on_the_run(self):
        # One short of a field is left out, never read as zero.
        short = {name: value for name, value in HEALTH.items() if name != "security_upgrades"}
        misfit = self.claimed(self.run_of(APP))
        self.report(misfit, {"readings": {APP: {"host.health": [short]}}})
        self.assertFalse(ProviderInventory.objects.filter(kind="host.health").exists())
        self.assertIn("1 reading it stated", misfit.result["left_out"])

        run = self.claimed(self.run_of(APP))
        self.report(run, {"readings": {APP: {"host.health": [HEALTH], "host.filesystem": [FILESYSTEM]}}})

        (record,) = ProviderInventory.objects.get(kind="host.health").records
        self.assertEqual((record["machine"], record["units_failed"]), (APP, HEALTH["units_failed"]))
        self.assertFalse(ProviderInventory.objects.filter(kind="host.filesystem").exists())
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


class ControllerWaitingTests(TestCase):
    def test_the_controllers_page_lists_the_work_and_reads_waiting_for_it_and_none_finished_or_the_workers(self):
        resource = declare("example-dns", "adguard.rewrite")
        asked = {
            "resource": resource,
            "action": "reconcile",
            "requested_actor": "someone",
            "requested_interface": "web",
        }
        OperationRequest.objects.create(**asked, idempotency_key="waiting")
        # HQ's playbook worker takes a run, never the controller.
        OperationRequest.objects.create(**{**asked, "action": "run"}, idempotency_key="worker")
        OperationRequest.objects.create(
            **asked,
            idempotency_key="finished",
            state=OperationRequest.State.SUCCEEDED,
            completed_at=timezone.now(),
        )
        store("adguard.rewrite", {"domain": "a.example.com", "answer": "192.0.2.10"})
        nothing_asked()
        cadence.ask(reads=("adguard.rewrite",))

        page = controller_page()

        self.assertEqual(
            [(work.record.identity, work.word.label) for work in page.waiting],
            [("example-dns", "Queued")],
        )
        # No controller reports to this HQ, so the read asked of it waits for nothing.
        self.assertEqual(
            [(read.reads.kind, standing.state) for read, standing in page.reads], [("adguard.rewrite", "failed")]
        )


class PressStandingTests(TestCase):
    def test_a_press_says_how_its_operation_ended_and_is_followed_until_the_reading_after_it_is_in(self):
        key, kind = "example-app-container", "portainer.container"
        spec = {"connection_ref": "example-portainer", "host": "example-01", "name": "app"}
        resource = declare(key, kind, spec)
        # A controller reports to this HQ, so a reading asked for is coming.
        cadence.note_controller()
        nothing_asked()

        def standing():
            link = offer(Press("infrastructure.resource.start", key, name="start"), cli_principal())
            press = PageAction.of(link).asked
            return press.standing.state, press.standing.note, press.following

        self.assertEqual(standing(), ("idle", "", False))
        now, state = timezone.now(), OperationRequest.State
        for ended, said, stands in (
            (state.FAILED, "Docker refused to start app: port 8080 is in use.", ("failed", False)),
            (state.SUCCEEDED, "app is running.", ("done", True)),
        ):
            with self.subTest(ended):
                OperationRequest.objects.create(
                    resource=resource,
                    action=OperationRequest.Action.START,
                    state=ended,
                    requested_actor="example-person",
                    requested_interface="web",
                    idempotency_key=f"example-{ended}",
                    claimed_by="example-controller",
                    claimed_at=now,
                    completed_at=now,
                    result={"message": said},
                )
                # As its report asks.
                cadence.ask(reads=(kind,))
                self.assertEqual(standing(), (stands[0], said, stands[1]))

        rows_swept()
        store(kind)
        self.assertEqual(standing(), ("idle", "", False))
