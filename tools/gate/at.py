"""The test task: manage.py test on the labels named, here or at another ref,
closing on the line tools/gate/verdict.py prints.

mise parses the task's arguments (its usage in mise-tasks/test.toml) and this
reads what it parsed. What `--at` and `--keep` do is the task's help
(`mise run test --help`).
"""

import fnmatch
import json
import os
import shlex
import signal
import sys
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Self

from hq.config.sandbox import DATABASE, isolate
from hq.platform.application.ui import counted
from tools.gate.verdict import FAILED_IMPORT, REPORTS, Gate, Step
from tools.task import (
    RefError,
    Usage,
    changed_tests,
    commit_of,
    git,
    is_test_file,
    overlay,
    usage,
    worktree,
)

ROOT = Path(__file__).resolve().parents[2]
# Everything after it is the developer's, so a later --parallel or -k wins.
TEST = ["manage.py", "test", "--noinput", "--parallel", "auto"]
# The ref's own dependencies, as `mise run test` installs them here.
UV_RUN = ["uv", "run", "--group", "browser", "--group", "fuzz", "python"]
IMPORT_ERROR = "ImportError: Failed to import test module:"
UNIMPORTED = 3
# Imports the module each label names, as written, in the ref's environment
# before its suite starts. The suite imports lazily (hq/config/imports.py), so a
# name a label's module imports that the ref lacks raises only once a test, or
# a parallel worker unpickling one, first uses it: read as a failing test, or a
# pool whose workers die and restart. Imported here first, it reads as the
# label that does not import, recorded as the loader records a module that
# raised on import. A label naming no module of the tree (an option's value, a
# directory) is left to the suite. Its arguments: the record's test prefix, its
# exception's, the variable naming the record's folder, then the labels.
IMPORTS = """
import importlib, json, os, pathlib, re, sys, traceback
prefix, said, folder, *labels = sys.argv[1:]
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "hq.config.settings")
import django
django.setup()
records = []
for label in labels:
    parts = [part for part in re.split(r"[/.]", label.removesuffix(".py")) if part]
    found = (
        end for end in range(len(parts), 0, -1)
        if pathlib.Path(*parts[:end]).with_suffix(".py").is_file()
        or pathlib.Path(*parts[:end], "__init__.py").is_file()
    )
    if (end := next(found, None)) is None:
        continue
    try:
        importlib.import_module(".".join(parts[:end]))
    except ImportError as error:
        traceback.print_exc()
        print(f"{said} {label}", flush=True)
        records.append({"test": prefix + label, "exception": f"{said} {label}: {error}", "traceback": traceback.format_exc()})
if records and os.environ.get(folder):
    pathlib.Path(os.environ[folder], "imports.json").write_text(json.dumps(records))
sys.exit(bool(records))
"""
# Django's default discovery pattern: a file it finds tests in on its own.
TEST_MODULE = "test*.py"
# The Go module, and the Go gate's command (test:controller's) up to its packages.
GO = "controller"
GO_TEST = [
    "gotestsum",
    "--format",
    "standard-quiet",
    "--raw-command",
    "--",
    "go",
    "-C",
    GO,
    "test",
    "-json",
    "-count=1",
]
# Where gotestsum writes the go test events it renders (`go doc cmd/test2json`).
GO_EVENTS = "GOTESTSUM_JSONFILE"
# The shell suites, each run through the task lint:shell runs them with, which
# says which shells a suite runs under (mise-tasks/lint/shell/suites).
SHELL_SUITES = "tests/shell"
SHELL_SUITE = "test-*.sh"
SHELL_TASK = "lint:shell:suites"
MISE = ["mise"]
# A folder of fixtures a test reads by path, from any tree: Go's convention, which go build skips
# (`go help packages`), and a Python test may read another tree's (a case table the controller shares).
TESTDATA = "testdata"


class KeepRefused(Exception):
    """A --keep names no test file this tree changed from the ref and the ref has a copy of."""


def is_testdata(path: str) -> bool:
    """A file under a ``testdata/`` folder: support of every suite, never a test module."""

    return TESTDATA in Path(path).parts[:-1]


def is_python_test_file(path: str) -> bool:
    """A file the Python suite runs or reads: a test file (``is_test_file``), or any tree's testdata."""

    return is_test_file(path) or is_testdata(path)


def is_go_test_file(path: str) -> bool:
    """A file the controller's tests are built from: a ``_test.go`` file, one under ``testdata/``, or one of a
    package of test support, which Go names for what it fakes (``connecttest``)."""

    parts = Path(path).parts
    if parts[:1] != (GO,):
        return False
    if path.endswith("_test.go") or is_testdata(path):
        return True
    return path.endswith(".go") and any(part.endswith("test") for part in parts[1:-1])


