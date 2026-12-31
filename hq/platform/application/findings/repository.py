"""Findings from what GitHub says of the repositories HQ is built from: what waits on a person there.

Read from the ``github.repository`` reading. One about an out-of-date reading
says what was read, in the past tense, as a notice only.
"""

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import timedelta
from typing import Any

from django.utils.text import get_text_list

from hq.domains.control_plane.observations.contract import ReadingPart
from hq.domains.control_plane.observations.github import CODE_SCANNING, DEPENDABOT, LEAKED_CREDENTIALS
from hq.domains.control_plane.observations.github_pulls import JobFailure
from hq.domains.projects.models import Project
from hq.platform.application.routes import reverse, reverse_if_there

from ..action_links import Press, read_link
from ..checks import Check
from ..dependency_updates import DEPENDENCY_UPDATES, RUN_NOW, Updater, updated_by
from ..deploy_outcomes import signature_verified
from ..derivations import reached
from ..failure_causes import NO_CAUSE, VULNERABILITY, failure_cause
from ..github_alerts import LEAKED, SERIOUS_ALERTS, SEVERITY_ORDER
from ..github_estate import (
    ALERT_PAGES,
    REPOSITORY_KIND,
    WAITING_RULE,
    WAITING_SERIOUS_AFTER,
    Repository,
    repositories,
    repository_for,
)
from ..github_public import repository_key
from ..labels import prose, say, short_commit
from ..moments import Span, length, moment
from ..quoted import Quoted
from ..repo_rules import COMMANDS, STANDARD, calls_workflows, left_out, measurements
from ..tone import Tone
from ..ui import counted, ended, first_few
from ..web_addresses import commit_page, web_url
from .model import Finding, FindingEstate, FindingRule, Follows, Level, Notice, opens
from .standard import Help, Measured, Per, Standard, why
from .steps import Advice, ByHand, Do, Why, Yours
lazy from .. import domains
lazy from ..deploy_flow import deploy_holding, failed_on, refusal_expected

FAILING = "github-failing"
UNVERIFIED = "github-unverified"
ALERTS = "github-alerts"
REPO_RULES = "repo-rules"

# Each finding about one repository, with what it says once its reading is out of date.
Said = tuple[Finding, str]


def _about(repo: Repository, part: str = "", **fields: Any) -> Finding:
    return Finding(
        part=f"{repo.name}:{part}" if part else repo.name,
        part_label=repo.short,
        observed_at=repo.observed_at,
        **fields,
    )


# Where a finding of a repository stands once the reading it is drawn from is old.
LAST_KNOWN = Level(Tone.ATTENTION, "its repository's last read is out of date")


def _as_read(repo: Repository, found: Said) -> Finding:
    """A finding as of the reading it is drawn from."""

    finding, was = found
    if not repo.reading.stale:
        return finding
    # It tells of the reading it is drawn from; one with no time is the same unread reading until one arrives.
    return replace(finding, claim=was, crossed=LAST_KNOWN, notice=Notice(repo.observed_at or "unread"), held=False)


def _each(
    said: Callable[[Repository, FindingEstate], Iterator[Said]],
) -> Callable[[FindingEstate], tuple[Finding, ...]]:
    def detect(estate: FindingEstate) -> tuple[Finding, ...]:
        return tuple(
            _as_read(repo, found)
            for repo in sorted(repositories().values(), key=lambda item: item.name)
            for found in said(repo, estate)
        )

    return detect


WAITS = Level(Tone.ATTENTION, "a run waits on a reviewer")
WAITED_LONG = Level(Tone.SERIOUS, f"a run has waited on a reviewer for {WAITING_SERIOUS_AFTER}")


