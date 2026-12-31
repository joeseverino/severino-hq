"""A pass of the worker runs only what its claim binds it to, holds the run's
lease while it runs, stops when HQ or the timeout says so, never runs a run a
crash may have started, and reports a bounded outcome no secret reaches; a
scan it claims reports the catalog it read, and a scan a crash cut short is
read again.

Every pass here runs over the fake bridge and runner (``fakes``): no host,
socket or credential. Whatever it sends is held to the bridge contract
(``PassTestCase.work``), so no test says a bound or a shape again.
"""

import copy
import json
import shlex
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hq_runner.ansible import arguments
from hq_runner.claim import Refused
from hq_runner.events import STATED_BYTES
from hq_runner.journal import Journal
from hq_runner.preview import PREVIEW_BYTES, handed
from hq_runner.worker import RENEW_EVERY_SECONDS, work_once

from . import fakes
from .test_contract import departures

PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
    "-----END OPENSSH PRIVATE KEY-----"
)
TOKEN = "ghs_example0123456789token"


def crash():
    raise SystemExit("the worker stopped")


class PassTestCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.journal = Journal(Path(scratch.name) / "journal.json")
        self.clock = fakes.Clock()

    def work(self, bridge: fakes.Bridge, runner: Any, scan=fakes.scanned, secrets=(), reach=fakes.reach, profile=""):
        """One pass, everything it sent held to the bridge contract."""

        outcome = work_once(
            bridge,
            controller_id=fakes.WORKER,
            # The profile whose logins the worker is lent.
            profile=profile or fakes.PRIVILEGE,
            installed=fakes.installed,
            reach=reach,
            journal=self.journal,
            runner=runner,
            scan=scan,
            clock=self.clock,
            secrets=secrets,
        )
        for schema, sent in (("ControllerReport", bridge.reports), ("RunProgress", bridge.progress)):
            for said in sent:
                self.assertEqual(departures(schema, said), [])
        return outcome

    def played(self, *events, claim=None, **runner) -> tuple[dict, list[dict]]:
        """What a run whose events are ``events`` reports, and its tasks as HQ last held them."""

        bridge = fakes.Bridge(claim or fakes.pending())
        self.work(bridge, fakes.Runner(events, **runner))
        (report,) = bridge.reports
        return report, bridge.events

    def tick(self) -> None:
        self.clock.now += RENEW_EVERY_SECONDS