def is_go_test_module(path: str, _labels: list[str]) -> bool:
    """A file go test compiles into its package's tests; any other Go test file is support."""

    return path.endswith("_test.go") and not is_testdata(path)


def is_shell_test_file(path: str) -> bool:
    """A file under tests/shell: a suite, or a fake or fixture one reads."""

    return Path(path).parts[:2] == tuple(Path(SHELL_SUITES).parts)


def is_shell_suite(path: str, _labels: list[str] | None = None) -> bool:
    """A suite lint:shell runs, ``tests/shell/test-*.sh``; anything else under tests/shell is its support."""

    normal = Path(os.path.normpath(path))
    return normal.parent.as_posix() == SHELL_SUITES and fnmatch.fnmatch(normal.name, SHELL_SUITE)


def shell_command(suites: list[str], tree: Path) -> list[str]:
    """The command that runs the suites as lint:shell does, read from ``tree``, the task from this checkout,
    so the gate's environment runs them."""

    return [*MISE, "-C", str(ROOT), "run", SHELL_TASK, *(str(tree / os.path.normpath(suite)) for suite in suites)]


def is_test_module(path: str, labels: list[str]) -> bool:
    """Whether ``path`` holds tests: Django finds it on its own, or a label names it or something in it."""

    if is_testdata(path):
        return False
    module = path.removesuffix(".py").replace("/", ".")
    named = (label.removesuffix(".py").replace("/", ".") for label in labels)
    return fnmatch.fnmatch(Path(path).name, TEST_MODULE) or any(
        label == module or label.startswith(f"{module}.") for label in named
    )


@dataclass
class Layout:
    """What the ref's worktree takes from this tree, and the test files it keeps as the ref has them.

    The summary names apart the support whose copy at the ref this tree's replaced, since a run that
    replaced the code a test holds tests this tree's code, not the ref's,
    and may pass for it. Which support is that code and which a fixture the new test needs is the developer's to
    say (``--keep``): a fixture held at the ref fails the new test for a reason the fix never touched,
    which reads as the proof it is not. A test module is kept the same way, so a new test can run beside
    a test module whose fakes or helpers the fix changed."""

    present: list[str]
    deleted: list[str]
    support: list[str]
    kept: list[str]
    module: tuple[str, str] = ("test module", "test modules")
    # Support this tree adds, which the ref has no copy of.
    new: list[str] = field(default_factory=list)

    def summary(self) -> str:
        modules = len(self.present) + len(self.deleted) - len(self.support)
        replaced = [
            f"{path} (deleted here)" if path in self.deleted else path for path in self.support if path not in self.new
        ]
        said = counted(modules, *self.module) + " from this tree"
        if replaced:
            said += f"; not test modules, laid over the ref's own: {', '.join(replaced)} (--keep <path> runs the ref's)"
        if self.new:
            said += f"; support new in this tree: {', '.join(self.new)}"
        kept = f"; kept at the ref: {', '.join(self.kept)}" if self.kept else ""
        return f"{said}{kept}"


def layout(
    present: list[str],
    deleted: list[str],
    keep: list[str],
    labels: list[str],
    is_module: Callable[[str, list[str]], bool] = is_test_module,
    module: tuple[str, str] = ("test module", "test modules"),
    new: Collection[str] = (),
) -> Layout:
    """Every changed test file laid over the ref but those ``keep`` names, which stay as the ref has them,
    refusing a keep that names no changed test file, one the ref lacks, or the only test modules this tree
    has; ``new`` is the changed files the ref has no copy of."""

    changed = {*present, *deleted}
    support = sorted(path for path in changed if not is_module(path, labels))
    for path in keep:
        if path not in changed:
            raise KeepRefused(f"{path} is no test file this tree changed from the ref, so there is nothing to keep")
        if path in new:
            raise KeepRefused(f"{path} is new in this tree, so there is nothing at the ref to keep")
    left = [path for path in changed if is_module(path, labels) and path not in keep]
    if not left and (held := sorted({path for path in keep if is_module(path, labels)})):
        raise KeepRefused(
            f"{', '.join(held)} holds this tree's tests, so keeping it lays out none from this tree and "
            f"this run proves nothing: the proof is the same command without --keep {' --keep '.join(held)}"
        )
    return Layout(
        present=[path for path in present if path not in keep],
        deleted=[path for path in deleted if path not in keep],
        support=[path for path in support if path not in keep],
        kept=sorted(set(keep)),
        module=module,
        new=[path for path in support if path in new],
    )


