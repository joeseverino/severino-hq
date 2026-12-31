from dataclasses import replace
from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.observations.host import REHEARSAL_KIND
from hq.domains.control_plane.provider_adapters.github import CURRENT, KIND
from hq.platform.core.testing import declare

from ...conditions import REPORTED
from ...deploy_outcomes import AWAITING, DEPLOYING, NOT_APPROVED, declared, standings
from ...github_estate_testing import check_runs
from ...tone import Tone
from . import Example, Examples, Raised, Says, ago

# The stage the controller words an extension production runs at.
LIVE_STAGE = "live"
RUN = "https://github.example.com/example/host/actions/runs/9"
# Past the longest a run may take, or a run wait on a reviewer, before it stalls.
STALLED = timedelta(hours=2)


def delivered(stage: str, state: str, behind_for: timedelta = timedelta(minutes=1)) -> None:
    """A delivery whose pinned commit production does not run yet, at ``stage`` as the controller words
    it and ``state`` as it decides it."""

    declare(
        "delivery",
        KIND,
        {"repository": "example/host", "branch": "main", "production": CURRENT},
        generation=1,
        observed_generation=1,
        last_observed_at=timezone.now(),
        status={
            "extensions": [
                {
                    "plugin": "example.alpha",
                    "running": ("b" if stage == LIVE_STAGE else "a") * 40,
                    "pinned": "b" * 40,
                    "stage": stage,
                    "stage_state": state,
                    "run_url": RUN,
                }
            ]
        },
        conditions=[
            {
                "type": "Degraded",
                "status": True,
                "reason": REPORTED,
                "message": f"example.alpha: bbbbbbb is pinned, production still runs aaaaaaa. {stage}.",
                "since": (timezone.now() - behind_for).isoformat(),
            }
        ],
    )


def delivery(stage: str, state: str, **said) -> Example:
    return Example(readings={KIND: ()}, given=lambda: delivered(stage, state, **said))


def rehearsed(
    result: str, *, failing: bool = False, outcome: str = "", standing: str = DEPLOYING, stage: str = LIVE_STAGE
) -> Example:
    """Production's deploy of a host image at ``standing``, its rehearsal
    standing as ``result`` says; ``failing``, its run failing the repository's
    main, as GitHub reads the run on its head; ``outcome``, the end it
    reported (deploy/outcomes.json); ``stage``, what the delivery says of an
    extension behind, where one is."""

    image = f"ghcr.io/example/host@sha256:{'c' * 64}"
    # As the Deploy workflow marks it: waiting, then approved and begun.
    began = {**standings()[standing], "state_at": ago(minutes=4)}
    deploy = {"environment": "production", "sha": "c" * 40, "image": image, "created_at": ago(minutes=5), "url": RUN}
    deploy |= began
    if outcome:
        deploy |= {"outcome": outcome, "state": declared()[outcome]["state"]}
    record = {
        "connection_ref": "github",
        "repository": "Example/Host",
        "head": {"sha": "c" * 40},
        "deployments": [deploy],
    }
    if failing:
        record["default_branch"] = "main"
        record["check_runs"] = check_runs(Deploy="failure")
    checks = [{"name": "migrate", "outcome": "failed,4", "held": False}] if result == "fail" else []
    rehearsal = {"revision": "c" * 40, "image": image, "result": result, "checks": checks}
    return Example(
        readings={KIND: (), "github.repository": (record,), REHEARSAL_KIND: (rehearsal,)},
        given=lambda: delivered(stage, "" if stage == LIVE_STAGE else "ended"),
    )


def raising(example: Example, *raised: Says) -> Example:
    return replace(example, raises=raised)


def deploy(claim: str, *, severity: Tone | None = None) -> Raised:
    """What HQ's deploy says while it stands at a step its run moves, news of
    the commit on its way until it stalls or fails there."""

    return Raised((f"HQ deploys: {claim}", claim), severity=severity, notice=None if severity else "b" * 40)


RUNNING = delivery("Deploy run 9 is running", "running")
WAITING = delivery("Deploy run 9 is waiting for approval", "waiting")
LIVE = delivery(LIVE_STAGE, "")
# Its run ended with no deployment of it recorded: nothing was signed.
UNSIGNED = replace(
    delivery("Deploy run 9 ended without deploying it", "ended"),
    readings={KIND: (), "github.repository": ({"connection_ref": "github", "repository": "Example/Host"},)},
)

EXAMPLES = (
    Examples(
        "deploy-running",
        fires=(
            raising(RUNNING, deploy("Compose running")),
            raising(delivery("No deploy has started", "not_started"), deploy("Compose not started")),
            # A run that failed, and one on its way for longer than a deploy takes, are problems rather than news.
            raising(UNSIGNED, deploy("Compose failed", severity=Tone.SERIOUS)),
            raising(
                delivery("Deploy run 9 is running", "running", behind_for=STALLED),
                deploy("Compose stalled", severity=Tone.SERIOUS),
            ),
            # A rehearsal that refused the release, which leaves the deploy behind it waiting.
            raising(
                rehearsed("fail", outcome="not-deployed"),
                replace(
                    deploy("Rehearsal failed", severity=Tone.SERIOUS),
                    gist="Database migration: failed after 4 seconds.",
                ),
            ),
            # Its run failing main is what follows from it, said beneath it.
            raising(
                rehearsed("fail", failing=True, outcome="not-deployed"),
                replace(deploy("Rehearsal failed", severity=Tone.SERIOUS), beneath=("Host: Failing on main",)),
            ),
            # One approved after its rehearsal failed has not failed: its deploy rehearses it again.
            raising(rehearsed("fail"), replace(deploy("Deploy running"), notice="c" * 40)),
            # A deploy that ended without going live is its step failing, said once.
            raising(rehearsed("pass", outcome="not-deployed"), deploy("Deploy failed", severity=Tone.SERIOUS)),
        ),
        quiet=(
            WAITING,
            LIVE,
            # A failure before anyone is asked refuses nothing: the approval is still theirs, and the deploy rehearses again.
            rehearsed("fail", standing=AWAITING),
            # A release turned down, or superseded, is no failed deploy, whatever its run's end reads as.
            rehearsed("pass", standing=AWAITING, outcome=NOT_APPROVED),
            rehearsed("pass", standing=AWAITING, outcome=NOT_APPROVED, stage="Deploy run 9 ended without deploying it"),
        ),
        # GitHub says the deploy runs whatever its rehearsal found.
        unread=frozenset({"host.rehearsal"}),
    ),
)
