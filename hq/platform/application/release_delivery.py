"""DORA's delivery measures of HQ's releases (dora.dev/guides/dora-metrics),
derived on read from production's deployments as GitHub keeps them and stored
nowhere: how often a release went live, the share of deploys whose change
failed, and how long production took to recover from one. Change lead time
needs each commit's time, which no deployment carries yet."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from . import deploy_outcomes
from .moments import moment
lazy from . import releases

# The span each measure is counted over, ending now.
WINDOW = timedelta(days=30)
# A deploy no reviewer approved never tried its change.
UNTRIED = "not-approved"


@dataclass(frozen=True, slots=True)
class Delivery:
    """The deploys that ended within ``WINDOW``: how many went live, how many
    tried a change and how many of those failed, and how long each failure
    took to recover from."""

    live: int
    tried: int
    failed: int
    recoveries: tuple[timedelta, ...]

    @property
    def fail_percent(self) -> float | None:
        return self.failed / self.tried * 100 if self.tried else None

    @property
    def recovery_seconds(self) -> float | None:
        """The median time from a failed deploy to the next clean one."""

        return median(each.total_seconds() for each in self.recoveries) if self.recoveries else None


def _clean(deployment: Mapping[str, Any]) -> bool:
    declared = deploy_outcomes.outcome(deployment)
    return declared is not None and declared["production"] == "release" and not declared["check_failed"]


def delivery(now: datetime) -> Delivery:
    """HQ's delivery over the ``WINDOW`` before ``now``."""

    ended = sorted(
        (
            (at, deployment)
            for deployment in releases.held().deployments
            if (at := moment(deployment.get("ended_at"))) is not None and at > now - WINDOW
        ),
        key=lambda pair: pair[0],
    )
    tried = [
        (at, deployment)
        for at, deployment in ended
        if deploy_outcomes.outcome(deployment) is not None and deployment.get("outcome") != UNTRIED
    ]
    failed = [
        (at, deployment) for at, deployment in tried if (deploy_outcomes.outcome(deployment) or {}).get("check_failed")
    ]
    recoveries = tuple(
        next(later - at for later, deployment in tried if later > at and _clean(deployment))
        for at, _ in failed
        if any(later > at and _clean(deployment) for later, deployment in tried)
    )
    return Delivery(
        live=sum(deploy_outcomes.went_live(deployment) for _, deployment in ended),
        tried=len(tried),
        failed=len(failed),
        recoveries=recoveries,
    )
