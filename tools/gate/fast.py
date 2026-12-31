"""The inner-loop gate: what a change's own files answer in under a minute.

Three things run, side by side, waiting for no other run on the machine: the
quick gates whose sources the change touched, the test modules it edits, and
for each module it changes the test module named for it beside it (``foo.py``
and ``tests/test_foo.py``). Nothing is inferred, so a pass proves no more than
that: GitHub runs the suite on the pushed branch, and that is what proves a
change (docs/Development.md, What `fast` runs).
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from tools.gate import landing
from tools.gate.verdict import Gate, Step
from tools.task import FAST_BASE, Usage, changed_paths, usage

# The tag of the quick gates: each declares the files it reads as its sources,
# and mise's --affected picks those a change touched.
QUICK = "fast"
# The task that runs fast's tests, and the config environment of the one run of mise it
# shares with the quick gates (mise.fast.toml), whose output is mise's summary.
TESTS = "fast:tests"
ENVIRONMENT = "fast"


@functools.cache
def quick_tasks(root: Path) -> dict[str, dict[str, Any]]:
    """Every task tagged QUICK, by name, as mise lists it, read once per checkout."""

    listed = mise_json("tasks", "ls", "--tag", QUICK, "--hidden", "--local", "--json", root=root)
    return {task["name"]: task for task in listed}


# A quick gate whose tool fixes what it finds declares this flag, which writes
# the fixes instead of checking (mise-tasks/lint.toml); fast runs it first.
FIX = re.compile(r'^flag "--fix"', re.MULTILINE)
# A quick gate whose tool reads a file at a time declares this argument, and is
# handed the files the change touched (mise.toml, the hk task template).
FILES = re.compile(r'^arg "\[files\]\.\.\."', re.MULTILINE)
# A file task declares its usage in its own header, which mise's listing leaves out.
FILE_USAGE = re.compile(r"^#USAGE (.*)$", re.MULTILINE)


def declares(task: str, option: re.Pattern[str]) -> bool:
    """Whether the quick gate ``task`` declares ``option`` in its usage."""

    listed = quick_tasks(landing.ROOT)[task]
    if listed.get("file"):
        said = "\n".join(FILE_USAGE.findall(Path(listed["file"]).read_text(encoding="utf-8")))
    else:
        said = listed.get("usage") or ""
    return bool(option.search(said))


def words(tasks: tuple[str, ...], paths: list[str], *flags: str) -> list[str]:
    """``tasks`` as one run of mise names them, each that reads a file at a time on ``paths``."""

    return [word for task in tasks for word in (":::", task, *(paths if declares(task, FILES) else ()), *flags)]


# How a verdict names the files the fixes rewrote, which the checkout holds
# uncommitted: a commit of them is the tree the run judged.
REWROTE = "the fixes rewrote, uncommitted:"


def fix(tasks: tuple[str, ...], paths: list[str]) -> list[str]:
    """Run the fix mode of each of ``tasks`` that has one and return the paths it
    rewrote, so the gates then judge fixed files and formatting never fails a run. What
    a fixer still finds, its gate reports."""

    fixing = tuple(task for task in tasks if declares(task, FIX))
    if not fixing:
        return []
    before = dirty()
    asked = ["mise", "run", "--continue-on-error", *words(fixing, paths, "--fix")[1:]]
    subprocess.run(asked, cwd=landing.ROOT, check=False, capture_output=True)
    after = dirty()
    # A path in one alone was rewritten too: one the fix left as HEAD has it is no longer dirty.
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


def dirty() -> dict[str, str]:
    """Each path where the checkout differs from HEAD, untracked ones included, by a digest of its bytes."""

    present, _ = changed_paths("HEAD", landing.ROOT)
    return {
        path: hashlib.sha256((landing.ROOT / path).read_bytes()).hexdigest()
        for path in present
        if (landing.ROOT / path).is_file()
    }


def selected_tasks(base: str) -> tuple[str, ...]:
    """The quick gates whose sources or definition the change touches, as mise's --affected reads it from
    ``base`` with this checkout's work. HEAD is named so no CI metadata stands in for it."""

    affected = ("--affected", "--affected-base", base, "--affected-head", "HEAD", "--affected-json")
    return tuple(task["name"] for task in mise_json("run", "--tag", QUICK, *affected)["tasks"])


def mise_json(*args: str, root: Path | None = None) -> Any:
    """What a mise command prints as JSON, run in ``root`` or this checkout; its errors print as they come."""

    run = subprocess.run(["mise", *args], cwd=root or landing.ROOT, check=True, stdout=subprocess.PIPE, text=True)
    return json.loads(run.stdout)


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


def command(tasks: tuple[str, ...], paths: list[str], labels: list[str], base: str) -> list[str]:
    """One run of mise over the gates and the tests, told the ref the change is read from. Every task runs to its
    end when one fails, so one run names every failure."""

    asked = [*words(tasks, paths), *([":::", TESTS, *labels] if labels else [])][1:]
    return ["env", f"{FAST_BASE}={base}", "mise", "--env", ENVIRONMENT, "run", "--continue-on-error", *asked]


def judge(gate: Gate, steps: list[Step], fixed: list[str]) -> int:
    """Close the run on ``steps``, naming the files its fixes rewrote."""

    said = f"; {REWROTE} {' '.join(fixed)}" if fixed else ""
    gate.close(steps, f" (GitHub's run on the pushed branch proves the change){said}", said)
    return 0 if all(step.ok for step in steps) else 1


def main(asked: Usage) -> int:
    gate = Gate("fast", landing.ROOT)
    # The task's usage reads CHECK_BASE behind its own argument.
    base = landing.merge_base(asked.text("base") or None)
    changed, deleted = changed_paths(base, landing.ROOT)
    tasks = selected_tasks(base)
    if fixed := fix(tasks, [*changed, *deleted]):
        print(f"[fast] the quick gates' fixes rewrote: {' '.join(fixed)}", flush=True)
        # The gate judges the tree they left, the one a commit of those files gives.
        gate.restart()
        changed, deleted = changed_paths(base, landing.ROOT)
    labels = tests_of(changed)
    print(f"[fast] base {base[:9]}: {len(changed)} changed, {len(deleted)} deleted", flush=True)
    print(f"[fast] gates: {' '.join(tasks) or 'none'}", flush=True)
    print(f"[fast] tests: {' '.join(labels) or 'none is named for what changed'}", flush=True)
    steps = []
    if tasks or labels:
        steps.append(gate.run("gates and tests", command(tasks, [*changed, *deleted], labels, base)))
    steps.append(gate.run("patch integrity", ["git", "diff", "--check", base]))
    return judge(gate, steps, fixed)


if __name__ == "__main__":
    sys.exit(main(usage()))
