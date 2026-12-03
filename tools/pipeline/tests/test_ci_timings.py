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
