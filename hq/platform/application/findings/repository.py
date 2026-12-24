"""Findings from what GitHub says of the repositories HQ is built from: what waits on a person there.

Read from the ``github.repository`` reading. One about an out-of-date reading
says what was read, in the past tense, as a notice only.
"""

import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any

from hq.domains.control_plane.observations.contract import ReadingPart
from hq.domains.control_plane.observations.github import CODE_SCANNING, DEPENDABOT, LEAKED_CREDENTIALS
from hq.domains.control_plane.observations.github_pulls import JobFailure
from hq.domains.projects.models import Project
from hq.platform.application.routes import reverse

from ..action_links import Press, read_link
from ..checks import Check
from ..dependency_updates import DEPENDENCY_UPDATES, RUN_NOW, Updater, updated_by
from ..deploy_outcomes import signature_verified
from ..derivations import reached
from ..failure_causes import NO_CAUSE, VULNERABILITY, failure_cause
from ..github_estate import (
    ALERT_PAGES,
    ARTIFACT_ATTENTION_DAYS,
    ARTIFACT_SERIOUS_DAYS,
    REPOSITORY_KIND,
    SERIOUS_ALERTS,
    SEVERITY_ORDER,
    WAITING_RULE,
    WAITING_SERIOUS_AFTER,
    Repository,
    repositories,
    repository_for,
)
from ..github_posture import COMMANDS, STANDARD, calls_workflows, left_out, postures
from ..github_public import repository_key
from ..labels import short_commit
from ..moments import Span, length, moment
from ..tone import Tone
from ..ui import counted, ended
from ..web_addresses import web_url
from .model import Finding, FindingEstate, FindingRule, Follows, Level, Notice, opens
from .standard import Help, Measured, Per, Standard
from .steps import Advice, ByHand, Do, Why, Yours
lazy from .. import domains
lazy from ..deploy_flow import failed_on
lazy from ..plugins import installed_plugins

PROJECTS = "hq.projects"
FAILING = "github-failing"
UNVERIFIED = "github-unverified"
ALERTS = "github-alerts"
LAPSING = "github-artifact"
POSTURE = "github-posture"

# Each finding about one repository, with what it says once its reading is out of date.
Said = tuple[Finding, str]


def _named(one: str, many: str, names: list[str]) -> str:
    """Names under what they are ("Failing job: Scan"), so a line of bare
    names never leaves a reader guessing; the first four, then a count."""

    shown = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
    return f"{one if len(names) == 1 else many}: {shown}" if names else ""


def _about(repo: Repository, part: str = "", **fields: Any) -> Finding:
    return Finding(
        part=f"{repo.name}:{part}" if part else repo.name,
        part_label=repo.short,
        observed_at=repo.observed_at,
        **fields,
    )


# Where a finding of a repository stands once the reading it is drawn from is old.
LAST_KNOWN = Level(Tone.ATTENTION, "its repository was last read too long ago to know that it still stands")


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
            gist=ended(f"Commit {short_commit(run.get('sha'))} of {repo.short}"),
            evidence=(
                *((("Run", name),) if (name := run.get("name")) else ()),
                ("Waiting", length(started) if started else Span(timedelta(0))),
            ),
            primary=opens("Review deployment", web_url(run.get("url")) or repo.url),
            # A run held for a required reviewer is a request its reader decides, on GitHub.
            held=True,
        )
        yield finding, f"Deploy to {where} was waiting for your approval"


FAILS = Level(Tone.SERIOUS, "a workflow's latest run on the default branch fails, or a check on its newest commit")


