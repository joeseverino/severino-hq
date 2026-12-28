"""The automation worker's own pass against HQ's own bridge, with HQ away for
part of it: neither side is a fake of the other, so a promise between them is
held as production keeps it."""

import json
import tempfile
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.tests import bridge_client
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.tests.procedures import APP
from hq.platform.application.tests.test_run_lease import LeasedRunTestCase
from hq_runner.bridge import Bridge, BridgeError, BridgeRefused
from hq_runner.connections import Target
from hq_runner.journal import Journal
from hq_runner.tests import fakes
from hq_runner.worker import work_once

# The automation timer's wait between passes (severino-hq-automation.timer).
NEXT_PASS = timedelta(minutes=15)


class HQ(Bridge):
    """The worker's client, answered by HQ's bridge in this process, or by nobody for the calls it is ``away``."""

    def __init__(self) -> None:
        super().__init__("/run/example/bridge.sock")
        # How many calls from now nobody answers, and those nobody did, by action.
        self.away = 0
        self.missed: list[str] = []

    def call(self, action: str, query: Any, payload: Any = None) -> dict[str, Any]:
        if self.away:
            self.away -= 1
            self.missed.append(action)
            raise BridgeError("HQ is not serving the bridge: no socket at its path")
        sent = json.dumps(payload).encode() if payload is not None else b""
        answer = bridge_client.request(f"/{action}", query=dict(query), body=sent, app=bridge_client.worker())
        if answer.status != 200:
            raise (BridgeRefused if answer.status < 500 else AssertionError)(answer.json()["detail"])
        return dict(answer.json())


class InterruptedRunTests(LeasedRunTestCase):
    privilege = fakes.PRIVILEGE

    def setUp(self):
        super().setUp()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.journal = Journal(Path(scratch.name) / "journal.json")
        held = frozen()
        self.clock = held.__enter__()
        self.addCleanup(held.__exit__, None, None, None)
        self.hq = HQ()

    def work(self, between: Callable[[], None] | None = None) -> fakes.Runner:
        """One pass of the worker, ``between`` run after each event of its playbook."""

        runner = fakes.Runner(fakes.WELL, between=between)
        work_once(
            self.hq,
            controller_id=fakes.WORKER,
            profile=self.privilege,
            installed=fakes.installed,
            reach=lambda host, profile: Target(
                "example", host, profile, "192.0.2.10", 22, "example", fakes.SSH_DIR, fakes.SSH_DIR
            ),
            journal=self.journal,
            runner=runner,
            scan=fakes.scanned,
            clock=self.now,
            sleep=lambda seconds: self.clock.shift(timedelta(seconds=seconds)),
        )
        return runner

    def now(self) -> float:
        return self.clock.at.timestamp()

    def ended(self) -> tuple[str, str]:
        operation = self.operation()
        return operation.state, operation.result["outcome"]["ending"]

    def test_a_run_hq_was_there_for_ends_as_its_playbook_did(self):
        self.assertEqual([run.hosts for run in self.work().runs], [(APP,)])
        self.assertEqual(self.ended(), ("succeeded", "succeeded"))

    def test_a_playbook_plays_on_through_a_restart_of_hq(self):
        def restarting():
            # Away for one renewal, seconds into a lease of minutes.
            self.hq.away = int(not self.hq.missed)
            self.clock.shift(timedelta(seconds=5))

        self.work(restarting)

        self.assertEqual(self.hq.missed, ["renew"])
        self.assertEqual(self.ended(), ("succeeded", "succeeded"))

    def test_a_run_that_ended_while_hq_was_away_reads_as_it_ended(self):
        def leaving():
            played.append(True)
            self.hq.away = 1000 * (len(played) == len(fakes.WELL))

        played: list[bool] = []
        with self.assertRaises(BridgeError):
            self.work(leaving)
        self.assertTrue(self.journal.read().report["success"])

        self.hq.away = 0
        self.clock.shift(NEXT_PASS)
        self.work()

        self.assertEqual(self.ended(), ("succeeded", "succeeded"))

    def test_a_run_whose_report_hq_refuses_ends_with_why_and_the_worker_takes_the_next(self):
        def moved():
            asked = {**self.operation().input, "generation": 99}
            OperationRequest.objects.filter(pk=refused).update(input=asked)

        refused, following = self.operation_id, self.asked()

        self.work(moved)
        self.assertEqual([run.operation for run in self.work().runs], [following])

        self.assertEqual(self.ended(), ("cancelled", "unknown"))
        self.assertIn("generation", self.operation().result["outcome"]["message"])
        self.operation_id = following
        self.assertEqual(self.ended(), ("succeeded", "succeeded"))

    def test_a_run_its_worker_went_on_without_ends_at_that_workers_next_claim(self):
        self.ask(capability=["automation.operation:run"], profile=self.privilege, attempt="given-up")
        self.assertEqual(self.operation().state, "claimed")

        self.work()

        self.assertEqual(self.ended(), ("cancelled", "unknown"))
