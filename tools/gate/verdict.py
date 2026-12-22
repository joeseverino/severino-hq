"""A gate's last lines name what failed and the command that reruns just that, so nobody reads back through its output.

`var/gate/<name>.txt` keeps the lines whole beside the run before it, and
`var/gate/<name>.log` all the run printed (docs/Development.md, The gates).
`python -m tools.gate.verdict <name> <command...>` runs one command so, and
`--step <label> <command...>...` several.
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
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from tools.gate.tree import working_tree

ROOT = Path(__file__).resolve().parents[2]
# The folder a step's test runs write their failed tests into, a JSON list of
# FailedTest records per run (hq/platform/core/run_report.py, which this
# helper does not import, so it runs where only tools/ is). GateVerdictTests
# runs that runner's record under a gate, which holds the two to one shape.
REPORTS = "HQ_TEST_REPORTS"
# A file each command is handed, where it may say what it judged, for a gate
# whose name alone does not (the pages and widths a survey drew): its first
# line, what the judging came to, joins the verdict line when the step failed,
# and every line is kept under it.
DETAIL = "HQ_GATE_DETAIL"
# A file each command is handed for the one command that runs again what it
# failed, for a command whose failures no task or test label reruns (a look
# that reads its task's flags): it stands for that step in the rerun.
RERUN = "HQ_GATE_RERUN"
# The report mise writes of the run a command starts (`mise run --report-file`):
# each task the run scheduled, with its status and duration. mise hands the
# variable to no task, so only the outermost run writes it.
RUN_REPORT = "MISE_TASK_REPORT_FILE"
# mise keeps each task's last output (`mise tasks log`), where a failed task's
# last lines are read.
TASK_LOGS = "MISE_TASK_LOGS"


# The line once a run that waited holds the heavy turn, the wait as mise
# writes one (4.2s, 3m02s, 2h01m): mise's for a task's locks, every lock the
# task holds named (src/task/task_lock.rs, held_names), and tools/gate/turn.py's
# for a share of it.
WAITED = re.compile(
    r"^(?:\[[^\]\s]+\] )*got (?:locks? [\w.:-]+(?:, [\w.:-]+)*|a share of \d+) after ((?:\d+(?:\.\d+)?[hms])+)\s*$"
)
PART = re.compile(r"(\d+(?:\.\d+)?)([hms])")
SPAN = {"h": 3600.0, "m": 60.0, "s": 1.0}
# The runner's heading over a failed test's traceback, under the task whose
# run printed it: the test's id is in the parentheses.
FAILED_UNDER = re.compile(r"^(?:\[[^\]\s]+\] )*\[([^\]\s]+)\] (?:FAIL|ERROR): \S+ \(([^)\s]+)\)")
# What a run says it spent, kept in the verdict file under the step times,
# since that file is what outlives the run: the test runner's slowest classes
# under their heading (hq/platform/core/run_report.py, report_class_times),
# and tools/lib/measured's line on a heavy run's process tree.
CLASSES = re.compile(r"^(?:\[[^\]\s]+\] )*(Slowest test classes:)\s*$")
CLASS_TIME = re.compile(r"^(?:\[[^\]\s]+\] )*(\s+\d+(?:\.\d+)?s\s+\S+)\s*$")
MEASURED = re.compile(r"^((?:\[[^\]\s]+\] )*)heavy: (.+\bwall\b.+)$")
# A terminal escape sequence. mise colors its task lines on a CI runner even
# into a pipe (and wherever CLICOLOR_FORCE is set), so a line is read without
# them while the copy passed through keeps its color.
ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# How the test loader reports a module that raised on import, whatever the
# runner around it writes: a ref older than the failure record writes none.
UNIMPORTED = re.compile(r"^ImportError: Failed to import test module: (\S+)")
# A traceback kept in the file stops here.
KEPT_LINES = 60
# A traceback's frame in code of the test's own, not of unittest's asserts.
OWN_FRAME = re.compile(r'^  File "(?![^"]*/unittest/)')
# A failed task's last lines kept in the file, and shown above the verdict, so
# why it failed is read there rather than by running it again.
TAIL_KEPT = 20
# How many error annotations GitHub shows of one step, how many of a failed task's last lines one holds, and
# where a line is cut, so the whole stays under the 4,096 characters the runner keeps of a message.
ANNOTATED = 10
ANNOTATED_LINES = 12
ANNOTATED_WIDTH = 250
# Whether a command's output is shown as it runs: "all" shows it, "short"
# keeps it to the gate's log. Unset, a terminal and a CI job are shown it all,
# since a CI job's own log is the one kept there; anything else reading the
# output (an agent's shell, which keeps the head of a long one) is shown the
# gate's own lines and, on a failure, each failed task's last lines and each
# failed test's last frame, the log named for the rest.
OUTPUT = "HQ_GATE_OUTPUT"
# Past this many failing tests the line names the first few and counts the rest,
# and the rerun names their classes.
SHOWN = 10
# The folder verdicts are kept in: var/gate, or the one this variable names,
# which every process a gate starts inherits. A gate tool's test names its own,
# so a gate it runs as a subprocess keeps its fixture verdict there too.
VERDICTS_FOLDER = "HQ_GATE_VERDICTS"
VERDICTS = Path(os.environ.get(VERDICTS_FOLDER) or ROOT / "var" / "gate")
# The verdict file's first line: the tree the gate judged, or UNSETTLED when
# the checkout changed while it ran, or git could not say.
TREE_LINE = "tree {}"
UNSETTLED = "-"
# The checkout a gate judges: this one, or the one this variable names, which
# every process a gate starts inherits (an extension's check judges its own).
JUDGED_FOLDER = "HQ_GATE_TREE"
JUDGED = Path(os.environ.get(JUDGED_FOLDER) or ROOT)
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


def failed_tests(folder: Path) -> list[FailedTest]:
    """Every failed test the runs under a step wrote into its folder."""

    return [FailedTest(**record) for path in sorted(folder.glob("*.json")) for record in json.loads(path.read_text())]


def test_label(test: str) -> str:
    """The label that runs a failed test again: its id, a class fixture's class, an unimported module."""

    if fixture := re.fullmatch(r"\w+ \(([\w.]+)\)", test):
        return fixture[1]
    return test.split(" ", 1)[0].removeprefix(FAILED_IMPORT)


