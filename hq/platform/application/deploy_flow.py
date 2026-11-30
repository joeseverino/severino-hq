"""HQ's deploy, declared as a sequence (``sequences.SequenceSpec``): what is
on its way to production, the run that composes it, the approval GitHub's
required reviewer gives, the checks the Deploy job runs before deploying, the
rehearsal on a copy of production's data, the deploy and the production HQ
reads after it. Each step is read from a record HQ already keeps: the
delivery the controller reports (``github.delivery``, each extension's
admitted and running commit and its stage), the repository's reading (the
runs held for a reviewer, production's deployments) and the host's record of
the last rehearsal (``host.rehearsal``). HQ only shows the approval; GitHub
alone takes it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import (
    PROVIDER as HOST,
    REHEARSAL_FAILED,
    REHEARSAL_KIND,
    REHEARSAL_RUNNING,
)
from hq.domains.control_plane.provider_adapters.github import KIND

from . import deploy_outcomes
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .conditions import DEGRADED, held_since
from .github_estate import WAITING_SERIOUS_AFTER, Repository, repositories
from .moments import Span, moment
from .sequences import Example, Finds, Read, SequenceSpec, Step, StepSpec
from .ui import counted
lazy from .facts import stored_snapshots

# How long a run may compose, or a deploy run, before that is a problem.
STALLED_AFTER = timedelta(minutes=30)
# The controller's stage of an extension behind production (github_delivery.go, stage).
_STARTING, _RUNNING, _WAITING = "not_started", "running", "waiting"
# A deployment's states once it ended, where its deploy reported no outcome.
_ENDED = {"success": DONE, "failure": FAILED, "error": FAILED, "inactive": FAILED}
WAITING = Read(Standing(IDLE))
_REVIEWED = "Waiting on a reviewer"


def _short(sha: object) -> str:
    return str(sha or "")[:7]


@dataclass(frozen=True)
class Deploy:
    """HQ's deploys as one record holds them, and the repository it deploys from."""

    record: ManagedResource
    repository: Repository | None

    @cached_property
    def behind(self) -> tuple[Mapping[str, Any], ...]:
        """Each extension whose admitted commit production does not run yet."""

        items = (self.record.status or {}).get("extensions") or ()
        return tuple(
            item
            for item in items
            if isinstance(item, Mapping) and item.get("admitted") and item.get("admitted") != item.get("running")
        )

    @cached_property
    def stage(self) -> Mapping[str, Any] | None:
        """The least advanced of ``behind``: a failed run first, then one held, running, not started."""

        order = ("failed", _WAITING, _RUNNING, _STARTING)
        ranked = sorted(self.behind, key=lambda item: order.index(s) if (s := item.get("stage_state")) in order else 0)
        return ranked[0] if ranked else None

    @cached_property
    def held(self) -> Mapping[str, Any] | None:
        """The newest run GitHub holds for a reviewer."""

        runs = sorted(self.repository.waiting if self.repository else (), key=lambda run: run.get("created_at") or "")
        return runs[-1] if runs else None

    @property
    def going(self) -> bool:
        """Whether anything is on its way to production."""

        return bool(self.behind or self.held)

    @property
    def started(self) -> datetime | None:
        """When what is on its way set out: the held run's start, else when production fell behind."""

        if self.held is not None:
            return moment(self.held.get("created_at"))
        return held_since(self.record.conditions, DEGRADED) if self.behind else None

    @cached_property
    def release(self) -> Mapping[str, Any] | None:
        """Production's deployment of what is on its way, since it set out;
        the last one while nothing is on its way."""

        releases = self.repository.releases if self.repository else ()
        if not self.going:
            return next(iter(releases), None)
        started = self.started
        return next(
            (each for each in releases if started and (at := moment(each.get("created_at"))) and at >= started), None
        )

    @cached_property
    def rehearsal(self) -> Mapping[str, Any] | None:
        """The host's record of the rehearsal of the image ``release`` deploys."""

        image = (self.release or {}).get("image")
        stored = next(iter(stored_snapshots().get(REHEARSAL_KIND, ())), None)
        records = (stored.records or ()) if stored is not None and image else ()
        return next((each for each in records if isinstance(each, Mapping) and each.get("image") == image), None)

    @property
    def reviewed(self) -> bool:
        """Whether production's environment names a required reviewer."""

        environment = self.repository.production_environment if self.repository else None
        return bool(environment and environment.get("reviewers"))


