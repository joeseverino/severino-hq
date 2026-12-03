"""What a test run reports: each failed test for the gate running it, each
class's time, each layout defect once, and the results a parallel worker
sends its parent."""

import cProfile
import json
import os
import pickle
import pstats
import resource
import sys
import traceback
import unittest
import unittest.util
from dataclasses import asdict, dataclass, replace
from pathlib import Path

# Bound here, so a test that patches time.monotonic moves its own clock and never a class's time.
from time import monotonic
from typing import override

from django.test.runner import RemoteTestResult, RemoteTestRunner

from hq.platform.core import stalls, verdicts
from hq.platform.core.isolation_testing import CompositionIsolation, fresh
from hq.platform.core.stalls import StallMarks

# A gate names a folder here, and the run writes each test that failed into
# it, for the gate's closing line. tools/gate/verdict.py, which runs without
# the host, names it too; GateVerdictTests runs this record under a gate.
REPORTS = "HQ_TEST_REPORTS"
# A run asked for profiles (``--profile``) names a folder here, and each test
# class writes the profile of its run there, from its setUpClass to its
# tearDownClass, in whichever process ran it. cProfile, since the sampling
# profiler (profiling.sampling) reads another process's memory, which macOS
# grants only to root.
PROFILES = "HQ_TEST_PROFILES"
# The frames a class's profile is summed up by, the costliest first.
PROFILE_FRAMES = 25


@dataclass(frozen=True)
class FailedTest:
    """A test that failed or errored: its id, the exception's first line, and the traceback the run printed."""

    test: str
    exception: str
    traceback: str


class FailureRecord(unittest.TestResult):
    """Each failed test as the result is told of it, a parallel worker's
    replayed in the parent with its traceback (tblib). A test whose subtests
    fail is recorded once, by its first."""

    def addError(self, test, err):
        super().addError(test, err)
        self._record(test, err, self.errors)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._record(test, err, self.failures)

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._record(test, err, self.failures if issubclass(err[0], test.failureException) else self.errors)

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        _failed(self, FailedTest(test.id(), "unexpected success", ""))

    def _record(self, test, err, printed) -> None:
        # A worker's exception sent as text reads as the exception it stands in for.
        said = str(err[1]) if isinstance(err[1], SentException) else traceback.format_exception_only(err[0], err[1])
        exception = "".join(said).partition("\n")[0]
        # unittest has just added the traceback it prints, as this test's last entry.
        _failed(self, FailedTest(test.id(), exception, printed[-1][1]))


def _failed(result: unittest.TestResult, failed: FailedTest) -> None:
    """Keep a failed test for ``write_failures``, by its first failure."""

    vars(result).setdefault("failed", {}).setdefault(failed.test, failed)


def write_failures(result) -> None:
    """Write the run's failed tests where the gate running it reads them, when one does."""

    folder = os.environ.get(REPORTS)
    failed = list(vars(result).get("failed", {}).values())
    if folder and failed:
        Path(folder, f"{os.getpid()}.json").write_text(json.dumps([asdict(each) for each in failed]))


class ClassTimes:
    """Each test class's wall time, its class fixtures included, by class.

    Django's ``--durations`` times each test from ``setUp`` to its cleanups
    (``unittest.TestCase.run``), so it never sees ``setUpClass``, where a
    browser class renders every page and launches the browser, and it cannot
    say which class a parallel run waited on, since Django gives each worker
    whole classes.
    """

    def addClassTime(self, test, seconds):
        vars(self).setdefault("class_times", {})[unittest.util.strclass(type(test))] = seconds


@dataclass
class Cost:
    """What one row of a test's ledger spent: how many times it ran, its
    seconds in all, and its slowest run with where that was."""

    count: int
    seconds: float
    slowest: float
    where: str = ""

    def add(self, other: Cost) -> None:
        self.count += other.count
        self.seconds += other.seconds
        if other.slowest > self.slowest:
            self.slowest, self.where = other.slowest, other.where


def tally(rows: dict[str, Cost], row: str, cost: Cost) -> None:
    """``cost`` added to ``row`` of the ledger ``rows``."""

    if (held := rows.get(row)) is None:
        rows[row] = replace(cost)
    else:
        held.add(cost)


class Costs:
    """What each row of each ledger a test reports cost, summed over the
    run's tests, by ledger: a cost below a class's, which ``ClassTimes``
    cannot see (a browser check, a rule's subtest)."""

    def addCosts(self, test, costs):
        kept = vars(self).setdefault("costs", {})
        for ledger, rows in costs.items():
            for row, cost in rows.items():
                tally(kept.setdefault(ledger, {}), row, cost)