def narrowed(labels: list[str]) -> list[str]:
    """The labels, or past SHOWN of them their classes, so the rerun stays one line."""

    if len(labels) <= SHOWN:
        return labels
    classes = [label.rsplit(".", 1)[0] if label.rsplit(".", 1)[-1].startswith("test") else label for label in labels]
    return list(dict.fromkeys(classes))


def command_line(cmd: list[str]) -> str:
    """A step's command as typed at a prompt, from the checkout, or nothing for
    one no prompt takes on one line (an inline script)."""

    if any("\n" in word for word in cmd):
        return ""
    words = list(cmd)
    if words[:1] == ["env"]:
        words = words[1:]
    if words[:1] == [sys.executable]:
        words[:1] = ["uv", "run", "python"]
    return shlex.join(words)


@dataclass
class Step:
    label: str
    ok: bool = True
    code: int = 0
    tasks: list[str] = field(default_factory=list)
    tests: list[FailedTest] = field(default_factory=list)
    seconds: float = 0.0
    took: dict[str, float] = field(default_factory=dict)
    # Seconds the step's heavy commands waited for the heavy turn.
    waited: float = 0.0
    unimported: list[str] = field(default_factory=list)
    # The command the step ran, which reruns a failure it names nothing in.
    command: list[str] = field(default_factory=list)
    # What the command said it judged, through DETAIL, and what reruns it, through RERUN.
    detail: list[str] = field(default_factory=list)
    again: str = ""
    # Each failed test's label, by the task whose run printed it.
    under: dict[str, str] = field(default_factory=dict)
    # The step's own last lines, and each failed task's as mise logged it.
    said: deque[str] = field(default_factory=lambda: deque(maxlen=TAIL_KEPT))
    logged: dict[str, list[str]] = field(default_factory=dict)
    # What the step's runs said they spent (CLASSES, MEASURED), in the order said.
    spent: list[str] = field(default_factory=list)
    classes: bool = False

    def read(self, line: str) -> None:
        line = ESCAPE.sub("", line)
        if line.strip():
            self.said.append(line)
        if (module := UNIMPORTED.match(line)) and module[1] not in self.unimported:
            self.unimported.append(module[1])
        if failed := FAILED_UNDER.match(line):
            self.under.setdefault(test_label(failed[2]), failed[1])
        if waiting := WAITED.match(line):
            self.waited += sum(float(amount) * SPAN[unit] for amount, unit in PART.findall(waiting[1]))
        self.cost(line)

    def reported(self, report: Path, cwd: Path) -> None:
        """What mise reported of the run the command started, when it started one: each task's time,
        and each failed task with the last lines mise logged of it."""

        if not report.is_file():
            return
        for task in json.loads(report.read_text())["tasks"]:
            if task["duration_ms"] is not None:
                self.took[task["name"]] = task["duration_ms"] / 1000
            if task["status"] == "failed" and task["name"] not in self.tasks:
                self.tasks.append(task["name"])
                self.logged[task["name"]] = task_log(task["name"], cwd)

    def cost(self, line: str) -> None:
        """Keep ``line`` among what the step spent when it is one of the lines that say so."""

        if heading := CLASSES.match(line):
            self.classes = True
            self.spent += ["", heading[1]]
        elif self.classes and (timed := CLASS_TIME.match(line)):
            self.spent.append(timed[1])
        else:
            self.classes = False
            if measured := MEASURED.match(line):
                self.spent += ["", f"{measured[1]}heavy: {measured[2]}"]

    def tails(self) -> dict[str, list[str]]:
        """Each failed task's last lines, or the step's own when it names
        no task or mise logged none of it: whatever failed but a test, whose
        traceback says why."""

        if self.ok:
            return {}
        named = self.tasks or ([] if self.tests else [self.label])
        tails = {task: self.logged.get(task) or list(self.said) for task in named if task not in self.under.values()}
        return {task: said for task, said in tails.items() if said}

    def failures(self) -> list[str]:
        if self.ok:
            return []
        named = list(self.tasks)
        if self.tests:
            more = len(self.tests) - SHOWN
            shown = ", ".join(failed.test for failed in self.tests[:SHOWN])
            named.append(f"tests: {shown}" + (f" and {more} more" if more > 0 else ""))
        return named or [self.label]

    def everything_failed(self) -> list[str]:
        """Every failed task and test, none counted away, each test with the exception it raised."""

        if self.ok:
            return []
        tests = [f"{failed.test}: {failed.exception}" if failed.exception else failed.test for failed in self.tests]
        return [*self.tasks, *tests] or [self.label]

    def tracebacks(self) -> list[str]:
        """Each failed test's traceback under its name, cut at KEPT_LINES."""

        if self.ok:
            return []
        lines = []
        for failed in self.tests:
            if report := failed.traceback.splitlines():
                lines += ["", f"{failed.test}:", *cut(report)]
        return lines

    def last_frames(self) -> dict[str, list[str]]:
        """The first SHOWN failed tests' tracebacks from their last frame of the
        test's own code on, where the failing line and what it raised are, cut
        at KEPT_LINES."""

        if self.ok:
            return {}
        frames = {}
        for failed in self.tests[:SHOWN]:
            report = failed.traceback.rstrip("\n").splitlines()
            starts = [at for at, line in enumerate(report) if OWN_FRAME.match(line)]
            if shown := cut(report[starts[-1] :] if starts else report) or [failed.exception] * bool(failed.exception):
                frames[failed.test] = shown
        return frames


