"""Each lint:drift-* gate declares the files it writes, which fix:derived and .gitattributes read."""

import re

from django.test import SimpleTestCase, tag

from tests.mise_tasks import ROOT, body, mise_tasks, writes

DRIFT = "lint:drift-"
# The tag that makes a gate its files' declaration, the one fix:derived runs.
DERIVED = "derived"
# A task a gate's run starts, and the message it echoes when it fails.
RECORDS = re.compile(r"\bmise run [\w:-]+")
ECHOED = re.compile(r"""\becho (["'])(.*?)\1""")
DECLARE = "Tag it derived and name each file its fix writes in its vars.writes (docs/Development.md, Derived files)."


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
