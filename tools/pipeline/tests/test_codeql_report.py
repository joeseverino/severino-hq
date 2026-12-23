"""A CodeQL analysis passes only when it ran and left no alert, and GitHub holds none open."""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, tag

REPORT = Path(__file__).resolve().parents[1] / "codeql_report.jq"


def result(rule):
    """One SARIF 2.1.0 result, as `codeql database analyze --format=sarif-latest` writes it."""
    return {
        "ruleId": rule,
        "rule": {"id": rule, "index": 0},
        "message": {"text": "Something the query found."},
        "locations": [
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": "hq/example.py", "uriBaseId": "%SRCROOT%", "index": 0},
                    "region": {"startLine": 12, "startColumn": 5, "endColumn": 20},
                }
            }
        ],
    }


def sarif(*runs):
    analyses = [{"tool": {"driver": {"name": "CodeQL", "rules": []}}, "results": list(results)} for results in runs]
    return {"$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0", "runs": analyses}


def alert(state):
    """One alert of GitHub's code-scanning alerts answer, in the shape of a recorded one."""
    return {
        "number": 2055,
        "state": state,
        "rule": {"id": "py/unused-local-variable"},
        "tool": {"name": "CodeQL"},
        "most_recent_instance": {
            "ref": "refs/pull/1/merge",
            "state": state,
            "location": {
                "path": "hq/example.py",
                "start_line": 44,
                "end_line": 44,
                "start_column": 18,
                "end_column": 26,
            },
            "message": {"text": "Variable _closing is not used."},
        },
    }


@tag("source")
class ReportTests(SimpleTestCase):
    def test_the_filter_both_scans_end_with_passes_only_an_analysis_with_nothing_open(self):
        """scan:codeql hands it a SARIF file, scan:alerts the alerts GitHub
        holds, a page or a list of pages, each run as they run it."""

        jq = shutil.which("jq")
        self.assertTrue(jq, "mise.toml pins jq")
        for passes, data in (
            (True, sarif([])),
            (False, sarif()),
            (False, {"version": "2.1.0"}),
            (False, sarif([result("py/sql-injection")])),
            (False, sarif([], [result("py/unused-import")])),
            *((True, none) for none in ([], [[]], [[], []])),
            (True, [[alert("dismissed"), alert("fixed")]]),
            (False, [alert("open")]),
            (False, [[alert("open")]]),
            (False, [[alert("dismissed")], [alert("open")]]),
        ):
            with self.subTest(passes=passes, data=data), tempfile.NamedTemporaryFile("w", suffix=".sarif") as read:
                read.write(json.dumps(data))
                read.flush()
                done = subprocess.run([str(jq), "-r", "-f", str(REPORT), read.name], capture_output=True, check=False)
                self.assertEqual(done.returncode == 0, passes)