def task_log(task: str, cwd: Path) -> list[str]:
    """The last lines of ``task``'s last run in the project at ``cwd``, as mise logged it."""

    done = subprocess.run(["mise", "tasks", "log", task], cwd=cwd, capture_output=True, text=True, check=False)
    return [ESCAPE.sub("", line) for line in done.stdout.splitlines() if line.strip()][-TAIL_KEPT:]


def cut(lines: list[str]) -> list[str]:
    return [*lines[:KEPT_LINES], *(["..."] if len(lines) > KEPT_LINES else [])]


def hand_on(tests: list[FailedTest]) -> None:
    """Write a step's failed tests into the folder of the gate this one runs under, when it runs under one.

    A gate that runs another (`check` runs `test --composed`) hands its step a
    folder of its own, so without this the outer verdict would name the inner
    gate's task and lose its tests.
    """

    if (outer := os.environ.get(REPORTS)) and tests:
        handle, _ = tempfile.mkstemp(suffix=".json", dir=outer)
        with os.fdopen(handle, "w") as record:
            json.dump([asdict(failed) for failed in tests], record)


def pass_through(output: int, step: Step, *to: BinaryIO) -> None:
    """Copy the command's output to each of ``to``, byte for byte, each line read on the way past."""

    pending = b""
    # Chunks, not lines: the runner's progress dots arrive without a newline.
    while chunk := os.read(output, 65536):
        for sink in to:
            sink.write(chunk)
            sink.flush()
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
            step.read(line.decode(errors="replace"))
    step.read(pending.decode(errors="replace"))