def _waiting(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    for run in repo.waiting or ():
        started = moment(run.get("created_at", ""))
        where = ", ".join(run.get("environments") or ()) or "an environment"
        finding = _about(
            repo,
            str(run.get("id")),
            claim=f"Deploy to {where} needs your approval",
            crossed=WAITED_LONG if started and reached(started + WAITING_SERIOUS_AFTER.value) else WAITS,
            gist=prose(ended(f"Commit {short_commit(run.get('sha'))} of {repo.short}"), refusal_expected(run)),
            evidence=(
                *((("Run", name),) if (name := run.get("name")) else ()),
                ("Waiting", length(started) if started else Span(timedelta(0))),
            ),
            primary=opens("Review deployment", web_url(run.get("url")) or repo.url),
            # A run held for a required reviewer is a request its reader decides, on GitHub.
            held=True,
            subject_link=deploy_holding(run),
        )
        yield finding, f"Deploy to {where} was waiting for your approval"


FAILS = Level(Tone.SERIOUS, "a workflow's latest run on the default branch fails, or a check on its newest commit")


def _failed_deploy(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The finding of each deploy whose failure is what fails the repository ``finding`` is about, by its key."""

    repo = repository_for(finding.part)
    return failed_on(estate, repo.head.get("sha", ""), tuple(run.url for run in repo.failing_runs)) if repo else ()


# The most failing jobs a row names before it counts the rest; its evidence says each with its cause.
_JOBS_NAMED = 3


def _which(jobs: Sequence[str]) -> str:
    """Which of several jobs fail, the first by name: "5 failing jobs: build, lint, scan and 2 others."."""

    named = first_few(jobs, _JOBS_NAMED, "other", "others")
    return ended(f"{counted(len(jobs), 'failing job', 'failing jobs')}: {get_text_list(named, 'and')}")


def _failing(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    if not repo.failing:
        return
    checks = repo.checks
    # Each job by the step it failed at, and why, where the reading says; that nothing says, where none does.
    failures, jobs = checks.failures, checks.failing
    failing = [f"{job} (at {failures[job].step})" if job in failures and failures[job].step else job for job in jobs]
    causes = [(failure_cause(failures[job]) if job in failures else "") or NO_CAUSE for job in jobs]
    evidence: tuple[tuple[str, str], ...]
    if len(jobs) > 1:
        gist = _which(jobs)
        evidence = tuple((Quoted(job), Quoted(cause)) for job, cause in zip(failing, causes, strict=True))
    else:
        gist = say(t"Failing job: {Quoted(failing[0])}. {Quoted(causes[0])}") if jobs else NO_CAUSE
        evidence = (("Failing", failing[0] if jobs else "1 check"),)
    runs = repo.failing_runs
    one = runs[0] if len(runs) == 1 else None
    sha = repo.head.get("sha", "")
    finding = _about(
        repo,
        claim=f"Failing on {repo.default_branch}",
        crossed=FAILS,
        gist=gist,
        evidence=evidence,
        primary=opens("Open run", one.url) if one else opens("Open checks", commit_page(repo.url, sha)),
        offers=() if one else runs,
        steps=tuple(dict.fromkeys(step for job in jobs if job in failures and (step := _next_step(failures[job])))),
    )
    yield finding, f"Was failing on {repo.default_branch}"


# A mise lock that holds no entry for a version its config pins, or that
# its config does not name: what locking again from the config answers.
_UNLOCKED = re.compile(r"mise ERROR .*(is not in the lockfile|cannot lock)")
# The standard library release that fixes a vulnerability govulncheck reports.
_FIXED_IN_GO = re.compile(r"^Fixed in: (\S+)@(go\d\S*)")


def _next_step(failure: JobFailure) -> Advice | None:
    """What to do about a job's failure in its own terms, where its log says
    which: none for any other, which the rule's step answers."""

    log = [line.strip() for line in failure.log]
    if any(_UNLOCKED.search(line) for line in log):
        return ByHand("Lock tools", "mise lock", Why.OTHER_MACHINE)
    vulnerability = next((found[1] for line in log if (found := VULNERABILITY.match(line))), "")
    fixed = next((found for line in log if (found := _FIXED_IN_GO.match(line))), None)
    if fixed:
        return Do(
            ended(f"Move Go to {fixed[2]}, the release that fixes {vulnerability or fixed[1]} in {fixed[1]}"),
            value=fixed[2],
            label="Upgrade Go",
        )
    return None


REFUSED = Level(Tone.SERIOUS, "the last deploy refused its image's signature")


def _unverified(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    if repo.production is None or signature_verified(repo.production) is not False:
        return
    finding = _about(
        repo,
        claim="Its last deploy refused an unsigned image",
        crossed=REFUSED,
        primary=opens("Open deploy", web_url(repo.production.url) or repo.url),
    )
    yield finding, "Its last deploy had refused an unsigned image"


# What settles the alerts of each part GitHub raises them in.
_SETTLES = {
    DEPENDABOT: Do("Upgrade the dependency each Dependabot alert names.", label="Upgrade dependencies"),
    CODE_SCANNING: Do("Fix the code each code scanning alert flags.", label="Fix code"),
    LEAKED_CREDENTIALS: Do("Revoke each leaked credential, then close its alert.", label="Revoke credentials"),
}


def _alert_parts(repo: Repository) -> tuple[tuple[ReadingPart, str, str], ...]:
    """Each part with open serious alerts, its counts, worst first, and those
    only development meets: (Dependabot, "1 critical, 2 high", "1 in a development dependency")."""

    found = []
    for part in ALERT_PAGES:
        counts = repo.alerts_of(part)
        held = [f"{counts[level]} {level}" for level in SEVERITY_ORDER if level in SERIOUS_ALERTS and counts.get(level)]
        if held:
            development = repo.development_said(counts, SERIOUS_ALERTS) if part is DEPENDABOT else ""
            found.append((part, ", ".join(held), development))
    return tuple(found)


def _listed(*said: str) -> str:
    return ", ".join(filter(None, said))


def _updates_press(repo: Repository, project: Project) -> Press | None:
    """HQ's dependency update run where it covers ``project``, or the switch
    that has it cover one nothing else updates, as the project's page offers
    them; None for a repository its own Renovate or Dependabot updates."""

    updater = updated_by(project.dependency_updates, repo)
    if updater is Updater.HQ:
        return Press(RUN_NOW, project.slug)
    return Press(DEPENDENCY_UPDATES, project.slug, variant="on") if updater is Updater.NONE else None


HIGH = Level(Tone.ATTENTION, "a high severity alert is open, or a critical one in a development dependency")
CRITICAL = Level(Tone.SERIOUS, "a leaked credential or a critical alert is open")


def _alerts(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    kinds = repo.alert_links(SERIOUS_ALERTS)
    if not kinds:
        return
    one, many = repo.serious_said
    unanswered = [alert for alert in repo.unmatched_alerts if alert.get("severity") in SERIOUS_ALERTS]
    unfixed = sum(
        1
        for alert in repo.record.dependabot_alerts or ()
        if alert.get("severity") in SERIOUS_ALERTS and not alert.get("first_patched_version")
    )
    project = domains.by_repository().get(repository_key(repo.name)) if unanswered else None
    updates = f"{project.get_absolute_url()}#updates" if project else ""
    # A run opens an update only of a dependency a released version fixes.
    fixable = any(alert.get("first_patched_version") for alert in unanswered)
    press = _updates_press(repo, project) if project and fixable else None
    parts = _alert_parts(repo)
    finding = _about(
        repo,
        claim=counted(repo.serious_alerts, one, many),
        crossed=CRITICAL if repo.reaches(LEAKED, "critical") else HIGH,
        gist=ended("; ".join(_listed(f"{counts} from {part.label}", scope) for part, counts, scope in parts)),
        evidence=(
            *((part.label, _listed(counts, scope)) for part, counts, scope in parts),
            *((("No update open", str(len(unanswered))),) if unanswered else ()),
        ),
        steps=tuple(press if press and part is DEPENDABOT else _SETTLES[part] for part, _counts, _scope in parts),
        primary=opens("Open updates", updates) if updates else opens("Open alerts", kinds[0].url),
        offers=kinds if updates or len(kinds) > 1 else (),
        # Every one a Dependabot alert no version fixes yet.
        awaiting_fix=unfixed == repo.serious_alerts,
    )
    yield finding, f"{counted(repo.serious_alerts, f'{one} was', f'{many} were')} open"


def _rule_help(check: Check, subjects: tuple[Measured, ...]) -> Help:
    """Each repository's exact commands, and what they leave out as a note on the last step."""

    missing = [item.measurement.subject for item in subjects]
    settings = tuple(read_link("open", repo.short, f"{repo.url}/settings") for repo in missing)
    # A setting is GitHub's API's, whose write the App is not given; an edit of a file is not.
    runs = tuple(
        ByHand(label, command, Why.NOT_GRANTED if command.startswith("gh ") else Why.NO_COMMAND)
        for repo in missing
        for label, command in COMMANDS[check.id](repo)
    )
    called = tuple(
        Do(
            f"{repo.short}: check that this workflow pins its own actions, then require pinning.",
            value=workflow,
            label="Check workflow pins",
        )
        for repo in missing
        for workflow in (calls_workflows(repo) if check.id == "actions-pinned" else ())
    )
    steps = runs + called or ((replace(check.fix, notes=why(check)),) if check.fix else ())
    if steps and (said := left_out(check, missing)):
        steps = (*steps[:-1], replace(steps[-1], notes=(*steps[-1].notes, said)))
    return Help(fixes=steps, offers=settings)


def repositories_measured(_estate: FindingEstate | None = None) -> tuple[Measured, ...]:
    """Each repository HQ is built from, measured against the repository standard."""

    return tuple(
        Measured(
            measurement=found, name=found.subject.short, observed_at=found.subject.observed_at, reads=REPOSITORY_KIND
        )
        for found in measurements()
    )


REPOSITORY_STANDARD = Standard(
    name=REPO_RULES,
    title="Repo rules not met",
    levels=(
        Level(Tone.ATTENTION, "a repository does not meet a rule"),
        Level(Tone.SERIOUS, "a repository does not meet a serious rule"),
    ),
    checks=STANDARD,
    subjects=repositories_measured,
    raises=Per.CHECK,
    remedy=Yours(Do("In each repository that fails the check, change the setting it names.", label="Edit setting")),
    # The page of the checks leaves with its section; the findings stay, since HQ reads a repository for more than it.
    primary=lambda: (
        opens("Open repo rules", page)
        if (page := reverse_if_there("repo-rules"))
        else opens("Open findings", reverse("control_plane:findings"))
    ),
    helps=_rule_help,
)

# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        WAITING_RULE,
        "Deployments that need approval",
        (WAITS, WAITED_LONG, LAST_KNOWN),
        _each(_waiting),
        remedy=Yours(Do("Approve or reject the run on GitHub.", label="Review run")),
        clears="a reviewer approves or rejects the run",
        tools=("github_app",),
        reads=REPOSITORY_KIND,
        gathered=True,
    ),
    FindingRule(
        FAILING,
        "Failing workflows",
        (FAILS, LAST_KNOWN),
        _each(_failing),
        remedy=Yours(Do("Read the failing run's log on GitHub, then fix the error it reports.", label="Read run log")),
        follows=(Follows("deploy-running", _failed_deploy),),
        reads=REPOSITORY_KIND,
        gathered=True,
        tools=("github_app",),
    ),
    FindingRule(
        UNVERIFIED,
        "Unverified deploys",
        (REFUSED, LAST_KNOWN),
        _each(_unverified),
        remedy=Yours(
            Do(
                "Read the deploy's log on GitHub, then deploy an image the compose workflow signed.",
                label="Read deploy log",
            )
        ),
        reads=REPOSITORY_KIND,
        gathered=True,
        tools=("github_app",),
    ),
    FindingRule(
        ALERTS,
        "Security alerts",
        (HIGH, CRITICAL, LAST_KNOWN),
        _each(_alerts),
        remedy=Yours(Do("Upgrade, fix or revoke what each alert names.", label="Fix alerts")),
        reads=REPOSITORY_KIND,
        gathered=True,
        tools=("github_app",),
    ),
    REPOSITORY_STANDARD.rule(tools=("github_app",)),
)
