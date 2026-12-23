"""What fast runs for a change, the tree it judges when its fixes rewrite a file, and which gates it can pick."""

import contextlib
import io
import os
import subprocess
import tempfile
import time
from pathlib import Path, PurePath
from unittest import mock

from django.test import SimpleTestCase, tag

from tests.mise_tasks import mise_tasks, runs
from tools.gate import fast, forks, verdict
from tools.gate.tests.base import fixture_git
from tools.gate.verdict import TREE_LINE, Step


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
        self.enterContext(mock.patch.object(forks, "ROOT", root))
        return root

    def test_a_change_runs_the_tests_it_edits_and_the_one_named_for_each_module(self):
        self.checkout()
        self.assertEqual(fast.tests_of(["example/source.py"]), ["example.tests.test_source"])
        self.assertEqual(fast.tests_of(["example/tests/test_other.py"]), ["example.tests.test_other"])
        # A module named test_*.py outside a tests directory is no test.
        others = ["example/unnamed.py", "example/test_kit.py", "example/derived.json"]
        self.assertEqual(fast.tests_of(others), [])

    def test_the_tree_judged_is_the_one_the_fixes_left_and_the_line_names_what_they_rewrote(self):
        root = self.checkout()
        base = self.git("rev-parse", "HEAD")
        (root / "example/source.py").write_text("EXAMPLE = 2\n")
        real, ran = subprocess.run, []

        def mise(command, *args, **kwargs):
            """Every run of mise passes, and the fix mode's writes the derived file; every other command runs."""

            if command[0] != "mise":
                return real(command, *args, **kwargs)
            (root / "example/derived.json").write_text("2\n")
            return subprocess.CompletedProcess(command, 0)

        def step(label, command):
            ran.append(command)
            return Step(label)

        verdicts = root.parent / "verdicts"
        listed = {
            "example:files": {"usage": 'arg "[files]..." var=#true\nflag "--fix"'},
            "example:whole": {"usage": ""},
        }
        screen = io.StringIO()
        with (
            mock.patch.object(verdict, "VERDICTS", verdicts),
            mock.patch.object(fast, "quick_tasks", return_value=listed),
            mock.patch.object(fast, "selected_tasks", return_value=tuple(listed)),
            mock.patch.object(forks, "merge_base", return_value=base),
            mock.patch.object(fast.subprocess, "run", side_effect=mise),
            mock.patch.object(fast, "run", side_effect=step),
            contextlib.redirect_stdout(screen),
        ):
            status = fast.main(mock.Mock(text=mock.Mock(return_value="")))

        self.assertEqual(status, 0)
        # A commit of what the fixes rewrote, beside the change, is the tree the verdict names.
        self.git("add", "--all")
        committed = self.git("write-tree")
        self.assertEqual((verdicts / "fast.txt").read_text().splitlines()[0], TREE_LINE.format(committed))
        self.assertIn(f"{fast.REWROTE} example/derived.json", screen.getvalue().splitlines()[-1])
        # One run of mise: a gate that reads a file at a time on the files, another whole, then the tests.
        words = ran[0][ran[0].index("example:files") :]
        files = ["example/derived.json", "example/source.py"]
        tests = [fast.TESTS, "example.tests.test_source"]
        self.assertEqual(words, ["example:files", *files, ":::", "example:whole", ":::", *tests])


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


class VerdictLineTests(SimpleTestCase):
    def test_the_line_names_only_what_failed_and_a_passing_look_says_nothing(self):
        look = Step("look", detail=["every_layout_check_holds holds on all 3 pages at 2 widths"])
        tests = Step("tests", ok=False, tasks=["fast:tests"])
        started = time.monotonic()

        failed = verdict.verdict("fast", started, [look, tests])
        passed = verdict.verdict("fast", started, [look])
        judged = verdict.verdict("fast", started, [Step("look", ok=False, detail=["2 findings on 3 pages"])])

        self.assertIn("fast:tests", failed)
        self.assertNotIn("holds on", failed)
        self.assertNotIn("holds on", passed)
        self.assertIn("2 findings on 3 pages", judged)
