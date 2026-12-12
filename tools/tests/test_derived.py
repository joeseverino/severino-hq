"""fix:derived rewrites only a file whose source moved, and a writer that fails fails the run."""

import os
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from django.core.management import CommandError
from django.test import SimpleTestCase

from tools import derived


class DerivedTests(SimpleTestCase):
    def test_a_fix_leaves_a_current_file_untouched_and_writes_a_stale_one(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(derived, "ROOT", Path(folder)):
            path = Path(folder) / "example.txt"
            path.write_bytes(b"current")
            os.utime(path, (0, 0))
            self.assertEqual(derived.hold(path, b"current", "lint:drift-example", fix=True), 0)
            self.assertEqual(path.stat().st_mtime, 0)
            self.assertEqual(derived.hold(path, b"moved", "lint:drift-example", fix=True), 0)
            self.assertEqual(path.read_bytes(), b"moved")

    def test_a_failing_writer_fails_the_run(self):
        run = subprocess.run
        writers = (
            ({"command": "example_missing_writer"}, CommandError),
            ({}, subprocess.CalledProcessError),
        )
        for declared, failure in writers:
            with (
                self.subTest(declared),
                mock.patch.object(derived, "mise_tasks", return_value={"lint:drift-example": {"tags": ["derived"]}}),
                mock.patch.object(derived, "task_vars", return_value=declared),
                mock.patch("django.setup"),
                mock.patch.object(derived.subprocess, "run", side_effect=lambda argv, **kw: run(["false"], **kw)),
                self.assertRaises(failure),
            ):
                derived.rewrite()
