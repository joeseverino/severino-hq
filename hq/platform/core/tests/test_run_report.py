import io
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from hq.platform.core.run_report import Spent, report_class_times


class ClassTimesTests(TestCase):
    def test_every_class_is_ranked_in_the_log_and_the_job_summary_with_the_run_s_cpu_beside_its_wall(self):
        classes = {f"example.tests.test_rank.Example{n:02d}Tests": float(n) for n in range(25)}
        printed = io.StringIO()
        with tempfile.TemporaryDirectory() as folder:
            summary = Path(folder) / "summary"
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
                report_class_times(SimpleNamespace(class_times=classes), printed, Spent.now())
            kept = summary.read_text()
        heading = printed.getvalue().strip().splitlines()[0]
        self.assertRegex(heading, r"\d+\.\ds wall, \d+\.\ds CPU")
        self.assertIn(heading.rstrip(":"), kept)
        for name in classes:
            self.assertIn(name, printed.getvalue())
            self.assertIn(f"`{name}`", kept)
