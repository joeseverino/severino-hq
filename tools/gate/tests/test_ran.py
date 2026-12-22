"""The record fast selects by comes from CI, fetched once for every worktree, and a run without one says why."""

import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.gate import ran
from tools.gate.tests.base import fixture_git

# A stand-in for gh: the artifacts GitHub lists for a name, from the folder FAKE_GH names, and a run's
# artifact downloaded from there; with FAKE_GH_DOWN set, the error gh prints without a network.
GH = """#!/bin/sh
[ -z "${FAKE_GH_DOWN:-}" ] || { echo "error connecting to api.github.com" >&2; exit 1; }
if [ "$1" = api ]; then
    for word in "$@"; do case "$word" in name=*) name="${word#name=}" ;; esac; done
    cat "$FAKE_GH/$name.json" 2>/dev/null || echo '{"total_count": 0, "artifacts": []}'
else
    cp "$FAKE_GH/$3.record" "$7/record.json"
fi
"""
RECORD = {"tests": ["", "example.tests.test_page"], "bodies": {"example.page": {"get": ["0", [1]]}}}
REPOSITORY = 1240


def listed(run: int, head_repository: int = REPOSITORY) -> dict:
    """GitHub's answer to listing an artifact by name, as its REST schema shapes one, in the members fetch reads."""

    return {
        "artifacts": [
            {
                "expired": False,
                "workflow_run": {"id": run, "repository_id": REPOSITORY, "head_repository_id": head_repository},
            }
        ],
    }


class CiRecordTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name, "checkout")
        self.github = Path(folder.name, "github")
        bin_dir = Path(folder.name, "bin")
        for each in (self.root, self.github, bin_dir):
            each.mkdir()
        (bin_dir / "gh").write_text(GH)
        (bin_dir / "gh").chmod(0o755)
        environment = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_GH": str(self.github)}
        patched = mock.patch.dict(os.environ, environment)
        patched.start()
        self.addCleanup(patched.stop)
        git = fixture_git(self.root)
        git("init", "-q", "-b", "main")
        self.trees = []
        for n in range(3):
            (self.root / "page.py").write_text(f"N = {n}\n")
            git("add", "page.py")
            git("commit", "-q", "-m", f"change {n}")
            self.trees.insert(0, git("rev-parse", "HEAD^{tree}"))
        self.head = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/main", self.head)
        self.git = git

    def kept_by_ci(self, tree: str, run: int, head_repository: int = REPOSITORY) -> None:
        name = f"test-record-{tree}"
        (self.github / f"{name}.json").write_text(json.dumps(listed(run, head_repository)))
        (self.github / f"{run}.record").write_text(json.dumps(RECORD))

    def test_the_record_ci_kept_of_the_nearest_commit_is_fetched_once_for_every_worktree(self):
        self.kept_by_ci(self.trees[1], 41)

        found = ran.recorded(self.head, self.root)
        self.assertEqual(found.record.tests, {"example.tests.test_page"})
        self.assertIn(self.trees[1][:9], found.said)

        # Kept under the common git directory, it is read again without GitHub.
        with mock.patch.dict(os.environ, {"FAKE_GH_DOWN": "1"}):
            again = ran.recorded(self.head, self.root)
        self.assertEqual(again.record.tests, {"example.tests.test_page"})

    def test_commits_landed_here_alone_cost_none_of_the_reach(self):
        self.kept_by_ci(self.trees[0], 42)
        # A worktree's branch, made from a branch tracked on GitHub that others landed on here since.
        self.git("remote", "add", "origin", "https://github.example.com/example/app")
        self.git("branch", "-q", "--set-upstream-to=origin/main")
        for n in range(ran.REACH + 1):
            (self.root / "page.py").write_text(f"LANDED = {n}\n")
            self.git("commit", "-q", "-a", "-m", f"landed {n}")
        self.git("switch", "-q", "-c", "work")

        self.assertIsNotNone(ran.recorded(self.git("rev-parse", "HEAD"), self.root).record)

    def test_another_worktree_downloading_leaves_the_last_record_available(self):
        self.kept_by_ci(self.trees[1], 41)
        ran.recorded(self.head, self.root)
        self.kept_by_ci(self.trees[0], 42)
        download = ran.fetch

        def alongside(tree, path, root):
            with mock.patch.object(ran, "fetch", side_effect=AssertionError("duplicate download")):
                other = ran.recorded(self.head, self.root)
            self.assertIn(self.trees[1][:9], other.said)
            return download(tree, path, root)

        with mock.patch.object(ran, "fetch", side_effect=alongside):
            found = ran.recorded(self.head, self.root)
        self.assertIn(self.trees[0][:9], found.said)

    def test_a_remote_run_reads_only_the_record_sent_even_with_another_landing_branch(self):
        self.kept_by_ci(self.trees[0], 42)
        ran.recorded(self.head, self.root)
        with mock.patch.object(ran.chain, "answered", side_effect=AssertionError("used remote branches")):
            found = ran.recorded(self.head, self.root, sent=self.trees[0])
            self.assertEqual(found.record.tests, {"example.tests.test_page"})
            for missing in ("", self.trees[1], "../other"):
                with self.subTest(missing=missing):
                    self.assertIsNone(ran.recorded(self.head, self.root, sent=missing).record)

    def test_without_github_or_a_kept_record_the_line_says_why_and_the_source_answers(self):
        self.kept_by_ci(self.trees[0], 42)
        with mock.patch.dict(os.environ, {"FAKE_GH_DOWN": "1"}):
            found = ran.recorded(self.head, self.root)

        self.assertIsNone(found.record)
        line = ran.said(found)
        self.assertIn("error connecting to api.github.com", line)
        self.assertIn("read from the source alone", line)

    def test_a_record_a_forks_pull_request_left_is_never_taken(self):
        self.kept_by_ci(self.trees[0], 43, head_repository=REPOSITORY + 1)

        found = ran.recorded(self.head, self.root)
        self.assertIsNone(found.record)
        self.assertIn("CI kept none", found.said)
