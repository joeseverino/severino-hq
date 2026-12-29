"""Which repositories HQ's dependency update run covers, and when it is due.

HQ holds no credential, so it only plans: ``plan`` tells the controller each
repository a project opts in to (``project.dependency_updates.set``), by owner, and
whether a run is due, once a day and on ``request_run``. Create PR asks a run of
one repository instead, with the branch Renovate is to open in it
(``request_open``), and HQ asks one itself where an image has a new tag or the
default branch moved (``_ring``). The controller runs it
(``controller/providers/github_dependency_run.go``), and the hand-off and the
reading each run comes back as, with each branch its report names, are
docs/Derived-Facts.md#dependency-updates.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, TypedDict

from pydantic import Field

from hq.domains.control_plane.observations.github import (
    DEPENDENCY_RUN_KIND as KIND,
    REPOSITORY,
    DependencyRunRecord,
    Upgrade,
)
from hq.domains.jobs.models import JobState
from hq.domains.projects.models import Project
from hq.platform.application.json_schemas import MESSAGE
lazy from hq.domains.control_plane.provider_adapters.github import UPDATE_BRANCH
lazy from hq.platform.core.audit import record_operation

from .asks import AskedAnswer, asked_read
from .checks import Need
from .github_public import RepositoryKey, repository_key
from .labels import short_commit
from .projection import iso, read_once
from .tone import Tone
lazy from . import derived_inputs, reading_due
lazy from .app_updates import managed_by
lazy from .cadence import ask
lazy from .capabilities import command_spec
lazy from .containers.running import containers
lazy from .domains import there
lazy from .facts import loaded, stored_snapshot
lazy from .github_estate import repositories
lazy from .public_registry import listed_tags
lazy from .sweep_verdict import reach

if TYPE_CHECKING:
    from hq.domains.control_plane.provider_inventory import ProviderInventory

    from .github_estate import Repository

RUN_NOW = "project.dependency_updates.run"
# The subject an ask names to start a run of them all: one that names none, as
# a listener that reconnects asks, reads the last run's outcome.
EVERY_REPOSITORY = "every repository"
# The switch that has a run cover a project.
DEPENDENCY_UPDATES = "project.dependency_updates.set"
# Each outcome a run reports, as the job state every page words and tones.
SEEN = {"ok": JobState.SUCCEEDED, "handed_off": JobState.RUNNING, "timeout": JobState.LOST}


def seen(outcome: str) -> JobState:
    """A run's reported outcome as the job state every page words and tones."""

    return SEEN.get(outcome, JobState.FAILED)


_REPOSITORY = re.compile(REPOSITORY)


def owners() -> dict[str, list[RepositoryKey]]:
    """Each opted-in repository as ``owner/name``, by its owner, both sorted.

    A project whose repository is not a GitHub repository is not covered, and
    none is while Projects is disabled.
    """

    found: dict[str, set[RepositoryKey]] = {}
    for url in there(Project.objects).filter(dependency_updates=True).values_list("repository_url", flat=True):
        if matched := _REPOSITORY.match(key := repository_key(url)):
            found.setdefault(matched[1], set()).add(key)
    return {owner: sorted(found[owner]) for owner in sorted(found)}


def covered() -> list[RepositoryKey]:
    """Each opted-in repository as ``owner/name``."""

    return [name for names in owners().values() for name in names]


class Updater(StrEnum):
    """What keeps a repository's dependencies up to date."""

    HQ = "hq"
    RENOVATE = "renovate"
    DEPENDABOT = "dependabot"
    # Nothing does: the one state HQ's run is offered for.
    NONE = "none"

    @property
    def label(self) -> str:
        return _UPDATER_WORDS[self]

    @property
    def tone(self) -> Tone:
        return Tone.NEUTRAL if self is Updater.NONE else Tone.GOOD


_UPDATER_WORDS = {
    Updater.HQ: "HQ's run",
    Updater.RENOVATE: "Renovate",
    Updater.DEPENDABOT: "Dependabot",
    Updater.NONE: "Off",
}
# The tools a repository can run itself, each known by its own name in what
# GitHub lists of the repository: a workflow it ran (Dependabot's runs are
# GitHub's "Dependabot Updates"), a workflow or action it uses, and the branch
# prefix of the pull requests it opens.
_OWN = (Updater.RENOVATE, Updater.DEPENDABOT)


