"""What each test module ran: the record fast selects tests from (docs/Development.md, What `fast` runs).

A run of the suite under coverage.py keeps each line it runs under the test module running then (a dynamic
context, switched as each class sets up: hq/platform/core/run_report.py ``measuring``). The record keeps,
for each function body a test ran a line of, its module, its name and its fingerprint then (names.py
``fingerprint``), pytest-testmon's model: a body whose fingerprint differs in the tree now, or that is gone,
selects the tests that ran it, so the record answers on any tree. It is kept under the repository's common
git directory, so every worktree reads the one record.
"""

from __future__ import annotations

import argparse
import ast
import json
import shutil
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

from coverage import CoverageData

from tools.gate import chain
from tools.gate.names import Statement, at_base, fingerprint, functions, module_name
from tools.gate.tree import working_tree

# Where the record is kept, under the common git directory.
RECORD = ("severino", "test-map.json")
# The task that records it.
TASK = "fast:map"


class Record:
    """Each body a test module ran, by module and name, with its fingerprint as it ran, and each module the
    run measured (one none of whose bodies ran holds none)."""

    def __init__(self, path: Path):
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


def kept(root: Path = chain.ROOT) -> Path:
    return chain.passes(root).parent.joinpath(*RECORD[1:])


def recorded(root: Path = chain.ROOT) -> Record | None:
    """The record, when one is kept."""

    return Record(path) if (path := kept(root)).is_file() else None


def said(record: Record | None, described: int = 0, tests: int = 0) -> str:
    """What fast's line on its selection says of the record it selected by."""

    if record is None:
        return f"no record of what each test ran, so the reach is read from the source alone: `mise run {TASK}`"
    return (
        f"selected by the record of what each test ran, which describes {described}/{tests} test modules; the"
        f" rest, new or having run a body changed since, take the reach read from the source"
        f" (`mise run {TASK}` renews it)"
    )


def keep(record: Path, root: Path = chain.ROOT) -> None:
    """Keep the file ``record`` as the record, in place of the one before it."""

    # One the second machine sent back comes from a temporary folder, which may be another disk.
    shutil.move(record, kept(root))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tree", action="store_true", help="print the tree of the checkout as its files stand")
    parser.add_argument("--keep", nargs=2, metavar=("DATA", "TREE"), help="keep the record of DATA, run on TREE")
    asked = parser.parse_args()
    if asked.tree:
        print(working_tree(chain.ROOT))
    elif asked.keep:
        data, tree = Path(asked.keep[0]), asked.keep[1]
        measured = CoverageData(str(data))
        measured.read()
        record = recorded_from(measured, at_base(tree, sorted(measured.measured_files())))
        written = data.with_name("record.json")
        written.write_text(json.dumps(record), encoding="utf-8")
        keep(written)
        print(f"recorded what {len(set(record['tests']) - {''})} test modules ran, on tree {tree[:9]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
