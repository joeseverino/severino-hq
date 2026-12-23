"""A local Scorecard run passes only when every file-based check scores 10."""

import json
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

from django.test import SimpleTestCase

from tools.pipeline import scorecard_report


def check(name, score=10, details=None):
    """One entry of `scorecard --show-details --format json`'s checks, as v5 writes it."""
    return {
        "details": details,
        "score": score,
        "reason": "reason",
        "name": name,
        "documentation": {"url": "https://example.com/checks.md", "short": "What the check determines."},
    }


class ScorecardReportTests(SimpleTestCase):
    def judge(self, *found) -> int:
        """The verdict on a run that scored every check 10 but those ``found``."""

        names = {each["name"] for each in found}
        checks = [*found, *(check(name) for name in scorecard_report.CHECKS if name not in names)]
        with (
            tempfile.NamedTemporaryFile("w", suffix=".json") as report,
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            report.write(json.dumps({"scorecard": {"version": "v5.6.0"}, "score": 10.0, "checks": checks}))
            report.flush()
            return scorecard_report.main(report.name)

    def test_a_run_passes_only_with_every_check_at_ten_and_no_warning_from_a_strict_one(self):
        warned = ["Info: detected", "Warn: no pull requests merged into dev branch"]
        for passes, *found in (
            (True,),
            (True, check("SAST", 10, warned)),
            *((False, check(name, 10, warned)) for name in scorecard_report.STRICT),
            (False, check("Security-Policy", 3)),
            (False, check("Security-Policy", 3, ["Info: found something"])),
            # One that could not run.
            (False, check("Packaging", -1)),
        ):
            with self.subTest(found=found):
                self.assertEqual(self.judge(*found) == 0, passes)

    def test_a_check_the_run_did_not_report_fails(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as report, redirect_stdout(StringIO()):
            report.write(json.dumps({"checks": [check(name) for name in scorecard_report.CHECKS[1:]]}))
            report.flush()
            self.assertEqual(scorecard_report.main(report.name), 1)
