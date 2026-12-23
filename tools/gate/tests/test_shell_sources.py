"""The shell scripts the gate checks, and what ShellCheck cannot tell of them."""

import io
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from django.test import SimpleTestCase

from tools.gate.shell_sources import main, violations
from tools.gate.tests.base import fixture_git

SH = b"#!/bin/sh\n"


class ShellSourceTests(SimpleTestCase):
    def test_every_script_git_sees_is_listed_and_a_name_shellcheck_cannot_take_is_refused(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def listed(*asked: str) -> tuple[int, set[str]]:
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                return main([*asked] or None, root), set(out.getvalue().splitlines())

        for name, text in {
            ".gitignore": b"ignored\n",
            "-dash script": b"#!/bin/dash -e\n",
            "library": b"# shellcheck shell=sh\n",
            "data": b"\xff\n" + SH,
            "ignored": SH,
        }.items():
            (root / name).write_bytes(text)
        git = fixture_git(root)
        git("init", "-q")
        git("add", "library")
        self.assertEqual(listed(), (0, {"-dash script", "library"}))
        self.assertEqual(listed("library", "data", "gone"), (0, {"library"}))
        (root / "two\nlines").write_bytes(SH)
        self.assertEqual(listed(), (1, {"-dash script", "library"}))
        (root / "two\nlines").unlink()

        workflow = root / ".github" / "workflows" / "ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_bytes(b"jobs:\n  run: gh api repos/o/r/actions/runs/1/jobs\n")
        self.assertEqual(listed()[0], 1)

    def test_a_page_read_alone_and_a_suffixed_mktemp_are_found_where_each_breaks(self):
        lines = [b"gh api /jobs", b"gh api /jobs --paginate", b"mktemp file.XXXX.ext", b"mktemp file.XXXX"]
        for name, expected in (("run", [1, 3]), ("test-check.sh", [3]), ("workflow.yml", [1])):
            with self.subTest(name=name):
                found = violations(Path(name), lines, script=name != "workflow.yml")
                self.assertEqual([line for line, _ in found], expected)