class RunTests(PassTestCase):
    def test_a_run_is_the_installed_procedure_on_the_claimed_hosts_with_its_parameters(self):
        for check in (True, False):
            claim = fakes.pending(parameters={"service": "db"}, timeout=30)
            claim["input"]["check"] = check
            bridge, runner = fakes.Bridge(claim), fakes.Runner(fakes.WELL)

            with self.subTest(check=check), tempfile.TemporaryDirectory() as private:
                self.assertEqual(self.work(bridge, runner).operation, fakes.OPERATION)

                (run,) = runner.runs
                self.assertEqual(run.procedure, fakes.PROCEDURES[fakes.PROCEDURE])
                self.assertEqual((run.hosts, run.parameters), ((fakes.APP,), {"service": "db"}))
                self.assertEqual(run.timeout_seconds, 30)
                self.assertIs("--check" in shlex.split(arguments(run, Path(private))["cmdline"]), check)
                (report,) = bridge.reports
                self.assertEqual((report["success"], report["observed_generation"]), (True, 2))
                self.assertIsNone(self.journal.read())

    def test_a_worker_claims_its_own_profiles_runs_and_only_the_read_one_scans(self):
        for profile, scans in ((fakes.PRIVILEGE, False), ("read", True)):
            bridge = fakes.Bridge()
            self.assertIsNone(self.work(bridge, fakes.Runner(), profile=profile))
            ((_claim, asked),) = bridge.calls
            self.assertEqual((asked["profile"], bridge.reports), (profile, []))
            self.assertIn("automation.operation:run", asked["capabilities"])
            self.assertIs("automation.source:scan" in asked["capabilities"], scans)

    def test_a_claim_that_does_not_bind_a_run_is_refused_before_it_runs(self):
        """What a procedure may do on a host is what its reviewed record says,
        so a claim short of one, or beside one, plays nothing."""

        def changed(change: Callable[[dict, dict], object], **asked) -> dict:
            claim = fakes.pending(**asked)
            change(claim["input"], claim["resource"]["spec"])
            return claim

        without_input = fakes.pending()
        del without_input["input"]
        for case, claim, said in (
            ("another revision than installed", fakes.pending(revision=fakes.OTHER_REVISION), "reviewed at"),
            ("no input", without_input, "no run input"),
            (
                "a procedure not installed",
                changed(
                    lambda run, spec: (run.update(operation="example.other"), spec.update(operation="example.other"))
                ),
                "example.other",
            ),
            (
                "another procedure than its record",
                changed(lambda run, _: run.update(operation="example.other")),
                "another procedure",
            ),
            ("no machine", changed(lambda run, _: run.update(hosts=[])), "no machine"),
            ("a check spelled as a word", changed(lambda run, _: run.update(check="true")), "check"),
            ("a check spelled as a number", changed(lambda run, _: run.update(check=1)), "check"),
            ("a check left null", changed(lambda run, _: run.update(check=None)), "check"),
            ("a read naming a privilege", fakes.pending(effect="read"), "privilege"),
            (
                "a machine the read login does not reach",
                fakes.pending(effect="read", privilege=""),
                "as the read profile",
            ),
            (
                "a machine its tasks are delegated to",
                changed(lambda _, spec: spec.update(delegates_to=["db.example.com"])),
                "db.example.com",
            ),
        ):
            with self.subTest(case):
                bridge, runner = fakes.Bridge(claim), fakes.Runner(fakes.RECORDED)
                self.work(bridge, runner)
                (report,) = bridge.reports
                self.assertEqual((runner.runs, bridge.progress, report["success"]), ([], [], False))
                self.assertEqual(report["outcome"]["ending"], "refused")
                self.assertIn(said, report["outcome"]["message"])

    def test_a_run_goes_through_its_privileges_login_and_one_naming_none_never_escalates(self):
        for asked, login, escalates in (
            ({}, fakes.PRIVILEGE, True),
            ({"effect": "read", "privilege": ""}, "read", False),
            ({"effect": "infrastructure_change", "privilege": ""}, "read", False),
        ):
            looked: list[tuple[str, str]] = []

            def reach(host: str, profile: str, looked=looked):
                looked.append((host, profile))
                return fakes.reach(host, fakes.PRIVILEGE)

            with self.subTest(**asked):
                runner = fakes.Runner()
                self.work(fakes.Bridge(fakes.pending(**asked)), runner, reach=reach)
                (run,) = runner.runs
                self.assertEqual((looked, run.escalates), ([(fakes.APP, login)], escalates))