def outlets() -> list[BinaryIO]:
    """Where a command's output goes: the open gate's log, and the screen when
    it shows all; ours alone outside a gate."""

    if OPENED is None:
        return [sys.stdout.buffer]
    return [OPENED.log, *([OPENED.screen.buffer] if OPENED.shows_all else [])]


def run(label: str, cmd: list[str], cwd: Path = ROOT) -> Step:
    """Run a command, its output passed to the open gate's log (``outlets``), and gather what failed in it."""

    step = Step(label, command=cmd)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="gate-") as reports:
        detail, again = Path(reports, "detail.txt"), Path(reports, "rerun.txt")
        # Out of the glob failed_tests reads the folder's test records with.
        report = Path(reports, "mise-run.report")
        env = {**os.environ, "PYTHONUNBUFFERED": "1", REPORTS: reports, TASK_LOGS: "1"}
        env |= {DETAIL: str(detail), RERUN: str(again)}
        # Only a command that runs mise is handed the report's path: mise keeps it from its
        # tasks, where any other program (a test run) hands it to each mise its tests start.
        env.pop(RUN_REPORT, None)
        if "mise" in cmd:
            env[RUN_REPORT] = str(report)
        with subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
            if proc.stdout is None:
                raise RuntimeError("the gate was started without a pipe from its output")
            try:
                pass_through(proc.stdout.fileno(), step, *outlets())
            except KeyboardInterrupt:
                # The terminal's interrupt reached the command too.
                proc.wait()
                raise
            except BaseException:
                proc.terminate()
                proc.wait()
                raise
        step.tests = failed_tests(Path(reports))
        step.reported(report, cwd)
        step.detail = detail.read_text(encoding="utf-8").splitlines() if detail.is_file() else []
        step.again = again.read_text(encoding="utf-8").strip() if again.is_file() else ""
    hand_on(step.tests)
    step.seconds = time.monotonic() - started
    step.code = proc.returncode
    step.ok = step.code == 0
    return step


def verdict(name: str, started: float, steps: list[Step], passed: str = "", outcome: str = "FAILED") -> str:
    elapsed = f"{time.monotonic() - started:.1f}s"
    if waited := sum(step.waited for step in steps):
        elapsed += f", {waited:.0f}s of it waiting for the turn"
    failed = [failure for step in steps for failure in step.failures()]
    # Only a failed step's judging is said, so the line reads as the failures alone.
    said = [step.detail[0] for step in steps if step.detail and not step.ok]
    if failed:
        return f"[{name}] {outcome} in {elapsed}: {'; '.join([*said, *failed])}"
    return f"[{name}] passed in {elapsed}" + passed


def test_reruns(name: str, steps: list[Step], tests: str) -> dict[str, list[str]]:
    """Each failed test's label, under the command that reruns it."""

    labels: dict[str, dict[str, None]] = {}
    for step in steps:
        for failed in step.tests:
            label = test_label(failed.test)
            command = tests or TESTS_RERUN.get(step.under.get(label, "")) or TESTS_RERUN.get(name, TEST_RERUN)
            labels.setdefault(command, {})[label] = None
    return {command: list(named) for command, named in labels.items()}


def rerun(name: str, steps: list[Step], tests: str = "") -> str:
    """The command that runs again just what failed: each failed task, the
    failed tests by label rather than the task that ran them, and a failed step
    that names neither by its own command, a step that said what reruns it by
    that. Every `mise run` among them is one, `:::` between its runs."""

    said = [step.again for step in steps if not step.ok and step.again]
    failed = [step for step in steps if not step.ok and not step.again]
    runs = [task for step in failed for task in step.tasks if task not in step.under.values()]
    others = [*said]
    others += [typed for step in failed if not step.tasks and not step.tests and (typed := command_line(step.command))]
    others += [
        shlex.join([*shlex.split(command), *narrowed(named)])
        for command, named in test_reruns(name, failed, tests).items()
    ]
    runs += [command.removeprefix(MISE_RUN) for command in others if command.startswith(MISE_RUN)]
    others = [command for command in others if not command.startswith(MISE_RUN)]
    if runs := list(dict.fromkeys(runs)):
        others.insert(0, MISE_RUN + ("-c " if len(runs) > 1 else "") + " ::: ".join(runs))
    return "; ".join(others)


