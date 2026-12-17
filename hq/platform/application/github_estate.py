"""What GitHub says about the repositories HQ is built from, and what needs you.

Read from the GitHub App's ``github.repository`` reading, which the controller
takes under a read-only token per repository, with the ``github.workflow_run``
and ``github.open_pull_request`` readings taken in the same pass; nothing here
calls GitHub. A
project joins to its repository by its URL, and the action queue takes the
few things on GitHub that wait on a person: a deploy held for approval, a
default branch failing, a serious alert, an admission about to lapse.
"""

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, NamedTuple

from django.utils import timezone
from pydantic import BaseModel

from hq.domains.control_plane.observations.contract import ReadingPart
from hq.domains.control_plane.observations.github import (
    CODE_SCANNING,
    DEPENDABOT,
    FAILING_CONCLUSIONS,
    LEAKED_CREDENTIALS,
    PROVIDER,
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
    WORKFLOW_RUN_KIND,
    CheckRun,
    Checks,
    CheckSuite,
    Deployment,
    DeploymentStatus,
    JobFailure,
    PullRequest,
    PullRequestRecord,
    Push,
    RepositoryRecord,
    WorkflowRun,
    WorkflowRunRecord,
)
from hq.domains.control_plane.provider_adapters.github import PROPOSAL_BRANCH, UPDATE_BRANCH
from hq.platform.application.labels import capfirst, dotted, short_commit

from . import asks, deploy_outcomes, release_timeline
from .action_links import read_link
from .card_items import Badge, ListRow, RowTitle
from .check_refusals import Refused, refused
from .containers.image_findings import SERIOUS
from .entity_links import web_url
from .expiry import days_until
from .freshness import Freshness, freshness
from .github_public import repository_key
from .inbound_events import Told, told
from .labels import say
from .moments import Span, moment, when
from .projection import read_once
from .sequences import Step
from .thresholds import Threshold
from .tone import Phrase, Severity, Tone
from .ui import counted
from .workflow_contracts import ActionLink
lazy from .app_updates import app_updates
lazy from .facts import loaded, snapshots_of
lazy from .images import GHCR, ImageRef

# An admission artifact that lapses stops the composition admitting its
# extension, and nothing else says so until a deploy fails.
ARTIFACT_ATTENTION_DAYS = Threshold(14, "days")
ARTIFACT_SERIOUS_DAYS = Threshold(3, "days")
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


# Each word GitHub says a check in: its conclusion once it completed, else its
# status, or the head's combined state; one it adds stands idle in its own words.
_FAILED_WORDS = {
    "failure": "Failed",
    "timed_out": "Timed out",
    "action_required": "Action required",
    "startup_failure": "Failed to start",
}
CHECK_STATES = {
    "success": CheckState("Passed", asks.DONE),
    **{name: CheckState(_FAILED_WORDS[name], asks.FAILED) for name in sorted(FAILING_CONCLUSIONS)},
    "pending": CheckState("Running", asks.RUNNING),
    "in_progress": CheckState("Running", asks.RUNNING),
    "queued": CheckState("Queued", asks.QUEUED),
    "waiting": CheckState("Waiting", asks.QUEUED),
    "requested": CheckState("Queued", asks.QUEUED),
}


def check_state(said: str) -> CheckState:
    return CHECK_STATES.get(said) or CheckState(capfirst(said.replace("_", " ")), asks.IDLE)


# The one severity secret scanning reports: a credential found in the code.
LEAKED = "leaked"
# Alert severities, worst first, across every part that reports them.
SEVERITY_ORDER = ("critical", "high", "medium", "moderate", "low", "note", "warning", "error", LEAKED, "unknown")
# The alerts that put a repository in the action queue: a leaked credential is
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
# The environment whose deployments are releases, as Deploy names it.
PRODUCTION = "production"


