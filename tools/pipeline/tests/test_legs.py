"""Which legs a change runs: advisories are read where a lock moves, never for a change that moves none."""

import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, tag

from tools.gate.tests.base import fixture_git
from tools.pipeline import legs
from tools.task import trusted_mise

# What mise reads as it loads this checkout's tasks: the Go pin comes from go.mod.
CONFIG = ("mise.toml", "mise.lock", "tools/pipeline/toolchain.env", "controller/go.mod")


@tag("source")
class LegsTests(SimpleTestCase):
    def test_the_advisories_are_read_where_a_lock_a_pin_or_an_ignore_moves(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder, "tree")
            shutil.copytree(legs.ROOT / "mise-tasks", root / "mise-tasks")
            for path in CONFIG:
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(legs.ROOT / path, root / path)
            git = fixture_git(root)
            git("init", "--quiet")
            git("add", "--all")
            git("commit", "--quiet", "-m", "base")

            def selected(path: str) -> dict[str, bool]:
                """The legs a change of ``path`` alone runs: mise matches a change by its name, so any text does."""

                (root / path).parent.mkdir(parents=True, exist_ok=True)
                with (root / path).open("a", encoding="utf-8") as file:
                    file.write("# moved\n")
                git("add", "--all")
                git("commit", "--quiet", "-m", path)
                return legs.select("HEAD~1", "HEAD", root).runs

            with patch.dict(os.environ, trusted_mise(root, Path(folder, "state"))):
                for path in (
                    "uv.lock",
                    "worker/package-lock.json",
                    "controller/go.mod",
                    "mise.lock",
                    "osv-scanner.toml",
                ):
                    with self.subTest(path):
                        runs = selected(path)
                        # The audit runs inside Lint, so Lint runs wherever it does.
                        self.assertTrue(runs["audit"] and runs["lint"], runs)
                for path in ("templates/partials/_example.html", "hq/example.py"):
                    with self.subTest(path):
                        runs = selected(path)
                        self.assertTrue(runs["lint"], runs)
                        self.assertFalse(runs["audit"], runs)