def updated_by(opted_in: bool, repository: Repository | None) -> Updater | None:
    """What updates the repository's dependencies: HQ's run where its project
    opts in, else the Renovate or Dependabot its own workflows run, else
    nothing. None where the GitHub App does not read it or its workflows, so
    nothing can tell."""

    if opted_in:
        return Updater.HQ
    if repository is None:
        return None
    record = repository.record
    names = [
        *(run.name for run in repository.runs),
        *(record.called_workflows or ()),
        *(str(pin.get("action", "")) for pin in record.pins or ()),
    ]
    branches = [pull.branch for pull in repository.pull_requests]
    for updater in _OWN:
        if any(updater in name.casefold() for name in names) or any(
            branch.startswith(f"{updater}/") for branch in branches
        ):
            return updater
    # Nothing updates it only once its workflows were read.
    return Updater.NONE if record.pins is not None and record.called_workflows is not None else None


def _snapshot() -> ProviderInventory | None:
    return stored_snapshot(KIND)


def last_started(snapshot: ProviderInventory | None) -> datetime | None:
    """When the latest run the reading holds started, or was handed off."""

    return max(filter(None, (record.started_at for record in loaded(snapshot, DependencyRunRecord))), default=None)


# What Renovate waits for before it opens a branch, by the result its report
# gives one it holds (its ``BranchResult``), as every page words it.
HELD = {
    "needs-approval": "until it is approved",
    "needs-pr-approval": "until its pull request is approved",
    "pending": "until its release is old enough",
    "not-scheduled": "until its schedule allows",
    "update-not-scheduled": "until its schedule allows",
    "pr-limit-reached": "while it is at its pull request limit",
    "branch-limit-reached": "while it is at its branch limit",
    "commit-per-run-limit-reached": "while it is at its commit limit",
    "commit-hourly-limit-reached": "while it is at its commit limit",
    "minimum-group-size-not-met": "until its group is large enough",
}


@dataclass(frozen=True, slots=True)
class Branch:
    """One branch of a repository as the run's report says Renovate left it."""

    branch: str
    result: str
    # The number of the pull request it has, None for none.
    pull_request: int | None
    # Each image it moves, with the tag and digest it moves to.
    upgrades: tuple[Upgrade, ...]

    @property
    def held(self) -> bool:
        """Whether Renovate holds it back, with no pull request."""

        return self.pull_request is None and self.result in HELD

    @property
    def until(self) -> str:
        """What Renovate waits for before it opens it, "" where it waits for nothing."""

        return HELD.get(self.result, "") if self.held else ""


@dataclass(frozen=True, slots=True)
class Run:
    """How the latest run that covered a repository went, as root reported it."""

    # ``ok``, ``failed``, ``timeout``, or ``handed_off``: still running.
    outcome: str
    started_at: datetime
    finished_at: datetime | None
    # Each branch of the repository the report of the latest run that ended
    # ``ok`` names: a run under way, failed or cut short leaves them standing.
    branches: tuple[Branch, ...] = ()

    @property
    def seen(self) -> JobState:
        return seen(self.outcome)

    @property
    def tone(self) -> Tone:
        return self.seen.tone


def last_run(repository: str) -> Run | None:
    """The latest run that covered ``repository`` (a URL or ``owner/name``).

    None when no run the reading holds named it. Read once per projection.
    """

    key = repository_key(repository)
    return read_once("dependency_updates.last_runs", _last_runs).get(key) if key else None


def _last_runs() -> dict[RepositoryKey, Run]:
    latest: dict[RepositoryKey, tuple[datetime, DependencyRunRecord]] = {}
    ended: dict[RepositoryKey, tuple[datetime, DependencyRunRecord]] = {}
    for record in loaded(_snapshot(), DependencyRunRecord):
        if (started := record.started_at) is None:
            continue
        for key in map(repository_key, record.repositories):
            for held in (latest, ended) if record.outcome == "ok" else (latest,):
                if key not in held or held[key][0] < started:
                    held[key] = (started, record)
    found = {}
    for key, (started, record) in latest.items():
        report = ended[key][1].branches if key in ended else ()
        branches = tuple(
            Branch(each.branch, each.result, each.pull_request, tuple(each.upgrades))
            for each in report
            if repository_key(each.repository) == key
        )
        found[key] = Run(record.outcome, started, record.finished_at, branches)
    return found


