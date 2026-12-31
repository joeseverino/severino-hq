"""A gate's last line names what failed and the command that reruns just that, so nobody reads back through its output.

`python -m tools.gate.verdict <name> <command...>` runs the command and exits as it did. `var/gate/<name>.log`
holds all it printed, and `var/gate/<name>.txt` the tree it judged, the verdict line, and why each task and test
failed (docs/Development.md, The gates). How long a task took is `mise tasks history`'s to say, and what one
that passed printed `mise tasks log`'s.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from tools.gate.tree import working_tree

ROOT = Path(__file__).resolve().parents[2]
# The folder a gate's test runs write their failed tests into, a JSON list of
# FailedTest records per run (hq/platform/core/run_report.py, which this
# helper does not import, so it runs where only tools/ is).
REPORTS = "HQ_TEST_REPORTS"
# A file each command is handed, where it may say what it judged, for a gate
# whose name alone does not (the pages and widths a survey drew): its first
# line joins the verdict line when the command failed, and every line is kept.
DETAIL = "HQ_GATE_DETAIL"
# A file each command is handed for the one command that runs again what it
# failed, for failures no task or test label reruns (a look with its flags).
RERUN = "HQ_GATE_RERUN"
# The folder verdicts are kept in, and the checkout a gate judges, where not
# this one's: every process a gate starts inherits both.
VERDICTS = Path(os.environ.get("HQ_GATE_VERDICTS") or ROOT / "var" / "gate")
JUDGED = Path(os.environ.get("HQ_GATE_TREE") or ROOT)
# The verdict file's first line: the tree the gate judged, or UNSETTLED when
# the checkout changed while it ran, or git could not say.
TREE_LINE = "tree {}"
UNSETTLED = "-"
# A terminal escape sequence, which a CI runner's tools print into a pipe.
ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# A traceback's frame in code of the test's own, not of unittest's asserts.
OWN_FRAME = re.compile(r'^  File "(?![^"]*/unittest/)')
# How many of a failed task's last lines, and of a traceback's first, are kept.
TAIL, TRACEBACK = 40, 60
# Past this many failing tests the line names the first few and counts the rest,
# and the rerun names their classes.
SHOWN = 10
# How many error annotations GitHub shows of one step, how many of a failed task's last lines one holds, and
# where a line is cut, so the whole stays under the 4,096 characters the runner keeps of a message.
ANNOTATED, ANNOTATED_LINES, ANNOTATED_WIDTH = 10, 24, 150
# The command that reruns a test by label, by the task or gate it failed under.
TESTS_RERUN = {"test:composed": "mise run test --composed"}
TEST_RERUN = "mise run test"
MISE_RUN = "mise run "
# How the test loader names a module that raised on import.
FAILED_IMPORT = "unittest.loader._FailedTest."


@dataclass(frozen=True)
class FailedTest:
    test: str
    exception: str = ""
    traceback: str = ""
    # The mise task whose run failed it.
    task: str = ""

    def __str__(self) -> str:
        return f"{self.test}: {self.exception}" if self.exception else self.test

    @property
    def label(self) -> str:
        """The label that runs it again: its id, a class fixture's class, an unimported module."""

        if fixture := re.fullmatch(r"\w+ \(([\w.]+)\)", self.test):
            return fixture[1]
        return self.test.split(" ", 1)[0].removeprefix(FAILED_IMPORT)

    def why(self, *, whole: bool) -> list[str]:
        """Its traceback, or that from its last frame in the test's own code on, where the failing line is."""

        lines = self.traceback.splitlines()
        own = [at for at, line in enumerate(lines) if OWN_FRAME.match(line)]
        said = lines[own[-1] :] if own and not whole else lines
        return [
            "",
            f"{self.test} ended on:",
            *(said[:TRACEBACK] or [self.exception]),
            *["..."] * (len(said) > TRACEBACK),
        ]


