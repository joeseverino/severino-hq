"""The inner-loop gate: what a change's own files answer in under a minute.

First whatever a tool can fix is fixed and the rest judged: the checks of one
file at a time on the changed files, and each gate tagged FIX that reads one.
Then, on the tree that left, the other quick gates, the test modules the change
edits and the one named for each module it changes (``foo.py`` and
``tests/test_foo.py``). Nothing is inferred, so GitHub's run on the pushed
branch is what proves a change (docs/Development.md, What `fast` runs).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path, PurePath

from tools.gate import landing
from tools.gate.verdict import Gate
from tools.task import Usage, changed_paths, usage

# The tags of the gates fast picks from, by mise's --affected on their sources: one whose --fix writes what
# its tool fixes and judges the rest, and one that only judges.
FIX, QUICK = "fix", "fast"
# A change to one of these, a pin, hk.pkl or what a check of one file is made of, can move what it finds in any
# file, so lint:files reads the whole tree.
RULES = (
    *("hk.pkl", "_typos.toml", "tools/lint/**", "mise.toml", "mise.lock", "mise-tasks/*.toml"),
    *("pyproject.toml", "uv.lock", "tools/pipeline/toolchain.env", "tools/source_scans.py"),
    *("hq/platform/core/plain_words.py", "hq/platform/core/plugin_validation.py"),
    *("hq/platform/application/file_rules.py", "hq/platform/application/table_layout.py"),
    *("hq/platform/application/interface_text.py", "hq/platform/core/example_estate/automation.py"),
)


def affected(tag: str) -> list[str]:
    """The gates tagged ``tag`` whose sources or definition the change touches, from MISE_AFFECTED_BASE to HEAD
    with this checkout's work."""

    asked = ["mise", "run", "--tag", tag, "--affected", "--affected-json"]
    listed = subprocess.run(asked, cwd=landing.ROOT, check=True, stdout=subprocess.PIPE, text=True)
    return [task["name"] for task in json.loads(listed.stdout)["tasks"]]


def tests_of(changed: list[str]) -> list[str]:
    """The labels of the test modules ``changed`` edits, and of the one named for each module in it."""

    found = set()
    for path in (Path(path) for path in changed if path.endswith(".py")):
        edited = path.name.startswith("test_") and "tests" in path.parent.parts
        test = path if edited else path.parent / "tests" / f"test_{path.name}"
        # A test outside a package (a fixture tree's) is no module Django loads.
        if (landing.ROOT / test).is_file() and (landing.ROOT / test.parent / "__init__.py").is_file():
            found.add(".".join(test.with_suffix("").parts))
    return sorted(found)


def main(asked: Usage) -> int:
    gate = Gate("fast", landing.ROOT)
    # The task's usage reads CHECK_BASE behind its own argument.
    base = landing.merge_base(asked.text("base") or None)
    # What mise's --affected and a gate that compares with a base read. HEAD is named so no CI metadata stands in.
    os.environ |= {"MISE_AFFECTED_BASE": base, "MISE_AFFECTED_HEAD": "HEAD"}
    present, deleted = changed_paths(base, landing.ROOT)
    fixers, before, steps = affected(FIX), gate.tree, []
    # Every file is read beside the other gates, since a fix is a changed file's.
    whole = any(PurePath(path).full_match(rule) for path in (*present, *deleted) for rule in RULES)
    gates = [*(["lint:files"] if whole else []), *affected(QUICK)]
    labels = tests_of(present)
    print(f"[fast] base {base[:9]}: {len(present)} changed, {len(deleted)} deleted", flush=True)
    print(f"[fast] gates: {' '.join(dict.fromkeys(['lint:files', *fixers, *gates]))}", flush=True)
    print(f"[fast] tests: {' '.join(labels) or 'none is named for what changed'}", flush=True)
    if present:
        fixing = [word for fixer in fixers for word in (":::", fixer, "--fix")]
        steps.append(gate.run("fixes", ["mise", "run", "-c", "lint:files", "--fix", *present, *fixing]))
    # The gate judges the tree the fixes left, the one a commit of what they rewrote gives.
    gate.restart()
    rewrote = landing.answered("diff", "--name-only", before or "HEAD", gate.tree or "HEAD")
    # What failed on the changed files is said once.
    gates = [each for each in gates if not any(each in step.tasks for step in steps)]
    if runs := [*gates, *(["fast:tests"] if labels else [])]:
        words = [word for run in runs for word in (":::", run)][1:]
        steps.append(gate.run("gates and tests", ["mise", "run", "-c", *words, *labels]))
    said = f"; the fixes rewrote, uncommitted: {' '.join(rewrote)}" if rewrote else ""
    gate.close(steps, f" (GitHub's run on the pushed branch proves the change){said}", said)
    return 0 if all(step.ok for step in steps) else 1


if __name__ == "__main__":
    sys.exit(main(usage()))