class Defect(unittest.TestCase):
    """One layout defect as the run's failure, under the test that first
    found it, so a gate's closing line names a test it can run again."""

    def __init__(self, verdict: verdicts.Verdict):
        super().__init__()
        self.verdict = verdict

    @override
    def id(self) -> str:
        return self.verdict.first.test or "layout defect"

    @override
    def __str__(self) -> str:
        return self.verdict.head()

    @override
    def shortDescription(self) -> None:
        return None


class Findings(unittest.TextTestResult):
    """Each finding the run's browser tests recorded, failed once per defect
    as the run stops (``verdicts``), before its failures are printed, and
    each report listed, failing nothing; a share of a split run writes them
    to the folder its verdict reads instead."""

    def addFindings(self, test, findings):
        vars(self).setdefault("findings", []).extend(findings)

    def stopTestRun(self):
        super().stopTestRun()
        if not (found := vars(self).pop("findings", [])):
            return
        if folder := os.environ.get(verdicts.FOLDER):
            path = verdicts.write(folder, found)
            print(f"{verdicts.tally(verdicts.verdicts(found))}, for the verdict over every share: {path}")
            return
        for verdict in verdicts.verdicts(found):
            if verdict.report:
                self.stream.write(f"{verdict}\n\n")
            else:
                # Its words as they are, never through addFailure, which formats a
                # test's exception and reads the output buffered while it ran.
                defect = Defect(verdict)
                self.failures.append((defect, str(verdict)))
                _failed(self, FailedTest(defect.id(), verdict.head(), str(verdict)))


class CompositionTextResult(
    FailureRecord, StallMarks, CompositionIsolation, ClassTimes, Costs, Findings, unittest.TextTestResult
):
    pass


@dataclass(frozen=True)
class SentSubtest:
    """A failed subtest as a parallel worker sends it to the parent: what the
    parent's result reads from one, as text.

    A ``_SubTest`` carries its whole test case, so one whose case holds a test
    client or an open connection does not pickle, and Django's worker then
    raises rather than report the failure.
    """

    name: str
    description: str
    short_description: str | None
    failureException: type[BaseException]

    @classmethod
    def of(cls, subtest: unittest.TestCase) -> SentSubtest:
        return cls(subtest.id(), str(subtest), subtest.shortDescription(), subtest.failureException)

    def id(self) -> str:
        return self.name

    def shortDescription(self) -> str | None:
        return self.short_description

    def __str__(self) -> str:
        return self.description


class SentException(Exception):
    """An exception a parallel worker could not pickle, as its text, so the
    parent reports the failure. Django's worker otherwise raises, and the
    whole run ends on multiprocessing's MaybeEncodingError."""


class SentFailure(SentException, AssertionError):
    """A failed assertion a worker could not pickle, still counted a failure."""


def sendable(test: unittest.TestCase, err):
    """``err`` as a worker can send it: itself when it pickles, else its
    text in a SentException with its traceback (tblib pickles that), or
    without one if even that does not pickle."""

    if err is None or _pickles(err):
        return err
    kind, value, trace = err
    text = "".join(traceback.format_exception_only(kind, value)).rstrip("\n")
    sent = SentFailure if issubclass(kind, test.failureException) else SentException
    return (sent, sent(text), trace if _pickles(trace) else None)


def _pickles(value) -> bool:
    try:
        pickle.loads(pickle.dumps(value))  # noqa: S301 - a value of its own, round-tripped to learn whether it crosses to the parent
    except Exception:  # noqa: BLE001 - whatever pickling raises, the value cannot cross to the parent.
        return False
    return True


class CompositionRemoteResult(StallMarks, CompositionIsolation, RemoteTestResult):
    def addError(self, test, err):
        super().addError(test, sendable(test, err))

    def addFailure(self, test, err):
        super().addFailure(test, sendable(test, err))

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, sendable(test, err))

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest if err is None else SentSubtest.of(subtest), sendable(test, err))

    def addClassTime(self, _test, seconds):
        # A worker's result keeps nothing: the parent replays this event
        # against the subsuite's test at that index.
        self.events.append(("addClassTime", self.test_index, seconds))

    def addCosts(self, _test, costs):
        self.events.append(("addCosts", self.test_index, costs))

    def addFindings(self, _test, findings):
        self.events.append(("addFindings", self.test_index, findings))


class CompositionRemoteRunner(RemoteTestRunner):
    resultclass = CompositionRemoteResult


def measuring(module: str) -> None:
    """Under coverage with a core that keeps contexts (CI's suite run, mise-tasks/test/suite), what runs from
    here on is kept under the test module's name: tools/gate/ran.py reads which tests ran which lines by it."""

    # Imported only by a run under coverage, which the image never makes.
    coverage = sys.modules.get("coverage")
    current = coverage.Coverage.current() if coverage else None
    if current is not None and current.config.core == "ctrace":
        current.switch_context(module)