@dataclass
class Step:
    """One command a gate ran, and what failed in it."""

    label: str
    # What reruns a failure that names no task or test.
    command: list[str] = field(default_factory=list)
    code: int = 0
    tasks: list[str] = field(default_factory=list)
    tests: list[FailedTest] = field(default_factory=list)
    # The last lines of each failed task but one whose failed tests say why, or else the command's own.
    ended: dict[str, list[str]] = field(default_factory=dict)
    # What the command said through DETAIL and RERUN.
    detail: list[str] = field(default_factory=list)
    again: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0

    def failures(self) -> list[str]:
        """What failed, as the verdict line names it: every task, and the first of its tests."""

        more = len(self.tests) - SHOWN
        tests = ", ".join(failed.test for failed in self.tests[:SHOWN]) + (f" and {more} more" if more > 0 else "")
        return [*self.tasks, *([f"tests: {tests}"] if tests else [])] or [self.label]

    def why(self, *, whole: bool) -> list[str]:
        """Each failed task's last lines, then each failed test's traceback, or the first SHOWN's last frames."""

        ended = [line for task, said in self.ended.items() for line in ("", f"{task} ended on:", *said)]
        tests = self.tests if whole else self.tests[:SHOWN]
        return ended + [line for failed in tests for line in failed.why(whole=whole)]

    def reruns(self, name: str, tests: str) -> list[str]:
        """What runs again just what failed: what the step said, else each failed task, and the failed tests
        by label rather than the task that ran them, else the step's own command."""

        if self.again or not (self.tasks or self.tests):
            return [self.again or shlex.join(self.command)]
        labels: dict[str, list[str]] = {}
        for failed in self.tests:
            command = tests or TESTS_RERUN.get(failed.task) or TESTS_RERUN.get(name, TEST_RERUN)
            labels.setdefault(command, []).append(failed.label)
        named = [f"{command} {shlex.join(narrowed(each))}" for command, each in labels.items()]
        return [*(MISE_RUN + task for task in self.ended), *named]

    def by_gate(self, name: str) -> dict[str, Step]:
        """The step cut to each gate that failed in it: a task with its last lines, or the failed tests of the
        task that ran them."""

        gates = {
            task: replace(self, tasks=self.tasks and [task], tests=[], ended={task: said})
            for task, said in self.ended.items()
        }
        for failed in self.tests:
            gates.setdefault(failed.task or name, replace(self, tasks=[], tests=[], ended={})).tests.append(failed)
        return gates


def last_lines(text: str) -> list[str]:
    said = (ESCAPE.sub("", line) for line in text.splitlines() if line.strip())
    # mise writes a task's own command first, which its name already says.
    return [line for line in said if not line.startswith("$ ")][-TAIL:]


def narrowed(labels: list[str]) -> list[str]:
    """The labels, or past SHOWN of them their classes, so the rerun stays one line."""

    if len(labels) > SHOWN:
        labels = [re.sub(r"\.test[^.]*$", "", label) for label in labels]
    return list(dict.fromkeys(labels))


def rerun(name: str, steps: list[Step], tests: str = "") -> str:
    """The commands that run again just what failed, every `mise run` among them one, `:::` between its runs."""

    commands = dict.fromkeys(command for step in steps if not step.ok for command in step.reruns(name, tests))
    runs = [command.removeprefix(MISE_RUN) for command in commands if command.startswith(MISE_RUN)]
    others = [command for command in commands if not command.startswith(MISE_RUN)]
    return "; ".join([*([MISE_RUN + "-c " * (len(runs) > 1) + " ::: ".join(runs)] if runs else []), *others])


def github_errors(name: str, steps: list[Step], tests: str) -> list[str]:
    """GitHub's error for each gate that failed: the command that reruns it, then its failed tests or its last
    lines. Past ANNOTATED the last one names the rest."""

    gates = [each for step in steps if not step.ok for each in step.by_gate(name).items()]
    shown = gates if len(gates) <= ANNOTATED else gates[: ANNOTATED - 1]
    said = []
    for gate, step in shown:
        lines = [*map(str, step.tests[:SHOWN]), *[f"and {len(step.tests) - SHOWN} more"] * (len(step.tests) > SHOWN)]
        lines += [line for tail in step.ended.values() for line in tail[-ANNOTATED_LINES:]]
        said.append(annotation(gate, [f"Rerun: {rerun(name, [step], tests)}", *lines]))
    if left := [gate for gate, _ in gates[len(shown) :]]:
        said.append(annotation(f"{len(left)} more gates failed", [", ".join(left)]))
    return said


