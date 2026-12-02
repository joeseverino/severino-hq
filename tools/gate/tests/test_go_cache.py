"""A Go test that reads a file outside its module judges that file as the tree holds it, so a gate's pass
names a tree whose Go tests ran on it."""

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

func TestTheFileOutsideTheModuleSaysPass(t *testing.T) {
\tdata, err := os.ReadFile("../outside.txt")
\tif err != nil || string(data) != "pass" {
\t\tt.Fatalf("outside.txt says %q", data)
\t}
}
"""


@tag("source")
class GoTestCacheTests(SimpleTestCase):
    def test_a_changed_file_outside_the_module_fails_the_next_run(self):
        with tempfile.TemporaryDirectory() as folder:
            module = Path(folder, "module")
            module.mkdir()
            (module / "go.mod").write_text("module example.com/example\n\ngo 1.21\n")
            (module / "example_test.go").write_text(TEST)
            outside = Path(folder, "outside.txt")

            # Go as the repository's own config sets it up, whatever this process inherited.
            command = ["mise", "-C", str(ROOT), "exec", "--", "go", "-C", str(module), "test", "."]
            env = {name: value for name, value in os.environ.items() if not name.startswith("GO")}

            def run() -> subprocess.CompletedProcess[str]:
                return subprocess.run(command, env=env, capture_output=True, text=True, check=False)

            outside.write_text("pass")
            first = run()
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            outside.write_text("fail")
            second = run()
            self.assertNotEqual(second.returncode, 0, f"a cached pass stood for the changed file: {second.stdout}")
