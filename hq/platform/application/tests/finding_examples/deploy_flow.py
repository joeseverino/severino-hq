from dataclasses import replace
from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.provider_adapters.github import COMPOSE_WORKFLOW, CURRENT, KIND
from hq.platform.core.testing import declare

from ...tone import Tone
from . import AT, Ago, Example, Examples, Raised, Says, ago

# The stage the controller words an extension production runs at.
LIVE_STAGE = "live"
RUN = "https://github.example.com/example/host/actions/runs/9"
REPOSITORY = "github.repository"
# Past the longest a run may compose, or a run wait on a reviewer, before it stalls.
STALLED = timedelta(hours=2)


def delivered(stage: str, state: str, behind_for: timedelta = timedelta(minutes=1)) -> None:
    """A delivery whose approved commit production does not run yet, at ``stage`` as the controller words
    it and ``state`` as it decides it."""

    declare(
        "delivery",
        KIND,
        {"repository": "example/host", "workflow": COMPOSE_WORKFLOW, "branch": "main", "production": CURRENT},
        generation=1,
        observed_generation=1,
        last_observed_at=timezone.now(),
        status={
            "extensions": [
                {
                    "plugin": "example.alpha",
                    "running": ("b" if stage == LIVE_STAGE else "a") * 40,
                    "admitted": "b" * 40,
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
                "reason": "NotDelivered",
                "message": f"example.alpha: bbbbbbb is approved, production still runs aaaaaaa. {stage}.",
                "since": (timezone.now() - behind_for).isoformat(),
            }
        ],
    )


def delivery(stage: str, state: str, **said) -> Example:
    return Example(readings={KIND: ()}, given=lambda: delivered(stage, state, **said))


def held(since: Ago) -> Example:
    """The host's deploy run held for production's reviewer since ``since``, nothing behind on the delivery."""

    run = {"id": 9, "name": "Deploy", "environments": ["production"], "created_at": since, "url": RUN}
    record = {"connection_ref": "github", "repository": "example/host", "head": {"sha": "c" * 40}, "waiting": [run]}
    return Example(readings={KIND: (), REPOSITORY: (record,)}, given=lambda: delivered(LIVE_STAGE, ""))


def raising(example: Example, *raised: Says) -> Example:
    return replace(example, raises=raised)


def deploy(claim: str, *, since: timedelta = timedelta(minutes=1), severity: Tone | None = None) -> Raised:
    """What HQ's deploy says while it stands at a step its run moves, a notice until it stalls or fails there."""

    step = claim.split(" ", 1)[0]
    notice = None if severity else f"{step} {(AT - since).isoformat()}"
    return Raised((f"HQ deploys: {claim}", claim), severity=severity, notice=notice)


def review(claim: str, *, severity: Tone | None = None) -> Raised:
    """What HQ's deploy says while it waits on a reviewer, never news."""

    return Raised((f"HQ deploys: {claim}", claim), severity=severity)


RUNNING = delivery("Compose run 9 is running", "running")
WAITING = delivery("Deploy run 9 is waiting for approval", "waiting")
LIVE = delivery(LIVE_STAGE, "")

EXAMPLES = (
    Examples(
        "deploy-running",
        fires=(
            raising(RUNNING, deploy("Compose running")),
            raising(delivery("No deploy has started", "not_started"), deploy("Compose not started")),
            # A run that failed, and one on its way for longer than a deploy takes, are problems rather than news.
            raising(delivery("Compose run 9 failed", "failed"), deploy("Compose failed", severity=Tone.SERIOUS)),
            raising(
                delivery("Compose run 9 is running", "running", behind_for=STALLED),
                deploy("Compose stalled", severity=Tone.SERIOUS),
            ),
        ),
        quiet=(WAITING, LIVE),
    ),
    Examples(
        "github-waiting",
        # Held for hours, it is serious.
        fires=(
            raising(WAITING, review("Approval waiting on a reviewer")),
            raising(held(ago(minutes=5)), review("Approval waiting on a reviewer")),
            raising(held(ago(hours=3)), review("Approval stalled", severity=Tone.SERIOUS)),
        ),
        quiet=(RUNNING, LIVE),
    ),
)
