"""What GitHub says about the repositories HQ is built from, and what asks for a person.

Read from the GitHub App's ``github.repository`` reading, which the controller
takes under a read-only token per repository, with the ``github.workflow_run``
and ``github.open_pull_request`` readings taken in the same pass; nothing here
calls GitHub. A
project joins to its repository by its URL, and Notifications takes the
few things on GitHub that wait on a person: a deploy held for approval, a
default branch failing, a serious alert.
"""

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any, NamedTuple, Self

from django.conf import settings
from django.utils import timezone
from django.utils.text import get_text_list

from hq.domains.control_plane.observations.contract import ObservationRecord, ReadingPart
from hq.domains.control_plane.observations.git_repository import HeadCommit
from hq.domains.control_plane.observations.github import (
    ACTIONS,
    CODE_SCANNING,
    DEPENDABOT,
    LEAKED_CREDENTIALS,
    PROVIDER,
    REPOSITORY_KIND,
    ActionsRunner,
    DependabotAlert,
    Deployment,
    RepositoryRecord,
    WaitingRun,
    WorkflowRunRecord,
)
from hq.domains.control_plane.observations.github_pulls import (
    FAILING_CONCLUSIONS,
    AlertCounts,
    CheckRun,
    JobFailure,
    PullRequestRecord,
    check_word,
)
from hq.domains.control_plane.observations.host import HostRehearsalRecord
from hq.domains.control_plane.provider_adapters.github import PROPOSAL_BRANCH, UPDATE_BRANCH
from hq.domains.control_plane.reading_parts import refused_parts
from hq.platform.application.labels import dotted, short_commit

from . import asks, deploy_outcomes, release_timeline
from .action_links import read_link
from .check_refusals import Refused
from .containers.image_findings import SERIOUS
from .deploy_outcomes import PRODUCTION
from .failure_causes import NO_CAUSE, failing_said, refused_by, stated
from .freshness import Freshness, freshness
from .github_public import RepositoryKey, repository_key
from .inbound_events import Told, told
from .labels import say
from .moments import Span, when
from .projection import iso, projected, read_once
from .sequence_steps import Step
from .tables import Below, Cell, Said
from .thresholds import Threshold
from .tone import Phrase, Severity, Tone
from .ui import counted
from .web_addresses import web_url
from .workflow_contracts import ActionLink
lazy from .app_updates import app_updates
lazy from .facts import kept_by, last_held, loaded, snapshots_of

# A deploy held for approval is fine for a while; hours later it is a
# scheduled run about to be cancelled.
WAITING_SERIOUS_AFTER = Threshold(timedelta(hours=1), "time")
# The rule that raises a run held for a reviewer, which a deploy's Approval step leaves to it.
WAITING_RULE = "github-waiting"


class CheckState(NamedTuple):
    """How a check, a workflow run or a head's checks as a whole stand, in
    the one word every page says it in."""

    word: str
    # As asked-for work stands (``asks``), which colors it.
    state: str

    @property
    def tone(self) -> Tone:
        return Tone(asks.Standing(self.state, word=self.word).tone or Tone.NEUTRAL)


# How each word GitHub says a check in stands as asked-for work, its words
# ``check_word``'s; one it adds stands idle.
_STANDS = {
    "success": asks.DONE,
    **dict.fromkeys(FAILING_CONCLUSIONS, asks.FAILED),
    **dict.fromkeys(("pending", "in_progress"), asks.RUNNING),
    **dict.fromkeys(("queued", "waiting", "requested"), asks.QUEUED),
}


def check_state(said: str) -> CheckState:
    return CheckState(check_word(said), _STANDS.get(said, asks.IDLE))


# The one severity secret scanning reports: a credential found in the code.
LEAKED = "leaked"
# Alert severities, worst first, across every part that reports them.
SEVERITY_ORDER = ("critical", "high", "medium", "moderate", "low", "note", "warning", "error", LEAKED, "unknown")
# The alerts that put a repository in Notifications: a leaked credential is
# usable by whoever reads the code, whatever its scanner calls it.
SERIOUS_ALERTS = (*SERIOUS, LEAKED)
# GitHub's list of each part's open alerts, under the repository's
# ``/security``: the overview there leads with a security policy, not alerts.
ALERT_PAGES: Mapping[ReadingPart, str] = {
    CODE_SCANNING: "code-scanning",
    DEPENDABOT: "dependabot",
    LEAKED_CREDENTIALS: "secret-scanning",
}
# The branches an app update's pull request is opened from: Renovate's, and
# HQ's own proposals of a Compose change (``github.PullBranch``).
UPDATE_BRANCHES = (UPDATE_BRANCH, PROPOSAL_BRANCH)


