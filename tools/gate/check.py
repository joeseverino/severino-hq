"""The check task: every gate CI runs, and with --release the one command
whose exit 0 means ready to release.

What a plain, --release, --remote and --skip-host run each add, and where each
keeps its verdict: docs/Development.md, What `check` runs.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from tools.gate.verdict import Gate, Step, run
from tools.pipeline.ci_timings import API
from tools.task import RefError, git, usage

ROOT = Path(__file__).resolve().parents[2]

CI = ".github/workflows/ci.yml"
COMPOSE = ".github/workflows/compose.yml"
DEPLOY = ".github/workflows/deploy.yml"
# Deploy waits for an approval this gate comes before.
PASSING = {"success", "skipped", "neutral"}
# hq-host check's exit for a host whose release could not be verified.
UNVERIFIED = 3
# Watches that fail in a row before the watch, not the run, is the fault.
WATCH_FAILURES = 5


# Every gate CI runs, by the task of each job's name, one at a time: each
# suite starts a worker per core, and two at once exhaust a small machine.
GATES = ["mise", "run", "-c", "-j", "1", "lint", ":::", "test", ":::", "browser", ":::", "build", ":::", "scan"]
# The deploy host's half, tools/gate/host.py, which exits as hq-host check did.
HOST = ["mise", "run", "check:host"]


@dataclass
class Summary:
    name: str
    rows: list[tuple[str, Step]] = field(default_factory=list)

    def add(self, status: str, step: Step) -> None:
        step.ok = status == "passed"
        self.rows.append((status, step))

    def command(self, label: str, cmd: list[str]) -> None:
        print(f"[{self.name}] {label}", flush=True)
        step = run(label, cmd)
        self.add("passed" if step.ok else "FAILED", step)

    def check(self, label: str, gate) -> None:
        print(f"[{self.name}] {label}", flush=True)
        self.add("passed" if gate() else "FAILED", Step(label))


def trial(run: dict) -> bool:
    """Whether a run is of a push to a branch other than main: the gates alone, with no image built or composed."""

    return run["event"] == "push" and run["head_branch"] != "main"


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


class GitHub:
    """What GitHub ran on one commit, read until all of it has finished. A
    trial run counts where no pull request ran the commit, and never for a release."""

    def __init__(self, sha: str, repository: str, *, release: bool = False):
        self.sha, self.repository, self.release = sha, repository, release
        self.api = API()
        self.runs: list[dict] = []
        self.checks: list[dict] = []

    def read(self) -> None:
        listed = self.api.pages(
            f"repos/{self.repository}/actions/runs?head_sha={self.sha}&per_page=100", "workflow_runs"
        )
        newest: dict[str, dict] = {}
        for item in sorted(listed, key=lambda item: (not trial(item), item["created_at"])):
            item["path"] = item["path"].split("@", 1)[0]
            if item["path"] != DEPLOY and not (self.release and trial(item)):
                newest[item["path"]] = item
        self.runs = sorted(newest.values(), key=lambda item: item["path"])
        unread = {item["check_suite_id"] for item in listed if trial(item) and item not in self.runs}
        checks = self.api.pages(
            f"repos/{self.repository}/commits/{self.sha}/check-runs?filter=latest&per_page=100", "check_runs"
        )
        self.checks = [item for item in checks if item["check_suite"]["id"] not in unread]

    def ci(self) -> dict | None:
        return next((item for item in self.runs if item["path"] == CI), None)

    def unsettled(self) -> tuple[list[str], int | None]:
        """What is still missing or running, and a run to watch."""

        waiting = []
        ci = self.ci()
        if ci is None:
            waiting.append("no CI run on this commit" + " of main or a pull request" * self.release)
        elif ci["event"] == "push" and not trial(ci) and not any(item["path"] == COMPOSE for item in self.runs):
            waiting.append("CI's Release has not started Compose")
        running = [item for item in self.runs if item["status"] != "completed"]
        waiting += [f"{item['path']} is {item['status']}" for item in running]
        waiting += [
            f"check {item['name']} is {item['status']}" for item in self.checks if item["status"] != "completed"
        ]
        return waiting, (running[0]["id"] if running else None)

    def settle(self, deadline: float, poll: int) -> bool:
        failures = 0
        while True:
            self.read()
            waiting, running = self.unsettled()
            if not waiting:
                return True
            if time.monotonic() >= deadline:
                print("GitHub did not finish with this commit in time:", file=sys.stderr)
                for line in waiting:
                    print(f"  {line}", file=sys.stderr)
                return False
            if running is None:
                time.sleep(poll)
                continue
            error = self.watch(running, poll)
            if error is None:
                failures = 0
                continue
            failures += 1
            if failures >= WATCH_FAILURES:
                print(f"gh run watch failed {failures} times in a row: {error}", file=sys.stderr)
                return False
            time.sleep(poll)

    def watch(self, run: int, poll: int) -> str | None:
        """Wait for one run to finish; what gh said when it could not."""

        watched = subprocess.run(
            ["gh", "run", "watch", str(run), "-R", self.repository, "--interval", str(poll)],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if watched.returncode == 0:
            return None
        lines = watched.stderr.strip().splitlines()
        return lines[0] if lines else f"gh exited {watched.returncode}"

    def passed(self) -> bool:
        # CI concludes success only when its verdict job (Ready, or Release on main)
        # passed, or on a trial every job it ran, and on main the Compose it starts must pass too.
        ok = True
        for item in self.runs:
            print(f"  {item.get('conclusion') or '-'}  {item['path']} ({item['event']}, run {item['id']})")
        for item in self.checks:
            print(f"  {item.get('conclusion') or '-'}  {item['name']}")
        if any(
            item.get("conclusion") != "success"
            if item["path"] in (CI, COMPOSE)
            else item.get("conclusion") not in PASSING
            for item in self.runs
        ):
            print("  a workflow run did not pass")
            ok = False
        if any(item.get("conclusion") not in PASSING for item in self.checks):
            print("  a check did not pass")
            ok = False
        return ok


def checked_commit() -> str:
    """The commit GitHub checked for HEAD, or "": HEAD once a remote branch
    holds it, else its upstream's tip when that tip's tree is HEAD's, as a
    branch sent up as one commit over the remote's tip leaves it."""

    (sha,) = git("rev-parse", "HEAD")
    if git("branch", "-r", "--contains", sha):
        return sha
    try:
        (upstream,) = git("rev-parse", "@{upstream}")
    except RefError:
        return ""
    return upstream if git("rev-parse", "HEAD^{tree}") == git("rev-parse", f"{upstream}^{{tree}}") else ""


