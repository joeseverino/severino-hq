"""Findings from what GitHub says of the repositories HQ is built from: what waits on a person there.

Read from the ``github.repository`` reading. One about an out-of-date reading
says what was read, in the past tense, as a notice only.
"""

import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import PurePosixPath

from hq.domains.control_plane.observations.contract import ReadingPart
from hq.domains.control_plane.observations.github import CODE_SCANNING, DEPENDABOT, LEAKED_CREDENTIALS, JobFailure
from hq.platform.application.routes import reverse

from ..action_links import read_link
from ..derivations import reached
from ..entity_links import web_url
from ..github_estate import (
    ALERT_PAGES,
    ARTIFACT_ATTENTION_DAYS,
    ARTIFACT_SERIOUS_DAYS,
    NO_CAUSE,
    REPOSITORY_KIND,
    SERIOUS_ALERTS,
    SEVERITY_ORDER,
    VULNERABILITY,
    WAITING_RULE,
    WAITING_SERIOUS_AFTER,
    Repository,
    failure_cause,
    repositories,
)
from ..github_posture import COMMANDS, REASONS, STANDARD, calls_workflows, left_out, postures
from ..github_public import repository_key
from ..labels import short_commit
from ..moments import Span, length, moment
from ..standards import Check
from ..tone import Tone
from ..ui import counted, ended
from .model import Finding, FindingEstate, FindingRule, Notice, opens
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


def _about(repo: Repository, rule: str, part: str = "", **fields) -> Finding:
    return Finding(
        rule=rule,
        subject="",
        part=f"{repo.name}:{part}" if part else repo.name,
        part_label=repo.short,
        observed_at=repo.observed_at,
        reads=REPOSITORY_KIND,
        **fields,
    )


def _as_read(repo: Repository, found: Said) -> Finding:
    """A finding as of the reading it is drawn from."""

    finding, was = found
    if not repo.reading.stale:
        return finding
    # It tells of the reading it is drawn from; one with no time is the same unread reading until one arrives.
    return replace(finding, claim=was, severity=Tone.ATTENTION, notice=Notice(repo.observed_at or "unread"))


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