class EventTests(PassTestCase):
    def test_each_task_reaches_hq_as_it_starts_and_as_it_ends_while_the_run_runs(self):
        bridge = fakes.Bridge(fakes.pending())
        heard: list[list[tuple[str, str]]] = []

        def hears():
            heard.append([(e["task"], e["outcome"]) for e in bridge.events])

        self.work(bridge, fakes.Runner(fakes.WELL, between=hears))

        # What HQ held as each event after the first arrived, which the worker's
        # renewal on ansible-runner's ask after the one before it sent.
        said = {f"{each['event']}:{each.get('event_data', {}).get('task')}": at for at, each in enumerate(fakes.WELL)}
        self.assertEqual(heard[said["runner_on_ok:Say hello"]], [("Say hello", "started")])
        self.assertEqual(heard[said["playbook_on_task_start:Touch a file"]], [("Say hello", "ok")])
        self.assertEqual(heard[said["runner_on_ok:Touch a file"]], [("Say hello", "ok"), ("Touch a file", "started")])
        self.assertEqual(
            [(e["host"], e["task"], e["outcome"]) for e in bridge.events],
            [
                (fakes.APP, "Say hello", "ok"),
                (fakes.APP, "Touch a file", "changed"),
                (fakes.APP, "Hidden", "ok"),
                (fakes.APP, "Skip me", "skipped"),
            ],
        )

    def test_a_task_that_polls_a_unit_says_the_unit_s_line_and_no_other_output_of_a_poll(self):
        def told(*events) -> list[tuple[str, str]]:
            bridge = fakes.Bridge(fakes.pending())
            self.work(bridge, fakes.Runner(events))
            self.assertNotIn(fakes.RETRY["event_data"]["res"]["stdout"], json.dumps([bridge.reports, bridge.progress]))
            return [(e["outcome"], e["message"]) for sent in bridge.progress for e in sent.get("events", ())]

        start, first, second, end = fakes.UNIT_POLLED
        dropped = copy.deepcopy(second)
        dropped["event_data"]["res"]["status"]["StatusText"] = ""
        lines = [each["event_data"]["res"]["status"]["StatusText"] for each in (first, second)]
        self.assertEqual(
            # The same line read twice, and none once systemd dropped the unit, are nothing to tell.
            told(start, first, first, second, dropped, end),
            [("started", ""), *(("started", line) for line in lines), ("ok", "")],
        )

        for each in (elsewhere := copy.deepcopy([first, end])):
            each["event_data"]["res"]["_ansible_delegated_vars"] = {"ansible_delegated_host": fakes.APP}
        self.assertEqual(told(start, *elsewhere)[-1], ("ok", ""))

        begun, ended = ({**fakes.RETRY, "event": event} for event in ("runner_on_start", "runner_on_ok"))
        begun["event_data"] = {key: said for key, said in begun["event_data"].items() if key != "res"}
        self.assertEqual(told(begun, fakes.RETRY, ended), [("started", ""), ("ok", "")])

    def test_what_a_task_said_is_kept_apart_from_its_warnings_its_data_and_what_it_hid(self):
        _, (warned,) = self.played(fakes.WARNED)
        self.assertEqual(warned["outcome"], "ok")
        self.assertIn("Not all paths examined", warned["message"])
        self.assertIn("Skipped '/srv/example/closed/inner' path", *warned["warnings"])

        _, data = self.played(*fakes.SAID_DATA)
        self.assertEqual(
            [(json.loads(each["data"]), each["message"]) for each in data],
            [(event["event_data"]["res"]["msg"], "") for event in fakes.SAID_DATA],
        )

        _, (hidden,) = self.played(fakes.recorded("Hidden", "runner_on_ok"))
        self.assertIn("no_log", hidden["message"])

    def test_ansibles_own_check_of_a_roles_arguments_is_reported_only_when_it_fails(self):
        passed, task, failed = (event["event_data"]["task"] for event in fakes.CHECKED)
        _, events = self.played(*fakes.CHECKED, status="failed")
        self.assertEqual(passed, failed)
        self.assertEqual([(e["task"], e["outcome"]) for e in events], [(task, "ok"), (failed, "failed")])

    def test_a_run_past_the_most_tasks_a_report_lists_still_lists_what_failed(self):
        long = fakes.recorded("Say hello", "runner_on_ok")
        long["event_data"]["res"]["msg"] = long["event_data"]["task"] = "x" * 5000
        report, events = self.played(*[long] * 250, fakes.recorded("Fail", "runner_on_failed"), status="failed")
        self.assertIn("are not listed", report["message"])
        self.assertEqual(events[-1]["outcome"], "failed")


