"""How a deployment GitHub records ended, in words and a tone: the outcome its
deploy reported where deploy/outcomes.json declares one, else its state."""

import json
from collections.abc import Mapping
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from django.conf import settings

from . import release_timeline
from .tone import Tone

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
# GitHub's states of a deployment no deploy has begun on: Deploy records a
# release queued while its run waits for production's reviewer.
_UNSTARTED = frozenset({"", "queued", "pending"})
REVIEWED = "Waiting on a reviewer"


@cache
def declared() -> Mapping[str, Mapping[str, Any]]:
    """Each outcome deploy/outcomes.json declares, by its name."""

    return json.loads(OUTCOMES.read_text(encoding="utf-8"))["outcomes"]


def outcome(deployment: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The declared outcome its deploy reported, or None."""

    return declared().get(str(deployment.get("outcome") or ""))


def ended(deployment: Mapping[str, Any]) -> bool:
    """Whether its deploy ended: it reported a declared outcome, or GitHub holds an end state."""

    return outcome(deployment) is not None or str(deployment.get("state") or "") in ENDED_STATES


def awaiting_approval(deployment: Mapping[str, Any]) -> bool:
    """Whether it still waits for its reviewer: no deploy began on it and no one approved its run."""

    return str(deployment.get("state") or "") in _UNSTARTED and not deployment.get("approved_by")


def reported(state: str, description: str) -> str:
    """The outcome deploy/outcomes.json declares for a status of ``state``
    and ``description``, as the Deploy workflow writes it; "" for none."""

    return next(
        (name for name, each in declared().items() if (each["state"], each["description"]) == (state, description)), ""
    )


def production(deployment: Mapping[str, Any]) -> str:
    """What production ran once its deploy ended, in deploy/outcomes.json's
    word: its declared outcome's, or, for a deploy that declares none, the
    release where its state is success; "" where nothing says."""

    declared_outcome = outcome(deployment)
    if declared_outcome is not None:
        return str(declared_outcome["production"])
    return release_timeline.RELEASE if deployment.get("state") == "success" else ""


def signature_verified(deployment: Mapping[str, Any]) -> bool | None:
    """Whether root's hq-host found its image signed by the compose workflow
    before deploying it, as its declared outcome says: None where that
    outcome does not say, or it reported none."""

    declared_outcome = outcome(deployment)
    found = declared_outcome.get("signature") if declared_outcome is not None else None
    return None if found is None else found == "verified"


def deployed(deployment: Mapping[str, Any], at: datetime | None = None) -> release_timeline.Deployed:
    """A deployment as the timeline reads it: its commit, what production ran
    after it, and ``at``, when its deploy said so, where the reader needs it."""

    return release_timeline.Deployed(str(deployment.get("sha") or ""), production(deployment), at)


def digest(deployment: Mapping[str, Any]) -> str:
    """The digest the image its payload names is pinned by; "" for none."""

    return str(deployment.get("image") or "").partition("@")[2]


def went_live(deployment: Mapping[str, Any]) -> bool:
    """Whether production ran it once its deploy ended."""

    return production(deployment) == release_timeline.RELEASE


def said(deployment: Mapping[str, Any]) -> tuple[str, Tone]:
    """How it ended, in a few words, and in which tone; a release a later
    deploy replaced (``replaced``, which a release's record holds) says so."""

    if deployment.get("replaced") and went_live(deployment):
        return "Replaced", Tone.NEUTRAL
    declared_outcome = outcome(deployment)
    if declared_outcome is None:
        if awaiting_approval(deployment):
            return REVIEWED, Tone.ATTENTION
        return _STATES.get(str(deployment.get("state") or ""), _GOING)
    if declared_outcome["production"] == "release":
        return ("Live, a check failed", Tone.ATTENTION) if declared_outcome["check_failed"] else ("Live", Tone.GOOD)
    if declared_outcome["production"] == "previous":
        return "Not deployed", Tone.SERIOUS if declared_outcome["check_failed"] else Tone.NEUTRAL
    return "Production unknown", Tone.SERIOUS
