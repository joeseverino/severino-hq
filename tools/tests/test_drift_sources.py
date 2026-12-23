"""Each lint:drift-* gate fast runs, its sources match every file of this checkout its run reads, so no
change to one of them can leave the gate unrun: mise's --affected, which fast selects by, reads only
sources. A drift gate fast leaves to CI declares none.

Each gate runs as mise runs it with reads/ on PYTHONPATH, whose sitecustomize logs every file
each Python process the gate starts opens to read; each of these gates is Python alone."""

import os
import re
import subprocess
import tempfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePath
from typing import Any

from django.test import SimpleTestCase, tag

from tests.mise_tasks import ROOT, body, matched, mise_tasks, writes

DRIFT = "lint:drift-"
QUICK = "fast"
# The tag that makes a gate its files' declaration, the one fix:derived runs.
DERIVED = "derived"
# A task a gate's run starts, and the message it echoes when it fails.
RECORDS = re.compile(r"\bmise run [\w:-]+")
ECHOED = re.compile(r"""\becho (["'])(.*?)\1""")
DECLARE = "Tag it derived and name each file its fix writes in its vars.writes (docs/Development.md, Derived files)."
READS = Path(__file__).resolve().parent / "reads"


def inputs(opened: Iterable[str], root: Path) -> set[Path]:
    """The files of the checkout at ``root`` among the paths ``opened``: what git would track,
    so neither the virtual environment, a gate's own scratch, nor anything outside the checkout."""

    found = {
        path
        for path in map(Path, opened)
        if path.is_relative_to(root) and ".git" not in path.relative_to(root).parts and path.is_file()
    }
    named = "\0".join(str(path.relative_to(root)) for path in found)
    ignored = subprocess.run(
        ["git", "check-ignore", "--stdin", "-z"], cwd=root, input=named, capture_output=True, text=True, check=False
    ).stdout
    return found - {root / name for name in ignored.split("\0") if name}


def misses(task: dict[str, Any], read: Iterable[Path]) -> list[str]:
    """Each file of ``read`` the task's sources do not match, as its sources name it: from its dir."""

    return sorted(
        rel
        for rel in (os.path.relpath(path, task["dir"]) for path in read)
        if not matched(PurePath(rel), task["sources"])
    )


def reads(name: str) -> tuple[subprocess.CompletedProcess[str], set[Path]]:
    """Run gate ``name`` as mise does, and the files of this checkout it read."""

    with tempfile.TemporaryDirectory() as folder:
        log = Path(folder, "reads")
        env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"} | {
            "HQ_READS_LOG": str(log),
            "PYTHONPATH": os.pathsep.join(filter(None, (str(READS), os.environ.get("PYTHONPATH")))),
        }
        done = subprocess.run(["mise", "run", name], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
        opened = log.read_text().splitlines() if log.exists() else []
    return done, inputs(opened, ROOT)


@tag("source")
class DriftSourcesTests(SimpleTestCase):
    def test_every_drift_gate_declares_the_files_it_writes(self) -> None:
        """fix:derived runs those tagged derived, and .gitattributes marks what they declare."""

        gates = {name: task for name, task in mise_tasks().items() if name.startswith(DRIFT)}
        derived = {name for name, task in mise_tasks().items() if DERIVED in task["tags"]}
        self.assertTrue(derived)
        self.assertLessEqual(derived, gates.keys(), f"a gate tagged {DERIVED} is named {DRIFT}*")
        for name, task in gates.items():
            with self.subTest(name):
                # One that is not derived records itself, through a task its run starts.
                self.assertNotEqual(name in derived, bool(RECORDS.search(ECHOED.sub("", body(task)))), DECLARE)
                self.assertTrue(writes(task), DECLARE)
                missing = [path for path in writes(task) if not (ROOT / path).is_file()]
                self.assertEqual(missing if name in derived else [], [])

    def test_each_drift_gate_names_every_file_it_reads_in_its_sources(self) -> None:
        tasks = {
            name: task
            for name, task in mise_tasks().items()
            if name.startswith(DRIFT) and QUICK in (task.get("tags") or ())
        }
        self.assertTrue(tasks, "no task is named lint:drift-*, so this holds nothing")
        # Side by side, so the whole takes as long as the slowest gate.
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            runs = dict(zip(tasks, pool.map(reads, tasks), strict=True))
        for name, task in tasks.items():
            with self.subTest(name):
                done, read = runs[name]
                self.assertEqual(done.returncode, 0, f"{name} fails, so what it reads is not all seen:\n{done.stderr}")
                self.assertTrue(read, f"{name} read no file of this checkout, so its run was never seen")
                self.assertFalse(
                    [entry for entry in task["sources"] if "{" in entry],
                    f"{name}: a brace alternative is mise's alone, so name each path in a source of its own",
                )
                missed = misses(task, read)
                self.assertFalse(
                    missed,
                    f"{name} reads {', '.join(missed)}, which its sources in mise-tasks/lint.toml do not match,"
                    " so a change there would not run it: add each to them",
                )