def by_gate(name: str, step: Step) -> dict[str, Step]:
    """A failed step cut to each gate that failed in it: a task with its own last lines, or the failed tests
    of the task that ran them. One that names neither is the gate itself."""

    gates = {task: replace(step, tasks=[task], tests=[]) for task in step.tasks if task not in step.under.values()}
    for failed in step.tests:
        ran = step.under.get(test_label(failed.test), name)
        gates.setdefault(ran, replace(step, tasks=[], tests=[])).tests.append(failed)
    return gates or {name if step.label == name else f"{name} {step.label}": step}


def annotations(name: str, steps: list[Step], tests: str = "") -> list[str]:
    """GitHub's error for each gate that failed: the command that reruns it, then its failed tests or its last
    lines. Past ANNOTATED the last one names the rest."""

    gates = [each for step in steps if not step.ok for each in by_gate(name, step).items()]
    shown = gates if len(gates) <= ANNOTATED else gates[: ANNOTATED - 1]
    said = []
    for gate, step in shown:
        lines = [line for tail in step.tails().values() for line in tail[-ANNOTATED_LINES:]]
        if step.tests:
            lines = step.everything_failed()[:SHOWN]
            lines += [f"and {len(step.tests) - SHOWN} more"] * (len(step.tests) > SHOWN)
        command = rerun(name, [step], tests)
        said.append(annotation(gate, [*([f"Rerun: {command}"] if command else []), *lines]))
    if left := [gate for gate, _ in gates[len(shown) :]]:
        said.append(annotation(f"{len(left)} more gates failed", [", ".join(left)]))
    return said


def annotation(title: str, lines: list[str]) -> str:
    """GitHub's workflow command for an error, its marks escaped as the runner reads them back."""

    said = "\n".join(line if len(line) <= ANNOTATED_WIDTH else f"{line[:ANNOTATED_WIDTH]}..." for line in lines)
    title, said = (text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A") for text in (title, said))
    return f"::error title={title.replace(':', '%3A').replace(',', '%2C')}::{said}"


def timings(steps: list[Step]) -> list[str]:
    """How long each task took, slowest first, and each step's whole time when there are several."""

    took = {task: seconds for step in steps for task, seconds in step.took.items()}
    if len(steps) > 1:
        took |= {step.label: step.seconds for step in steps}
    ranked = sorted(took.items(), key=lambda item: -item[1])
    return ["", "Slowest first:", *(f"{seconds:8.1f}s  {task}" for task, seconds in ranked)] if ranked else []


def shows_all(screen: TextIO) -> bool:
    """Whether the gate shows its commands' output as they run (OUTPUT)."""

    if asked := os.environ.get(OUTPUT):
        return asked == "all"
    return bool(os.environ.get("CI")) or screen.isatty()


class Kept:
    """The gate's process's own output: shown on the screen, and copied into its log."""

    def __init__(self, screen: TextIO, log: BinaryIO) -> None:
        self.screen = screen
        self.log = log

    def write(self, text: str) -> int:
        self.screen.write(text)
        self.log.write(text.encode(errors="replace"))
        return len(text)

    def flush(self) -> None:
        self.screen.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.screen, name)


# The gate this process opened, whose log its commands' output goes to.
OPENED: Gate | None = None


