"""Which GitHub repositories the controller may carry, and which are due a full read.

The controller asks GitHub once a sweep whether each covered repository
changed (``controller/providers/github_probe.go``), and reads in full only one
whose answer moved from the fingerprint HQ holds, or whose full read is due or
asked for. HQ owns that state: the fingerprint rides in each record, and when
each is due in its row (``reading_due``). A repository read in full
spends only on what moved since: the plan sends each failure HQ holds by its
job's id, and each open pull request's head, checks and code scanning counts,
but for one a code scanning alert's event told of since, which a read takes
afresh. It also sends what GitHub keeps as it was once written, each by the key
that fixes it: each completed run's id and when it last changed, which the
read reports kept for HQ to fill with the jobs it holds as it stores them
(``observations.github.carry_held``), a release's approver, subject and
pull request by its commit and log, and the Compose layout by the head commit
it was read at.
"""

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, TypedDict

from hq.domains.control_plane.observations.firewall import FirewallList
from hq.domains.control_plane.observations.git_repository import CaddyFolder
from hq.domains.control_plane.observations.github import (
    CODE_SCANNING_ALERT_EVENT,
    PROVIDER,
    REPOSITORY_KIND,
    ComposeImage,
    MainCommit,
    ReleasePull,
    RepositoryRecord,
    WorkflowRunRecord,
)
from hq.domains.control_plane.observations.github_pulls import CheckRun, JobFailure, PullRequestRecord
from hq.platform.application.json_schemas import MESSAGE

lazy from . import reading_due
lazy from .facts import last_held
lazy from .inbound_events import told_of
lazy from .projection import iso
lazy from .sweep_verdict import reach

# The refs GitHub analyzes a pull request on.
_PULL_REF = re.compile(r"refs/pull/(\d+)/(?:merge|head)")


def _records[R: (RepositoryRecord, WorkflowRunRecord, PullRequestRecord)](shape: type[R]) -> dict[str, list[R]]:
    """The records HQ holds of one class, by repository."""

    found: dict[str, list[R]] = {}
    for _snapshot, record in last_held(shape):
        found.setdefault(record.repository, []).append(record)
    return found


def _failures(*holders: Mapping[str, JobFailure]) -> list[dict[str, Any]]:
    """Each failure a job's id names in these failures maps, once."""

    found = {failure.job: failure.stored() for failures in holders for failure in failures.values() if failure.job}
    return list(found.values())


def _rescanned(read_at: Mapping[str, datetime | None]) -> dict[str, set[int] | None]:
    """Each repository's pull requests a code scanning alert's event told of
    since its read, by number; None where one named no pull request's ref,
    which leaves none of its held alerts standing."""

    found: dict[str, set[int] | None] = {}
    for subject, refs in told_of(PROVIDER, CODE_SCANNING_ALERT_EVENT, read_at).items():
        pulls = [_PULL_REF.fullmatch(ref) for ref in refs]
        found[subject] = None if None in pulls else {int(pull[1]) for pull in pulls if pull}
    return found


def _runs(runs: Iterable[WorkflowRunRecord]) -> list[dict[str, Any]]:
    """Each completed run HQ holds, by its id and when GitHub last changed it:
    never one that timed out, which GitHub still says was cancelled, so the
    controller reads its jobs each time to say it did (``github_failures.go``)."""

    return [
        {"id": run.id, "updated_at": iso(run.updated_at)}
        for run in runs
        if run.status == "completed" and run.conclusion != "timed_out" and run.id and run.updated_at
    ]


def _releases(record: RepositoryRecord) -> list[dict[str, Any]]:
    """Each release HQ holds whose commit was read: only a release's carries a subject."""

    return [
        {
            "sha": deployment.sha,
            "url": deployment.url,
            "approved_by": None if deployment.awaiting else deployment.approved_by,
            "subject": deployment.subject,
            "pull_request": deployment.pull_request.stored() if deployment.pull_request else None,
        }
        for deployment in record.deployments
        if deployment.subject
    ]


def _apps(record: RepositoryRecord) -> dict[str, Any] | None:
    """The Compose layout HQ holds and the head commit it was read at, None
    where none was read."""

    head = record.head.get("sha", "")
    if not head or not record.compose or record.caddy_folders is None or record.firewalls is None:
        return None
    # One read before a service's health address, a firewall's names or a snippet's certificate were kept is read again.
    if (
        any("health" not in each for each in record.compose_images)
        or any("names" not in each for each in record.firewalls)
        or any("certificates" not in each for each in record.caddy_folders)
    ):
        return None
    return {
        "head": head,
        "compose": record.compose,
        "compose_images": record.compose_images,
        "caddy_folders": record.caddy_folders,
        "firewalls": record.firewalls,
        "history": record.history,
    }