def _asked() -> tuple[tuple[str, datetime], ...]:
    """What of the run each pending ask names, oldest first, with when it was
    asked: ``EVERY_REPOSITORY``, a repository, or a repository and a
    branch of it as ``owner/name@branch``. An ask of another subject, such as
    the run's own unit telling HQ it ended, or of none reads the run's outcome
    and asks no run."""

    return derived_inputs.runs_asked()


def _subject(subject: str) -> tuple[RepositoryKey, str]:
    """An ask's repository and branch, each "" where it names none."""

    repository, _, branch = subject.partition("@")
    return repository_key(repository), branch


def asked_at(repository: str = "") -> datetime | None:
    """When a run was asked for and has not been handed off yet: a run of
    every repository, or one of ``repository`` (a URL or ``owner/name``)."""

    key = repository_key(repository) if repository else ""
    return next(
        (at for subject, at in _asked() if subject == EVERY_REPOSITORY or (key and _subject(subject)[0] == key)), None
    )


def plan() -> dict[str, Any]:
    """Which repositories the run covers, by owner, and whether to run now.

    Due when somebody asked for a run, or by its row's interval
    (``sweep_verdict.counted_from``): an ask that names no run reads the
    outcome of the last one. Create PR's ask is a run of its one repository, with the
    branches asked of it, one repository an owner (``_scoped``).
    ``last_started_at`` is the latest run: a result the controller reads is
    news only when it started after it.
    """

    covered = owners()
    found = {
        "owners": [{"owner": owner, "repositories": names, "branches": []} for owner, names in covered.items()],
        "due": False,
        "last_started_at": iso(last_started(_snapshot())) or "",
    }
    if not covered:
        return found
    asked = [subject for subject, _at in _asked()]
    if scoped := _scoped(covered, asked):
        return {**found, "owners": scoped, "due": True}
    return {**found, "due": EVERY_REPOSITORY in asked or "" in reading_due.clocked(reach(), KIND)}


def oldest_started() -> datetime | None:
    """When the latest run of the opted-in repository run longest ago
    started, None where one was never run."""

    runs = _last_runs()
    started = [runs[name].started_at if name in runs else None for names in owners().values() for name in names]
    return None if None in started else min(filter(None, started), default=None)


def _scoped(covered: dict[str, list[RepositoryKey]], asked: list[str]) -> list[dict[str, Any]]:
    """Each owner's run asked of one repository, oldest ask first: an opted-in
    one and the branches asked of it, since Renovate checks a branch by name
    in every repository it is given. An owner whose run is under way has none:
    root keeps one result, so the next would lose what that one found."""

    found: dict[str, dict[str, Any]] = {}
    under_way = {name.partition("/")[0] for name, run in _last_runs().items() if run.seen == JobState.RUNNING}
    for subject in asked:
        repository, branch = _subject(subject)
        owner = repository.partition("/")[0]
        if repository not in covered.get(owner, ()) or owner in under_way:
            continue
        run = found.setdefault(owner, {"owner": owner, "repositories": [repository], "branches": []})
        if run["repositories"] == [repository] and branch and branch not in run["branches"]:
            run["branches"].append(branch)
    return list(found.values())


def waiting() -> tuple[str, ...]:
    """The subject of each ask of an opted-in repository that ``plan`` runs
    nothing for now, since a run of its owner is under way or another of the
    owner's repositories was asked first."""

    asked = [subject for subject, _at in _asked()]
    first = {name for run in _scoped(owners(), asked) for name in run["repositories"]}
    return tuple(each for each in asked if opted_in(name := _subject(each)[0]) and name not in first)


@dataclass(frozen=True, slots=True)
class DependencyRunCommand:
    """A run of every opted-in repository now."""


ANY_OPTED_IN = Need("any-opted-in", lambda _record: bool(owners()), "No project is opted in to dependency updates")


def opted_in(repository: str) -> bool:
    """Whether ``repository`` takes dependency updates."""

    key = repository_key(repository)
    return key in owners().get(key.partition("/")[0], ())


def request_run(_command: DependencyRunCommand) -> AskedAnswer:
    """Ask the controller to hand off a run now, and wake it.

    The ask is a read of ``github.dependency_run``: the controller's next pass
    finds the plan due, hands off, and reports the hand-off, which answers it.
    """

    at = ask(reads=(KIND,), subject=EVERY_REPOSITORY, activity=True)
    return asked_read((KIND,), at, message=command_spec(RUN_NOW).requested()).answer()