class Gate:
    """One gate's run, opened before anything it prints and closed on its verdict.

    Its first line names where the verdict and the log are kept, since a cut
    copy always shows the head. The kept file opens on the tree the gate
    judged, read as it opens and closes, so a pass is attested from the file
    alone.
    """

    def __init__(self, name: str, root: Path = JUDGED) -> None:
        self.name = name
        self.root = root
        self.started = time.monotonic()
        self.tree = tree_now(root)
        self.ended: str | None = None
        self.stem = re.sub(r"[^\w.-]+", "-", name).strip("-")
        self.path = VERDICTS / f"{self.stem}.txt"
        self.log_path = VERDICTS / f"{self.stem}.log"
        global OPENED
        if OPENED is not None:
            OPENED.shut()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            self.log_path.replace(self.log_path.with_name(f"{self.stem}.prev.log"))
        # Unbuffered, so the log keeps the order things were said in, and a reader following it sees each as said.
        self.log = self.log_path.open("wb", buffering=0)
        self.screen = sys.stdout
        self.shows_all = shows_all(self.screen)
        sys.stdout = Kept(self.screen, self.log)
        OPENED = self
        print(f"[{name}] all the run printed: {self.log_path}; verdict: the last line, kept whole in {self.path}")
        sys.stdout.flush()

    def restart(self) -> None:
        """Judge the checkout as it stands now: a gate that rewrites it first
        (fast's fixes) judges what it left."""

        self.tree = tree_now(self.root)

    def judged(self) -> str | None:
        """The tree the gate judged: the checkout's when it opened, if the
        checkout still holds it now; None if it changed in the run."""

        if self.ended is None:
            self.ended = tree_now(self.root) or UNSETTLED
        return self.tree if self.tree and self.tree == self.ended else None

    def close(
        self,
        steps: list[Step],
        passed: str = "",
        failed: str = "",
        outcome: str = "FAILED",
        tests: str = "",
    ) -> None:
        """Print the closing verdict, ending on the command that reruns what failed,
        after the path of the file that keeps it whole, the last run's beside it.

        ``tests`` is the command a failed test reruns under, when it is not
        ``mise run test``."""

        name, path = self.name, self.path
        named = [failure for step in steps for failure in step.everything_failed()]
        line = verdict(name, self.started, steps, passed, outcome)
        if named:
            line += failed + (f"; rerun: {command}" if (command := rerun(name, steps, tests)) else "")
        tails = {task: said for step in steps for task, said in step.tails().items()}
        self.keep(steps, line, named, tails)
        # A gate under another leaves them to it, which names what failed in both.
        if named and os.environ.get("GITHUB_ACTIONS") and not os.environ.get(REPORTS):
            path.with_suffix(".annotations").write_text("\n".join(annotations(name, steps, tests)) + "\n")
        for task, said in tails.items():
            print(f"[{name}] {task} ended on:", *(f"[{name}]   {said_line}" for said_line in said), sep="\n")
        if not self.shows_all:
            for test, frame in (frame for step in steps for frame in step.last_frames().items()):
                print(f"[{name}] {test} ended on:", *(f"[{name}]   {frame_line}" for frame_line in frame), sep="\n")
        print(f"[{name}] all the run printed in {self.log_path}; verdict kept in {path}")
        print(line, flush=True)
        self.shut()

    def keep(self, steps: list[Step], line: str, named: list[str], tails: dict[str, list[str]]) -> None:
        """Write the verdict file whole, the last one moved beside it."""

        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        # Two runs of one gate can close at once (a suite under sh and dash), so
        # the last verdict may already be moved, and a reader sees one whole.
        with contextlib.suppress(FileNotFoundError):
            path.replace(path.with_name(f"{self.stem}.prev.txt"))
        kept = [traceback for step in steps for traceback in step.tracebacks()]
        detail = [said for step in steps for said in step.detail]
        ended = [part for task, said in tails.items() for part in ("", f"{task} ended on:", *said)]
        spent = [said for step in steps for said in step.spent]
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, prefix=f".{self.stem}.", suffix=".txt", delete=False
        ) as whole:
            judged = TREE_LINE.format(self.judged() or UNSETTLED)
            whole.write("\n".join([judged, line, *detail, *named, *ended, *timings(steps), *spent, *kept]) + "\n")
        Path(whole.name).replace(path)

    def shut(self) -> None:
        """Give the process its own output back and close the log."""

        global OPENED
        if isinstance(sys.stdout, Kept) and sys.stdout.log is self.log:
            sys.stdout.flush()
            sys.stdout = self.screen
        self.log.close()
        OPENED = None if OPENED is self else OPENED


def tree_now(root: Path) -> str | None:
    """The checkout's tree as it stands, or None where git cannot say (no repository, no git)."""

    try:
        return working_tree(root)
    except (OSError, subprocess.CalledProcessError):
        return None


USAGE = "usage: python -m tools.gate.verdict <name> (<command...> | --step <label> <command...>...)"


def commands(name: str, argv: list[str]) -> list[tuple[str, list[str]]]:
    """(label, command) for each step: the one command under the gate's name, or each `--step`."""

    if not argv:
        sys.exit(USAGE)
    if argv[0] != "--step":
        return [(name, argv)]
    words: list[list[str]] = []
    for word in argv:
        if word == "--step":
            words.append([])
        else:
            words[-1].append(word)
    if any(len(step) < 2 for step in words):
        sys.exit(USAGE)
    return [(label, cmd) for label, *cmd in words]


def main(argv: list[str]) -> int:
    if not argv:
        sys.exit(USAGE)
    name, planned = argv[0], commands(argv[0], argv[1:])
    gate = Gate(name)
    steps = []
    try:
        for label, cmd in planned:
            if len(planned) > 1:
                print(f"[{name}] {label}", flush=True)
            steps.append(run(label, cmd))
    except KeyboardInterrupt:
        return 130
    gate.close(steps)
    return 0 if all(step.ok for step in steps) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