@dataclass(frozen=True, slots=True)
class CommitChecks:
    """A commit's checks, each as its last run stands, why the failing ones
    failed, by name, and the one reading of them every answer takes: the
    state, and what fails."""

    runs: tuple[CheckRun, ...] = ()
    failures: Mapping[str, JobFailure] = field(default_factory=dict)
    # What fails its branch from another commit: a job of a workflow whose newest run was there.
    beside: frozenset[str] = frozenset()
    # A branch's jobs, which fail it as their workflow's run does: a workflow may let one fail.
    judged: frozenset[str] = frozenset()
    # Whether one of them failed in a run HQ has not read, so nothing says whether the branch fails.
    unread: bool = False

    @classmethod
    def of(cls, record: PullRequestRecord | RepositoryRecord) -> Self:
        return cls(tuple(record.check_runs), record.failures)

    @property
    def failing(self) -> list[str]:
        """The failing checks by name."""

        failed = {run.name for run in self.runs if run.conclusion in FAILING_CONCLUSIONS}
        return sorted(failed - self.judged | self.beside)

    @property
    def running(self) -> int:
        """How many have not ended."""

        return sum(run.status != "completed" for run in self.runs)

    @property
    def state(self) -> str:
        """Failing once any fails, pending while any runs, "" where none is said or a failed job's run is unread."""

        if self.failing:
            return "failure"
        return "pending" if self.running else "success" if self.runs and not self.unread else ""


def laid[R: (PullRequestRecord, RepositoryRecord, WorkflowRunRecord)](
    record: R, member: str, said: Iterable[Told], aside: Collection[int]
) -> R:
    """``record`` with what events told of its checks, ``member``'s, since it
    was read: each job as its own event says it, never one of a run ``aside``
    holds. An app other than GitHub Actions tells of its suite alone, which
    stands as one check named for the app, once it failed. A check told since
    fails for a reason no read has given yet."""

    runs = {run.name: run for run in getattr(record, member)}
    failures = dict(record.failures)
    for each in said:
        if not isinstance(run := each.fact, CheckRun) or run.run_id in aside:
            continue
        if (app := each.said.get("app")) and (
            app == ACTIONS or (run.name not in runs and run.conclusion not in FAILING_CONCLUSIONS)
        ):
            continue
        runs[run.name] = run
        failures.pop(run.name, None)
    return record.model_copy(update={member: list(runs.values()), "failures": failures})


def _failed_as(row: Cell, why: str) -> Cell:
    """``row``, which names what failed, with why behind its fold: a tool's
    own output (``failing_said``), quoted as it was written."""

    return replace(row, below=(Below("", readout=why),)) if why and why != NO_CAUSE else row


def workflow_run(run: WorkflowRunRecord) -> tuple[Said, ...]:
    """One ``github.workflow_run`` record, as a row of a repository's panel:
    the workflow, its failing jobs, what it came to (or where it is while it
    has not finished) in its tone, then its branch, commit and age, over why
    they failed (``_failed_as``)."""

    said = run.conclusion or run.status
    state = check_state(said) if said else None
    failing = [job.name for job in run.jobs if job.conclusion in FAILING_CONCLUSIONS]
    failed, why = failing_said(failing, run.failures)
    named = Cell(run.name or "Workflow").leading_to(web_url(run.url))
    return (
        _failed_as(named.beside(failed, Phrase(state.word, state.tone) if state else None), why),
        str(dotted(run.branch, short_commit(run.sha), _age(run.created_at))),
    )


def _age(stamp: datetime | None) -> str:
    """How long ago a provider's stamp was, or nothing where it has none."""

    return when(stamp) if stamp else ""


def _pull_row(pull: PullRequestRecord, *details: str, age: str) -> tuple[Said, ...]:
    """A pull request as a row: its title leading to it on GitHub, its number
    first in the detail, then ``details``, what it waits for, its failing
    checks and how its checks stand, over why they failed (``_failed_as``)."""

    checks = pull_checks(pull)
    said = str(dotted(f"#{pull.number}", *details, *checks.waits, checks.failing))
    named = Cell(pull.title).leading_to(web_url(pull.url)).beside(said, Phrase(checks.badge, checks.tone))
    return _failed_as(named, checks.why), age


class PullChecks(NamedTuple):
    """A pull request's checks as every page says them: the badge, its tone,
    the failing ones named while they fail, why, in the failing tool's own
    words (what its update run could not update, else its first failing
    job's cause, ``failure_cause``) or that nothing says, and the page that
    shows it: the failing check's run, else the pull request's checks; and
    what else GitHub says it waits for."""

    badge: str
    tone: Tone
    failing: str
    why: str
    run: str
    # What the failing checks refused, where every one states a refusal HQ knows (``check_refusals``).
    refused: Refused | None = None
    # What it waits for besides, in GitHub's answer (``waits_beside``).
    waits: tuple[str, ...] = ()