def _failed_deploy(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The finding of each deploy whose failure is what fails the repository ``finding`` is about, by its key."""

    repo = repository_for(finding.part)
    return failed_on(estate, repo.head.get("sha", ""), tuple(run.url for run in repo.failing_runs)) if repo else ()


def _failing(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    if not repo.failing:
        return
    checks = repo.checks
    # Each job by the step it failed at, and why, where the reading says; that nothing says, where none does.
    failures, jobs = checks.failures, checks.failing
    failing = [f"{job} (at {failures[job].step})" if job in failures and failures[job].step else job for job in jobs]
    causes = [(job, cause) for job in jobs if job in failures and (cause := failure_cause(failures[job]))]
    said = [cause if len(jobs) == 1 else f"{job}: {cause}" for job, cause in causes] or [NO_CAUSE]
    runs = repo.failing_runs
    one = runs[0] if len(runs) == 1 else None
    sha = repo.head.get("sha", "")
    finding = _about(
        repo,
        claim=f"Failing on {repo.default_branch}",
        crossed=FAILS,
        gist=". ".join(part for part in (_named("Failing job", "Failing jobs", failing), *said) if part),
        evidence=(("Failing", ", ".join(failing) or "1 check"),),
        primary=opens("Open run", one.url) if one else opens("Open checks", f"{repo.url}/commit/{sha}"),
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


def _alert_parts(repo: Repository) -> tuple[tuple[ReadingPart, str], ...]:
    """Each part with open serious alerts and its counts, worst first: (Dependabot, "1 critical, 2 high")."""

    found = []
    for part in ALERT_PAGES:
        counts = repo.alerts_of(part)
        held = [f"{counts[level]} {level}" for level in SEVERITY_ORDER if level in SERIOUS_ALERTS and counts.get(level)]
        if held:
            found.append((part, ", ".join(held)))
    return tuple(found)


def _updates_press(repo: Repository, project: Project) -> Press | None:
    """HQ's dependency update run where it covers ``project``, or the switch
    that has it cover one nothing else updates, as the project's page offers
    them; None for a repository its own Renovate or Dependabot updates."""

    updater = updated_by(project.dependency_updates, repo)
    if updater is Updater.HQ:
        return Press(RUN_NOW, project.slug)
    return Press(DEPENDENCY_UPDATES, project.slug, variant="on") if updater is Updater.NONE else None


HIGH = Level(Tone.ATTENTION, "a high severity alert is open")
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
        crossed=CRITICAL if repo.leaked_credentials or repo.alerts_at("critical") else HIGH,
        gist=ended("; ".join(f"{counts} from {part.label}" for part, counts in parts)),
        evidence=(
            *((part.label, counts) for part, counts in parts),
            *((("No update open", str(len(unanswered))),) if unanswered else ()),
        ),
        steps=tuple(press if press and part is DEPENDABOT else _SETTLES[part] for part, _counts in parts),
        primary=opens("Open updates", updates) if updates else opens("Open alerts", kinds[0].url),
        offers=kinds if updates or len(kinds) > 1 else (),
        # Every one a Dependabot alert no version fixes yet.
        awaiting_fix=unfixed == repo.serious_alerts,
    )
    yield finding, f"{counted(repo.serious_alerts, f'{one} was', f'{many} were')} open"


LAPSES = Level(Tone.ATTENTION, f"an admission artifact lapses within {ARTIFACT_ATTENTION_DAYS}")
LAPSES_SOON = Level(Tone.SERIOUS, f"an admission artifact lapses within {ARTIFACT_SERIOUS_DAYS}")


def _lapsing(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    # Compose reads each composed extension's ``admission-<id>`` from its own
    # repository, so no other artifact keeps anything in the build.
    composed = {
        f"admission-{manifest.id}": manifest
        for manifest in installed_plugins()
        if repository_key(manifest.source_repository) == repository_key(repo.name)
    }
    for artifact in repo.expiring(composed):
        days = artifact["days"]
        workflow = PurePosixPath(composed[artifact["name"]].source_workflow).name
        finding = _about(
            repo,
            artifact["name"],
            claim=f"Its admission lapses in {Span(timedelta(days=days))}",
            crossed=LAPSES_SOON if days <= ARTIFACT_SERIOUS_DAYS.value else LAPSES,
            evidence=(("Lapses in", Span(timedelta(days=days))),),
            primary=opens("Open workflow", f"{repo.url}/actions/workflows/{workflow}"),
        )
        yield finding, f"Its admission was due to lapse in {Span(timedelta(days=days))}"


def _posture_help(check: Check, subjects: tuple[Measured, ...]) -> Help:
    """Each repository's exact commands, and what they leave out as the last step, in words."""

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
    said = left_out(check, missing)
    if not runs:
        return Help(fixes=called, why=said, offers=settings)
    return Help(fixes=runs + called + ((Do(said, label="Pin actions"),) if said else ()), offers=settings)


def repositories_measured(_estate: FindingEstate | None = None) -> tuple[Measured, ...]:
    """Each repository HQ is built from, measured against the repository standard."""

    return tuple(
        Measured(
            measurement=found, name=found.subject.short, observed_at=found.subject.observed_at, reads=REPOSITORY_KIND
        )
        for found in postures()
    )


REPOSITORY_STANDARD = Standard(
    name=POSTURE,
    title="Repository checks",
    levels=(
        Level(Tone.ATTENTION, "a repository misses a check of HQ's standard"),
        Level(Tone.SERIOUS, "a repository misses a check HQ's standard holds serious"),
    ),
    checks=STANDARD,
    subjects=repositories_measured,
    raises=Per.CHECK,
    remedy=Yours(
        Do(
            "In each repository that fails the check, change the setting it names.",
            label="Change setting",
        ),
        "HQ's GitHub App reads a repository's settings and holds no permission to change them.",
    ),
    primary=lambda: opens("Open repo checks", reverse("posture")),
    helps=_posture_help,
)

# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        WAITING_RULE,
        "Deployments awaiting approval",
        (WAITS, WAITED_LONG, LAST_KNOWN),
        _each(_waiting),
        remedy=Yours(
            Do("Approve or reject the run on GitHub.", label="Review run"),
            "Only a required reviewer can approve a deployment.",
        ),
        clears="a reviewer approves or rejects the run",
        tools=("github_app",),
        reads=REPOSITORY_KIND,
        domain=PROJECTS,
        gathered=True,
    ),
    FindingRule(
        FAILING,
        "Failing workflows",
        (FAILS, LAST_KNOWN),
        _each(_failing),
        remedy=Yours(
            Do(
                "Read the failing run's log on GitHub, then fix the error it reports.",
                label="Read run log",
            ),
            "HQ has no command that fixes a failing run.",
        ),
        follows=(Follows("deploy-running", _failed_deploy),),
        reads=REPOSITORY_KIND,
        domain=PROJECTS,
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
            ),
            "HQ sees that the signature was refused, not why.",
        ),
        reads=REPOSITORY_KIND,
        domain=PROJECTS,
        gathered=True,
        tools=("github_app",),
    ),
    FindingRule(
        ALERTS,
        "Security alerts",
        (HIGH, CRITICAL, LAST_KNOWN),
        _each(_alerts),
        remedy=Yours(
            Do("Upgrade, fix or revoke what each alert names.", label="Fix alerts"),
            "No update HQ can ask for settles these.",
        ),
        reads=REPOSITORY_KIND,
        domain=PROJECTS,
        gathered=True,
        tools=("github_app",),
    ),
    FindingRule(
        LAPSING,
        "Lapsing admissions",
        (LAPSES, LAPSES_SOON, LAST_KNOWN),
        _each(_lapsing),
        remedy=Yours(
            Do("Run the extension's admission workflow again on GitHub.", label="Rerun admission"),
            "HQ has no command that runs a GitHub workflow.",
        ),
        clears="its admission runs again, which renews the artifact",
        reads=REPOSITORY_KIND,
        domain=PROJECTS,
        gathered=True,
        tools=("github_app",),
    ),
    REPOSITORY_STANDARD.rule(domain=PROJECTS, tools=("github_app",)),
)