class EndingTests(PassTestCase):
    def test_a_run_says_how_it_ended_and_on_what(self):
        # A delegated task's result as ansible-core 2.22 records it, under the
        # play's host, naming the machine delegated to.
        delegated = fakes.recorded("Fail", "runner_on_failed")
        delegated["event_data"]["res"]["_ansible_delegated_vars"] = {
            "ansible_delegated_host": "delegate.example.com",
            "ansible_connection": "ssh",
        }
        unparsed, absent = fakes.STOPPED["broken_role"], fakes.STOPPED["missing_collection"]
        for case, events, status, outcome, last in (
            ("a failed task", fakes.RECORDED, "failed", ("task_failed", "Fail", fakes.APP), "failed"),
            ("a delegated one", [delegated], "failed", ("task_failed", "Fail", "delegate.example.com"), "failed"),
            # An error line never replaces it.
            (
                "a failed task and an error",
                [*unparsed, *fakes.RECORDED],
                "failed",
                ("task_failed", "Fail", fakes.APP),
                "failed",
            ),
            ("a machine not reached", [fakes.UNREACHED], "failed", ("unreachable", None, fakes.APP), "unreachable"),
            ("a login's key refused", [fakes.KEY_REFUSED], "failed", ("key_refused", None, fakes.APP), "refused"),
            ("its timeout", fakes.OUTCOMES[:2], "timeout", ("timed_out", None, None), "changed"),
            ("stopped before its first task", unparsed, "failed", ("errored", None, None), None),
            ("a module it lacks", absent, "failed", ("errored", None, None), None),
        ):
            with self.subTest(case):
                report, held = self.played(*events, status=status)
                self.assertFalse(report["success"])
                ending, task, host = outcome
                said = report["outcome"]
                self.assertEqual(said["ending"], ending)
                if task or host:
                    self.assertEqual((task or said["task"], said["host"]), (said["task"], host))
                self.assertEqual(held[-1]["outcome"] if held else None, last)
                self.assertNotIn("started", [each["outcome"] for each in held])
                # A delegated task's names the machine it ran for beside the one it acted on.
                ran_for = [each["ran_for"] for each in held if "ran_for" in each]
                self.assertEqual(ran_for, [fakes.APP] if events == [delegated] else [])

    def test_a_run_ansible_stopped_says_its_error_and_where_in_the_project(self):
        elsewhere = copy.deepcopy(fakes.STOPPED["missing_collection"])
        for event in elsewhere:
            event["stdout"] = event["stdout"].replace("/srv/example/project", "/srv/example/elsewhere")
        for events, said, where in (
            (fakes.STOPPED["broken_role"], "YAML parsing failed", "roles/broken/tasks/main.yml:4:1"),
            (
                fakes.STOPPED["missing_collection"],
                "example.absent.compose_restart",
                "playbooks/missing_collection.yml:7:7",
            ),
            # A place outside the project is never said.
            (elsewhere, "example.absent.compose_restart", ""),
        ):
            with self.subTest(said=said, where=where):
                message = self.played(*events, status="failed")[0]["outcome"]["message"]
                self.assertIn(said, message)
                self.assertIn(where, message)
                for never in ("/srv/example", "\x1b", "[ERROR]"):
                    self.assertNotIn(never, message)

    def test_a_long_run_renews_its_lease_each_interval_and_stops_when_hq_says_so(self):
        # Events that begin no task on a machine, so only time asks for a renewal.
        quiet = [event for event in fakes.RECORDED if event["event"] == "playbook_on_task_start"][:4]
        bridge = fakes.Bridge(fakes.pending())
        self.work(bridge, fakes.Runner(quiet, between=self.tick))
        self.assertEqual([action for action, _ in bridge.calls].count("renew"), len(quiet))
        # Ansible ends well a playbook whose plays match none of the run's machines.
        self.assertFalse(bridge.reports[0]["success"])
        self.assertIn(fakes.APP, bridge.reports[0]["outcome"]["message"])

        for reason, ending in (("Held", "paused"), ("Cancelled", "cancelled")):
            stop = {"ok": True, "continue": False, "reason": reason, "lease_expires_at": None}
            bridge = fakes.Bridge(fakes.pending(), renewals=[stop])
            with self.subTest(reason):
                self.work(bridge, fakes.Runner(fakes.OUTCOMES, between=self.tick))
                (report,) = bridge.reports
                self.assertEqual((report["success"], report["outcome"]["ending"]), (False, ending))
                self.assertEqual(len(bridge.events), 1, "nothing plays past the stop")