def workflow_run(run: WorkflowRunRecord) -> ListRow:
    """One ``github.workflow_run`` record, as a row of a repository's panel:
    the workflow, its failing jobs and why (``failing_said``), what it came
    to (or where it is while it has not finished) in its tone, then its
    branch, commit and age."""

    said = run.conclusion or run.status
    state = check_state(said) if said else None
    failing = [job.name for job in run.jobs if job.conclusion in FAILING_CONCLUSIONS]
    return ListRow(
        RowTitle(run.name or "Workflow", web_url(run.url), external=True),
        detail=str(dotted(*failing_said(failing, run.failures))),
        meta=str(dotted(run.branch, short_commit(run.sha), _age(run.created_at))),
        state=Badge(state.word, state.tone) if state else None,
    )


def failing_said(failing: Sequence[str], failures: Mapping[str, JobFailure], *first: str) -> tuple[str, str]:
    """Failing checks as every page names them, and why in the failing tool's
    own words: the first of ``first`` that says (an update run's artifact
    problem), else the first failing check's cause (``failure_cause``)."""

    causes = (*first, *(failure_cause(failures[job]) for job in failing if job in failures))
    return ", ".join(failing), next((each for each in causes if each), "")


def _age(stamp: datetime | None) -> str:
    """How long ago a provider's stamp was, or nothing where it has none."""

    return when(stamp) if stamp else ""


def _pull_row(pull: PullRequestRecord, *details: str, meta: str = "", state: Badge | None = None) -> ListRow:
    """A pull request as a row: its title leading to it on GitHub, its number first in the detail."""

    return ListRow(
        RowTitle(pull.title, web_url(pull.url), external=True),
        detail=str(dotted(f"#{pull.number}", *details)),
        meta=meta,
        state=state,
    )


class PullChecks(NamedTuple):
    """A pull request's checks as every page says them: the badge, its tone,
    the failing ones named while they fail, why, in the failing tool's own
    words (what its update run could not update, else its first failing
    job's cause, ``failure_cause``) or that nothing says, and the page that
    shows it: the failing check's run, else the pull request's checks."""

    badge: str
    tone: Tone
    failing: str
    why: str
    run: str
    # What the failing checks refused, where every one states a refusal HQ knows (``check_refusals``).
    refused: Refused | None = None


def pull_checks(
    checks: Checks | None, artifact_problem: Sequence[str], runs: Sequence[CheckRun], url: str
) -> PullChecks:
    state = check_state(checks.state) if checks is not None and checks.state else None
    badge, tone = (f"Checks {state.word.lower()}", state.tone) if state else ("No checks", Tone.NEUTRAL)
    if checks is None or checks.state != "failure":
        return PullChecks(badge, tone, "", "", "")
    failing, why = failing_said(checks.failing, checks.failures, _stated(artifact_problem))
    named = sorted(runs, key=lambda run: run.name not in checks.failing)
    failed = next((link for run in named if run.conclusion in FAILING_CONCLUSIONS and (link := web_url(run.url))), "")
    shown = web_url(url)
    known = (
        None
        if artifact_problem or not checks.failing or any(job not in checks.failures for job in checks.failing)
        else _refused(*(checks.failures[job] for job in checks.failing))
    )
    run = failed or (f"{shown}/checks" if shown else "")
    return PullChecks(badge, tone, failing, why or NO_CAUSE, run, known)


def pull_checks_of(pull: PullRequestRecord) -> PullChecks:
    """``pull_checks`` of a ``github.open_pull_request`` record."""

    return pull_checks(pull.checks, pull.artifact_problem, pull.check_runs, pull.url)


class PullCheck(NamedTuple):
    """One check on a pull request's head, and whether GitHub told HQ of it
    since the pull request was read, which its next read replaces."""

    run: CheckRun
    told: bool = False


def check_step(check: PullCheck) -> Step:
    """One check of a pull request's head as a step every page draws: its
    name, ``Passed`` in ``58 s`` or ``Running`` since 2 minutes ago, told
    where an event said it since the read, linked to its run on GitHub where
    one is named."""

    run = check.run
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
    return Step(run.name, standing, by=PROVIDER, told=check.told)


