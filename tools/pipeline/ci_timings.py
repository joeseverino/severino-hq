"""A CI run's time: each job's and step's seconds, how long after its last step
each job was marked done, the critical path, and how each job compares with its
time on recent successful runs.

`mise run audit:ci-timings <run>...` prints where runs' time went, and under each
test job the machine it drew and each heavy task's CPU, read-only;
`check --remote` prints each check's time beside its typical one
(tools/gate/check.py).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from urllib.parse import quote

CI = ".github/workflows/ci.yml"
# Successful pull request runs a job's typical time is the median of: a push to
# main skips most jobs, so its runs say nothing of them.
RECENT = 10
# A job is named as grown past both: two and a half times its typical time, and
# two minutes more. A macOS browser shard alone sometimes takes twice its time.
GROWTH = 2.5
MARGIN = 120
# A test job, whose log says the machine it drew (hq/platform/core/run_report.py ``report_machine``) and
# what each heavy task spent (tools/lib/measured): a slow run is then a slower machine, a contended one,
# or more work, told apart without reading the log by hand.
TESTED = "Test"
SAID = re.compile(r"\[([^\]\s]+)\] ((?:Machine|heavy): .*)$")
ESCAPES = re.compile(r"\x1b\[[0-9;]*m")


@dataclass(frozen=True)
class Span:
    name: str
    start: datetime
    end: datetime

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())


@dataclass(frozen=True)
class Job(Span):
    steps: tuple[Span, ...]
    id: int = 0

    @property
    def end_lag(self) -> int:
        """Seconds between the job's last step and GitHub marking it done: the
        platform's time, which no step of the repository's spent."""

        if not self.steps:
            return 0
        return int((self.end - max(step.end for step in self.steps)).total_seconds())


def when(text: str) -> datetime:
    """GitHub's one shape of instant; HQ's own parser is not importable here."""
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z")


def ran(record: dict) -> bool:
    """A job or step that ran: a skipped one has no time of its own."""
    return record.get("conclusion") != "skipped" and bool(record.get("started_at")) and bool(record.get("completed_at"))


def job(record: dict) -> Job | None:
    """A job, or a check run, as GitHub's REST API lists it, when it ran; a
    check run carries no steps."""

    if not ran(record):
        return None
    steps = tuple(
        Span(step["name"], when(step["started_at"]), when(step["completed_at"]))
        for step in record.get("steps", [])
        if ran(step)
    )
    return Job(record["name"], when(record["started_at"]), when(record["completed_at"]), steps, record.get("id", 0))


def jobs(records: Iterable[dict]) -> list[Job]:
    found = [item for record in records if (item := job(record))]
    return sorted(found, key=lambda item: (item.start, item.name))


def minutes(seconds: int) -> str:
    return f"{seconds // 60}m {seconds % 60:02d}s"


@dataclass(frozen=True)
class Typical:
    """The median seconds of each job, and of each job's steps, over the runs
    where it ran."""

    jobs: dict[str, int]
    steps: dict[tuple[str, str], int]

    @classmethod
    def of(cls, runs: Iterable[list[Job]]) -> Typical:
        job_times: dict[str, list[int]] = defaultdict(list)
        step_times: dict[tuple[str, str], list[int]] = defaultdict(list)
        for found in runs:
            for item in found:
                job_times[item.name].append(item.seconds)
                for step in item.steps:
                    step_times[item.name, step.name].append(step.seconds)
        return cls(
            {name: int(median(times)) for name, times in job_times.items()},
            {name: int(median(times)) for name, times in step_times.items()},
        )

    def usual(self, item: Job) -> int | None:
        """The job's typical seconds, or its steps' typical seconds summed when
        that is longer: a job whose costly steps run only on some changes (an
        image built or reused) is judged by the steps it ran."""

        if item.name not in self.jobs:
            return None
        ran = sum(self.steps.get((item.name, step.name), 0) for step in item.steps)
        return max(self.jobs[item.name], ran)

    def beside(self, item: Job) -> str:
        usual = self.usual(item)
        return minutes(item.seconds) + (f", typically {minutes(usual)}" if usual is not None else "")

    def grown(self, item: Job) -> str | None:
        """A line naming the job, when it took well past its typical time, and
        the step whose time grew most."""

        usual = self.usual(item)
        if usual is None or item.seconds < GROWTH * usual or item.seconds - usual < MARGIN:
            return None
        line = f"{item.name} took {minutes(item.seconds)}, typically {minutes(usual)}"
        if item.steps:
            step = max(item.steps, key=lambda step: step.seconds - self.steps.get((item.name, step.name), 0))
            before = self.steps.get((item.name, step.name))
            line += f"; its step {step.name} took {minutes(step.seconds)}, " + (
                f"typically {minutes(before)}" if before is not None else "new"
            )
        return line


class API:
    """GitHub's REST API, read through gh as its own login."""

    @staticmethod
    def _call(args: list[str]) -> str:
        return subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=True).stdout

    def get(self, path: str) -> dict:
        return json.loads(self._call([path]))

    def pages(self, path: str, key: str | None = None) -> list:
        """Every item of a listing, from every page."""
        pages = json.loads(self._call(["--paginate", "--slurp", path]))
        return [item for page in pages for item in (page[key] if key else page)]

    def log(self, repository: str, job: int) -> str:
        """A job's log, or nothing once GitHub has let it expire. mise colors each task's prefix, so it holds
        escapes gh refuses to print unasked."""
        try:
            return self._call(["--allow-escape-sequences", f"repos/{repository}/actions/jobs/{job}/logs"])
        except subprocess.CalledProcessError:
            return ""

    def jobs(self, repository: str, run: int | str) -> list[Job]:
        return jobs(self.pages(f"repos/{repository}/actions/runs/{run}/jobs?per_page=100", "jobs"))

    def typical(self, repository: str, before: str) -> Typical:
        """Each CI job's typical time, over the recent successful pull request
        runs created before the instant given."""

        listed = self.get(
            f"repos/{repository}/actions/workflows/{CI.rsplit('/', 1)[1]}/runs"
            f"?status=success&event=pull_request&per_page={RECENT}&created={quote('<' + before)}"
        )
        with ThreadPoolExecutor() as pool:
            return Typical.of(pool.map(lambda item: self.jobs(repository, item["id"]), listed["workflow_runs"]))