class StatedTests(PassTestCase):
    """A run's report carries what its playbook stated: its result, and the
    readings and previewed files of the run's own machines, each part whole or
    left out and said."""

    def stating(self, artifact: dict | None = None) -> dict:
        event = copy.deepcopy(fakes.READINGS)
        if artifact is not None:
            event["event_data"]["artifact_data"] = artifact
        return self.played(*fakes.WELL[:-1], event)[0]

    def test_a_stated_result_is_the_runs_message(self):
        by_machine = copy.deepcopy(fakes.STATED)
        by_machine["event_data"]["artifact_data"]["result"] = {"example-b": "Two", "example-a": "One"}
        for event, said in (
            (fakes.STATED, fakes.STATED["event_data"]["artifact_data"]["result"]),
            (by_machine, "example-a: One; example-b: Two"),
        ):
            with self.subTest(said):
                self.assertEqual(self.played(*fakes.WELL[:-1], event)[0]["outcome"]["message"], said)

    def test_readings_are_reported_of_the_runs_own_machine_alone(self):
        recorded = fakes.READINGS["event_data"]["artifact_data"]["readings"]

        report = self.stating()

        self.assertEqual(report["stated"], {"readings": {fakes.APP: recorded[fakes.APP]}})
        self.assertIn("2 parts", report["message"])
        self.assertIn("for a machine it was not run on", report["message"])
        self.assertNotIn("elsewhere.example.com", json.dumps(report))

    def test_a_part_past_a_bound_or_of_no_readings_shape_is_left_out_and_the_rest_reported(self):
        record, long = {"mount": "/"}, "x" * 501
        kept = {"host.reboot": [{"required": True}]}
        bounds, shape = "past the bridge's bounds", "not shaped as a reading"
        for case, kinds, why in (
            ("more records than the bound", {"host.filesystem": [record] * 201}, bounds),
            ("a value too long", {"host.filesystem": [{"mount": long}]}, bounds),
            ("a nested value too long", {"host.filesystem": [{"packages": [long]}]}, bounds),
            ("a member name too long", {"host.filesystem": [{long: 1}]}, bounds),
            ("a kind named too long", {"host." + "x" * 96: [record]}, bounds),
            ("records that are not a list", {"host.filesystem": record}, shape),
            ("a record that is not an object", {"host.filesystem": ["/"]}, shape),
        ):
            with self.subTest(case):
                report = self.stating({"readings": {fakes.APP: {**kinds, **kept}}})
                self.assertEqual(report["stated"], {"readings": {fakes.APP: kept}})
                self.assertIn(why, report["message"])
        kinds = {f"host.part{index}": [{"text": "x" * 400}] * 10 for index in range(20)}
        self.assertGreater(len(json.dumps(kinds)), STATED_BYTES)
        for case, readings, why in (
            ("too much in all", {fakes.APP: kinds}, bounds),
            ("readings not keyed by machine", ["host.filesystem"], shape),
            ("a machine's readings not keyed by kind", {fakes.APP: ["host.filesystem"]}, shape),
        ):
            with self.subTest(case):
                report = self.stating({"readings": readings})
                self.assertNotIn("stated", report)
                self.assertIn(why, report["message"])

    def test_the_file_a_playbook_wrote_of_its_machine_is_reported_whole_or_left_out_and_said(self):
        diff = "".join(f"TASK [Task {n}] ***\n  - before\n  + after\n" for n in range(300)) + "x" * 600 + "\n"
        with tempfile.TemporaryDirectory() as scratch:
            secret, directory = Path(scratch, "secret"), Path(scratch, "preview")
            secret.write_text("not the playbook's", encoding="utf-8")
            directory.mkdir()
            (directory / fakes.APP).symlink_to(secret)
            linked = handed(directory)
        for case, preview, kept, why in (
            ("as written", {fakes.APP: diff.encode()}, diff, ""),
            ("beside another machine's", {fakes.APP: b"mine", "db.example.com": b"theirs"}, "mine", "was not run on"),
            ("past the bound", {fakes.APP: b"x" * (PREVIEW_BYTES + 1)}, None, "past the bridge's bounds"),
            ("a link, never followed", linked, None, "not a regular file"),
        ):
            with self.subTest(case):
                report, _ = self.played(*fakes.WELL, preview=preview)
                self.assertEqual(report.get("preview"), {fakes.APP: kept} if kept else None)
                self.assertIn(why, report["message"])
                self.assertEqual(bool(report["message"]), bool(why))