@dataclass(frozen=True)
class Suite:
    """One language's tests as a run at a ref takes them: the command for its arguments in the ref's
    worktree, which changed files are its tests and which of those are support, and how a run that never
    reached the ref's code reads (``unrun`` returns what the closing line adds, or None for a run that did)."""

    command: Callable[[list[str], Path], list[str]]
    is_test: Callable[[str], bool]
    is_module: Callable[[str, list[str]], bool]
    module: tuple[str, str]
    flags: tuple[str, ...]
    outcome: str
    unrun: Callable[[Step, list[str], Path], str | None]
    # The variable that names a file the command writes its events to, which ``unrun`` is handed.
    events: str = ""
    # The command that imports the labels in the ref's worktree before the suite runs, or None for none.
    imports: Callable[[list[str], Path], list[str] | None] = lambda *_: None


def import_command(labels: list[str], tree: Path) -> list[str] | None:
    """IMPORTS on the labels, with the ref's own interpreter, where the ref's suite is Django's (it has
    a manage.py, whose settings IMPORTS sets up)."""

    if not labels or not (tree / "manage.py").is_file():
        return None
    return [*UV_RUN, "-c", IMPORTS, FAILED_IMPORT, IMPORT_ERROR, REPORTS, *labels]


def python_suite() -> Suite:
    return Suite(
        imports=import_command,
        command=lambda args, _tree: [*UV_RUN, *TEST, *args],
        is_test=is_python_test_file,
        is_module=is_test_module,
        module=("test module", "test modules"),
        flags=(),
        outcome="DOES NOT IMPORT at the ref, so no test ran on its code",
        unrun=python_unrun,
    )


def go_suite() -> Suite:
    return Suite(
        command=lambda args, _tree: [*GO_TEST, *args],
        is_test=is_go_test_file,
        is_module=is_go_test_module,
        module=("Go test file", "Go test files"),
        flags=("--go",),
        outcome="DOES NOT BUILD at the ref, so no test ran on its code",
        unrun=go_unrun,
        events=GO_EVENTS,
    )


def shell_suite() -> Suite:
    """The suites the arguments name, the ref's own scripts under them; a suite reaches nothing it could
    fail to load, so every failure is the suite's."""

    return Suite(
        command=shell_command,
        is_test=is_shell_test_file,
        is_module=is_shell_suite,
        module=("shell suite", "shell suites"),
        flags=(),
        outcome="FAILED",
        unrun=lambda *_: None,
    )


def shell_run(typed: Typed) -> bool:
    """Whether the arguments name shell suites, refusing them beside anything else."""

    if not any(map(is_shell_suite, typed.args)):
        return False
    if typed.go or not all(map(is_shell_suite, typed.args)):
        raise ValueError(
            f"a shell suite ({SHELL_SUITES}/{SHELL_SUITE}) runs as {SHELL_TASK} runs it, so name only suites, "
            "without --go or a test option"
        )
    return True


def python_unrun(step: Step, labels: list[str], _events: Path) -> str | None:
    return unproven(shlex.join(["mise", "run", "test", *labels])) if unimported(step) else None


def go_unrun(_step: Step, _labels: list[str], events: Path) -> str | None:
    """The packages go test could not build, from the FailedBuild of its fail events."""

    unbuilt = sorted(set(unbuilt_packages(events)))
    if not unbuilt:
        return None
    return f"; {', '.join(unbuilt)}" + unproven("mise run test --go on those packages")


def unbuilt_packages(events: Path) -> list[str]:
    if not events.is_file():
        return []
    found = []
    for line in events.read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:  # noqa: S112 - a line go test wrote that is no JSON is no event
            continue
        if isinstance(event, dict) and event.get("Action") == "fail" and event.get("FailedBuild"):
            found.append(str(event["FailedBuild"]))
    return found


def run_at(ref: str, keep: list[str], args: list[str], suite: Suite | None = None) -> int:
    suite = suite or python_suite()
    commit = commit_of(ref, ROOT)
    gate = Gate(f"test at {ref} ({commit[:12]})")
    labels = [arg for arg in args if not arg.startswith("-")]
    present, deleted = changed_tests(commit, ROOT, suite.is_test)
    laid = layout(present, deleted, keep, labels, suite.is_module, suite.module, new_at(commit, present))
    # A run folder for everything the ref's runs write, its worktree among them, as a test run has,
    # since a ref older than the gate's sandbox writes its database and scratch to TMPDIR.
    isolate(os.environ.get(DATABASE, ""))
    with worktree(commit, ROOT, lint_tools=True) as tree:
        overlay(tree, laid.present, laid.deleted, ROOT)
        # The ref's own environment: uv refuses this one's, and says so, once it is outside it.
        os.environ.pop("VIRTUAL_ENV", None)
        events = tree.parent / "events.json"
        if suite.events:
            os.environ[suite.events] = str(events)
        step = run_suite(gate, suite, args, labels, tree)
        unrun = suite.unrun(step, labels, events)
    keeps = (word for path in laid.kept for word in ("--keep", path))
    at_ref = ["mise", "run", "test", "--at", ref, *keeps, *suite.flags]
    # A run that names no test reruns as typed.
    step.command = [*at_ref, *args]
    said, rerun = f"with {laid.summary()}", shlex.join(at_ref)
    if unrun is not None:
        gate.close([step], failed=f"{unrun}; {said}", outcome=suite.outcome, tests=rerun)
        return UNIMPORTED
    gate.close([step], passed=f", {said}", failed=f"; {said}", tests=rerun)
    return step.code


