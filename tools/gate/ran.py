"""What each test module ran: the record fast selects tests from (docs/Development.md, What `fast` runs).

CI's suite keeps each line it runs under the test module running then (a dynamic context, switched as each
class sets up: hq/platform/core/run_report.py ``measuring``). The
record keeps, for each function body a test ran a line of, its module, its name and its fingerprint then
(names.py ``fingerprint``), pytest-testmon's model: a body whose fingerprint differs in the tree now, or
that is gone, selects the tests that ran it, so the record answers on any tree. CI keeps it as an artifact
named by the tree it ran on (mise-tasks/test/suite), the way testmon's data file is shared from CI; fast
fetches the one of the newest commit GitHub has of its base's history, keeping it under
the repository's common git directory, so every worktree reads one download.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import fcntl
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from coverage import CoverageData

from tools.gate import chain, turn
from tools.gate.names import Statement, at_base, fingerprint, functions, module_name
from tools.gate.tree import working_tree

# The artifact CI's suite keeps the record in, named by the tree the suite ran on.
ARTIFACT = "test-record-{}"
# Where fetched records are kept, under the common git directory, each named by its tree.
RECORDS = "test-records"
SENT_RECORD = "HQ_GATE_RECORD"
# How many fetched records are kept there, the newest fetched.
KEPT = 8
# How many of the commits GitHub has a record is looked for in: a commit whose pull request left Test out
# (a change to docs alone) has none.
REACH = 10
# How long GitHub has to answer each ask before the run goes on without it.
GITHUB_WAIT = 20


class Record:
    """Each body a test module ran, by module and name, with its fingerprint as it ran, and each module the
    run measured (one none of whose bodies ran holds none)."""

    def __init__(self, path: Path):
        self.tree = path.stem
        kept = json.loads(path.read_text(encoding="utf-8"))
        ran = kept["tests"]
        self.bodies = {
            module: {name: (printed, frozenset(ran[i] for i in by)) for name, (printed, by) in bodies.items()}
            for module, bodies in kept["bodies"].items()
        }
        # The tests the record holds; "" is the start of the suite, before any test.
        self.tests = frozenset(ran) - {""}
        # Each module's bodies that ran as the suite started (tools/gate/names.py ``name_reach``).
        self.started = {
            module: frozenset(name for name, (_, by) in bodies.items() if "" in by)
            for module, bodies in self.bodies.items()
        }

    def ran(self, bodies: Mapping[str, Iterable[str]]) -> set[str]:
        """The test modules that ran one of ``bodies`` (module -> the bodies' names)."""

        held = self.bodies
        return set().union(*(held[m][n][1] for m, names in bodies.items() if m in held for n in names if n in held[m]))

    def alone(self, bodies: Mapping[str, Iterable[str]], tests: frozenset[str]) -> set[str]:
        """Those of ``tests`` that ran one of ``bodies`` no other test module ran."""

        each = (self.ran({module: [name]}) - {""} for module, names in bodies.items() for name in names)
        return set().union(*(by for by in each if by <= tests))

    def changed(self, every: Mapping[str, tuple[Statement, ...]]) -> set[str]:
        """The test modules that ran a body whose fingerprint differs in ``every`` (the tree now), or that is
        gone from it: what each runs now may differ from what it ran."""

        found: set[str] = set()
        for module, bodies in self.bodies.items():
            now = joined((unit.name, unit.fingerprint) for s in every.get(module, ()) for unit in s.units)
            found.update(*(by for name, (printed, by) in bodies.items() if now.get(name) != printed))
        return found - {""}


def joined(prints: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Each name's fingerprint, those of every body it names (a property's getter and setter) in order."""

    found: dict[str, list[str]] = {}
    for name, printed in prints:
        found.setdefault(name, []).append(printed)
    return {name: ",".join(each) for name, each in found.items()}


def recorded_from(measured: CoverageData, texts: Mapping[str, str]) -> dict:
    """The record of a coverage run, each module it measured read from its text as it ran."""

    tests = sorted(measured.measured_contexts())
    index = {test: i for i, test in enumerate(tests)}
    bodies: dict[str, dict[str, list]] = {}
    for path in sorted(f for f in measured.measured_files() if f.endswith(".py") and f in texts):
        lines = measured.contexts_by_lineno(path)
        units = functions(ast.parse(texts[path]).body)
        ran: dict[str, set[str]] = {}
        for name, function in units:
            ran.setdefault(name, set()).update(
                *(lines.get(n, ()) for n in range(function.body[0].lineno, (function.end_lineno or 0) + 1))
            )
        prints = joined((name, fingerprint(name, function)) for name, function in units)
        bodies[module_name(Path(path))] = {
            name: [prints[name], sorted(index[test] for test in by)] for name, by in ran.items() if by
        }
    return {"tests": tests, "bodies": bodies}


class Found(NamedTuple):
    """The record fast selects by, and where it came from, or why there is none."""

    record: Record | None
    said: str


def recorded(base: str, root: Path = chain.ROOT, *, sent: str | None = None) -> Found:
    """The record CI kept for the newest of the REACH commits on ``base``'s first-parent history that a
    remote branch holds, fetched once for every worktree: CI never ran a commit landed here alone. A commit
    kept here is read without asking GitHub; once GitHub fails to answer, only those are."""

    folder = kept(root)
    # A detached runner has different branches and may have no GitHub credentials.
    if sent is not None:
        if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sent) and (record := opened(folder / f"{sent}.json")):
            return Found(record, f"the sent CI record of tree {sent[:9]}")
        return Found(None, "no matching CI record arrived from the sender")
    ours = chain.answered("rev-list", "--first-parent", base, "--not", "--remotes", root=root)
    reach = (f"--skip={len(ours)}", f"--max-count={REACH}")
    trees = chain.answered("log", "--first-parent", *reach, "--format=%T", base, root=root)
    asking: str | None = None
    for back, tree in enumerate(trees):
        path = folder / f"{tree}.json"
        if not path.is_file() and asking is None:
            asking = fill(tree, path, root)
        if record := opened(path):
            return Found(
                record, f"the record CI kept of tree {tree[:9]}, {back} back from what GitHub has of {base[:9]}"
            )
    if asking:
        return Found(None, asking)
    return Found(None, f"CI kept none for the newest {len(trees)} commits GitHub has of {base[:9]}")


def opened(path: Path) -> Record | None:
    """The record at ``path``, or None where there is none: a concurrent download can retire the oldest
    record before it is opened."""

    with contextlib.suppress(FileNotFoundError):
        return Record(path)
    return None


def kept(root: Path = chain.ROOT) -> Path:
    """The folder of the records fetched from CI."""

    return chain.passes(root).parent / RECORDS


def fill(tree: str, path: Path, root: Path) -> str | None:
    """One worktree downloads and prunes. Others use the last record or source selection without waiting."""

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with (path.parent / "download.lock").open("a") as lock:
            if not turn.flocked(lock.fileno(), fcntl.LOCK_EX):
                return "another worktree is fetching a record"
            return None if path.is_file() else fetch(tree, path, root)
    except OSError as error:
        return f"cannot cache the test record ({error})"


def fetch(tree: str, path: Path, root: Path) -> str | None:
    """Keep at ``path`` the record CI kept of ``tree``, when it kept one. None unless GitHub failed to
    answer, which is said in words. Only a run of this repository's own branches counts: a fork's pull
    request runs no less than its own code."""

    def gh(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["gh", *args], cwd=root, capture_output=True, text=True, timeout=GITHUB_WAIT, check=False)

    name = ARTIFACT.format(tree)
    endpoint = "repos/{owner}/{repo}/actions/artifacts"
    try:
        listed = gh("api", "--method", "GET", endpoint, "-f", f"name={name}", "-f", "per_page=10")
        if listed.returncode:
            return failed(listed)
        runs = [
            artifact["workflow_run"]
            for artifact in json.loads(listed.stdout).get("artifacts", [])
            if not artifact.get("expired")
            and artifact["workflow_run"].get("head_repository_id") == artifact["workflow_run"].get("repository_id")
        ]
        if not runs:
            return None
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            got = gh("run", "download", str(runs[0]["id"]), "--name", name, "--dir", folder)
            if got.returncode:
                return failed(got)
            # Renamed in place, so a worktree reading it at once reads all of it or none.
            Path(folder, "record.json").replace(path)
    except OSError, subprocess.TimeoutExpired:
        return "GitHub did not answer"
    for old in sorted(path.parent.glob("*.json"), key=lambda each: each.stat().st_mtime)[:-KEPT]:
        old.unlink(missing_ok=True)
    return None


def failed(done: subprocess.CompletedProcess[str]) -> str:
    return f"GitHub did not answer: {(done.stderr.strip().splitlines() or ['gh failed'])[-1]}"


def said(found: Found, described: int = 0, tests: int = 0) -> str:
    """What fast's line on its selection says of the record it selected by."""

    if found.record is None:
        return f"no record of what each test ran ({found.said}), so the reach is read from the source alone"
    return (
        f"selected by {found.said}, which describes {described}/{tests} test modules; the rest, new or having"
        f" run a body changed since, take the reach read from the source"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tree", action="store_true", help="print the tree of the checkout as its files stand")
    parser.add_argument(
        "--write", nargs=3, metavar=("DATA", "TREE", "OUT"), help="write to OUT the record of DATA, run on TREE"
    )
    asked = parser.parse_args()
    if asked.tree:
        print(working_tree(chain.ROOT))
    elif asked.write:
        data, tree, out = Path(asked.write[0]), asked.write[1], Path(asked.write[2])
        measured = CoverageData(str(data))
        measured.read()
        record = recorded_from(measured, at_base(tree, sorted(measured.measured_files())))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record), encoding="utf-8")
        print(f"recorded what {len(set(record['tests']) - {''})} test modules ran, on tree {tree[:9]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