# What GitHub's log marks a step's end with when the tool said nothing of
# its own: an exit code alone.
_EXITED = re.compile(r"(Process completed|The process '.*' failed) with exit code \d+\.?")
# A vulnerability govulncheck reports, by its id.
VULNERABILITY = re.compile(r"^Vulnerability #\d+: (\S+)")
# A line of a tool's output that says what failed.
_SAYS_FAILED = re.compile(r"\b(error|fatal|panic|failed|failure)\b", re.IGNORECASE)
# The most failure annotations a cause names before it counts the rest.
_ANNOTATIONS_SHOWN = 3
# What a failing check says where nothing it carries says why.
NO_CAUSE = "Cause unknown"


def failure_cause(said: JobFailure) -> str:
    """Why a job failed, in its own words: where its sealed failure logs were
    opened, what they say, since the public log only points at them; else
    what its check run's failure annotations say; else the error GitHub's log
    marks, where it says more than an exit code; else the first line of the
    step's output that says what failed. Empty where none says: the lines
    before a failure are output, not its cause (``JobFailure``)."""

    if withheld := [line.strip() for each in said.withheld for line in each.log]:
        return _stated(withheld)
    if (known := _refused(said)) is not None:
        return known.line
    if annotated := _annotated(said):
        return annotated
    if said.error and not _EXITED.fullmatch(said.error):
        return said.error
    return _said_failed([line.strip() for line in said.log])


def _said_failed(lines: Sequence[str]) -> str:
    """The first of ``lines`` that says what failed, or ""."""

    return next((line for line in lines if _SAYS_FAILED.search(line) or VULNERABILITY.match(line)), "")


def _stated(lines: Sequence[str]) -> str:
    """What a failure's own statement of it says (its sealed log, what an
    update run could not update): the line that says what failed, else its last."""

    return _said_failed(lines) or (lines[-1] if lines else "")


def _failures(said: JobFailure) -> list[str]:
    """Each of a job's failure annotations by its message's first line, once,
    leaving out GitHub's own mark of an exit code."""

    messages = (each.message.strip().partition("\n")[0] for each in said.annotations if each.level == "failure")
    return list(dict.fromkeys(message for message in messages if message and not _EXITED.fullmatch(message)))


def _refused(*failed: JobFailure) -> Refused | None:
    """What ``failed`` refused, where each job's every failure annotation
    states a refusal HQ knows (``check_refusals``); None otherwise."""

    lines = [_failures(each) for each in failed]
    return refused(line for each in lines for line in each) if lines and all(lines) else None


def _annotated(said: JobFailure) -> str:
    """What a job's failure annotations say (``_failures``): the first few, then a count."""

    shown = _failures(said)
    more = f" and {len(shown) - _ANNOTATIONS_SHOWN} more" if len(shown) > _ANNOTATIONS_SHOWN else ""
    return "; ".join(shown[:_ANNOTATIONS_SHOWN]) + more


def _severity_rank(level: str) -> int:
    return SEVERITY_ORDER.index(level) if level in SEVERITY_ORDER else len(SEVERITY_ORDER)


