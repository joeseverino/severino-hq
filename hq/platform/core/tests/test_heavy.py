"""A heavy test stops a run outside CI before it begins, however the loader came by it."""

import io
import os
import unittest
from contextlib import redirect_stderr
from types import ModuleType
from unittest import mock

from django.test import SimpleTestCase, tag

from hq.platform.core import heavy
from hq.platform.core.test_runner import stop_a_heavy_run
from hq.platform.core.tests.shards import sweep


class HeavyRunTests(SimpleTestCase):
    def loaded(self, *walks):
        """What the loader makes of a module of one light test that imports ``walks``."""

        module = ModuleType("example_tests")
        for kind in (type("LightTests", (unittest.TestCase,), {"test_one": lambda _: None}), *walks):
            setattr(module, kind.__name__, kind)
        return unittest.TestLoader().loadTestsFromModule(module)

    def stops(self, suite, **environ) -> bool:
        outside = {name: value for name, value in os.environ.items() if name not in {"CI", heavy.ASKED, "HQ_SHARD"}}
        said = io.StringIO()
        with mock.patch.dict(os.environ, outside | environ, clear=True), redirect_stderr(said):
            try:
                stop_a_heavy_run(suite)
            except SystemExit as stopped:
                self.assertEqual(stopped.code, 2)
                self.assertEqual(said.getvalue().count("\n"), 1)
                return True
        return False

    def test_a_walk_an_import_loads_stops_the_run_unless_it_is_ci_or_asked_for(self):
        walk = tag(heavy.TAG)(type("WalkTests", (unittest.TestCase,), {"test_all": lambda _: None}))
        self.assertFalse(self.stops(self.loaded()))
        self.assertTrue(self.stops(self.loaded(walk)))
        self.assertFalse(self.stops(self.loaded(walk), CI="true"))
        self.assertFalse(self.stops(self.loaded(walk), **{heavy.ASKED: "1"}))

    def test_a_sweep_stops_whole_and_runs_in_one_share(self):
        swept = type("SweepTests", (unittest.TestCase,), {"test_pages": sweep(lambda _: None)})
        self.assertTrue(self.stops(self.loaded(swept)))
        self.assertFalse(self.stops(self.loaded(swept), HQ_SHARD="1/4"))
