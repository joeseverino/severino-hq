"""How a deployment GitHub records ended, in words and a tone: the outcome its
deploy reported where deploy/outcomes.json declares one, else its state."""

import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple

from django.conf import settings

from . import release_timeline
from .tone import Tone, Toned

OUTCOMES = Path(settings.BASE_DIR) / "deploy" / "outcomes.json"


class Ended(Toned):
    """Where a deployment ended."""

    DEPLOYED = "Deployed", Tone.GOOD
    FAILED = "Deploy failed", Tone.SERIOUS
    REPLACED = "Replaced", Tone.ATTENTION
    DEPLOYING = "Deploying", Tone.ATTENTION
    LIVE = "Live", Tone.GOOD
    NOT_DEPLOYED = "Not deployed", Tone.NEUTRAL
    UNKNOWN = "Production unknown", Tone.SERIOUS


class Said(NamedTuple):
    """How a deployment ended: its state, its tone, and a failed check."""

    state: Ended
    tone: Tone
    note: str = ""

    @property
    def words(self) -> str:
        return f"{self.state}, {self.note}" if self.note else str(self.state)


# A state no declared outcome names, as what happened to the deployment.
_STATES = {"success": Ended.DEPLOYED, "failure": Ended.FAILED, "error": Ended.FAILED, "inactive": Ended.REPLACED}


@cache
def declared() -> Mapping[str, Mapping[str, Any]]:
    """Each outcome deploy/outcomes.json declares, by its name."""

    return json.loads(OUTCOMES.read_text(encoding="utf-8"))["outcomes"]


def outcome(deployment: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The declared outcome its deploy reported, or None."""

    return declared().get(str(deployment.get("outcome") or ""))


def production(deployment: Mapping[str, Any]) -> str:
    """What production ran once its deploy ended, in deploy/outcomes.json's
    word: its declared outcome's, or, for a deploy that declares none, the
    release where its state is success; "" where nothing says."""

    declared_outcome = outcome(deployment)
    if declared_outcome is not None:
        return str(declared_outcome["production"])
    return release_timeline.RELEASE if deployment.get("state") == "success" else ""


def went_live(deployment: Mapping[str, Any]) -> bool:
    """Whether production ran it once its deploy ended."""

    return production(deployment) == release_timeline.RELEASE


def said(deployment: Mapping[str, Any]) -> Said:
    """How it ended."""

    declared_outcome = outcome(deployment)
    if declared_outcome is None:
        state = _STATES.get(str(deployment.get("state") or ""), Ended.DEPLOYING)
        return Said(state, state.tone)
    failed = "a check failed" if declared_outcome["check_failed"] else ""
    if declared_outcome["production"] == "release":
        return Said(Ended.LIVE, Tone.ATTENTION if failed else Tone.GOOD, failed)
    if declared_outcome["production"] == "previous":
        return Said(Ended.NOT_DEPLOYED, Tone.SERIOUS if failed else Tone.NEUTRAL, failed)
    return Said(Ended.UNKNOWN, Tone.SERIOUS)