def pull_checks(pull: PullRequestRecord) -> PullChecks:
    checks = CommitChecks.of(pull)
    waits = pull.waits_beside(checks.state)
    state = check_state(checks.state) if checks.state else None
    badge, tone = (f"Checks {state.word.lower()}", state.tone) if state else ("No checks", Tone.NEUTRAL)
    if not checks.failing:
        return PullChecks(badge, tone, "", "", "", waits=waits)
    failing, why = failing_said(checks.failing, checks.failures, stated(pull.artifact_problem))
    failed = next((link for run in checks.runs if run.name in checks.failing and (link := web_url(run.url))), "")
    shown = web_url(pull.url)
    known = (
        None
        if pull.artifact_problem or any(job not in checks.failures for job in checks.failing)
        else refused_by(*(checks.failures[job] for job in checks.failing))
    )
    run = failed or (f"{shown}/checks" if shown else "")
    return PullChecks(badge, tone, failing, why or NO_CAUSE, run, known, waits)


def check_step(run: CheckRun) -> Step:
    """One check of a pull request's head as a step every page draws: its
    name, ``Passed`` in ``58 s`` or ``Running`` since 2 minutes ago, linked
    to its run on GitHub where one is named."""

    # One that ended neither passed nor failed (skipped, neutral) stands idle.
    state = check_state(run.conclusion if run.status == "completed" else run.status)
    took = ""
    if run.started_at is not None:
        took = (
            str(Span(run.completed_at - run.started_at))
            if run.completed_at is not None
            else say(t"since {when(run.started_at)}")
        )
    standing = asks.Standing(state.state, took, word=state.word, url=web_url(run.url))
    return Step(run.name, standing, by=PROVIDER)


def _severity_rank(level: str) -> int:
    return SEVERITY_ORDER.index(level) if level in SEVERITY_ORDER else len(SEVERITY_ORDER)


