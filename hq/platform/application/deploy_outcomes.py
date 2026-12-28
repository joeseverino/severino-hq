"""How a deployment GitHub records stands and ended, in words and a tone: the
standing or outcome its deploy reported where deploy/outcomes.json declares
one, else its state."""

import json
from collections.abc import Mapping
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.conf import settings

from . import release_timeline
from .tone import Tone

if TYPE_CHECKING:
    from hq.domains.control_plane.observations.github import Deployment

# The environment whose deployments are releases, as Deploy names it.
PRODUCTION = "production"
OUTCOMES = Path(settings.BASE_DIR) / "deploy" / "outcomes.json"
# A state no declared outcome names, as what happened to the deployment.
_STATES = {
    "success": ("Deployed", Tone.GOOD),
    "failure": ("Deploy failed", Tone.SERIOUS),
    "error": ("Deploy failed", Tone.SERIOUS),
    "inactive": ("Replaced", Tone.ATTENTION),
}
_GOING = ("Deploying", Tone.ATTENTION)
# GitHub's states of a deployment whose deploy ended.
ENDED_STATES = frozenset(_STATES)
# deploy/outcomes.json's standings of a release before its deploy ends.
AWAITING, DEPLOYING = "awaiting", "deploying"
REVIEWED = "Needs approval"
# The outcome of a release its reviewer turned down, or a newer one took the place of: nothing was deployed.
NOT_APPROVED = "not-approved"


@cache
def _declaration() -> Mapping[str, Any]:
    return json.loads(OUTCOMES.read_text(encoding="utf-8"))


def declared() -> Mapping[str, Mapping[str, Any]]:
    """Each outcome deploy/outcomes.json declares, by its name."""

    return _declaration()["outcomes"]


def _named(declarations: Mapping[str, Mapping[str, Any]], state: str, description: str) -> str:
    """The declaration a status of ``state`` and ``description`` is, as the
    Deploy workflow writes it; "" for none."""

    return next(
        (name for name, each in declarations.items() if (each["state"], each["description"]) == (state, description)),
        "",
    )


def reported(state: str, description: str) -> str:
    """The outcome deploy/outcomes.json declares for a status; "" for none."""

    return _named(declared(), state, description)


def standings() -> Mapping[str, Mapping[str, str]]:
    """Each status deploy/outcomes.json declares a release takes before its
    deploy ends, its state and description, by its name (``AWAITING``, ``DEPLOYING``)."""

    return _declaration()["standings"]


def standing(state: str, description: str) -> str:
    """The standing deploy/outcomes.json declares for a status; "" for none."""

    return _named(standings(), state, description)


def outcome(deployment: Deployment) -> Mapping[str, Any] | None:
    """The declared outcome its deploy reported, or None."""

    return declared().get(deployment.outcome)


def production(deployment: Deployment) -> str:
    """What production ran once its deploy ended, in deploy/outcomes.json's
    word: its declared outcome's, or, for a deploy that declares none, the
    release where its state is success; "" where nothing says."""

    declared_outcome = outcome(deployment)
    if declared_outcome is not None:
        return str(declared_outcome["production"])
    return release_timeline.RELEASE if deployment.state == "success" else ""


def signature_verified(deployment: Deployment) -> bool | None:
    """Whether root's hq-host found its image signed by the compose workflow
    before deploying it, as its declared outcome says: None where that
    outcome does not say, or it reported none."""

    declared_outcome = outcome(deployment)
    found = declared_outcome.get("signature") if declared_outcome is not None else None
    return None if found is None else found == "verified"


def deployed(deployment: Deployment, at: datetime | None = None) -> release_timeline.Deployed:
    """A deployment as the timeline reads it: its commit, what production ran
    after it, and ``at``, when its deploy said so, where the reader needs it."""

    return release_timeline.Deployed(deployment.sha, production(deployment), at)


def digest(deployment: Deployment) -> str:
    """The digest the image its payload names is pinned by; "" for none."""

    return deployment.image.partition("@")[2]


def went_live(deployment: Deployment) -> bool:
    """Whether production ran it once its deploy ended."""

    return production(deployment) == release_timeline.RELEASE


def state_said(state: str) -> tuple[str, Tone]:
    """GitHub's state of a deployment as what happened to it, and its tone."""

    return _STATES.get(state, _GOING)


def said(deployment: Deployment, *, reviewed: bool, replaced: bool = False) -> tuple[str, Tone]:
    """How it stands or ended, in a few words, and in which tone: one a later
    deploy ``replaced`` says so, and one waiting for approval says it waits on
    a reviewer where production's environment names one (``reviewed``)."""

    if replaced and went_live(deployment):
        return "Replaced", Tone.NEUTRAL
    declared_outcome = outcome(deployment)
    if declared_outcome is None:
        if deployment.awaiting and reviewed:
            return REVIEWED, Tone.ATTENTION
        return state_said(deployment.state)
    if declared_outcome["production"] == "release":
        return ("Live, a check failed", Tone.ATTENTION) if declared_outcome["check_failed"] else ("Live", Tone.GOOD)
    if declared_outcome["production"] == "previous":
        return "Not deployed", Tone.SERIOUS if declared_outcome["check_failed"] else Tone.NEUTRAL
    return "Production unknown", Tone.SERIOUS