class RedactionTests(PassTestCase):
    def test_no_secret_a_task_a_reading_or_a_file_holds_leaves_the_worker(self):
        api_key = "example-api-key-0123456789"
        leaky = fakes.recorded("Fail", "runner_on_failed")
        leaky["event_data"]["res"]["msg"] = f"could not log in with {api_key}: {PRIVATE_KEY}"
        hello = fakes.recorded("Say hello", "runner_on_ok")
        hello["event_data"]["res"]["msg"] = {"said": "connected", "password": "correct-horse-battery", "code": 48151623}
        hello["event_data"]["res"]["stdout"] = api_key
        stated = copy.deepcopy(fakes.READINGS)
        note = {"mount": "/", "note": f"password=correct-horse-staple {PRIVATE_KEY}"}
        stated["event_data"]["artifact_data"] = {"readings": {fakes.APP: {"host.filesystem": [note]}}}
        parameters = {
            "service": "web",
            "api_key": api_key,
            "api_token": "example-learned-secret",
            "pin_secret": "48151623",
        }
        bridge = fakes.Bridge(fakes.pending(parameters=parameters))

        preview = {fakes.APP: b"would write example-learned-secret to /etc/example.conf"}
        self.work(bridge, fakes.Runner([hello, leaky, stated], status="failed", preview=preview))

        sent = json.dumps([bridge.reports, bridge.progress])
        for secret in (
            api_key,
            "correct-horse-battery",
            "correct-horse-staple",
            "example-learned-secret",
            "48151623",
            "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ",
            "PRIVATE KEY",
        ):
            self.assertNotIn(secret, sent)
        self.assertIn("would write [redacted] to /etc/example.conf", sent)

    def test_a_tasks_own_name_is_said_whole_and_a_value_a_run_filled_it_with_is_not(self):
        """Ansible writes a role before its task's name, as a value is
        written after its own, and fills in a name that holds a variable."""

        with tempfile.TemporaryDirectory() as scratch:
            source = Path(scratch, "main.yml")
            source.write_text('- name: "Rotate the token: weekly"\n- name: "Set password={{ app_password }}"\n')
            events = []
            for task in (
                "render_secrets : Run the renderer",
                "render_secrets : Rotate the token: weekly",
                "render_secrets : Set password=correct-horse-battery",
                "render_secrets : Pin example-learned-secret",
            ):
                event = fakes.recorded("Say hello", "runner_on_ok")
                event["event_data"] |= {"task": task, "role": "render_secrets", "task_path": f"{source}:1"}
                event["event_data"]["res"] = {"msg": f"{task}, render_secrets : correct-horse-staple"}
                events.append(event)
            bridge = fakes.Bridge(fakes.pending(parameters={"api_token": "example-learned-secret"}))
            preview = (
                "TASK [render_secrets : Run the renderer] ***\n"
                "RUNNING HANDLER [example.secrets.render_secrets : Restart it] ***\n"
                "+password: correct-horse-battery\n+render_secrets : correct-horse-staple\n"
                "TASK [render_secrets : Set password=correct-horse-battery] ***\n"
            )
            self.work(bridge, fakes.Runner(events, status="successful", preview={fakes.APP: preview.encode()}))

        for heading in preview.splitlines()[:2]:
            self.assertIn(heading, json.dumps(bridge.reports))
        said = bridge.progress[-1]["events"]
        self.assertEqual(
            [event["task"] for event in said],
            [
                "render_secrets : Run the renderer",
                "render_secrets : Rotate the token: weekly",
                "render_secrets : Set password=[redacted]",
                "render_secrets : Pin [redacted]",
            ],
        )
        self.assertNotIn("correct-horse", json.dumps([bridge.progress, bridge.reports]))


