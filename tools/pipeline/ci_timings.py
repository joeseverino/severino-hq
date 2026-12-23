"""A CI run's time: each job's and step's seconds, how long after its last step
each job was marked done, and the critical path.

`mise run audit:ci-timings <run>...` prints where runs' time went, and under each
test job the machine it drew, read-only.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

# A test job, whose log says the machine it drew (hq/platform/core/run_report.py ``report_machine``): a
# slow run is then a slower machine or a contended one, told apart from more work without reading the log by hand.
TESTED = "Test"
SAID = re.compile(r"\[([^\]\s]+)\] (Machine: .*)$")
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
    id: int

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
    """A job as GitHub's REST API lists it, when it ran."""

    if not ran(record):
        return None
    steps = tuple(
        Span(step["name"], when(step["started_at"]), when(step["completed_at"]))
        for step in record["steps"]
        if ran(step)
    )
    return Job(record["name"], when(record["started_at"]), when(record["completed_at"]), steps, record["id"])


def jobs(records: Iterable[dict]) -> list[Job]:
    found = [item for record in records if (item := job(record))]
    return sorted(found, key=lambda item: (item.start, item.name))


class API:
    """GitHub's REST API, read through gh as its own login."""

    @staticmethod
    def _call(args: list[str]) -> str:
        return subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=True).stdout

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
    """Each task's line on the machine it drew, from a test job's log, as task and line."""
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
