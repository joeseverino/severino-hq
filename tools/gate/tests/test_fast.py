"""What fast runs for a change, the tree it judges when its fixes rewrite a file, and which gates it can pick."""

import contextlib
import io
import os
import subprocess
import tempfile
from pathlib import Path, PurePath
from unittest import mock

from django.test import SimpleTestCase, tag

from tests.mise_tasks import mise_tasks, runs
from tools.gate import fast, landing, verdict
from tools.gate.tests.base import fixture_git
from tools.gate.tree import working_tree
from tools.gate.verdict import TREE_LINE, Step

# A moment long past, stamped on the file and the index alike, so the index's
# entry for the file is racily clean: written in the same instant as the index.
STAMP = 1_700_000_000


class FastTests(SimpleTestCase):
    def checkout(self) -> Path:
        """A repository of one commit, which fast then runs in."""

        root = Path(self.enterContext(tempfile.TemporaryDirectory()), "checkout")
        tests = ("example/tests/__init__.py", "example/tests/test_source.py", "example/tests/test_other.py")
        for name in (*tests, "example/__init__.py", "example/test_kit.py"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("")
        (root / "example/source.py").write_text("EXAMPLE = 1\n")
        (root / "example/unnamed.py").write_text("")
        (root / "example/derived.json").write_text("1\n")
        self.git = fixture_git(root)
        self.git("init", "--quiet")
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "base")
        self.enterContext(mock.patch.object(landing, "ROOT", root))
        return root

    def test_a_change_runs_the_tests_it_edits_and_the_one_named_for_each_module(self):
        self.checkout()
        self.assertEqual(fast.tests_of(["example/source.py"]), ["example.tests.test_source"])
        self.assertEqual(fast.tests_of(["example/tests/test_other.py"]), ["example.tests.test_other"])
        # A module named test_*.py outside a tests directory is no test.
        others = ["example/unnamed.py", "example/test_kit.py", "example/derived.json"]
        self.assertEqual(fast.tests_of(others), [])

    def test_the_tree_judged_is_the_one_the_fixes_left(self):
        root = self.checkout()
        base = self.git("rev-parse", "HEAD")
        (root / "example/source.py").write_text("EXAMPLE = 2\n")
        real = subprocess.run

        def mise(command, *args, **kwargs):
            """Every run of mise passes, and the fix mode's writes the derived file; every other command runs."""

            if command[0] != "mise":
                return real(command, *args, **kwargs)
            (root / "example/derived.json").write_text("2\n")
            return subprocess.CompletedProcess(command, 0)

        verdicts = root.parent / "verdicts"
        listed = {
            "example:files": {"usage": 'arg "[files]..." var=#true\nflag "--fix"'},
            "example:whole": {"usage": ""},
        }
        with (
            mock.patch.object(verdict, "VERDICTS", verdicts),
            mock.patch.object(fast, "quick_tasks", return_value=listed),
            mock.patch.object(fast, "selected_tasks", return_value=tuple(listed)),
            mock.patch.object(landing, "merge_base", return_value=base),
            mock.patch.object(fast.subprocess, "run", side_effect=mise),
            mock.patch.object(verdict.Gate, "run", side_effect=lambda label, _command: Step(label)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            status = fast.main(mock.Mock(text=mock.Mock(return_value="")))

        self.assertEqual(status, 0)
        # A commit of what the fixes rewrote, beside the change, is the tree the verdict names.
        self.git("add", "--all")
        committed = self.git("write-tree")
        self.assertEqual((verdicts / "fast.txt").read_text().splitlines()[0], TREE_LINE.format(committed))


@tag("source")
class SelectableTests(SimpleTestCase):
    def test_every_gate_fast_may_run_is_selected_by_what_it_reads(self):
        """fast runs a gate only when mise's --affected picks it among those tagged QUICK, by its
        sources: one with no sources is picked on every change."""

        from tests.mise_tasks import matched

        listed = mise_tasks()
        for name, task in listed.items():
            if fast.QUICK not in (task.get("tags") or ()):
                continue
            with self.subTest(name):
                self.assertTrue(
                    task["sources"],
                    f"{name} declares no sources, so mise's --affected selects it on every change:"
                    " declare what it reads",
                )
                missed = [
                    relative
                    for relative in (os.path.relpath(path, task["dir"]) for path in runs(task))
                    if not matched(PurePath(relative), task["sources"])
                ]
                self.assertFalse(missed, f"{name} runs {', '.join(missed)}, which its sources leave out: add each")


class WorkingTreeTests(SimpleTestCase):
    def test_a_same_size_rewrite_racily_clean_in_the_index_is_in_the_tree(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            git = fixture_git(root)
            git("init", "--quiet")
            # git then judges a file by its size and times alone, and the stamp fixes those.
            git("config", "core.trustctime", "false")
            source = root / "source.py"
            source.write_text("EXAMPLE = 1\n")
            os.utime(source, (STAMP, STAMP))
            git("add", "--all")
            git("commit", "--quiet", "-m", "base")
            index = Path(root, git("rev-parse", "--git-path", "index"))
            os.utime(index, (STAMP, STAMP))
            source.write_text("EXAMPLE = 2\n")
            os.utime(source, (STAMP, STAMP))

            seen = working_tree(root)

            git("add", "--all")
            self.assertEqual(seen, git("write-tree"))