def critical_path(found: list[Job]) -> list[Job]:
    """Read off the clock, since the run's record carries no `needs`: from the job
    that finished last, back through the job that finished last before it
    started, which is the one it waited for."""

    if not found:
        return []
    path = [max(found, key=lambda job: job.end)]
    while True:
        before = [job for job in found if job.end <= path[0].start]
        if not before:
            return path
        path.insert(0, max(before, key=lambda job: job.end))


def said(log: str) -> list[str]:
    """Each task's lines on the machine and on what it spent, from a test job's log, as task and line."""
    return [f"{m[1]}  {m[2]}" for line in ESCAPES.sub("", log).splitlines() if (m := SAID.search(line.rstrip()))]


def report(found: list[Job], logs: dict[int, str] | None = None) -> str:
    if not found:
        return "No job in this run has run.\n"
    origin = min(job.start for job in found)
    lines = []
    for job in found:
        offset = int((job.start - origin).total_seconds())
        lines.append(f"{job.seconds:5d}s  {job.name}  (+{offset}s, end lag {job.end_lag}s)")
        lines.extend(f"         {step.seconds:5d}s  {step.name}" for step in job.steps)
        lines.extend(f"         {line}" for line in said((logs or {}).get(job.id, "")))
    path = critical_path(found)
    wall = int((path[-1].end - origin).total_seconds())
    lines.append("")
    chain = " -> ".join(f"{job.name} {job.seconds}s" for job in path)
    lag = sum(job.end_lag for job in path)
    lines.append(f"Critical path: {chain} = {wall}s, {lag}s of it end lag")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    """Each run's report, headed by its id when there are several. A word that is
    not a run id is refused before gh runs, so none can reach it as a flag."""

    if not argv:
        print("usage: ci_timings.py <run>...", file=sys.stderr)
        return 2
    for run in argv:
        if not (run.isascii() and run.isdigit()):
            print(f"ci_timings: {run} is not a run id, the number gh run list prints", file=sys.stderr)
            return 2
    api = API()
    for index, run in enumerate(argv):
        try:
            found = api.jobs("{owner}/{repo}", run)
            tested = [job.id for job in found if job.name.startswith(TESTED)]
            with ThreadPoolExecutor() as pool:
                logs = dict(zip(tested, pool.map(lambda job: api.log("{owner}/{repo}", job), tested), strict=True))
        except subprocess.CalledProcessError as error:
            print((error.stderr or str(error)).strip(), file=sys.stderr)
            return 1
        if len(argv) > 1:
            sys.stdout.write(("\n" if index else "") + f"Run {run}\n")
        sys.stdout.write(report(found, logs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
