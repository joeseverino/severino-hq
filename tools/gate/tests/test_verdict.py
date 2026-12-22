"""What a failed gate tells GitHub: each gate that failed in it, with what failed and the command that reruns it."""

import contextlib
import io
import os
import re
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.gate import verdict
from tools.gate.verdict import FailedTest, Gate, Step

UNPREFIXED = re.compile(r"::error title=([^:,]+)::(.+)")


def read_back(kept: str) -> list[tuple[str, str]]:
    """Each annotation's title and message, as GitHub's runner reads them from a line's start."""

    unescape = (("%3A", ":"), ("%2C", ","), ("%0D", "\r"), ("%0A", "\n"), ("%25", "%"))
    found = []
    for line in kept.splitlines():
        match = UNPREFIXED.fullmatch(line)
        assert match, line
        title, message = match.groups()
        for mark, said in unescape:
            title, message = title.replace(mark, said), message.replace(mark, said)
        found.append((title, message))
    return found


class AnnotationTests(SimpleTestCase):
    def closed(self, *steps: Step, **env: str) -> list[tuple[str, str]] | None:
        """What a gate that closed on ``steps`` kept for GitHub, None when it kept nothing."""

        clean = {name: value for name, value in os.environ.items() if name != verdict.REPORTS}
        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(verdict, "VERDICTS", Path(folder)),
            mock.patch.dict(os.environ, {**clean, "GITHUB_ACTIONS": "true", **env}, clear=True),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            Gate("test").close(list(steps))
            kept = Path(folder, "test.annotations")
            return read_back(kept.read_text()) if kept.exists() else None

    def test_each_failed_gate_is_named_with_what_failed_and_its_rerun(self):
        found = self.closed(
            Step("Python", ok=True, tasks=[]),
            Step(
                "suite",
                ok=False,
                tasks=["test:suite", "lint:ruff"],
                tests=[FailedTest("example.tests.A.test_one", "AssertionError: 100% of it, twice")],
                under={"example.tests.A.test_one": "test:suite"},
                logged={"lint:ruff": ["example.py:1:1 F401", "Found 1 error."]},
            ),
        )
        said = dict(found or [])
        self.assertEqual(set(said), {"lint:ruff", "test:suite"})
        self.assertIn("mise run lint:ruff", said["lint:ruff"])
        self.assertIn("example.py:1:1 F401\nFound 1 error.", said["lint:ruff"])
        self.assertIn("mise run test example.tests.A.test_one", said["test:suite"])
        self.assertIn("AssertionError: 100% of it, twice", said["test:suite"])

    def test_more_gates_than_github_shows_are_counted_and_named(self):
        tasks = [f"lint:example-{number}" for number in range(14)]
        found = self.closed(Step("lint", ok=False, tasks=tasks)) or []
        self.assertEqual(len(found), 10)
        title, rest = found[-1]
        self.assertIn(str(14 - 9), title)
        self.assertEqual({name for name, _ in found[:-1]} | set(rest.split(", ")), set(tasks))

    def test_a_pass_and_a_gate_another_one_reports_keep_none(self):
        self.assertIsNone(self.closed(Step("lint")))
        with tempfile.TemporaryDirectory() as outer:
            self.assertIsNone(self.closed(Step("lint", ok=False, tasks=["lint:x"]), **{verdict.REPORTS: outer}))
