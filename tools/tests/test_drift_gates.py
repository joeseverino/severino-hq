"""Each lint:drift-* gate is a declaration of the files it writes, which
fix:derived runs and .gitattributes marks, or a gate that records itself and
names the task it records with."""

import re
from typing import Any

from django.test import SimpleTestCase, tag

from tests.mise_tasks import ROOT, body, mise_tasks, writes

DRIFT = "lint:drift-"
# The tag that makes a gate its files' declaration, the one fix:derived runs.
DERIVED = "derived"
# A task a gate's run starts, and the message it echoes when it fails.
RUNS_TASK = re.compile(r"\bmise run ([\w:-]+)")
ECHOED = re.compile(r"""\becho (["'])(.*?)\1""")
DECLARE = "Tag it derived and name each file its fix writes in its vars.writes (docs/Development.md, Derived files)."


def drift_gates() -> dict[str, str]:
    """Each drift gate by name, with what it runs."""

    return {name: body(task) for name, task in mise_tasks().items() if name.startswith(DRIFT)}


def derived() -> dict[str, dict[str, Any]]:
    """Each gate tagged derived, by name."""

    return {name: task for name, task in mise_tasks().items() if DERIVED in task["tags"]}


def records_itself(run: str) -> bool:
    """A gate whose run is its own rewrite, into a file beside the one it holds,
    so its failure is the message it echoes."""

    return bool(RUNS_TASK.search(ECHOED.sub("", run)))


# Each reads every task the checkout declares.
@tag("source", "tree")
class DriftGateTests(SimpleTestCase):
    def test_every_drift_gate_is_a_declaration_or_records_itself(self):
        gates = drift_gates()
        declarations = derived()
        self.assertTrue(declarations)
        for name, run in gates.items():
            with self.subTest(name):
                self.assertNotEqual(name in declarations, records_itself(run), f"{name}: {DECLARE}")
                self.assertTrue(writes(mise_tasks()[name]), f"{name} declares no file it writes. {DECLARE}")
        self.assertLessEqual(declarations.keys(), gates.keys(), f"a gate tagged {DERIVED} is named {DRIFT}*")
        for name, task in declarations.items():
            for path in writes(task):
                with self.subTest(name, path=path):
                    self.assertTrue((ROOT / path).is_file(), f"{name} declares it writes {path}, which is not here")

    def test_a_gate_that_records_itself_names_the_task_it_records_with(self):
        for name, run in drift_gates().items():
            if not records_itself(run):
                continue
            with self.subTest(name):
                ran = set(RUNS_TASK.findall(ECHOED.sub("", run)))
                named = {task for _, said in ECHOED.findall(run) for task in RUNS_TASK.findall(said)}
                self.assertTrue(named, f"{name}'s failure names no task")
                self.assertLessEqual(named, ran)
                self.assertNotIn("fix", named)
