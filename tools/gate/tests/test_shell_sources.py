"""The shell gate and fast recognize the same scripts and enforce the same contracts."""

import io
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.gate import chain, fast
from tools.gate.shell_sources import main, violations
from tools.gate.tests.base import fixture_git


class ShellSourceTests(SimpleTestCase):
    def test_changed_and_deleted_sources_include_only_a_shell_first_line(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git = fixture_git(root)
        git("init", "-q")
        gone = root / "gone"
        gone.write_bytes(b"#!/usr/bin/env bash\necho deleted\n")
        git("add", "gone")
        git("commit", "-qm", "base")
        gone.unlink()
        (root / "-new script").write_bytes(b"#!/bin/dash -e\n")
        (root / "library").write_bytes(b"# shellcheck shell=sh\n")
        (root / "data").write_bytes(b"\xff\n#!/bin/sh\n")
        with mock.patch.object(chain, "ROOT", root):
            selected = fast.shell_files(["-new script", "data", "library", "gone", "missing"], "HEAD")
        self.assertCountEqual(selected, ["-new script", "library", "gone"])

    def test_lint_lists_new_scripts_reads_workflows_and_refuses_a_name_shellcheck_cannot_take(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git = fixture_git(root)
        git("init", "-q")
        (root / ".gitignore").write_text("ignored\n")
        (root / "tracked").write_bytes(b"#!/bin/sh\n")
        git("add", ".gitignore", "tracked")
        git("commit", "-qm", "base")
        (root / "new").write_bytes(b"#!/bin/sh\n")
        (root / "ignored").write_bytes(b"#!/bin/sh\n")
        workflows = root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_bytes(b"jobs:\n  run: gh api repos/o/r/actions/runs/1/jobs\n")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            listed = main(root)
        self.assertEqual(listed, 1)
        self.assertCountEqual(out.getvalue().split(), ["new", "tracked"])
        self.assertIn(".github/workflows/ci.yml:2", err.getvalue())

        (workflows / "ci.yml").unlink()
        (root / "two\nlines").write_bytes(b"#!/bin/sh\n")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            listed = main(root)
        self.assertEqual(listed, 1)
        self.assertIn("ShellCheck needs one path per line. Rename 'two\\nlines'.", err.getvalue())
        self.assertCountEqual(out.getvalue().split(), ["new", "tracked"])

    def test_contracts_distinguish_workflows_suites_and_scripts(self):
        lines = [b"gh api /jobs", b"gh api /jobs --paginate", b"mktemp file.XXXX.ext", b"mktemp file.XXXX"]
        for name, expected in (("run", [1, 3]), ("test-check.sh", [3]), ("workflow.yml", [1])):
            with self.subTest(name=name):
                self.assertEqual(
                    [line for line, _ in violations(Path(name), lines, script=name != "workflow.yml")], expected
                )