def plan() -> dict[str, Any]:
    """Each repository HQ holds a record of, with its fingerprint, whether
    its full read is due, each failure it holds by its job's id, and each open
    pull request whose code scanning was read, with the head and checks that
    read saw, read longest ago first, the order the controller reads due ones
    in.

    A stored record the reading's schema refuses, one of an older contract,
    is not held (``ProviderInventory.loaded``), so the controller reads that
    repository in full.
    """

    due = reading_due.clocked(reach(), REPOSITORY_KIND)
    runs, pulls = _records(WorkflowRunRecord), _records(PullRequestRecord)
    # One App connection reads each repository, so one record holds it.
    repositories = {name: records[0] for name, records in _records(RepositoryRecord).items() if name}
    rescanned = _rescanned({name: record.read_at for name, record in repositories.items()})
    held: list[dict[str, Any]] = []
    for name, record in repositories.items():
        open_pulls = pulls.get(name, [])
        told = rescanned.get(name, set())
        apps = _apps(record)
        held.append(
            {
                "repository": name,
                "fingerprint": record.fingerprint,
                # Compose files kept in a form this release cannot hand back are read again now,
                # since no commit may come to change the fingerprint.
                "due": name in due or (apps is None and bool(record.compose)),
                "failures": _failures(
                    record.failures,
                    *(run.failures for run in runs.get(name, [])),
                    *(pull.failures for pull in open_pulls),
                ),
                "pulls": [
                    {
                        "number": pull.number,
                        "head": pull.head,
                        "check_runs": [run.stored() for run in pull.check_runs],
                        "code_scanning": pull.alerts["code_scanning"],
                    }
                    for pull in open_pulls
                    if "code_scanning" in pull.alerts and told is not None and pull.number not in told
                ],
                "runs": _runs(runs.get(name, [])),
                "releases": _releases(record),
                "apps": apps,
                "read_at": record.read_at or datetime.min.replace(tzinfo=UTC),
            }
        )
    held.sort(key=lambda entry: entry.pop("read_at"))
    return {"held": held}


@MESSAGE
class GitHubPullHeld(TypedDict):
    """One open pull request as HQ holds it: its head, the checks on it, and the open code scanning alerts on its merge
    ref by severity, as the read that saw them found them. While its head and checks are what they were, and every
    check has ended, no analysis since could have moved its alerts.
    """

    number: int
    head: str
    check_runs: list[CheckRun]
    code_scanning: dict[str, int]


@MESSAGE
class GitHubRunHeld(TypedDict):
    """One completed workflow run HQ holds the jobs of: while GitHub lists it completed and last changed at
    ``updated_at``, its jobs and why each failing one failed are what they were, so a read reports it kept and HQ
    fills them in as it stores the reading."""

    id: int
    updated_at: str


@MESSAGE
class GitHubReleaseHeld(TypedDict):
    """One release as HQ holds it: its commit's subject and the pull request that merged it, which that commit fixes,
    and who approved the run its log ``url`` names, empty for none, which is decided once the release's status has
    left the waiting standing: ``approved_by`` is None while it waits, and asked again."""

    sha: str
    url: str
    approved_by: str | None
    subject: str
    pull_request: ReleasePull | None


@MESSAGE
class GitHubAppsHeld(TypedDict):
    """The Compose layout HQ holds, as read at the ``head`` commit, which fixes it."""

    head: str
    compose: list[str]
    compose_images: list[ComposeImage]
    caddy_folders: list[CaddyFolder]
    firewalls: list[FirewallList]
    history: list[MainCommit]


@MESSAGE
class GitHubRepositoryHeld(TypedDict):
    """One repository's record as HQ holds it: its owner/name, its fingerprint (empty when none was taken), whether a
    full read is due, and what a full read need not ask GitHub again: each failure HQ holds of a job, by its id, each
    open pull request whose code scanning was read, each completed run, each release whose commit was read, and the
    Compose layout.
    """

    repository: str
    """owner/name, as GitHubRepositoryRecord's repository."""
    fingerprint: str
    due: bool
    failures: list[JobFailure]
    pulls: list[GitHubPullHeld]
    runs: list[GitHubRunHeld]
    releases: list[GitHubReleaseHeld]
    apps: GitHubAppsHeld | None


@MESSAGE
class GitHubRepositoriesPlan(TypedDict):
    """Each GitHub repository HQ holds a record of, with the fingerprint of what GitHub's change query answered when
    that record was read, and whether its full read is due on HQ's clock. A repository whose answer still has that
    fingerprint, and is not due, is carried: the controller sends only its name and HQ keeps the record.
    """

    held: list[GitHubRepositoryHeld]