def request_open(repository: str, branch: str, *, message: str) -> AskedAnswer:
    """Ask a run of ``repository`` alone, which has Renovate open ``branch``
    in it as if its box were ticked; with no branch, a run that sees its
    newer releases. The ask is the read ``request_run``'s is, of that subject."""

    key = repository_key(repository)
    at = ask(reads=(KIND,), subject=f"{key}@{branch}" if branch else key, activity=True)
    return asked_read((KIND,), at, message=message).answer()


def _ring(repository: RepositoryKey, news: str, **metadata: Any) -> bool:
    """Ask a run of ``repository`` for ``news`` of it that HQ learned itself;
    whether it did. None while one is asked, which sees the news too. A run
    under way may have looked before it, so the ask then waits for that run to
    end (``waiting``). It is no person's ask, so HQ is no more in use for it."""

    if asked_at(repository) is not None:
        return False
    ask(reads=(KIND,), subject=repository)
    record_operation(RUN_NOW, f"Requested a Renovate run for {repository}: {news}", metadata=metadata)
    return True


def ring_pushed(repository: str, commit: str) -> None:
    """Ask a run of ``repository``, whose default branch moved to ``commit``,
    so Renovate closes or rebases what the push already holds. Only one that
    is opted in and holds an open pull request of Renovate's has any.

    Its security properties: it is asked for a push whose signature the
    Worker verified, the run's token holds that one repository, and several
    pushes ask one run. A run pushes to Renovate's own branches alone, so it
    asks none itself; where a repository has Renovate merge, each merge closes
    a pull request, so its runs end with them."""

    held = repositories().get(repository) if opted_in(repository) else None
    if held and any(pull.branch.startswith(UPDATE_BRANCH) for pull in held.pull_requests):
        _ring(repository_key(repository), f"the push of {short_commit(commit)}", pushed=commit)


def ring_runs(before: Mapping[str, frozenset[str]]) -> tuple[str, ...]:
    """Ask a run of each opted-in repository that manages a container of an
    image the registry reading lists a tag of it did not list ``before``, so
    Renovate looks at a release the day it is out; the repositories asked.
    An image ``before`` holds no reading of asks nothing.

    Its security properties: a change of tags asks at most one run of each
    repository, however many of its images changed, and none of one whose run
    is asked (``_ring``). Each is ``request_open``'s ask of one
    repository, the read ``project.dependency_updates.run`` asks, so the run's
    token holds that one repository. It is written in the audit log as the
    refresh's own operation, the scheduler's for the scheduled one, with the
    images and tags that asked it. A run changes no registry reading, so it
    cannot ask itself again.
    """

    released = {
        image: tuple(sorted(tags - before[image]))
        for image, tags in listed_tags().items()
        if image in before and tags - before[image]
    }
    covered = {name for names in owners().values() for name in names}
    found: dict[RepositoryKey, dict[str, tuple[str, ...]]] = {}
    for item in containers():
        image = item.standing.image.name
        managed = managed_by(item) if image in released else None
        if managed is not None and (key := repository_key(managed.repository)) in covered:
            found.setdefault(key, {})[image] = released[image]
    asked = []
    for repository, images in sorted(found.items()):
        said = ", ".join(f"{image} {', '.join(tags)}" for image, tags in images.items())
        if _ring(repository, said, released=images):
            asked.append(repository)
    return tuple(asked)


@MESSAGE
class DependencyUpdatesOwner(TypedDict):
    """One account's opted-in repositories, each as owner/name under that account: what one token names."""

    owner: str
    """A GitHub login, lower-cased, as GitHubDependencyRunRecord's owner."""
    repositories: Annotated[list[str], Field(min_length=1)]
    """Repositories as owner/name, lower-cased, as GitHubDependencyRunRecord's repositories."""
    branches: Annotated[list[str], Field(max_length=50)]
    """The branches Renovate is to open, as if their boxes on the Dependency Dashboard were ticked (its
    checkedBranches), each as GitHubDependencyRunRecord's branches name one, in the one repository a run that names
    any covers; empty for a run of every repository named.
    """


@MESSAGE
class DependencyUpdatesPlan(TypedDict):
    """Which repositories HQ's dependency update run covers, by the account that owns them, and whether to run now. HQ
    holds the clock: due says the repository run longest ago is due again or an operator asked. last_started_at is when
    the latest run HQ holds started or was handed off, or empty: a result is news only when it started after it.
    """

    owners: list[DependencyUpdatesOwner]
    due: bool
    last_started_at: str