def _merged(deploy: Deploy) -> Read:
    if deploy.behind:
        parts = tuple(
            Step(
                str(item.get("plugin", "")),
                Standing(DONE, f"Runs {_short(item.get('running'))}", word=f"{_short(item.get('admitted'))} admitted"),
                by=GITHUB,
            )
            for item in deploy.behind
        )
        return Read(Standing(DONE, word=counted(len(parts), "extension", "extensions")), parts)
    said = deploy.held or deploy.release or {}
    return Read(Standing(DONE, said.get("subject", ""), word=_short(said.get("sha")) or "Merged"))


def _compose(deploy: Deploy) -> Read | None:
    stage = deploy.stage
    if stage is None:
        return None
    state, url, since = stage.get("stage_state"), str(stage.get("run_url") or ""), deploy.started
    if deploy.held is not None or deploy.release is not None or state == _WAITING:
        return Read(Standing(DONE, word="Done"))
    if state == _STARTING:
        return Read(Standing(IDLE, since=since, word="Not started"))
    if state == _RUNNING:
        return Read(Standing(RUNNING, since=since, word="Running", url=url))
    return Read(Standing(FAILED, str(stage.get("stage", "")), word="Failed", url=url))


def _approval(deploy: Deploy) -> Read | None:
    if (release := deploy.release) is not None:
        by = release.get("approved_by")
        return Read(Standing(DONE, word=f"Approved by {by}" if by else "Approved", url=str(release.get("url") or "")))
    if (run := deploy.held) is not None:
        since = moment(run.get("created_at"))
        environments = run.get("environments") or ()
        wait = next(
            (
                environment.get("wait_minutes") or 0
                for environment in (deploy.repository.environments if deploy.repository else ())
                if environment.get("name") in environments
            ),
            0,
        )
        note = f"To {', '.join(environments)}" if environments else ""
        standing = Standing(QUEUED, note, since=since, word=_REVIEWED, url=str(run.get("url") or ""))
        return Read(standing, until=since + timedelta(minutes=wait) if since and wait else None)
    if (stage := deploy.stage) is not None and stage.get("stage_state") == _WAITING:
        # Held before the repository's next read names the run.
        url = str(stage.get("run_url") or "")
        return Read(Standing(QUEUED, str(stage.get("stage", "")), since=deploy.started, word=_REVIEWED, url=url))
    return WAITING if deploy.reviewed else None


def _checks(deploy: Deploy) -> Read | None:
    release = deploy.release
    if release is None:
        return WAITING if deploy.going else None
    ran = release.get("verified") or ()
    if not ran:
        return None
    parts = tuple(
        Step(
            str(each.get("name", "")),
            Standing(DONE if each.get("conclusion") == "success" else FAILED, word=each.get("conclusion") or "Not run"),
            by=GITHUB,
        )
        for each in ran
    )
    failed = any(part.standing.state == FAILED for part in parts)
    return Read(Standing(FAILED if failed else DONE, word="Failed" if failed else "Passed"), parts)


def _ended(release: Mapping[str, Any]) -> bool:
    return deploy_outcomes.outcome(release) is not None or str(release.get("state") or "") in _ENDED


def _rehearse(deploy: Deploy) -> Read | None:
    release = deploy.release
    if release is None:
        return WAITING if deploy.going else None
    if (rehearsal := deploy.rehearsal) is None:
        # Read on the host's next pass; a deploy that ended without one never rehearsed.
        return None if _ended(release) else WAITING
    parts = tuple(
        Step(
            str(each.get("name", "")),
            Standing(DONE if each.get("held") else FAILED, word=str(each.get("outcome", ""))),
            by=HOST,
        )
        for each in rehearsal.get("checks") or ()
    )
    result = rehearsal.get("result")
    if result == REHEARSAL_RUNNING:
        return Read(Standing(RUNNING, since=moment(release.get("created_at")), word="Rehearsing"), parts)
    if result == REHEARSAL_FAILED:
        refused = next((part.title for part in parts if part.standing.state == FAILED), "")
        return Read(Standing(FAILED, refused, word="Failed"), parts)
    return Read(Standing(DONE, word="Passed"), parts)


