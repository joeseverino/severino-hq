"""Every open pull request the GitHub App reads, as a readable resource: its
checks as every page says them, each job's conclusion, and why each failing
job failed, down to the path and line its annotations name.

Read from the ``github.open_pull_request`` reading (``github_estate``), so an
agent watching one (``hq://pull_requests/{key}``) is told the moment a read
of its checks is stored.
"""

from collections.abc import Mapping
from typing import Annotated, Any, TypedDict

from hq.domains.control_plane.observations.contract import stored_record
from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND, PullRequestRecord as Stored

from .answer_fields import PullDraft, PullTitle, PullUrl
from .describe import Describe
from .integration_specs import DetailRead, ListRead, ResourceSpec, typed_keys
from .projection import page_of, projection_scope
from .record_errors import one_of
from .resources import BoundedQuery
from .security import Capability
lazy from .github_estate import pull_checks_of, repositories

PULL_REQUESTS = "pull_requests"


class JobRow(TypedDict):
    """One check on the head, as its last run stands, in GitHub's words."""

    name: Annotated[str, Describe("The check's name: a workflow's job, another app's check, or a status.")]
    status: Annotated[str, Describe("`queued`, `in_progress` or `completed`, as GitHub says it.")]
    conclusion: Annotated[str, Describe("How it ended once completed (`success`, `failure`); empty before.")]
    url: Annotated[str, Describe("Its run's page on GitHub, where GitHub names one.")]


class AnnotationRow(TypedDict):
    """One annotation a failing job's check run carries, in GitHub's words."""

    path: Annotated[str, Describe("The file it names, from the repository's root.")]
    line: Annotated[int, Describe("The line of that file it starts at.")]
    level: Annotated[str, Describe("`failure`, `warning` or `notice`.")]
    message: Annotated[str, Describe("What it says, on one line.")]


class FailureRow(TypedDict):
    """Why one failing job failed, in its own words."""

    step: Annotated[str, Describe("The step it failed at; empty for a check no workflow runs.")]
    error: Annotated[str, Describe("The error GitHub's log of that step marks.")]
    log: Annotated[list[str], Describe("The step's last lines of output before the error.")]
    annotations: Annotated[list[AnnotationRow], Describe("Each annotation its check run carries.")]


class PullRequestRow(TypedDict):
    """One open pull request and how its head's checks stand."""

    key: Annotated[str, Describe("The pull request as `owner.name.number`, the address `get_resource` reads it by.")]
    repository: Annotated[str, Describe("Its repository, `owner/name`.")]
    number: Annotated[int, Describe("Its number in that repository.")]
    title: PullTitle
    url: PullUrl
    author: Annotated[str, Describe("The login that opened it.")]
    branch: Annotated[str, Describe("Its head branch.")]
    head: Annotated[str, Describe("The commit its checks ran on.")]
    draft: PullDraft
    checks: Annotated[str, Describe("How its head's checks stand, as every page says it: `Checks failed`.")]
    failing: Annotated[str, Describe("The failing checks by name, while they fail.")]
    why: Annotated[str, Describe("Why, in the failing tool's own words.")]


class PullRequestRecord(PullRequestRow):
    """One open pull request, every check on its head, and why each failing job failed."""

    jobs: Annotated[list[JobRow], Describe("Every check on its head.")]
    failures: Annotated[dict[str, FailureRow], Describe("Why each failing job failed, by the job's name.")]


def _key(pull: Mapping[str, Any]) -> str:
    # A dot parts what no owner and no number holds, so the key is one path segment.
    return f"{str(pull.get('repository')).replace('/', '.', 1)}.{pull.get('number')}"


def _row(pull: Mapping[str, Any]) -> dict[str, Any]:
    checks = pull_checks_of(pull)
    return {
        "key": _key(pull),
        "repository": str(pull.get("repository") or ""),
        "number": int(pull.get("number") or 0),
        "title": str(pull.get("title") or ""),
        "url": str(pull.get("url") or ""),
        "author": str(pull.get("author") or ""),
        "branch": str(pull.get("branch") or ""),
        "head": str(pull.get("head") or ""),
        "draft": bool(pull.get("draft")),
        "checks": checks.badge,
        "failing": checks.failing,
        "why": checks.why,
    }


def _record(pull: Mapping[str, Any]) -> dict[str, Any]:
    checks = stored_record(PULL_REQUEST_KIND, pull, Stored).checks
    return {
        **_row(pull),
        "jobs": [
            {field: str(run.get(field) or "") for field in typed_keys(JobRow)} for run in pull.get("check_runs") or ()
        ],
        "failures": {
            name: failure.model_dump(mode="json", include=set(typed_keys(FailureRow)))
            for name, failure in (checks.failures if checks is not None else {}).items()
        },
    }


def _pulls() -> list[Mapping[str, Any]]:
    return [pull for repository in repositories().values() for pull in repository.pull_requests]


def list_pull_requests(*, limit: int = 50) -> dict[str, Any]:
    """Every open pull request the App reads, repository by repository."""

    with projection_scope():
        return page_of(_pulls(), limit, each=_row)


def get_pull_request(key: str) -> dict[str, Any]:
    with projection_scope():
        return _record(one_of(_pulls(), lambda pull: _key(pull) == key, "No open pull request answers to that key."))


def spec() -> ResourceSpec:
    return ResourceSpec(
        PULL_REQUESTS,
        "Pull requests",
        "Every open pull request the GitHub App reads: its checks, each job's conclusion, and why each "
        "failing job failed, with each annotation's path and line. Read-only.",
        Capability.READ,
        listing=ListRead(list_pull_requests, BoundedQuery, PullRequestRow),
        detail=DetailRead(get_pull_request, PullRequestRecord),
        identifier="key",
        web_route="projects:list",
    )
