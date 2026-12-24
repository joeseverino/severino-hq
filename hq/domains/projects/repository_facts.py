"""What a project's page says of its repository, as the GitHub App reads it."""

from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from hq.platform.application.card_items import Answer
from hq.platform.application.labels import Commit, Listed, dotted
from hq.platform.application.linked import Linked
from hq.platform.application.moments import Span, moment
from hq.platform.application.quoted import Quoted
from hq.platform.application.references import Kind
from hq.platform.application.routes import reverse
from hq.platform.application.standards import Measurement
from hq.platform.application.tables import Cell, Fact, Said, labeled
from hq.platform.application.tone import Phrase, Tone
from hq.platform.application.ui import counted
from hq.platform.application.web_addresses import web_url
lazy from hq.platform.application.dependency_updates import Run, Updater
lazy from hq.platform.application.entity_links import entity_link

if TYPE_CHECKING:
    from hq.platform.application.github_estate import Repository


def _names(names: Any) -> Listed[Any]:
    """Names GitHub holds, as they are written there."""

    return Listed(*map(Quoted, names), join="dots")


def standing_facts(repo: Repository) -> tuple[Fact, ...]:
    """What is at the head, whether it passes, what production runs, and what is open on it."""

    head, checks, production, live = repo.head, repo.checks, repo.production, repo.running
    if checks.failing:
        on_it: Said = _names(checks.failing)
    elif checks.runs:
        running = f"{checks.running} still running" if checks.running else ""
        on_it = dotted(f"{len(checks.runs)} on this commit", running)
    else:
        on_it = "No checks on this commit."
    runs = (
        dotted(
            Commit(live.sha),
            live.created_at,
            f"{repo.default_branch} has newer commits" if repo.undeployed else "",
        )
        if live
        else None
    )
    return (
        Fact(
            f"Latest commit on {repo.default_branch}",
            Commit(head["sha"], head.get("url", "")) if head.get("sha") else None,
            (
                Cell(Quoted(head.get("message", "")), cut=True),
                dotted(Quoted(head.get("author") or ""), moment(head.get("date"))),
            ),
            icon="commit",
        ),
        Fact("Checks", repo.checks_said, on_it, icon="check-circle"),
        Fact(
            "Production",
            repo.production_said if production else "None",
            (runs, repo.verification_said) if production else "No deployments on GitHub.",
            url=production.url if production else "",
            icon="deploy",
        ),
        Fact(
            "Security",
            repo.alerts_said,
            (dotted(*repo.severities) if repo.severities else "No open alerts.")
            if repo.alerts
            else "GitHub does not offer security alerts for this repository's plan.",
            url=repo.alerts_url if repo.alerts else "",
            icon="shield",
        ),
    )


def updates_fact(
    repo: Repository, updater: Updater | None, run: Run | None, *, opted_in: bool, asked: datetime | None
) -> Fact:
    """What keeps its dependencies up to date, and its last run, said as what
    happened: one that finished is only when it ran, and one that did not is
    marked. A run covers every opted-in repository, so "Not run yet" is said
    only of one that is opted in. The page's Update dependencies control
    refreshes this fact."""

    pulls = len(repo.update_pulls)
    waiting = Linked(counted(pulls, "open update", "open updates"), "#updates") if pulls else "none open"
    ran: Said = Cell("Not run yet", data={"updates-run": ""}) if opted_in else None
    if run is not None:
        words = {"ok": "Last ran", "handed_off": "Started"}.get(run.outcome, "Last run")
        ended = None if run.outcome == "ok" else run.seen
        ran = Cell(
            words,
            parts=Listed(Cell(moment=run.started_at), Cell.state(ended) if ended else None, join="spaced"),
            data={"updates-run": run.outcome},
        )
    requested = Cell("Run requested", parts=Listed(Cell(moment=asked), join="spaced"), data={"run-requested": ""})
    off = updater is None or updater == Updater.NONE
    return Fact(
        "Dependency updates",
        updater and dotted(Quoted(updater.label), None if off else waiting),
        (ran, requested if asked else None),
        id="updates-state",
        data={"updates-state": ""},
    )


def _released(repo: Repository) -> Fact | None:
    """Its latest release on GitHub, None where it has none."""

    if not (release := repo.release):
        return None
    return Fact(
        "Latest release",
        Quoted(release.get("tag", "")),
        moment(release.get("published_at")),
        url=web_url(release.get("url")),
    )


def _changes(repo: Repository) -> Fact | None:
    """What the default branch asks of a change to it."""

    label, rules = f"Changes to {repo.default_branch}", repo.rules
    if not rules:
        return Fact(label, "Not on this plan") if "branch_rules" in repo.refused else None
    checks, left_out = rules.get("required_checks", ()), repo.unrequired_checks
    said = "No ruleset"
    if repo.ruled:
        reviews = rules.get("reviews")
        approved = f" with {counted(reviews, 'approval')}" if reviews else ""
        asks = f"Pull request{approved}" if rules.get("pull_request") else "No pull request"
        said = f"{asks} and {counted(len(checks), 'check') if checks else 'no checks'}"
    pushed = "Blocked" if rules.get("blocks_force_push") else "Allowed"
    held = (
        ("Required", (_names(checks) if checks else "None") if repo.ruled else None),
        ("Not required", _names(left_out)),
        ("Force-push", pushed),
    )
    each = labeled((name, value) for name, value in held if not Cell.saying(value).says_nothing)
    return Fact(label, Answer(said, each=each.lines), repo.unrequired_said if left_out else None)


def _deploy_rules(environment: Mapping[str, Any]) -> Fact:
    wait, branches = environment.get("wait_minutes"), environment.get("branches", "any")
    only = {"protected": "Protected branches only", "any": ""}.get(branches, "Chosen branches only")
    reviewers = environment.get("reviewers")
    return Fact(
        "Deploy rules",
        Listed("Approval from", _names(reviewers), join="spaced") if reviewers else "No approval",
        dotted(f"{Span(timedelta(minutes=wait))} wait" if wait else "", only),
    )


def _held(repo: Repository, posture: Measurement | None) -> Iterator[Fact | None]:
    if posture is not None and posture.measured:
        address = reverse("posture")
        shortfalls = posture.shortfalls if posture.unmet else ()
        yield Fact(
            "Repository settings",
            Answer(posture.passing, each=(*shortfalls, Linked("Repository settings", address)) if shortfalls else ()),
            f"{'Private' if repo.private else 'Public'} repo rules",
            url="" if shortfalls else address,
        )
    yield _released(repo)
    yield _changes(repo)
    if repo.production_environment:
        yield _deploy_rules(repo.production_environment)
    for runner in repo.runners:
        online = runner["status"] == "online"
        yield Fact(
            "Runner",
            ("Running a job" if runner["busy"] else "Idle") if online else Phrase("Offline", Tone.ATTENTION),
            Listed("On", entity_link(Kind.MACHINE, runner["name"]), join="spaced"),
        )


def rule_facts(repo: Repository, posture: Measurement | None) -> tuple[Fact, ...]:
    """How the repository is set up and what it last released: its settings, what a change and a deploy need, and its runners."""

    return tuple(fact for fact in _held(repo, posture) if fact is not None)
