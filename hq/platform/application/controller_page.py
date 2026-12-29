"""The controller as HQ sees it: whether it is arriving, what it read, what waits for it.

Every reading on every page is the controller's, so "is it running, and what
did it last do" is a question HQ has to be able to answer in one place. All of
it is what HQ already holds: the heartbeat its bridge calls leave, the
readings it stored and when each was last attempted, the sweep policy, and
the work queued for it. Nothing here asks the controller anything.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.models import InboundSource

from .asks import Standing as Stands, read_standing
from .cadence import WorkerStanding, controller_standing, every_sweep, sweep_interval
from .connections.credential_sight import NOT_CONNECTED, Standing
from .freshness import freshness
from .moments import every
from .read_requests import AskedRead, asked_reads
from .references import Kind
from .sweep_verdict import reach
from .tone import Phrase, Tone
from .work_runs import WorkRun, controllers_waiting
lazy from . import inbound_findings
lazy from .facts import last_read
lazy from .findings.derived import finding_key, raised_findings
lazy from .findings.told import Told
lazy from .hq_context.sight_part import HqSight, sight
lazy from .problems import About, problems_of
lazy from .security import Principal


@dataclass(frozen=True, slots=True)
class ControllerPage:
    standing: WorkerStanding
    # When HQ last read anything (``facts.last_read``).
    read_at: datetime | None
    sweep_due: bool
    next_sweep_at: datetime | None
    # How often a sweep runs, in words; a reading on a clock of its own says
    # its clock on its row.
    sweep_every: str
    # Every reading the page lists, and how many of them every sweep reads.
    sight: HqSight
    every: int
    # Of what every sweep reads, the reading tried longest ago: the one to look at when it is late.
    oldest: Standing | None
    # The oldest reading was last tried longer ago than its kind may age:
    # sweeps are not landing.
    overdue: bool
    # The operations it has to take or is taking, and the reads asked of it, each with how it stands.
    waiting: tuple[WorkRun, ...]
    reads: tuple[tuple[AskedRead, Stands], ...]

    @property
    def cadence(self) -> str:
        """How many of the readings every sweep reads, and how often."""

        if self.every == len(self.sight.rows):
            return f"Reads everything {self.sweep_every}"
        return f"{self.every:,} of {self.sight.sees} are read {self.sweep_every}"

    @property
    def overdue_said(self) -> Phrase:
        return Phrase("Overdue", Tone.SERIOUS)


def controller_page() -> ControllerPage:
    seen, due_at = sight(), reach().next()
    due = due_at is not None and due_at <= timezone.now()
    readings = tuple(row for row in seen.rows if row.sight.state is not NOT_CONNECTED)
    # Every one tried, with when.
    tried = tuple((row, at) for row in readings if (at := row.sight.tried_at) is not None)
    oldest = min(
        ((row, at) for row, at in tried if every_sweep(row.sight.kind)), key=lambda pair: pair[1], default=None
    )
    return ControllerPage(
        standing=controller_standing(),
        read_at=last_read(),
        sweep_due=due,
        next_sweep_at=None if due else due_at,
        sweep_every=every(sweep_interval()),
        sight=seen,
        every=sum(every_sweep(row.sight.kind) for row in readings),
        oldest=oldest[0] if oldest else None,
        overdue=oldest is not None and freshness(oldest[0].sight.kind, oldest[1]).stale,
        waiting=tuple(controllers_waiting()),
        reads=tuple(
            (read, read_standing(read.kinds, read.requested_at, connection_ref=read.connection_ref))
            for read in asked_reads()
        ),
    )


def controller_keys(found: Iterable[Any]) -> list[str]:
    """The keys of the findings about a controller, which has no page of its
    own, so a page finds its problems by them."""

    return [
        finding_key(each) for finding in found for each in finding.every if Kind.CONTROLLER.identity_in(each.subject)
    ]


def controller_problems(principal: Principal) -> tuple[Told, ...]:
    """The open problems ``principal`` may read about the controller and the
    event listener its page shows beside it."""

    found = raised_findings(principal=principal)
    listener = [
        finding_key(each)
        for finding in found
        for each in finding.every
        if each.rule == inbound_findings.RULE and each.part == InboundSource.WORKER
    ]
    return problems_of(About(keys=[*controller_keys(found), *listener]), principal)