class ClassTimedSuite(unittest.TestSuite):
    """A suite that sets each class up on a fresh process (``isolation_testing.fresh``),
    tells its result how long each class took, from its ``setUpClass`` to the
    end of its ``tearDownClass``, and keeps the stall watch on while it runs.

    Django partitions a suite into suites of its own type, so under
    ``--parallel`` both happen in the worker the class ran in.
    """

    @override
    def run(self, result, debug=False):
        if getattr(result, "_testRunEntered", False):
            return super().run(result, debug)
        with stalls.stall_watch.watching():
            return super().run(result, debug)

    def _handleClassSetUp(self, test, result):
        if type(test) is not getattr(result, "_previousTestClass", None):
            measuring(type(test).__module__)
            fresh()
            stalls.stall_watch.mark(f"{unittest.util.strclass(type(test))} setUpClass")
            self._timing = (test, monotonic())
            if os.environ.get(PROFILES):
                self._profile = cProfile.Profile()
                self._profile.enable()
        super()._handleClassSetUp(test, result)

    def _tearDownPreviousClass(self, test, result):
        previous = getattr(result, "_previousTestClass", None)
        if previous is not None and previous is not type(test):
            stalls.stall_watch.mark(f"{unittest.util.strclass(previous)} tearDownClass")
        super()._tearDownPreviousClass(test, result)
        timing = vars(self).pop("_timing", None) if previous is not type(test) else None
        profile = vars(self).pop("_profile", None) if previous is not type(test) else None
        if profile is not None:
            profile.disable()
            profile.dump_stats(Path(os.environ[PROFILES]) / f"{unittest.util.strclass(previous)}.prof")
        if timing and (record := getattr(result, "addClassTime", None)):
            first, began = timing
            record(first, monotonic() - began)


@dataclass(frozen=True)
class Spent:
    """A moment of a run: the load average, the clock, and the CPU its process
    and every child it has reaped spent, a parallel run's workers included once
    the run ends."""

    load: tuple[float, float, float]
    wall: float
    cpu: float

    @classmethod
    def now(cls) -> Spent:
        own, workers = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
        return cls(os.getloadavg(), monotonic(), own.ru_utime + own.ru_stime + workers.ru_utime + workers.ru_stime)


def report_class_times(result, stream, began: Spent) -> None:
    """Every class of a run, the slowest first, under the load the machine was
    under and the run's wall and CPU: CPU short of the wall times the cores
    says a class's seconds were spent waiting for one. Appended to the job's
    summary on GitHub too."""

    times = sorted(vars(result).get("class_times", {}).items(), key=lambda item: item[1], reverse=True)
    if not times:
        return
    ended = Spent.now()
    load = " / ".join(f"{a:.2f} {b:.2f} {c:.2f}" for a, b, c in (began.load, ended.load))
    heading = (
        f"Slowest test classes (load average at start / end: {load}; "
        f"{ended.wall - began.wall:.1f}s wall, {ended.cpu - began.cpu:.1f}s CPU on {os.process_cpu_count()} cores)"
    )
    stream.write(f"\n{heading}:\n")
    for name, seconds in times:
        stream.write(f"  {seconds:8.1f}s  {name}\n")
    stream.flush()
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        rows = "".join(f"| {seconds:.1f} | `{name}` |\n" for name, seconds in times)
        task = os.environ.get("MISE_TASK_NAME", "")
        with Path(summary).open("a", encoding="utf-8") as kept:
            kept.write(f"### {task}{': ' if task else ''}{heading}\n\n| Seconds | Class |\n| ---: | --- |\n{rows}\n")


def report_profiles(stream) -> None:
    """Each profile the run's classes wrote, by cumulative time."""

    folder = os.environ.get(PROFILES)
    if not folder:
        return
    for path in sorted(Path(folder).glob("*.prof")):
        stream.write(f"\nProfile of {path.stem} ({path}):\n")
        pstats.Stats(str(path), stream=stream).strip_dirs().sort_stats("cumulative").print_stats(PROFILE_FRAMES)
    stream.flush()


def report_costs(result, stream) -> None:
    """Each ledger the run's tests kept, every row of it, the costliest first."""

    ledgers = vars(result).get("costs", {})
    if not ledgers:
        return
    for ledger, rows in ledgers.items():
        stream.write(f"\n{ledger}:\n  {'total':>9}  {'runs':>6}  {'mean':>9}  {'slowest':>9}  row (where slowest)\n")
        for row, cost in sorted(rows.items(), key=lambda item: item[1].seconds, reverse=True):
            where = f" ({cost.where})" if cost.where else ""
            mean = cost.seconds / cost.count if cost.count else 0
            stream.write(
                f"  {cost.seconds:8.2f}s  {cost.count:6d}  {mean * 1000:7.1f}ms  {cost.slowest * 1000:7.1f}ms  {row}{where}\n"
            )
    stream.flush()
