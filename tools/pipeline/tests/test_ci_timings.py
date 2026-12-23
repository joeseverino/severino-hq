"""audit:ci-timings hands gh nothing but run ids, so its unquoted list cannot reach gh as a flag."""

import io
from unittest import mock

from django.test import SimpleTestCase

from tools.pipeline import ci_timings


class RunWordTests(SimpleTestCase):
    def test_a_word_that_is_not_a_run_id_is_refused_before_gh_runs(self):
        for words in (["--web"], ["123", "-R"], ["12a"], ["١٢"], []):
            with (
                self.subTest(words=words),
                mock.patch.object(ci_timings.subprocess, "run") as run,
                mock.patch("sys.stderr", io.StringIO()) as said,
            ):
                self.assertEqual(ci_timings.main(words), 2)
                run.assert_not_called()
                self.assertIn("ci_timings", said.getvalue())


class LogTests(SimpleTestCase):
    def test_a_test_jobs_line_on_its_machine_is_read_from_its_colored_log(self):
        log = (
            "2026-12-11T18:25:33.7549912Z \x1b[34m[test]\x1b[0m \x1b[34m\x1b[1m[test:suite]\x1b[0m Slowest test classes:\n"
            "2026-12-11T18:25:33.7551000Z \x1b[34m[test]\x1b[0m \x1b[34m\x1b[1m[test:suite]\x1b[0m"
            " Machine: AMD EPYC 7763 64-Core Processor x4; steal 3.1% of CPU time over the run\x1b[0m\n"
        )
        self.assertEqual(
            ci_timings.said(log),
            ["test:suite  Machine: AMD EPYC 7763 64-Core Processor x4; steal 3.1% of CPU time over the run"],
        )