def github_gates(*, release: bool = False) -> bool:
    sha = checked_commit()
    if not sha:
        print(
            "HEAD is not pushed, and no upstream tip holds its tree, so GitHub has checked nothing of it.",
            file=sys.stderr,
        )
        return False
    if [sha] != git("rev-parse", "HEAD"):
        print(f"HEAD's tree is the upstream tip's, {sha[:12]}, which GitHub checked.")
    repository = gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner").strip()
    github = GitHub(sha, repository, release=release)
    deadline = time.monotonic() + int(os.environ.get("CHECK_REMOTE_TIMEOUT", "3600"))
    try:
        if not github.settle(deadline, int(os.environ.get("CHECK_REMOTE_POLL", "30"))):
            return False
        return github.passed()
    except subprocess.CalledProcessError as error:
        print(f"GitHub could not be read: {error.stderr or error}", file=sys.stderr)
        return False


def main() -> int:
    asked = usage()
    release = asked.switch("release") or asked.switch("skip_host")
    summary = Summary("check-release" if release else "check")
    gate = Gate(summary.name)
    if release:
        (head,) = git("rev-parse", "--short", "HEAD")
        # A check of uncommitted files proves nothing about the commit that ships.
        if git("status", "--porcelain"):
            summary.add("FAILED", Step("committed tree (uncommitted changes are not part of the release)"))
        else:
            summary.add("passed", Step(f"committed tree at {head}"))

    if asked.switch("remote"):
        summary.check("every GitHub check on this commit", lambda: github_gates(release=release))
        if release:
            # CI reads the advisories only where a change moves a lock.
            summary.command("today's advisories", ["mise", "run", "lint:audit"])
    else:
        summary.command("every gate CI runs", GATES)
    if not release:
        return report(summary, gate)

    destination = os.environ.get("SEVERINO_HQ_DEPLOY_HOST", "")
    if asked.switch("skip_host"):
        summary.add("SKIPPED", Step("deploy host (--skip-host)"))
    elif not destination:
        summary.add("FAILED", Step("deploy host: SEVERINO_HQ_DEPLOY_HOST is not set"))
    else:
        label = f"deploy host {destination}, read-only"
        print(f"[{summary.name}] {label}", flush=True)
        # The step as it ran, whose last lines say what the host found.
        step = run(label, HOST)
        if step.code == UNVERIFIED:
            # Named by what it found rather than by its task, which only exited as told.
            step.label, step.tasks = f"{label}: the release it runs is unverified", []
            summary.add("UNKNOWN", step)
        else:
            summary.add("passed" if step.ok else "FAILED", step)
    return report(summary, gate, passed=": READY", failed=": NOT READY")


def report(summary: Summary, gate: Gate, passed: str = "", failed: str = "") -> int:
    """The summary, then the verdict: 0 passed, 1 a gate failed, 2 the host unverified."""

    print(f"\n[{summary.name}] summary")
    for status, step in summary.rows:
        print(f"  {status:<8} {step.label}")
    failures = [step for status, step in summary.rows if status == "FAILED"]
    if failures:
        gate.close(failures, failed=failed)
        return 1
    if unverified := [step for status, step in summary.rows if status != "passed"]:
        gate.close(
            unverified, failed=". Every other gate passed; this is not a release verdict.", outcome="HOST NOT VERIFIED"
        )
        return 2
    gate.close([step for _, step in summary.rows], passed=passed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