def _waiting(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    for run in repo.waiting or ():
        started = moment(run.get("created_at", ""))
        where = ", ".join(run.get("environments") or ()) or "an environment"
        finding = _about(
            repo,
            WAITING_RULE,
            str(run.get("id")),
            claim=f"Deploy to {where} needs your approval",
            severity=Tone.SERIOUS if started and reached(started + WAITING_SERIOUS_AFTER.value) else Tone.ATTENTION,
            gist=ended(f"Commit {short_commit(run.get('sha'))} of {repo.short}"),
            evidence=(
                *((("Run", name),) if (name := run.get("name")) else ()),
                ("Waiting", length(started) if started else Span(timedelta(0))),
            ),
            primary=opens("Review deployment", web_url(run.get("url")) or repo.url),
        )
        yield finding, f"Deploy to {where} was waiting for your approval"


def _failing(repo: Repository, estate: FindingEstate) -> Iterator[Said]:
    if not repo.failing:
        return
    checks = repo.record.checks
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
        FAILING,
        claim=f"Failing on {repo.default_branch}",
        severity=Tone.SERIOUS,
        gist=". ".join(part for part in (_named("Failing job", "Failing jobs", failing), *said) if part),
        evidence=(("Failing", ", ".join(failing) or "1 check"),),
        primary=opens("Open run", one.url) if one else opens("Open checks", f"{repo.url}/commit/{sha}"),
        offers=() if one else runs,
        fixes=tuple(dict.fromkeys(step for job in jobs if job in failures and (step := _next_step(failures[job])))),
        follows=failed_on(estate, sha, tuple(run.url for run in runs)),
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
        return ByHand("Lock every tool mise.toml pins, then commit mise.lock", "mise lock", Why.OTHER_MACHINE)
    vulnerability = next((found[1] for line in log if (found := VULNERABILITY.match(line))), "")
    fixed = next((found for line in log if (found := _FIXED_IN_GO.match(line))), None)
    if fixed:
        return Do(
            ended(f"Move Go to {fixed[2]}, the release that fixes {vulnerability or fixed[1]} in {fixed[1]}"),
            value=fixed[2],
            label="Move Go to the fixed release",
        )
    return None


def _unverified(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    if repo.production_verified is not False:
        return
    failed = [step["name"] for step in repo.production["verified"] if step.get("conclusion") != "success"]
    finding = _about(
        repo,
        UNVERIFIED,
        claim="Its last deploy failed verification",
        severity=Tone.SERIOUS,
        gist=_named("Failed step", "Failed steps", failed),
        evidence=(("Failed steps", str(len(failed))),),
        primary=opens("Open deploy", web_url(repo.production.get("url")) or repo.url),
    )
    yield finding, "Its last deploy had failed verification"


def _alerts_said(repo: Repository) -> tuple[str, str]:
    """What the alert finding counts, as one and as many."""

    if repo.leaked_credentials == repo.serious_alerts:
        return "leaked credential", "leaked credentials"
    return "serious alert", "serious alerts"


# What settles the alerts of each part GitHub raises them in.
_SETTLES = {
    DEPENDABOT: Do("Upgrade the dependency each Dependabot alert names.", label="Upgrade the dependencies"),
    CODE_SCANNING: Do("Fix the code each code scanning alert flags.", label="Fix the code"),
    LEAKED_CREDENTIALS: Do("Revoke each leaked credential, then close its alert.", label="Revoke the credentials"),
}


def _alert_parts(repo: Repository) -> tuple[tuple[ReadingPart, str], ...]:
    """Each part with open serious alerts and its counts, worst first: (Dependabot, "1 critical, 2 high")."""

    found = []
    for part in ALERT_PAGES:
        counts = repo.record.alerts.get(part.name) or {}
        held = [f"{counts[level]} {level}" for level in SEVERITY_ORDER if level in SERIOUS_ALERTS and counts.get(level)]
        if held:
            found.append((part, ", ".join(held)))
    return tuple(found)


def _updates_url(repo: Repository) -> str:
    """The Updates section of the project the repository is, when one is."""

    project = domains.by_repository().get(repository_key(repo.name))
    return f"{project.get_absolute_url()}#updates" if project else ""


def _alerts(repo: Repository, _estate: FindingEstate) -> Iterator[Said]:
    kinds = repo.alert_links(SERIOUS_ALERTS)
    if not kinds:
        return
    one, many = _alerts_said(repo)
    unmatched = sum(1 for alert in repo.unmatched_alerts if alert.get("severity") in SERIOUS_ALERTS)
    unfixed = sum(
        1
        for alert in repo.record.dependabot_alerts or ()
        if alert.get("severity") in SERIOUS_ALERTS and not alert.get("first_patched_version")
    )
    updates = _updates_url(repo) if unmatched else ""
    parts = _alert_parts(repo)
    finding = _about(
        repo,
        ALERTS,
        claim=counted(repo.serious_alerts, one, many),
        severity=Tone.SERIOUS if repo.leaked_credentials or repo.alerts_at("critical") else Tone.ATTENTION,
        gist=ended("; ".join(f"{counts} from {part.label}" for part, counts in parts)),
        evidence=(
            *((part.label, counts) for part, counts in parts),
            *((("No update open", str(unmatched)),) if unmatched else ()),
        ),
        fixes=tuple(_SETTLES[part] for part, _counts in parts),
        primary=opens("Open updates", updates) if updates else opens("Open alerts", kinds[0].url),
        offers=kinds if updates or len(kinds) > 1 else (),
        # Every one a Dependabot alert no version fixes yet.
        awaiting_fix=unfixed == repo.serious_alerts,
    )
    yield finding, f"{counted(repo.serious_alerts, f'{one} was', f'{many} were')} open"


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
            LAPSING,
            artifact["name"],
            claim=f"Its admission lapses in {Span(timedelta(days=days))}",
            severity=Tone.SERIOUS if days <= ARTIFACT_SERIOUS_DAYS.value else Tone.ATTENTION,
            evidence=(("Lapses in", Span(timedelta(days=days))),),
            primary=opens("Open workflow", f"{repo.url}/actions/workflows/{workflow}"),
        )
        yield finding, f"Its admission was due to lapse in {Span(timedelta(days=days))}"


def _posture_help(check: Check, subjects: tuple[Measured, ...]) -> Help:
    """Each repository's exact commands, or why there are none; beside
    commands, what they leave out is the last step, in words."""

    missing = [item.measurement.subject for item in subjects]
    settings = tuple(read_link("open", repo.short, f"{repo.url}/settings") for repo in missing)
    derive = COMMANDS.get(check.id)
    if derive is None:
        return Help(why=REASONS[check.id], offers=settings)
    runs = tuple(ByHand(label, command, Why.NOT_GRANTED) for repo in missing for label, command in derive(repo))
    called = tuple(
        Do(
            f"{repo.short}: check that this workflow pins its own actions, then require pinning.",
            value=workflow,
            label="Check the workflow's pins",
        )
        for repo in missing
        for workflow in (calls_workflows(repo) if check.id == "actions-pinned" else ())
    )
    said = left_out(check, missing)
    if not runs:
        return Help(fixes=called, why=said, offers=settings)
    return Help(fixes=runs + called + ((Do(said, label="Pin the rest by hand"),) if said else ()), offers=settings)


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
    severity=Tone.ATTENTION,
    checks=STANDARD,
    subjects=repositories_measured,
    raises=Per.CHECK,
    remedy=Yours(
        Do(
            "In each repository that fails the check, change the setting it names.",
            label="Change the repository setting",
        ),
        "HQ's GitHub App reads a repository's settings and holds no permission to change them.",
    ),
    bars={
        Tone.SERIOUS: "a repository misses a check HQ's standard holds serious",
        Tone.ATTENTION: "a repository misses a check of HQ's standard",
    },
    primary=lambda: opens("Open repo checks", reverse("posture")),
    helps=_posture_help,
)

# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        WAITING_RULE,
        "Deployments awaiting approval",
        Tone.ATTENTION,
        _each(_waiting),
        remedy=Yours(
            Do("Approve or reject the run on GitHub.", label="Approve or reject the run"),
            "Only a required reviewer can approve a deployment.",
        ),
        bars={
            Tone.SERIOUS: f"a run has waited on a reviewer for {WAITING_SERIOUS_AFTER}",
            Tone.ATTENTION: "a run waits on a reviewer",
        },
        clears="a reviewer approves or rejects the run",
        domain=PROJECTS,
        gathered=True,
    ),
    FindingRule(
        FAILING,
        "Failing workflows",
        Tone.SERIOUS,
        _each(_failing),
        remedy=Yours(
            Do(
                "Read the failing run's log on GitHub, then fix the error it reports.",
                label="Read the failing run's log",
            ),
            "HQ has no command that fixes a failing run.",
        ),
        bars={Tone.SERIOUS: "a workflow's latest run on the default branch fails, or a check on its newest commit"},
        domain=PROJECTS,
        gathered=True,
    ),
    FindingRule(
        UNVERIFIED,
        "Unverified deploys",
        Tone.SERIOUS,
        _each(_unverified),
        remedy=Yours(
            Do(
                "Read the failed step in the deploy's log on GitHub, then fix the repository.",
                label="Read the deploy's log",
            ),
            "HQ sees which step failed, not why.",
        ),
        bars={Tone.SERIOUS: "a step of the last deploy's verification failed"},
        domain=PROJECTS,
        gathered=True,
    ),
    FindingRule(
        ALERTS,
        "Security alerts",
        Tone.ATTENTION,
        _each(_alerts),
        remedy=Yours(
            Do("Upgrade, fix or revoke what each alert names.", label="Act on each alert"),
            "HQ has no command that acts on these alerts.",
        ),
        bars={
            Tone.SERIOUS: "a leaked credential or a critical alert is open",
            Tone.ATTENTION: "a high severity alert is open",
        },
        domain=PROJECTS,
        gathered=True,
    ),
    FindingRule(
        LAPSING,
        "Lapsing admissions",
        Tone.ATTENTION,
        _each(_lapsing),
        remedy=Yours(
            Do("Run the extension's admission workflow again on GitHub.", label="Run the admission workflow again"),
            "HQ has no command that runs a GitHub workflow.",
        ),
        bars={
            Tone.SERIOUS: f"an admission artifact lapses within {ARTIFACT_SERIOUS_DAYS}",
            Tone.ATTENTION: f"an admission artifact lapses within {ARTIFACT_ATTENTION_DAYS}",
        },
        clears="its admission runs again, which renews the artifact",
        domain=PROJECTS,
        gathered=True,
    ),
    REPOSITORY_STANDARD.rule(domain=PROJECTS),
)
