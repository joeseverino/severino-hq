"""A browser gate runs under Django's parallel workers: a failure there is reported, not lost, a failed
subtest's page is shot as it fails, under the name of its page, width and rule, and a finding reaches
the parent, which fails once for each defect however many places found it and lists each report,
failing nothing."""

import io
import os
import pickle
import re
import tempfile
import threading
from contextlib import redirect_stdout
from unittest import mock

from django.test import SimpleTestCase

from hq.platform.core import verdicts
from hq.platform.core.run_report import CompositionRemoteResult, CompositionTextResult
from hq.platform.core.stylesheets import SHEETS
from hq.platform.core.tests import shards
from hq.platform.core.tests.browser.serving import static_file
from tools.browser.gate import BrowserGate
from tools.browser.probes import axe, settle
from tools.browser.survey import palette_probes
from tools.browser.watched import failure_name


class Probe(BrowserGate):
    """A gate holding what a real one holds, a browser no pickle can carry.
    Each shot is recorded by name with what the page held when it was taken.

    Its parts are not named test_, so discovery runs none of them on its own.
    """

    def start(self, **options):
        # BrowserGate.setUp runs as it is, cleanups and all, with this in
        # place of the browser it starts.
        self.page = threading.Lock()
        self.on = None
        self.shots = []

    def shoot(self, name):
        self.shots.append((name, self.on))

    def fails(self):
        for page, width in (("example/one", 402), ("example/two", 402), ("example/two", 820)):
            self.on = page
            with self.subTest(rule="overflow", page=page, width=width):
                if page == "example/one":
                    self.fail("on purpose")
                self.fail(f'{{"unseen columns": ["table.data-table +{width // 10}px"]}}')
        self.on = "example/last"


class ParallelBrowserGateTests(SimpleTestCase):
    def test_a_failure_reaches_the_parent_shot_on_its_page_and_a_defect_fails_once_at_every_place(self):
        probe = Probe("fails")
        result = CompositionRemoteResult()
        probe.run(result)

        # What the worker sends the parent once the test has finished.
        sent = pickle.loads(pickle.dumps(result.events))
        ((_, _, subtest, (kind, error, _)),) = [event for event in sent if event[0] == "addSubTest"]
        # The failure as the subtest raised it, under the test that ran it.
        self.assertEqual((kind, str(error)), (AssertionError, "on purpose"))
        self.assertTrue(subtest.id().startswith(probe.id()))
        self.assertNotIn("addError", [event[0] for event in sent])
        # A defect is shot where it is first found, never again at another width.
        shots = [
            (failure_name({"page": on, "width": 402, "rule": "overflow"}), on) for on in ("example/one", "example/two")
        ]
        self.assertEqual(probe.shots, shots)
        parent = CompositionTextResult(io.StringIO(), descriptions=False, verbosity=0)
        # Buffered, as the runner's result is, and stopped once no test's output is buffered.
        parent.buffer = True
        for event in (event for event in sent if event[0] == "addFindings"):
            parent.addFindings(probe, *event[2:])
        with redirect_stdout(io.TextIOWrapper(io.BytesIO())):
            parent.stopTestRun()
        ((_, defect),) = parent.failures
        for said in ("data_table", "example/two at 402px", "example/two at 820px"):
            self.assertIn(said, defect)

        # A split run's verdict over every share's findings fails on the defect, and over none passes.
        found = [finding for event in sent if event[0] == "addFindings" for finding in event[2]]
        for kept, fails in ((found, 1), ([], 0)):
            with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as said:
                with mock.patch.dict(os.environ, {verdicts.FOLDER: folder}):
                    share = CompositionTextResult(io.StringIO(), descriptions=False, verbosity=0)
                    share.addFindings(probe, kept)
                    share.stopTestRun()
                self.assertEqual(verdicts.main([folder]), fails)
            self.assertEqual("rule unseen columns" in said.getvalue(), bool(fails))


class SpreadWalk(BrowserGate):
    spread = True

    @shards.sweep
    def reads(self):
        return self.mine(range(23))


class SpreadSweepTests(SimpleTestCase):
    def test_a_walk_dealt_across_workers_and_jobs_reads_each_page_once_under_its_own_name(self):
        walk = SpreadWalk("reads")
        read = []
        for share in ("1/2", "2/2"):
            with mock.patch.dict(os.environ, {shards.VARIABLE: share}):
                # As a worker started afresh is handed it.
                dealt = [pickle.loads(pickle.dumps(part)) for part in shards.parts(walk, 3)]
                # Django gives a worker a class, so parts of one class would share a core.
                self.assertEqual(len({type(part) for part in dealt}), 3)
                self.assertEqual({part.id() for part in dealt}, {walk.id()})
                read += [page for part in dealt for page in part.reads()]
        self.assertCountEqual(read, range(23))


class SettledReadTests(SimpleTestCase):
    """A page is read as a reader ends up seeing it, so one read twice says one thing."""

    def test_every_palette_check_finishes_the_pages_transitions_first(self):
        first = f"async (arg) => {{ ({settle.FINISH_TRANSITIONS})(); return "
        axe.axe_probe.cache_clear()
        self.addCleanup(axe.axe_probe.cache_clear)
        with mock.patch.object(axe, "axe_core", return_value=""):
            sources = {check: source for check, (source, _arg) in palette_probes().items()}
            sources["axe"] = axe.rules_read()[0]
        self.assertIn("contrast", sources)
        self.assertEqual(sorted(check for check, source in sources.items() if not source.startswith(first)), [])

    def test_every_face_the_gate_serves_waits_for_its_font(self):
        served = b"\n".join(static_file(sheet)[1] for sheet in SHEETS)
        self.assertIn(b"@font-face", served)
        self.assertEqual(re.findall(rb"font-display:\s*optional", served), [])