def annotation(title: str, lines: list[str]) -> str:
    """GitHub's workflow command for an error, its marks escaped as the runner reads them back."""

    said = "\n".join(line if len(line) <= ANNOTATED_WIDTH else f"{line[:ANNOTATED_WIDTH]}..." for line in lines)
    title, said = (text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A") for text in (title, said))
    return f"::error title={title.replace(':', '%3A').replace(',', '%2C')}::{said}"


def before(kept: Path) -> None:
    """Move the last run's file to <name>.prev beside it, unless another run closing now has."""

    with contextlib.suppress(FileNotFoundError):
        kept.replace(kept.with_stem(f"{kept.stem}.prev"))


class Gate:
    """One gate's run, opened before anything it prints and closed on its verdict.

    Its first line names where the verdict and the log are kept, since a cut
    copy always shows the head. The kept file opens on the tree the gate
    judged, read as it opens and closes, so a pass is attested from the file
    alone.
    """

    def __init__(self, name: str, root: Path = JUDGED) -> None:
        self.name, self.root, self.started = name, root, time.monotonic()
        self.tree = tree_now(root)
        stem = re.sub(r"[^\w.-]+", "-", name).strip("-")
        self.path, self.log = VERDICTS / f"{stem}.txt", VERDICTS / f"{stem}.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        # mise keeps one run of a task, so a failure a rerun would write over is moved beside it.
        before(self.log)
        self.log.write_bytes(b"")
        # A CI job's log is the only one kept of it, and a person at a terminal follows the run, or debugs in it.
        self.shows_all = bool(os.environ.get("CI")) or sys.stdout.isatty()
        print(
            f"[{name}] all the run printed: {self.log}; verdict: the last line, kept whole in {self.path}", flush=True
        )

    def restart(self) -> None:
        """Judge the checkout as it stands now: a gate that rewrites it first
        (fast's fixes) judges what it left."""

        self.tree = tree_now(self.root)

    def run(self, label: str, cmd: list[str], cwd: Path = ROOT) -> Step:
        """Run a command, all it prints kept in the log, and gather what failed in it."""

        step = Step(label, cmd)
        # Under another gate its folder is inside that one's, which so reads the same failed tests.
        outer = os.environ.get(REPORTS)
        with tempfile.TemporaryDirectory(prefix="gate-", dir=outer, delete=not outer) as folder:
            detail, again, report = (Path(folder, name) for name in ("detail.txt", "rerun.txt", "mise.report"))
            env = os.environ | {"PYTHONUNBUFFERED": "1", "MISE_TASK_LOGS": "1"}
            env |= {REPORTS: folder, DETAIL: str(detail), RERUN: str(again)}
            # CI's toolchain has mise print a gate's lines bare; the tasks under it keep their labels.
            env.pop("MISE_TASK_OUTPUT", None)
            mise: list[str] = []
            if "mise" in cmd:
                at = cmd.index("run", cmd.index("mise"))
                mise = cmd[:at]
                output = [] if self.shows_all else ["--output", "summary"]
                cmd = [*mise, "run", "--report-file", str(report), *output, *cmd[at + 1 :]]
            step.code, printed = self.printed(cmd, cwd, env)
            for path in sorted(Path(folder).rglob("*.json")):
                step.tests += [FailedTest(**record) for record in json.loads(path.read_text(encoding="utf-8"))]
            if report.is_file():
                tasks = json.loads(report.read_text(encoding="utf-8"))["tasks"]
                step.tasks = list(dict.fromkeys(task["name"] for task in tasks if task["status"] == "failed"))
            step.detail = detail.read_text(encoding="utf-8").splitlines() if detail.is_file() else []
            step.again = again.read_text(encoding="utf-8").strip() if again.is_file() else ""
        for task in step.tasks:
            if task not in [failed.task for failed in step.tests]:
                kept = subprocess.run([*mise, "tasks", "log", task], cwd=cwd, stdout=subprocess.PIPE, check=False)
                step.ended[task] = last_lines(kept.stdout.decode(errors="replace")) or last_lines(printed)
        if not (step.ok or step.tasks or step.tests):
            step.ended[label] = last_lines(printed)
        return step

    def printed(self, cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str]:
        """The command's exit and what it printed, into the log, and on the screen where that shows all."""

        start = self.log.stat().st_size
        with (
            self.log.open("ab", buffering=0) as log,
            subprocess.Popen(
                cmd, cwd=cwd, env=env, stdout=subprocess.PIPE if self.shows_all else log, stderr=subprocess.STDOUT
            ) as proc,
        ):
            try:
                # Chunks, not lines: the runner's progress dots arrive without a newline.
                while proc.stdout and (chunk := os.read(proc.stdout.fileno(), 65536)):
                    log.write(chunk)
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                code = proc.wait()
            except BaseException as stopped:
                # The terminal's interrupt reached the command too.
                if not isinstance(stopped, KeyboardInterrupt):
                    proc.terminate()
                proc.wait()
                raise
        return code, self.log.read_bytes()[start:].decode(errors="replace")

    def close(
        self, steps: list[Step], passed: str = "", failed: str = "", outcome: str = "FAILED", tests: str = ""
    ) -> None:
        """Print why each task and test failed, then the verdict, ending on the command that reruns them, and
        keep both. ``tests`` is the command a failed test reruns under, when it is not ``mise run test``."""

        broke = [step for step in steps if not step.ok]
        elapsed = f"{time.monotonic() - self.started:.1f}s"
        line = f"[{self.name}] passed in {elapsed}{passed}"
        if broke:
            named = [step.detail[0] for step in broke if step.detail] + [
                each for step in broke for each in step.failures()
            ]
            again = rerun(self.name, broke, tests)
            line = f"[{self.name}] {outcome} in {elapsed}: {'; '.join(named)}{failed}; rerun: {again}"
        self.keep(steps, line)
        # A gate under another leaves GitHub's errors to it, which names what failed in both.
        if broke and os.environ.get("GITHUB_ACTIONS") and not os.environ.get(REPORTS):
            print(*github_errors(self.name, broke, tests), sep="\n")
        if why := [each for step in broke for each in step.why(whole=False)]:
            print(*why, "", sep="\n")
        print(f"[{self.name}] all the run printed in {self.log}; verdict kept in {self.path}")
        print(line, flush=True)

    def keep(self, steps: list[Step], line: str) -> None:
        """Write the verdict file, and the verdict as the log's last line."""

        judged = self.tree if self.tree and self.tree == tree_now(self.root) else UNSETTLED
        kept = [TREE_LINE.format(judged), line, *(said for step in steps for said in step.detail)]
        for step in steps:
            kept += [*map(str, step.tests), *step.why(whole=True)] if not step.ok else []
        # Whole beside it first, so a reader never sees half of one.
        whole = self.path.with_name(f"{self.path.name}.{os.getpid()}")
        whole.write_text("\n".join(kept) + "\n", encoding="utf-8")
        before(self.path)
        whole.replace(self.path)
        with self.log.open("a", encoding="utf-8") as log:
            log.write(f"{line}\n")


def tree_now(root: Path) -> str | None:
    """The checkout's tree as it stands, or None where git cannot say (no repository, no git)."""

    try:
        return working_tree(root)
    except (OSError, subprocess.CalledProcessError):
        return None


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        sys.exit("usage: python -m tools.gate.verdict <name> <command...>")
    name, *command = argv
    gate = Gate(name)
    try:
        step = gate.run(name, command)
    except KeyboardInterrupt:
        return 130
    gate.close([step])
    return step.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