def _deploy(deploy: Deploy) -> Read | None:
    release = deploy.release
    if release is None:
        return WAITING if deploy.going else None
    url = str(release.get("url") or "")
    if deploy_outcomes.outcome(release) is not None:
        word, _tone = deploy_outcomes.said(release)
        return Read(Standing(DONE if deploy_outcomes.went_live(release) else FAILED, word=word, url=url))
    if (ended := _ENDED.get(str(release.get("state") or ""))) is not None:
        return Read(Standing(ended, word=deploy_outcomes.said(release)[0], url=url))
    stage = deploy.stage or {}
    if stage.get("stage_state") == "failed":
        return Read(Standing(FAILED, str(stage.get("stage", "")), word="Failed", url=url))
    return Read(Standing(RUNNING, since=moment(release.get("created_at")), word="Deploying", url=url))


def _production(deploy: Deploy) -> Read:
    if deploy.going:
        return Read(Standing(IDLE, word="Once production runs it"))
    return Read(Standing(DONE, word="Current"))


def _about(_deploy: Deploy) -> str:
    return "Deploy"


def _subject(key: str) -> Deploy:
    record = ManagedResource.objects.get(key=key, kind=KIND)
    return Deploy(record, repositories().get(str((record.spec or {}).get("repository", ""))))


def _subjects() -> tuple[str, ...]:
    return tuple(ManagedResource.objects.filter(kind=KIND, enabled=True).values_list("key", flat=True))


ON_ITS_WAY = Finds(
    "deploy-running",
    "Deploys on their way",
    operator_action="Nothing, unless it stalls: then open its run on GitHub and read why.",
    no_help_reason="It finishes on its own.",
    clears="the deploy reaches production",
    under_way="a deploy is on its way to production",
    failed=f"a run failed, or stood past {Span(STALLED_AFTER)}",
    notice=True,
)
REVIEWER = Finds(
    "github-waiting",
    "Deployments awaiting approval",
    operator_action="Approve or reject the run on GitHub, as one of its required reviewers.",
    no_help_reason="Only a required reviewer can approve a deployment.",
    clears="a reviewer approves or rejects the run",
    under_way="a run waits on a reviewer",
    failed=f"a run has waited on a reviewer for {WAITING_SERIOUS_AFTER}",
)

MERGED = StepSpec("Merged", _merged, GITHUB)
COMPOSE = StepSpec("Compose", _compose, GITHUB, stalls_after=STALLED_AFTER, finds=ON_ITS_WAY)
APPROVAL = StepSpec(
    "Approval", _approval, GITHUB, waiting="After it composes", stalls_after=WAITING_SERIOUS_AFTER.value, finds=REVIEWER
)
CHECKS = StepSpec("Checks", _checks, GITHUB, waiting="After approval")
REHEARSE = StepSpec("Rehearse", _rehearse, HOST, waiting="After approval", stalls_after=STALLED_AFTER)
DEPLOY = StepSpec("Deploy", _deploy, GITHUB, waiting="After approval", stalls_after=STALLED_AFTER, finds=ON_ITS_WAY)
PRODUCTION = StepSpec("Production", _production, GITHUB)

# The example estate's one delivery.
_DELIVERY = "delivery"

DEPLOYS = SequenceSpec(
    "deploy",
    (MERGED, COMPOSE, APPROVAL, CHECKS, REHEARSE, DEPLOY, PRODUCTION),
    about=_about,
    subject=_subject,
    subjects=_subjects,
    record=KIND,
    examples={
        "held": Example("standard", _DELIVERY, APPROVAL, QUEUED),
        "composing": Example("deploy-running", _DELIVERY, COMPOSE, RUNNING),
        "not-composed": Example("deploy-failed", _DELIVERY, COMPOSE, FAILED),
        "not-rehearsed": Example("deploy-rehearsal-failed", _DELIVERY, REHEARSE, FAILED),
        "live": Example("deploy-live", _DELIVERY),
    },
)

RULES = DEPLOYS.rules()


def sequences() -> tuple[SequenceSpec, ...]:
    """The workflows HQ's infrastructure declares."""

    return (DEPLOYS,)