@dataclass(frozen=True, slots=True)
class Repository:
    name: str
    record: RepositoryRecord
    observed_at: datetime | None
    # Labels of the parts GitHub would not answer for this repository.
    refused: tuple[str, ...] = field(default=())

    @property
    def runs(self) -> tuple[WorkflowRunRecord, ...]:
        """Its ``github.workflow_run`` records, newest first, read for every
        repository at once by a page that shows them, with the runs its
        events told since laid over them (``_told_runs``)."""

        read = read_once("github_estate.runs", _runs).get(self.name, ())
        return self._told_over("runs", read, partial(_told_runs, record=self.record))

    @property
    def pull_requests(self) -> tuple[PullRequestRecord, ...]:
        """Its ``github.open_pull_request`` records as the controller listed
        them, read for every repository at once by a page that shows them,
        with what its events told since laid over them (``_told_pulls``)."""

        read = read_once("github_estate.pulls", _pulls).get(self.name, ())
        return self._told_over("pulls", read, partial(_told_pulls, record=self.record))

    def _told_over[T](self, part: str, read: T, lay: Callable[[T, _Said], T]) -> T:
        """``read`` with what its events told since laid over it by ``lay``, once per projection."""

        if not (said := self.told):
            return read
        return read_once(f"github_estate.{part}:{self.name}", lambda: lay(read, said))

    @property
    def head(self) -> dict[str, Any]:
        """Its default branch's head commit, as read or pushed since (``_told_head``)."""

        return _told_head(self.record, self.told)

    @property
    def pushed_at(self) -> datetime | None:
        return _told_pushed_at(self.record, self.told)

    @property
    def checks(self) -> Checks:
        """Its head's checks as read, none for a head pushed since the read,
        failing where a suite told since says so (``_told_checks``)."""

        sha = self.head.get("sha", "")
        read = self.record.checks if sha == self.record.head.get("sha", "") else Checks()
        return _told_checks(read, sha, self.told) or read

    @property
    def told(self) -> Mapping[str, tuple[Told, ...]]:
        """What its events told since its read, by what each is about, in the order they were said:
        read for every repository at once, by a page that shows it (``inbound_events.told``)."""

        return read_once("github_estate.told", _told).get(self.name, {})

    @property
    def deployments(self) -> list[Deployment]:
        """Its deployments as read, with what its events told since laid over them (``_told_deployments``)."""

        return self._told_over("deployments", self.record.deployments, _told_deployments)

    @property
    def waiting(self) -> list[dict[str, Any]]:
        """Its runs held for a reviewer as read, less each whose deployment
        an event since says its reviewer decided (``deployments``)."""

        if not self.told:
            return self.record.waiting
        decided = {item.run_id for item in self.deployments if item.told and item.run_id and not item.awaiting}
        return [run for run in self.record.waiting if run.get("id") not in decided]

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
        for run in self.runs:
            if run.branch != self.record.default_branch or run.conclusion not in FAILING_CONCLUSIONS:
                continue
            if url := web_url(run.url):
                name = run.name or "Workflow"
                found.append(read_link("failing-run", f"{name} run", url, reason=f"{name} failed on this branch."))
        return tuple(found)

    @property
    def workflow_runs(self) -> tuple[ListRow, ...]:
        """Each workflow's newest run on any branch, as the repository's panel shows it."""

        newest = {run.name: run for run in reversed(self.runs)}
        return tuple(workflow_run(run) for run in self.runs if newest[run.name] is run)

    @property
    def serious_alerts(self) -> int:
        return sum(self.alerts_at(level) for level in SERIOUS_ALERTS)

    @property
    def leaked_credentials(self) -> int:
        return self.alerts_at(LEAKED)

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
        words the action queue counts them in: "Not available" where GitHub
        offers none. Every page that counts a repository's alerts says this."""

        if not self.record.alerts:
            return Phrase("Not available")
        if not self.open_alerts:
            return Phrase("Clear", Tone.GOOD)
        if not self.serious_alerts:
            return Phrase(counted(self.open_alerts, "open alert", "open alerts"), Tone.ATTENTION)
        serious = counted(self.serious_alerts, *self.serious_said)
        if self.serious_alerts == self.open_alerts:
            return Phrase(serious, Tone.SERIOUS)
        return Phrase(f"{counted(self.open_alerts, 'open alert', 'open alerts')}, {serious}", Tone.SERIOUS)

    @property
    def update_pulls(self) -> tuple[PullRequestRecord, ...]:
        """Open pull requests of an app update, Renovate's or HQ's own proposal, newest first."""

        return tuple(pull for pull in self.pull_requests if pull.branch.startswith(UPDATE_BRANCHES))

    @property
    def other_pulls(self) -> tuple[PullRequestRecord, ...]:
        """Open pull requests a person or another tool opened."""

        return tuple(pull for pull in self.pull_requests if not pull.branch.startswith(UPDATE_BRANCHES))

    @property
    def pull_rows(self) -> tuple[ListRow, ...]:
        """``other_pulls`` as rows: each one's number, author, whether it is a
        draft, its failing checks and why, the code scanning alerts open on its
        merge ref, its age, and how its checks stand."""

        rows = []
        for pull in self.other_pulls:
            checks = pull_checks_of(pull)
            alerts = sum(pull.alerts.get("code_scanning", {}).values())
            rows.append(
                _pull_row(
                    pull,
                    pull.author,
                    "draft" if pull.draft else "",
                    checks.failing,
                    checks.why,
                    counted(alerts, "code scanning alert", "code scanning alerts") if alerts else None,
                    meta=_age(pull.updated_at),
                    state=Badge(checks.badge, checks.tone),
                )
            )
        return tuple(rows)

    @property
    def update_rows(self) -> tuple[ListRow, ...]:
        """The update pull requests, then the Dependabot alerts none of them
        answers, as one list: a pull request with how its checks stand (the
        failing ones named), an alert with its severity and what would fix it."""

        rows = []
        apps: dict[Any, list[str]] = {}
        for update in app_updates():
            if update.repository == self.name:
                apps.setdefault(update.number, []).extend((update.app, update.fixes_counted))
        for pull in self.update_pulls:
            checks = pull_checks_of(pull)
            opened = say(t"opened {when(pull.created_at)}") if pull.created_at else ""
            said = apps.get(pull.number, ())
            rows.append(
                _pull_row(pull, *said, checks.failing, checks.why, meta=opened, state=Badge(checks.badge, checks.tone))
            )
        for alert in self.unmatched_alerts:
            fixed = alert.get("first_patched_version")
            severity = Severity.of(alert.get("severity")) if alert.get("severity") else None
            rows.append(
                ListRow(
                    RowTitle(str(alert.get("package") or ""), web_url(alert.get("url")), external=True),
                    detail=str(
                        dotted(
                            "No update open",
                            f"fixed in {fixed}" if fixed else "no fixed version yet",
                            str(alert.get("manifest_path") or ""),
                        )
                    ),
                    state=Badge(severity, severity.tone) if severity else None,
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
    def unmatched_alerts(self) -> list[dict[str, Any]]:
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
            counts = next((counts for name, counts in self.record.alerts.items() if name == part.name), {})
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
    def production_verified(self) -> bool | None:
        """Whether production's last deploy found its image signed before
        deploying it, or refused it: None where its outcome does not say."""

        return deploy_outcomes.signature_verified(self.production) if self.production else None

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
    def deploy_said(self) -> Phrase:
        """Production's last deploy, and what its image's signature came to where its outcome says."""

        return self.verification_said or Phrase("Deployed" if self.production else "No deploy found")

    @property
    def verification_said(self) -> Phrase:
        """What production's last deploy found of its image's signature, where its outcome says."""

        if self.production_verified is None:
            return Phrase("")
        if self.production_verified:
            return Phrase("Signature verified", Tone.GOOD)
        return Phrase("Signature refused", Tone.SERIOUS)

    @property
    def deployed_cleanly(self) -> bool:
        """Whether production has a deploy whose signature was not refused:
        one whose outcome does not say is still the deploy."""

        return bool(self.production) and self.production_verified is not False

    @property
    def undeployed(self) -> bool | None:
        """Whether the default branch has moved past what production runs: None
        when either commit is unknown, so an unread deploy is never "current"."""

        head, deployed = str(self.head.get("sha", "")), self.deployed_sha
        if not head or not deployed:
            return None
        return head != deployed

    def expiring(self, names: Collection[str]) -> list[dict[str, Any]]:
        """The artifacts called one of ``names`` that lapse within ``ARTIFACT_ATTENTION_DAYS``, soonest first.

        Each admission run uploads its own under one name, and Compose reads the
        newest run's, so a name lapses when the last of its artifacts does.
        """

        last: dict[str, tuple[Any, dict[str, Any]]] = {}
        for item in self.record.artifacts:
            when = moment(item.get("expires_at", ""))
            name = item.get("name", "")
            if when is None or name not in names:
                continue
            if name not in last or last[name][0] < when:
                last[name] = (when, item)
        found = []
        for when, item in sorted(last.values(), key=lambda pair: pair[0]):
            days = days_until(when)
            if days <= ARTIFACT_ATTENTION_DAYS.value:
                found.append({**item, "days": max(days, 0)})
        return found


def repositories() -> dict[str, Repository]:
    """Every repository the App reads, by ``owner/name``. Read once per projection."""

    return read_once("github_estate.repositories", _load)


def pull_check_runs(found: Mapping[str, Repository]) -> dict[str, dict[int, tuple[PullCheck, ...]]]:
    """Each repository's open pull requests' checks, by its name and the pull's number: each as it
    was read, with what a job's event said since that read laid over it as told, the one place a
    told check stands in for a read one."""

    checks: dict[str, dict[int, tuple[PullCheck, ...]]] = {}
    for name, repository in found.items():
        for pull in repository.pull_requests:
            runs = {run.name: PullCheck(run) for run in pull.check_runs}
            for each in repository.told.get(pull.head, ()):
                if isinstance(each.fact, CheckRun):
                    runs[each.fact.name] = PullCheck(each.fact, told=True)
            checks.setdefault(name, {})[pull.number] = tuple(runs.values())
    return checks


def _by_repository[R: WorkflowRunRecord | PullRequestRecord](kind: str, shape: type[R]) -> dict[str, list[R]]:
    """A kind's records by the repository each names, as its schema reads them."""

    found: dict[str, list[R]] = {}
    for snapshot in snapshots_of(kind):
        for record in loaded(snapshot, shape):
            if record.repository:
                found.setdefault(record.repository, []).append(record)
    return found


def _runs() -> dict[str, tuple[WorkflowRunRecord, ...]]:
    return {
        name: tuple(sorted(runs, key=lambda run: run.created_at.timestamp() if run.created_at else 0.0, reverse=True))
        for name, runs in _by_repository(WORKFLOW_RUN_KIND, WorkflowRunRecord).items()
    }


def _pulls() -> dict[str, tuple[PullRequestRecord, ...]]:
    return {name: tuple(pulls) for name, pulls in _by_repository(PULL_REQUEST_KIND, PullRequestRecord).items()}


def _load() -> dict[str, Repository]:
    found: dict[str, Repository] = {}
    for snapshot in snapshots_of(REPOSITORY_KIND):
        refused_by_repo: dict[str, list[str]] = {}
        for item in snapshot.refused_parts:
            if isinstance(item, Mapping):
                refused_by_repo.setdefault(str(item.get("scope", "")), []).append(str(item.get("part", "")))
        for record in loaded(snapshot, RepositoryRecord):
            if record.repository:
                name = record.repository
                # A record carried across sweeps holds what it held when it
                # was read, so its age is that read's, never the sweep's.
                read_at = record.read_at or snapshot.observed_at
                found[name] = Repository(name, record, read_at, tuple(refused_by_repo.get(name, ())))
    return found


def _told() -> dict[str, dict[str, tuple[Told, ...]]]:
    return told(PROVIDER, {name: repository.record.read_at for name, repository in repositories().items()})


# What GitHub's events told of a repository since its read, laid over what was
# read: each fact stands as told until that repository's next read
# (``inbound_events.told``), which holds what an event's body cannot carry.
# Security: a fact is only ever one the Worker forwarded from a delivery whose
# signature it checked, and it never outlives the next read of its subject.
type _Said = Mapping[str, tuple[Told, ...]]

# The events whose runs are a pull request's, which on the default branch are
# never the branch's own (``WorkflowRunRecord``).
_PULL_EVENTS = frozenset({"pull_request", "pull_request_target"})
# What a push that deletes its ref moves it to.
_NO_COMMIT = "0" * 40


def _said[F: BaseModel](told: _Said, shape: type[F]) -> list[tuple[datetime, str, F]]:
    """Each fact of ``shape`` told, with when and what it is about, in the order they were said."""

    found = [(t.said_at, about, f) for about, said in told.items() for t in said if isinstance(f := t.fact, shape)]
    return sorted(found, key=lambda each: each[0])


def _told_head(record: RepositoryRecord, told: _Said) -> dict[str, Any]:
    """The default branch's head commit: the newest pushed to it since the
    read, as the read states a head, else the read's."""

    branch = f"refs/heads/{record.default_branch}"
    pushed = [(sha, push) for _at, sha, push in _said(told, Push) if push.ref == branch and sha != _NO_COMMIT]
    if not pushed:
        return record.head
    sha, push = pushed[-1]
    said = {"message": push.message.partition("\n")[0].rstrip("\r"), "author": push.author or push.author_name}
    return {"sha": sha, **said, "date": push.date, "url": push.url}


def _told_pushed_at(record: RepositoryRecord, told: _Said) -> datetime | None:
    """When the repository was last pushed to, any branch: the newest push told since the read, else the read's."""

    stamps = [stamp for stamp in (record.pushed_at, *(push.pushed_at for *_, push in _said(told, Push))) if stamp]
    return max(stamps, default=None)


def _told_checks(read: Checks | None, commit: str, told: _Said) -> Checks | None:
    """``read``, ``commit``'s checks, failing at once where an app's suite of
    it told since ended failing, which fails the commit whatever the rest come to."""

    suites = _said(told, CheckSuite)
    if any(about == commit and suite.conclusion in FAILING_CONCLUSIONS for _at, about, suite in suites):
        return (read or Checks()).model_copy(update={"state": "failure"})
    return read


def _told_runs(
    read: Sequence[WorkflowRunRecord], told: _Said, record: RepositoryRecord
) -> tuple[WorkflowRunRecord, ...]:
    """Each workflow's newest run on each branch, newest first, with each run
    told since standing as its workflow's on its branch; the jobs read of it
    kept only while it stands as read."""

    found = {(run.name, run.branch): run for run in read}
    for _at, sha, run in _said(told, WorkflowRun):
        if run.branch == record.default_branch and run.event in _PULL_EVENTS:
            continue
        held = found.get((run.name, run.branch))
        same = held if held is not None and held.url == run.url else None
        if held and not same and held.created_at and run.created_at and run.created_at < held.created_at:
            continue
        kept = same if same and (same.status, same.conclusion) == (run.status, run.conclusion) else None
        found[run.name, run.branch] = WorkflowRunRecord(
            connection_ref=record.connection_ref,
            repository=record.repository,
            sha=sha,
            id=same.id if same else 0,
            jobs=kept.jobs if kept else [],
            failures=kept.failures if kept else {},
            **run.model_dump(),
        )
    newest = sorted(found.values(), key=lambda run: run.created_at.timestamp() if run.created_at else 0.0, reverse=True)
    return tuple(newest)


def _told_pulls(
    read: Sequence[PullRequestRecord], told: _Said, record: RepositoryRecord
) -> tuple[PullRequestRecord, ...]:
    """The open pull requests, each opened since first: one told closed
    gone, one told otherwise as its event says it, and each one's checks
    failing where a suite of its head told since ended failing. A head moved
    since the read has none of the checks or alerts read of the old one."""

    found = {pull.number: pull for pull in read}
    for _at, sha, pull in _said(told, PullRequest):
        held = found.pop(pull.number, None)
        if pull.state == "closed":
            continue
        labels = list(held.labels) if held else []
        if pull.action == "labeled" and pull.label not in labels:
            labels.append(pull.label)
        elif pull.action == "unlabeled":
            labels = [label for label in labels if label != pull.label]
        stated = pull.model_dump(exclude={"action", "state", "label"}) | {"head": sha, "labels": labels}
        if held is None:
            found[pull.number] = PullRequestRecord(
                connection_ref=record.connection_ref, repository=record.repository, **stated
            )
            continue
        moved: dict[str, Any] = {} if sha == held.head else {"checks": None, "check_runs": [], "alerts": {}}
        found[pull.number] = held.model_copy(update=stated | moved)
    numbers = [pull.number for pull in read]
    order = [number for number in reversed(found) if number not in numbers] + [n for n in numbers if n in found]
    return tuple(
        pull.model_copy(update={"checks": checked})
        if (checked := _told_checks(pull.checks, pull.head, told)) is not pull.checks
        else pull
        for pull in map(found.__getitem__, order)
    )


def _told_deployments(read: Sequence[Deployment], told: _Said) -> list[Deployment]:
    """The deployments ``read`` with what events told since: each
    deployment's status laid over the deployment it is of, or, where the read
    holds none, as a deployment of its own, newest first as GitHub lists them,
    so a deploy's own end moves what production runs as it arrives. They are
    laid in the order they were said, whatever commit each is of, so a commit
    deployed again stands over one deployed between."""

    found = list(read)
    for at, sha, fact in _said(told, DeploymentStatus):
        _tell_deployment(found, sha, fact, at)
    return found


def _tell_deployment(deployments: list[Deployment], sha: str, fact: DeploymentStatus, at: datetime) -> None:
    """Lay ``fact``, said at ``at``, over the deployment of ``sha`` it is of.
    One the read holds as ended takes only GitHub's marking it inactive: a
    status of its own deploy (its run, else the job its log names) is one
    the read already holds, and any other is a deploy again of the same
    commit, a deployment of its own. GitHub's own inactive mark, which
    reports no outcome, marks only a deployment the read holds."""

    status: dict[str, Any] = {
        "state": fact.state,
        "state_at": at,
        "description": fact.description,
        "url": fact.url,
        "told": True,
    }
    if outcome := deploy_outcomes.reported(fact.state, fact.description):
        status |= {"outcome": outcome, "ended_at": at}
    named = {"environment": fact.environment, "sha": sha, "run": fact.run, "image": fact.image}
    for index, item in enumerate(deployments):
        if any(value and getattr(item, key) != value for key, value in named.items()):
            continue
        if fact.state == "inactive" or not item.ended:
            deployments[index] = item.model_copy(update=status)
            return
        if fact.run or (fact.url and item.url == fact.url):
            return
        break
    if fact.state == "inactive" and not outcome:
        return
    deployments.insert(0, Deployment(**named, created_at=at, **status))


def repository_for(url: str) -> Repository | None:
    """The repository a project's URL names, when the App reads it."""

    def load() -> dict[str, Repository]:
        return {repository_key(name): repo for name, repo in repositories().items()}

    key = repository_key(url)
    return read_once("github_estate.by_key", load).get(key) if key else None


def last_push(record: Any) -> datetime | None:
    """When a record's repository last moved: GitHub's reading of it where the
    App reads it, else the public read a refresh stored as its ``last_push_at``."""

    repository = repository_for(record.repository_url)
    return (moment(repository.pushed_at) if repository is not None else None) or record.last_push_at


def build_of(image: str) -> dict[str, Any] | None:
    """What GitHub says about a running image reference: the repository it is
    built from, and whether its digest carries a cosign signature.

    ``ghcr.io/owner/name/composition@sha256:…``, as a container reports it.
    None for an image not pinned by digest or not read through the App.
    """

    parsed = ImageRef.parse(image)
    if parsed is None or parsed.registry != GHCR or not parsed.digest:
        return None
    name, digest = parsed.repository.lower(), parsed.digest.removeprefix("sha256:")
    for repo in repositories().values():
        for item in repo.images or ():
            if item.get("name") == name:
                return {
                    "repository": repo.name,
                    "url": repo.url,
                    "image": name,
                    "signed": digest in (item.get("signed") or ()),
                }
    return None
