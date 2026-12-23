"""Go's test cache answers for a tree only while nothing its tests opened has changed, the files outside
controller/ among them, so a pass here never stands for a deploy/ it did not read."""

import os
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, tag

ROOT = Path(__file__).resolve().parents[3]

TEST = """package example

import (
\t"os"
\t"testing"
)

func TestTheUnitSaysPass(t *testing.T) {
\tdata, err := os.ReadFile("../deploy/unit.txt")
\tif err != nil || string(data) != "pass" {
\t\tt.Fatalf("unit.txt says %q", data)
\t}
}
"""


def go(at: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Go as the repository's own config sets it up, whatever this process inherited."""

    env = {name: value for name, value in os.environ.items() if not name.startswith("GO")}
    command = ["mise", "-C", str(ROOT), "exec", "--", "go", "-C", str(at), *args]
    return subprocess.run(command, env=env, capture_output=True, text=True, check=False)


@tag("source")
class GoTestCacheTests(SimpleTestCase):
    def test_a_changed_file_in_deploy_fails_the_run_after_a_pass(self):
        # Go rechecks the files inside the module, so the fixture's module stands where the repository's does.
        module = Path(go(ROOT / "controller", "env", "GOMOD").stdout.strip()).relative_to(ROOT)
        with tempfile.TemporaryDirectory() as folder:
            controller, unit = Path(folder, "controller"), Path(folder, "deploy", "unit.txt")
            controller.mkdir()
            unit.parent.mkdir()
            Path(folder, module).write_text("module example.com/example\n\ngo 1.27\n")
            (controller / "example_test.go").write_text(TEST)
            unit.write_text("pass")
            # Go keeps no result that read a file younger than two seconds.
            os.utime(unit, (1, 1))

            first, again = go(controller, "test", "."), go(controller, "test", ".")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertIn("(cached)", again.stdout)
            unit.write_text("fail")
            changed = go(controller, "test", ".")
            self.assertNotEqual(changed.returncode, 0, f"a cached pass stood for the changed file: {changed.stdout}")