class RestartTests(PassTestCase):
    def interrupted(self, bridge: fakes.Bridge, runner: fakes.Runner, error: type[BaseException]) -> str:
        """The attempt a pass that ended in ``error`` left in the journal."""

        with self.assertRaises(error):
            self.work(bridge, runner)
        return self.journal.read().attempt

    def test_a_run_a_crash_cut_short_never_runs_again_and_its_outcome_is_unknown(self):
        attempt = self.interrupted(
            fakes.Bridge(fakes.pending()), fakes.Runner(fakes.RECORDED, between=crash), SystemExit
        )
        # The lease is still live, so the retried claim is answered the same run.
        bridge, runner = fakes.Bridge(fakes.pending()), fakes.Runner(fakes.RECORDED)

        self.work(bridge, runner)

        self.assertEqual((bridge.calls[0][1]["attempt"], runner.runs), (attempt, []))
        (report,) = bridge.reports
        self.assertEqual((report["success"], report["outcome"]["ending"]), (False, "unknown"))
        self.assertIsNone(self.journal.read())

    def test_a_claim_whose_answer_was_lost_runs_once_under_the_same_attempt(self):
        def unanswered(*_args, **_kwargs):
            raise ConnectionError("the claim's answer was lost")

        lost = fakes.Bridge(fakes.pending())
        lost.claim = unanswered
        attempt = self.interrupted(lost, fakes.Runner(), ConnectionError)
        bridge, runner = fakes.Bridge(fakes.pending()), fakes.Runner(fakes.WELL)

        self.work(bridge, runner)

        self.assertEqual((bridge.calls[0][1]["attempt"], len(runner.runs)), (attempt, 1))


class ScanTests(PassTestCase):
    CATALOG = {
        "repository": "example/automation",
        "branch": "main",
        "revision": fakes.REVISION,
        "verification": {"verified": True, "reason": "valid", "author": "example-author"},
        "procedures": [],
        "files": [],
        "unpinned": [],
        "reaches": [],
    }

    def scanned(self, scan: Callable[[], dict]) -> dict:
        bridge, runner = fakes.Bridge(fakes.scan_pending(generation=3)), fakes.Runner(fakes.RECORDED)
        self.work(bridge, runner, scan=scan, secrets=(TOKEN,), profile="read")
        self.assertEqual((runner.runs, bridge.progress), ([], []))
        (report,) = bridge.reports
        self.assertEqual(report["observed_generation"], 3)
        self.assertNotIn(TOKEN, json.dumps(report))
        return report

    def test_a_scan_reports_its_catalog_even_after_a_crash_cut_one_short(self):
        with self.assertRaises(SystemExit):
            self.scanned(crash)
        report = self.scanned(lambda: self.CATALOG)
        self.assertEqual((report["success"], report["catalog"]), (True, self.CATALOG))
        self.assertIsNone(self.journal.read())
        # The token stays out of it wherever it stands.
        self.scanned(lambda: {**self.CATALOG, "files": [{"path": f"notes/{TOKEN}.txt", "object": fakes.REVISION}]})

    def test_a_scan_that_cannot_read_its_source_reports_why_and_no_catalog(self):
        def refused():
            raise Refused("FetchFailed", f"git fetch failed: {TOKEN} was refused")

        report = self.scanned(refused)
        self.assertEqual((report["success"], report["conditions"][0]["reason"]), (False, "FetchFailed"))
        self.assertNotIn("catalog", report)
