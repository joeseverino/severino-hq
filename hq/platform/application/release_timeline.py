"""Which release of HQ production ran when, from its deployments, newest first:
the one answer HQ's release pages and the release pipeline's tools read.

Plain standard library, for the pipeline jobs that set up no toolchain
(``tools.pipeline.production``). A deployment is reduced to what its outcome
says production ran after it (deploy/outcomes.json's ``production``) and when
its deploy said so; each reader reduces its own source to that.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

# What production runs after a deploy, as deploy/outcomes.json says it.
RELEASE, PREVIOUS, UNKNOWN = "release", "previous", "unknown"


@dataclass(frozen=True)
class Deployed:
    """One deployment to production: its commit, what production ran after
    it ("" while its deploy reported nothing), and when it said so."""

    sha: str
    production: str = ""
    at: datetime | None = None

    @property
    def went_live(self) -> bool:
        return self.production == RELEASE

    @property
    def settles(self) -> bool:
        """Whether production's state changed when it ended: it went live, or left production unknown."""

        return self.production in (RELEASE, UNKNOWN)


def running(deployments: Sequence[Deployed]) -> Deployed | None:
    """The release production runs: the newest that went live, unless a
    deploy since left production unknown."""

    settled = next((item for item in deployments if item.settles), None)
    return settled if settled is not None and settled.went_live else None


def unknown_since(deployments: Sequence[Deployed]) -> Deployed | None:
    """The deploy that left production unknown since the newest went live."""

    settled = next((item for item in deployments if item.settles), None)
    return settled if settled is not None and not settled.went_live else None


def live_at(deployments: Sequence[Deployed], at: datetime) -> Deployed | None:
    """The release production ran at ``at``: the newest that went live
    before it, unless a deploy between left production unknown."""

    settled = next((item for item in deployments if item.settles and item.at is not None and item.at < at), None)
    return settled if settled is not None and settled.went_live else None


def window(deployments: Sequence[Deployed], index: int) -> tuple[datetime, datetime | None] | None:
    """When the deployment at ``index`` was live, the instants ``live_at``
    gives it: from when it went live to when the next deploy settled
    production, open for the one that runs; None for one never live."""

    item = deployments[index]
    if not item.went_live or item.at is None:
        return None
    after = next((each.at for each in reversed(deployments[:index]) if each.settles and each.at is not None), None)
    return item.at, after


def standing(deployments: Sequence[Deployed]) -> int:
    """Which of one commit's ``deployments`` says how it stands: the newest,
    unless it left production as it was and an older one went live."""

    if deployments[0].production != PREVIOUS:
        return 0
    return next((at for at, item in enumerate(deployments) if item.went_live), 0)


def before(deployments: Sequence[Deployed], sha: str) -> Deployed | None:
    """The release production ran before ``sha``: the newest live release of
    another commit older than ``sha``'s newest deployment, or, for a commit
    never deployed, the newest live release. A commit deployed again is never
    its own release before."""

    at = next((index for index, item in enumerate(deployments) if item.sha == sha), None)
    if at is None:
        return next((item for item in deployments if item.went_live), None)
    return before_at(deployments, at)


def redeploys(deployments: Sequence[Deployed], index: int) -> bool:
    """Whether the deployment at ``index`` ran again the commit production
    already ran: the live release before it is the same one."""

    found = next((item for item in deployments[index + 1 :] if item.went_live), None)
    return found is not None and found.sha == deployments[index].sha


def retries(deployments: Sequence[Deployed], index: int) -> bool:
    """Whether the deployment at ``index`` tried again a commit whose earlier
    deployment never went live."""

    sha = deployments[index].sha
    return any(item.sha == sha and not item.went_live for item in deployments[index + 1 :])


def before_at(deployments: Sequence[Deployed], index: int) -> Deployed | None:
    """The release production ran before the deployment at ``index``: the
    newest older live release of another commit."""

    sha = deployments[index].sha
    return next((item for item in deployments[index + 1 :] if item.went_live and item.sha != sha), None)
