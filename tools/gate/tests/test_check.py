"""What a green read of GitHub's checks leaves for fast: the tree CI built, recorded as passed."""

import contextlib
import io
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.gate import chain, check
from tools.gate.tests.base import fixture_git


class RecordedTests(SimpleTestCase):
    def recorded(self, merged_with: str) -> list[str]:
        """The trees recorded as passed once CI's run of a pull request, merged
        with the commit ``merged_with`` names, reads green for its head."""

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder, "checkout")
            root.mkdir()
            git = fixture_git(root)
            git("init", "--quiet")
            commits = {}
            for name in ("base", "head"):
                (root / "example.txt").write_text(f"{name}\n")
                git("add", "--all")
                git("commit", "--quiet", "-m", name)
                commits[name] = git("rev-parse", "HEAD")
            git("checkout", "--quiet", "-b", "elsewhere", commits["base"])
            (root / "other.txt").write_text("other\n")
            git("add", "--all")
            git("commit", "--quiet", "-m", "elsewhere")
            commits["elsewhere"] = git("rev-parse", "HEAD")
            run = {
                "path": check.CI,
                "event": "pull_request",
                "pull_requests": [{"base": {"sha": commits[merged_with]}}],
            }
            passes = Path(folder, "passes")
            with (
                mock.patch.object(check, "ROOT", root),
                mock.patch.object(check, "checked_commit", return_value=commits["head"]),
                mock.patch.object(check, "gh", return_value="example/example\n"),
                mock.patch.object(check.GitHub, "settle", lambda github, *_: setattr(github, "runs", [run]) or True),
                mock.patch.object(check.GitHub, "passed", return_value=True),
                mock.patch.object(chain, "passes", return_value=passes),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(check.github_gates([]))
            recorded = sorted(path.name for path in passes.glob("*"))
            self.assertLessEqual(set(recorded), {git("rev-parse", f"{commits['head']}^{{tree}}")})
            return recorded

    def test_a_pull_request_whose_head_holds_its_base_records_the_heads_tree(self):
        self.assertTrue(self.recorded("base"))

    def test_a_pull_request_merged_with_a_base_its_head_lacks_records_nothing(self):
        self.assertFalse(self.recorded("elsewhere"))
