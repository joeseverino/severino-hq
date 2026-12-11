"""audit:ci-timings hands gh nothing but run ids, so its unquoted list cannot reach gh
as a flag, and check --remote names a CI job that took well past its typical time."""

import io
from datetime import UTC, datetime, timedelta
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


def stamp(seconds: int) -> str:
    return (datetime(2026, 11, 30, 10, tzinfo=UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def listed(name: str, **steps: int) -> dict:
    """A job as GitHub's REST API lists a run's jobs, its steps run back to back."""

    records, at = [], 0
    for step, seconds in steps.items():
        records.append(
            {"name": step, "conclusion": "success", "started_at": stamp(at), "completed_at": stamp(at + seconds)}
        )
        at += seconds
    return {"name": name, "conclusion": "success", "started_at": stamp(0), "completed_at": stamp(at), "steps": records}


def typical(*runs: list[dict]) -> ci_timings.Typical:
    return ci_timings.Typical.of(ci_timings.jobs(run) for run in runs)


class GrowthTests(SimpleTestCase):
    def test_a_job_within_its_spread_or_running_a_step_it_sometimes_skips_is_not_named(self):
        reused = [listed("Build HQ", pull=15), listed("Lint", lint=200)]
        built = [listed("Build HQ", pull=15, compose=600), listed("Lint", lint=200)]
        now = ci_timings.jobs([listed("Build HQ", pull=15, compose=700), listed("Lint", lint=380)])
        for job in now:
            with self.subTest(job=job.name):
                self.assertIsNone(typical(reused, reused, reused, built).grown(job))


class LogTests(SimpleTestCase):
    def test_a_test_jobs_lines_on_its_machine_and_spending_are_read_from_its_colored_log(self):
        log = (
            "2026-12-11T18:25:33.7549912Z \x1b[34m[test]\x1b[0m \x1b[34m\x1b[1m[test:suite]\x1b[0m Slowest test classes:\n"
            "2026-12-11T18:25:33.7551000Z \x1b[34m[test]\x1b[0m \x1b[34m\x1b[1m[test:suite]\x1b[0m"
            " Machine: AMD EPYC 7763 64-Core Processor x4; steal 3.1% of CPU time over the run\n"
            "2026-12-11T18:25:46.7596881Z \x1b[34m[test]\x1b[0m \x1b[34m\x1b[1m[test:suite]\x1b[0m"
            " heavy: 19m44s wall, 55m42s CPU, load average 6.26 6.36 5.25\x1b[0m\n"
        )
        self.assertEqual(
            ci_timings.said(log),
            [
                "test:suite  Machine: AMD EPYC 7763 64-Core Processor x4; steal 3.1% of CPU time over the run",
                "test:suite  heavy: 19m44s wall, 55m42s CPU, load average 6.26 6.36 5.25",
            ],
        )