@dataclass(frozen=True, slots=True)
class Repository:
    name: str
    record: RepositoryRecord
    observed_at: datetime | None
    # The parts GitHub does not offer on this repository, by name.
    unoffered: frozenset[str] = frozenset()
    # Whether its last read answered; its record is of an earlier one where not.
    answered: bool = True

    @property
    def runs(self) -> tuple[WorkflowRunRecord, ...]:
        """Its ``github.workflow_run`` records, newest first, read for every
        repository at once by a page that shows them, with the runs its
        events told since laid over them (``_told_runs``)."""

        read = _runs().get(self.name, ())
        return self._told_over("runs", read, partial(_told_runs, record=self.record))

    @property
    def pull_requests(self) -> tuple[PullRequestRecord, ...]:
        """Its ``github.open_pull_request`` records as the controller listed
        them, read for every repository at once by a page that shows them,
        with what its events told since laid over them (``_told_pulls``)."""

        read = _pulls().get(self.name, ())
        return self._told_over("pulls", read, partial(_told_pulls, record=self.record, aside=self._aside))

    def _told_over[T](self, part: str, read: T, lay: Callable[[T, _Said], T]) -> T:
        """``read`` with what its events told since laid over it by ``lay``, once per projection."""

        if not (said := self.told):
            return read
        return read_once(f"github_estate.{part}:{self.name}", lambda: lay(read, said))

    @property
    def head(self) -> HeadCommit:
        """Its default branch's head commit, as read or pushed since (``_told_head``)."""

        return _told_head(self.record, self.told)

    @property
    def pushed_at(self) -> datetime | None:
        return _told_pushed_at(self.record, self.told)

    @property
    def checks(self) -> CommitChecks:
        """Its head's checks as read and told since (``laid``), those told
        alone for a head pushed since, with what fails the branch: a workflow
        fails it from a run that failed until one passes, by its failing jobs,
        or by its own name where none of them says so. A failed job of a run
        HQ has not read says neither."""

        sha, read = self.head.get("sha", ""), self.record
        if sha != read.head.get("sha", ""):
            read = read.model_copy(update={"check_runs": [], "failures": {}})
        head = CommitChecks.of(laid(read, "check_runs", self.told.get(sha, ()), self._aside))
        beside, failures = set(), dict(head.failures)
        for run in self._failing_runs:
            jobs = {job.name for job in run.jobs if job.conclusion in FAILING_CONCLUSIONS}
            beside |= jobs or {run.name}
            failures = {name: why for name, why in run.failures.items() if name in jobs} | failures
        ours, held = [check for check in head.runs if check.run_id], {run.id for run in self.runs}
        return replace(
            head,
            failures=failures,
            beside=frozenset(beside),
            judged=frozenset(job.name for job in ours),
            unread=any(job.conclusion in FAILING_CONCLUSIONS and job.run_id not in held for job in ours),
        )

    @property
    def _failing_runs(self) -> tuple[WorkflowRunRecord, ...]:
        """Each workflow's newest run on the default branch, where it failed."""

        branch, aside = self.record.default_branch, self._aside
        failed = (run for run in self.runs if run.branch == branch and run.conclusion in FAILING_CONCLUSIONS)
        return tuple(run for run in failed if run.id not in aside)

    @property
    def _aside(self) -> frozenset[int]:
        """The runs told since the read that may say nothing of the commit
        they ran at, by id: GitHub's own, or one dispatched, which may check
        another commit. The read, which has a run's title, says which; one
        dispatched on another branch never says anything of this one."""

        read = _runs().get(self.name, ())
        told = [run for _, run in _of_record(self.told, WorkflowRunRecord)]
        may = {run.id for run in told if run.event in _MAY_BE_ASIDE} - {run.id for run in read}
        apart = (run for run in read if run.event == "workflow_dispatch" and run.branch != self.record.default_branch)
        return frozenset(may) | {run.id for run in apart}

    @property
    def told(self) -> Mapping[str, tuple[Told, ...]]:
        """What its events told since its read, by what each is about, in the order they were said:
        read for every repository at once, by a page that shows it (``inbound_events.told``)."""

        return _told().get(self.name, {})

    @property
    def deployments(self) -> list[Deployment]:
        """Its deployments as read, with what its events told since laid over them (``_told_deployments``)."""

        return self._told_over("deployments", self.record.deployments, _told_deployments)

    @property
    def runners(self) -> list[ActionsRunner]:
        """Its runners as read, each busy as the newest job told of it since says."""

        told = {
            each.said["runner"]: job.status == "in_progress"
            for each, job in _of_record(self.told, CheckRun)
            if each.said.get("runner")
        }
        return [{**each, "busy": told.get(each["name"], each["busy"])} for each in self.record.runners]

    @property
    def waiting(self) -> list[WaitingRun]:
        """Its runs held for a reviewer: production's newest release while its
        status, read or told since, says it waits, then each run the read
        holds whose own deployments say neither that nor that they began."""

        newest = {(item.run_id, item.environment): item for item in reversed(self.deployments) if item.run_id}
        said = {at for at, item in newest.items() if item.awaiting or item.ended or item.state == "in_progress"}
        held = [
            run
            for run in self.record.waiting
            if not any((run.get("id"), environment) in said for environment in run.get("environments") or ())
        ]
        release = next(iter(self.releases), None)
        if release is None or not release.awaiting:
            return held
        run = self._run(release.run_id)
        waits = WaitingRun(
            id=release.run_id,
            name=run.name if run is not None else "",
            sha=release.sha,
            url=release.url,
            created_at=iso(release.created_at) or "",
            environments=[PRODUCTION],
        )
        return [waits, *held]

    def __getattr__(self, item: str) -> Any:
        """A field of the record, as its kind's schema reads it."""

        return getattr(self.record, item)

    @property
    def reading(self) -> Freshness:
        return freshness(REPOSITORY_KIND, self.observed_at)

    @property
    def short(self) -> str:
        return self.name.split("/", 1)[-1]

    @property
    def failing(self) -> bool:
        return self.checks.state == "failure"

    @property
    def checks_said(self) -> Phrase:
        """The head's checks in a word and their tone: none while nothing runs on it."""

        said = self.checks.state
        words = {"failure": "Failing", "pending": "Running", "success": "Passing"}.get(said, "None")
        return Phrase(words, check_state(said).tone if said else "")

    @property
    def failing_runs(self) -> tuple[ActionLink, ...]:
        """A link to each workflow whose newest run on the default branch failed."""

        found = []
        for run in self._failing_runs:
            if url := web_url(run.url):
                name = run.name or "Workflow"
                found.append(read_link("failing-run", f"{name} run", url, reason=f"{name} failed on this branch."))
        return tuple(found)

    @property
    def workflow_runs(self) -> tuple[tuple[Said, ...], ...]:
        """Each workflow's newest run on any branch, as the repository's panel shows it."""

        newest = {run.name: run for run in reversed(self.runs)}
        return tuple(workflow_run(run) for run in self.runs if newest[run.name] is run)

    @property
    def serious_alerts(self) -> int:
        return sum(self.alerts_at(level) for level in SERIOUS_ALERTS)

    @property
    def leaked_credentials(self) -> int:
        return self.alerts_at(LEAKED)

    def alerts_of(self, part: ReadingPart) -> AlertCounts:
        """``part``'s open alerts by severity, none where it was not read."""

        return next((counts for name, counts in self.record.alerts.items() if name == part.name), {})

    def alerts_at(self, level: str) -> int:
        return sum(counts.get(level, 0) for counts in self.record.alerts.values())

    @property
    def severities(self) -> list[str]:
        """Open alerts by severity in words, worst first: ``["2 high", "1 low"]``."""

        totals: dict[str, int] = {}
        for counts in self.record.alerts.values():
            for level, n in counts.items():
                totals[level] = totals.get(level, 0) + n
        return [f"{totals[level]} {level}" for level in sorted(totals, key=_severity_rank)]

    @property
    def serious_said(self) -> tuple[str, str]:
        """What its serious alerts are called, as one and as many: leaked
        credentials where every one is, else serious alerts."""

        if self.leaked_credentials == self.serious_alerts:
            return "leaked credential", "leaked credentials"
        return "serious alert", "serious alerts"

    @property
    def alerts_said(self) -> Phrase:
        """The open alerts counted in their tone, the serious ones named in the
        words Notifications counts them in, and none as clear only where
        every part was read. Every page that counts a repository's alerts says
        this."""

        if not self.record.alerts:
            return Phrase("Not offered" if self.unoffered.issuperset(part.name for part in ALERT_PAGES) else "Not read")
        if not self.open_alerts:
            read = [part.label for part in ALERT_PAGES if part.name in self.record.alerts]
            return Phrase(f"No open {get_text_list(read, 'or')}") if self.alerts_unread else Phrase("Clear", Tone.GOOD)
        if not self.serious_alerts:
            return Phrase(counted(self.open_alerts, "open alert", "open alerts"), Tone.ATTENTION)
        serious = counted(self.serious_alerts, *self.serious_said)
        if self.serious_alerts == self.open_alerts:
            return Phrase(serious, Tone.SERIOUS)
        return Phrase(f"{counted(self.open_alerts, 'open alert', 'open alerts')}, {serious}", Tone.SERIOUS)

    @property
    def alerts_unread(self) -> str:
        """The parts whose alerts were not read while another's were, and those GitHub does not offer here."""

        if not self.record.alerts:
            return ""
        missing = [part for part in ALERT_PAGES if part.name not in self.record.alerts]
        unoffered = [part.label for part in missing if part.name in self.unoffered]
        unread = [part.label for part in missing if part.name not in self.unoffered]
        return str(
            dotted(
                f"Not read: {', '.join(unread)}" if unread else "",
                f"Not offered: {', '.join(unoffered)}" if unoffered else "",
            )
        )

    @property
    def alerts_detail(self) -> str:
        """What stands behind ``alerts_said``: the open alerts by severity, and the parts not read."""

        return str(dotted(*self.severities, self.alerts_unread))

    @property
    def update_pulls(self) -> tuple[PullRequestRecord, ...]:
        """Open pull requests of an app update, Renovate's or HQ's own proposal, newest first."""

        return tuple(pull for pull in self.pull_requests if pull.branch.startswith(UPDATE_BRANCHES))

    @property
    def other_pulls(self) -> tuple[PullRequestRecord, ...]:
        """Open pull requests a person or another tool opened."""

        return tuple(pull for pull in self.pull_requests if not pull.branch.startswith(UPDATE_BRANCHES))

    @property
    def pull_rows(self) -> tuple[tuple[Said, ...], ...]:
        """``other_pulls`` as rows: each one's number, author, whether it is a
        draft, the code scanning alerts open on its merge ref, and its age."""

        rows = []
        for pull in self.other_pulls:
            alerts = sum(pull.alerts.get("code_scanning", {}).values())
            rows.append(
                _pull_row(
                    pull,
                    pull.author,
                    "draft" if pull.draft else "",
                    counted(alerts, "code scanning alert", "code scanning alerts") if alerts else "",
                    age=_age(pull.updated_at),
                )
            )
        return tuple(rows)

    @property
    def update_rows(self) -> tuple[tuple[Said, ...], ...]:
        """The update pull requests, then the Dependabot alerts none of them
        answers, as one list: a pull request with how its checks stand (the
        failing ones named), an alert with its severity and what would fix it."""

        rows = []
        apps: dict[Any, list[str]] = {}
        for update in app_updates():
            if update.repository == self.name:
                apps.setdefault(update.number, []).extend((update.app, update.fixes_counted))
        for pull in self.update_pulls:
            opened = say(t"opened {when(pull.created_at)}") if pull.created_at else ""
            said = apps.get(pull.number, ())
            rows.append(_pull_row(pull, *said, age=opened))
        for alert in self.unmatched_alerts:
            fixed = alert.get("first_patched_version")
            severity = Severity.of(alert.get("severity")) if alert.get("severity") else None
            rows.append(
                (
                    Cell(str(alert.get("package") or ""))
                    .leading_to(web_url(alert.get("url")))
                    .beside(
                        str(
                            dotted(
                                "No update open",
                                f"fixed in {fixed}" if fixed else "no fixed version yet",
                                str(alert.get("manifest_path") or ""),
                            )
                        ),
                        Phrase(str(severity), severity.tone) if severity else None,
                    ),
                )
            )
        return tuple(rows)

    @property
    def oldest_update_days(self) -> int | None:
        """How many whole days the longest open update has been open."""

        opened = [pull.created_at for pull in self.update_pulls if pull.created_at is not None]
        now = timezone.now()
        return max((max(0, (now - at) // timedelta(days=1)) for at in opened), default=None)

    @property
    def unmatched_alerts(self) -> list[DependabotAlert]:
        """Open Dependabot alerts no open update pull request answers, worst first.

        A name match: the reading does not say which package a pull request
        updates, so an alert is answered when its package's name appears in an
        update's branch or title, ignoring case.
        """

        updates = [f"{pull.branch} {pull.title}".lower() for pull in self.update_pulls]
        found = []
        for alert in self.record.dependabot_alerts or ():
            package = str(alert.get("package") or "").lower()
            if not package or not any(package in text for text in updates):
                found.append(alert)
        return sorted(found, key=lambda alert: _severity_rank(str(alert.get("severity") or "")))

    @property
    def open_alerts(self) -> int:
        return sum(sum(counts.values()) for counts in self.record.alerts.values())

    def alert_links(self, levels: Collection[str] = ()) -> tuple[ActionLink, ...]:
        """A link to GitHub's list of each part's open alerts, the part holding
        the worst first; with ``levels``, only the parts holding one of those."""

        found = []
        for part, page in ALERT_PAGES.items():
            counts = self.alerts_of(part)
            held = [level for level, n in counts.items() if n]
            if held and (not levels or any(level in levels for level in held)):
                link = read_link(f"alerts-{part.name}", part.label, f"{self.url}/security/{page}")
                found.append((min(map(_severity_rank, held)), link))
        return tuple(link for _, link in sorted(found, key=lambda item: item[0]))

    @property
    def alerts_url(self) -> str:
        """Where the open alerts are listed: the worst part's list, or the
        security overview when none is open."""

        links = self.alert_links()
        return links[0].url if links else f"{self.url}/security"

    @property
    def ruled(self) -> bool:
        """Whether a ruleset holds its default branch: GitHub answers for a
        branch none holds with every rule off."""

        return any((self.record.rules or {}).values())

    @property
    def unrequired_said(self) -> Phrase:
        """How many checks run without being required, in attention."""

        return Phrase(counted(len(self.unrequired_checks), "check not required", "checks not required"), Tone.ATTENTION)

    @property
    def unrequired_checks(self) -> list[str]:
        """Checks that run on a pull request but the default branch's rules do not
        require: the ones that could stop a merge and do not."""

        required = set((self.record.rules or {}).get("required_checks") or ())
        return [name for name in self.record.pull_request_checks if name not in required]

    @property
    def production_environment(self) -> Mapping[str, Any] | None:
        return next((item for item in self.record.environments if item.get("name") == PRODUCTION), None)

    @property
    def reviewed(self) -> bool:
        """Whether production's environment names a required reviewer."""

        environment = self.production_environment
        return bool(environment and environment.get("reviewers"))

    @property
    def releases(self) -> tuple[Deployment, ...]:
        """Production's deployments the reading keeps, newest first."""

        return tuple(item for item in self.deployments if item.environment == PRODUCTION)

    @property
    def production(self) -> Deployment | None:
        """Production's last deploy: its newest deployment a deploy began on,
        never a release still waiting for its reviewer."""

        return next((item for item in self.releases if not item.awaiting), None)

    @property
    def running(self) -> Deployment | None:
        """Production's deployment the host runs (``release_timeline.running``).
        A deploy that fails is rolled back without a deployment of its own, so
        this is the newest that went live, not the newest deployment; None
        before one has or while a deploy since left production unknown."""

        line = [deploy_outcomes.deployed(item) for item in self.releases]
        found = release_timeline.running(line)
        return self.releases[line.index(found)] if found is not None else None

    @property
    def started_here(self) -> Deployment | None:
        """Production's deployment this process runs, its deploy ended or not: the one whose image was
        rehearsed as the commit this build names, a pull request's head where that is what composed it."""

        rehearsed = kept_by(HostRehearsalRecord, "image")
        ours = {image for image, each in rehearsed.items() if each.revision == settings.SEVERINO_HQ_REVISION}
        return next((item for item in self.releases if item.image in ours), None)

    @property
    def running_run(self) -> WorkflowRunRecord | None:
        """The workflow run that put ``running`` there, as read or told since:
        it ends after its last job, so a step that follows the deploy (the
        events Worker's) is under way until it does. None where none is held."""

        return self._run(self.running.run_id) if self.running is not None else None

    def _run(self, run_id: int) -> WorkflowRunRecord | None:
        return next((run for run in self.runs if run_id and run.id == run_id), None)

    @property
    def deployed_sha(self) -> str:
        """The commit production runs, which every page and answer about a release names."""

        return self.running.sha if self.running is not None else ""

    def commit_of(self, digest: str, built: str) -> str:
        """The commit an image of this repository is released as: the one the
        production deployment of ``digest`` records, which every page about a
        release names. ``built``, the commit the image names, only where no
        deployment records it, since an image promoted from its pull request
        names that head, a commit no branch holds."""

        pinned = {deploy_outcomes.digest(item): item.sha for item in self.releases}
        pinned.pop("", None)
        if digest in pinned:
            return pinned[digest]
        deployed = self.deployed_sha
        # What production runs, unless this image is shown to be another.
        return deployed if deployed and not (digest and pinned) else built

    @property
    def production_said(self) -> Phrase:
        """How production's last deploy ended, in a few words and their tone: "" where there is none."""

        if self.production is None:
            return Phrase("")
        return Phrase(*deploy_outcomes.said(self.production, reviewed=self.reviewed))

    @property
    def verification_said(self) -> Phrase:
        """That the release production runs was found signed before it was
        deployed: "" where its deploy's outcome does not say, or no release is
        known to run. One whose signature is refused never runs."""

        verified = self.running is not None and deploy_outcomes.signature_verified(self.running)
        return Phrase("Signature verified", Tone.GOOD) if verified else Phrase("")

    @property
    def undeployed(self) -> bool | None:
        """Whether the default branch has moved past what production runs: None
        when either commit is unknown, so an unread deploy is never "current".
        Never past a commit this process runs, which GitHub records as deployed
        only once its deploy ends."""

        head, deployed = str(self.head.get("sha", "")), self.deployed_sha
        here = self.started_here
        if head and head in (settings.SEVERINO_HQ_REVISION, here.sha if here is not None else ""):
            return False
        if not head or not deployed:
            return None
        return head != deployed


@projected
def repositories() -> dict[str, Repository]:
    """Every repository the App reads, by ``owner/name``. Read once per projection."""

    found: dict[str, Repository] = {}
    for snapshot in snapshots_of(REPOSITORY_KIND):
        unoffered = {(refused.scope, refused.part.name) for refused in refused_parts(snapshot) if refused.unoffered}
        for record in loaded(snapshot, RepositoryRecord):
            if record.repository:
                name = record.repository
                # A record carried across sweeps holds what it held when it
                # was read, so its age is that read's, never the sweep's.
                read_at = snapshot.read_of(record)
                off = frozenset(part for scope, part in unoffered if scope == repository_key(name))
                answered = snapshot.answered(record.through, name)
                found[name] = Repository(name, record, read_at, off, answered)
    return found


def _by_repository[R: WorkflowRunRecord | PullRequestRecord](shape: type[R]) -> dict[str, list[R]]:
    """A kind's records by the repository each names, as its schema reads them."""

    found: dict[str, list[R]] = {}
    for _snapshot, record in last_held(shape, connected=True):
        if record.repository:
            found.setdefault(record.repository, []).append(record)
    return found


@projected
def _runs() -> dict[str, tuple[WorkflowRunRecord, ...]]:
    return {
        name: tuple(sorted(runs, key=lambda run: run.created_at.timestamp() if run.created_at else 0.0, reverse=True))
        for name, runs in _by_repository(WorkflowRunRecord).items()
    }


@projected
def _pulls() -> dict[str, tuple[PullRequestRecord, ...]]:
    return {name: tuple(pulls) for name, pulls in _by_repository(PullRequestRecord).items()}


@projected
def _told() -> dict[str, dict[str, tuple[Told, ...]]]:
    return told(PROVIDER, {name: at for name, held in repositories().items() if (at := held.observed_at) is not None})


# What GitHub's events told of a repository since its read, laid over what was
# read: each fact is a partial of the record it changes, and stands as told
# until that repository's next read (``inbound_events.told``), which holds
# what an event's body cannot carry.
# Security: a fact is only ever one the Worker forwarded from a delivery whose
# signature it checked, and it never outlives the next read of its subject.
type _Said = Mapping[str, tuple[Told, ...]]

# The events whose runs are a pull request's, which on the default branch are
# never the branch's own (``WorkflowRunRecord``).
_PULL_EVENTS = frozenset({"pull_request", "pull_request_target"})
# The events whose runs may be set apart from the commit they ran at, as
# ``githubAside`` in github_checks.go judges each by its title.
_MAY_BE_ASIDE = frozenset({"dynamic", "workflow_dispatch"})
# What a push that deletes its ref moves it to.
_NO_COMMIT = "0" * 40


def _of_record[F: ObservationRecord](told: _Said, record: type[F]) -> list[tuple[Told, F]]:
    """Each fact told that is a partial of ``record``, in the order they were said."""

    found = [(each, fact) for said in told.values() for each in said if isinstance(fact := each.fact, record)]
    return sorted(found, key=lambda pair: pair[0].said_at)


def _told_head(record: RepositoryRecord, told: _Said) -> HeadCommit:
    """The default branch's head commit: the newest pushed to it since the read, else the read's."""

    branch = f"refs/heads/{record.default_branch}"
    for push, fact in reversed(_of_record(told, RepositoryRecord)):
        if push.said.get("ref") == branch and push.about != _NO_COMMIT:
            return {"author": push.said.get("author_name", ""), **fact.head}
    return record.head


def _told_pushed_at(record: RepositoryRecord, told: _Said) -> datetime | None:
    """When the repository was last pushed to, any branch: the newest push told since the read, else the read's."""

    pushes = (fact.pushed_at for _, fact in _of_record(told, RepositoryRecord))
    return max((stamp for stamp in (record.pushed_at, *pushes) if stamp), default=None)


def _told_runs(
    read: Sequence[WorkflowRunRecord], told: _Said, record: RepositoryRecord
) -> tuple[WorkflowRunRecord, ...]:
    """Each workflow's newest run on each branch, newest first, with each run
    told since standing as its workflow's on its branch, and each of its jobs
    as told since. One that ran again keeps none of the jobs read of it."""

    found = {(run.name, run.branch): run for run in read}
    for _, run in _of_record(told, WorkflowRunRecord):
        if run.branch == record.default_branch and run.event in _PULL_EVENTS:
            continue
        held = found.get((run.name, run.branch))
        same = held if held is not None and held.url == run.url else None
        if held and not same and held.created_at and run.created_at and run.created_at < held.created_at:
            continue
        again = same is not None and same.conclusion and not run.conclusion
        found[run.name, run.branch] = run.over(
            same or WorkflowRunRecord(connection_ref=record.connection_ref, repository=record.repository)
        ).model_copy(update={"jobs": [], "failures": {}} if again else {})
    newest = sorted(found.values(), key=lambda run: run.created_at.timestamp() if run.created_at else 0.0, reverse=True)
    return tuple(laid(run, "jobs", _jobs_of(run, told), ()) for run in newest)


def _jobs_of(run: WorkflowRunRecord, told: _Said) -> Iterator[Told]:
    """What was told of each of ``run``'s own jobs: a check of another app's has no run."""

    ours = told.get(run.sha, ()) if run.id else ()
    return (each for each in ours if isinstance(each.fact, CheckRun) and each.fact.run_id == run.id)


def _told_pulls(
    read: Sequence[PullRequestRecord], told: _Said, record: RepositoryRecord, aside: frozenset[int]
) -> tuple[PullRequestRecord, ...]:
    """The open pull requests, each opened since first: one told closed
    gone, one told otherwise as its event says it, and each check of its head
    as told since (``laid``). A head moved since the read has none of the
    checks or alerts read of the old one."""

    found = {pull.number: pull for pull in read}
    for each, pull in _of_record(told, PullRequestRecord):
        held = found.pop(pull.number, None)
        if each.said.get("state") == "closed":
            continue
        held = held or PullRequestRecord(
            connection_ref=record.connection_ref, repository=record.repository, head=pull.head
        )
        action, label = each.said.get("action"), each.said.get("label", "")
        labels = [name for name in held.labels if name != label or action != "unlabeled"]
        if action == "labeled" and label not in labels:
            labels.append(label)
        moved: dict[str, Any] = {} if pull.head == held.head else {"check_runs": [], "failures": {}, "alerts": {}}
        found[pull.number] = pull.over(held).model_copy(update={"labels": labels, **moved})
    numbers = [pull.number for pull in read]
    order = [number for number in reversed(found) if number not in numbers] + [n for n in numbers if n in found]
    return tuple(laid(pull, "check_runs", told.get(pull.head, ()), aside) for pull in map(found.__getitem__, order))


def _told_deployments(read: Sequence[Deployment], told: _Said) -> list[Deployment]:
    """The deployments ``read`` with what events told since: each
    deployment's status laid over the deployment it is of, or, where the read
    holds none, as a deployment of its own, newest first as GitHub lists them,
    so a deploy's own end moves what production runs as it arrives. They are
    laid in the order they were said, whatever commit each is of, so a commit
    deployed again stands over one deployed between."""

    found = list(read)
    for each, fact in _of_record(told, Deployment):
        _tell_deployment(found, fact, each.said_at)
    return found


def _tell_deployment(deployments: list[Deployment], fact: Deployment, at: datetime) -> None:
    """Lay ``fact``, said at ``at``, over the deployment it is of. One the
    read holds as ended takes only GitHub's marking it inactive: a status of
    its own deploy (its run, else the job its log names) is one the read
    already holds, and any other is a deploy again of the same commit, a
    deployment of its own. GitHub's own inactive mark, which reports no
    outcome, marks only a deployment the read holds."""

    status: dict[str, Any] = {"state_at": at, "told": True}
    if outcome := deploy_outcomes.reported(fact.state, fact.description):
        status |= {"outcome": outcome, "ended_at": at}
    for index, item in enumerate(deployments):
        named = ((getattr(fact, key), getattr(item, key)) for key in ("environment", "sha", "run", "image"))
        if any(value and value != held for value, held in named):
            continue
        if fact.state == "inactive" or not item.ended:
            deployments[index] = fact.over(item).model_copy(update=status)
            return
        if fact.run or (fact.url and item.url == fact.url):
            return
        break
    if fact.state == "inactive" and not outcome:
        return
    deployments.insert(0, fact.model_copy(update=status))


@projected
def _by_key() -> dict[RepositoryKey, Repository]:
    return {repository_key(name): repo for name, repo in repositories().items()}


def repository_for(url: str) -> Repository | None:
    """The repository a URL or an ``owner/name`` names, however its case is
    written, when the App reads it."""

    key = repository_key(url)
    return _by_key().get(key) if key else None


def last_push(record: Any) -> datetime | None:
    """When a record's repository last moved; None where the App does not read it."""

    repository = repository_for(record.repository_url)
    return repository.pushed_at if repository is not None else None