def run_suite(gate: Gate, suite: Suite, args: list[str], labels: list[str], tree: Path) -> Step:
    """The suite's run in the ref's worktree, or the import of its labels when one of them does not import
    there. An import that fails for another reason (the ref's settings) leaves the verdict to the suite."""

    if (imports := suite.imports(labels, tree)) and (step := gate.run(gate.name, imports, cwd=tree)).tests:
        return step
    return gate.run(gate.name, suite.command(args, tree), cwd=tree)


def unproven(run: str) -> str:
    """What a run that reached none of the ref's code says: it proves nothing, and the proof that does."""

    return f"; this run proves nothing: break the fix in this tree and run {run}, which must fail, then restore the fix"


def new_at(commit: str, present: list[str]) -> list[str]:
    """The paths of ``present`` the commit has no file at."""

    return [path for path in present if not at_commit(commit, path)]


def at_commit(commit: str, path: str) -> bool:
    """Whether the commit has a file at ``path``, asked by the path itself, since a list git prints quotes some names."""

    try:
        git("cat-file", "-e", f"{commit}:{path}", root=ROOT)
    except RefError:
        return False
    return True


def unimported(step: Step) -> bool:
    """Whether a label's module raised on import at the ref; its name then stands for the module the loader tried."""

    failed = [
        each for each in step.tests if each.test.startswith(FAILED_IMPORT) and each.exception.startswith(IMPORT_ERROR)
    ]
    step.tests = [
        replace(each, test=each.test.removeprefix(FAILED_IMPORT)) if each in failed else each for each in step.tests
    ]
    return bool(failed)


@dataclass(frozen=True)
class Typed:
    """The task's arguments as mise parsed them: ``at`` is None without --at,
    and ``args`` is the labels and manage.py test's options in the order typed."""

    at: str | None = None
    keep: list[str] = field(default_factory=list)
    args: list[str] = field(default_factory=list)
    go: bool = False

    @classmethod
    def from_usage(cls, given: Usage) -> Self:
        return cls(
            at=given.text("at") if given.given("at") else None,
            keep=list(given.repeated("keep")),
            args=list(given.repeated("arguments")),
            go=given.switch("go"),
        )


def rooted(path: str) -> str:
    """A --keep path, from the checkout's root."""

    return Path(os.path.relpath(path, ROOT) if Path(path).is_absolute() else os.path.normpath(path)).as_posix()


def stop(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def run_here(argv: list[str], *, go: bool = False, shell: bool = False) -> int:
    gate = Gate("test")
    if go:
        # go test takes no package for controller/ itself, which holds none.
        command = [*GO_TEST, *(argv if any(arg.startswith("./") for arg in argv) else ["./...", *argv])]
    elif shell:
        command = shell_command(argv, ROOT)
    else:
        command = [sys.executable, *TEST, *argv]
    try:
        step = gate.run("test", command)
    except KeyboardInterrupt:
        return 130
    step.command = ["mise", "run", "test", *(["--go"] if go else []), *argv]
    gate.close([step])
    return step.code


def main(typed: Typed) -> int:
    signal.signal(signal.SIGTERM, stop)
    try:
        shell = shell_run(typed)
    except ValueError as error:
        print(f"mise run test: {error}", file=sys.stderr)
        return 2
    if typed.at is None:
        return run_here(typed.args, go=typed.go, shell=shell)
    if not typed.at or not all(typed.keep):
        print("mise run test: --at and --keep each need a value", file=sys.stderr)
        return 2
    suite = go_suite() if typed.go else shell_suite() if shell else python_suite()
    try:
        return run_at(typed.at, [rooted(path) for path in typed.keep], typed.args, suite)
    except (RefError, KeepRefused) as error:
        print(f"test --at {typed.at}: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(Typed.from_usage(usage())))
