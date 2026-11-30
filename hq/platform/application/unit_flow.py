"""A unit of HQ's machine on its way through a run, declared as a sequence
(``sequences.SequenceSpec``): the schedule its timer keeps, then the run of
the job it starts. Each step is read from the ``host.unit`` reading and
judged as of when that was read, so the page of a unit's record, the API and
the finding about a timer that is not starting its job (``findings.unit``)
read one judgment of when a schedule is overdue and a run has gone on too
long."""

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from hq.domains.control_plane.models import ManagedResource, ProviderInventory
from hq.domains.control_plane.observations.host import PROVIDER as HOST, UNIT_KIND

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .moments import moment
from .projection import read_once
from .sequences import Example, Read, SequenceSpec, StepSpec
lazy from .findings.unit import unit_state

if TYPE_CHECKING:
    from .findings.unit import UnitState

# How far behind its own next elapse a waiting timer may be. Above every
# RandomizedDelaySec shipped, which systemd adds after that instant.
OVERDUE_AFTER = timedelta(hours=2)
# How long a unit a timer started may still be starting. Above every
# TimeoutStartSec shipped, so systemd's own bound ends a slow run first.
STARTING_TOO_LONG = timedelta(hours=2)


@dataclass(frozen=True, slots=True)
class UnitWay:
    """A unit as the reading holds it, with the unit it starts where it is a timer, path or socket."""

    unit: UnitState
    started: UnitState | None = None

    @property
    def ran(self) -> UnitState | None:
        """The unit whose run the way ends in: the one it starts, else itself."""

        return self.started if self.unit.starter else self.unit


def _schedule(way: UnitWay) -> Read | None:
    timer = way.unit
    if not timer.unit.endswith(".timer"):
        return None
    if timer.active != "active":
        return Read(Standing(FAILED, word=timer.absent or "Not active"))
    if timer.sub == "elapsed":
        return Read(Standing(FAILED, "It has run out and nothing more is scheduled", word="Run out"))
    due = moment(timer.next_elapse_at)
    if timer.sub == "waiting" and due is not None:
        return Read(Standing(QUEUED, since=due, word="Due"), until=due, as_of=moment(timer.read_at))
    return Read(Standing(DONE, since=moment(timer.last_trigger_at), word="On schedule"))


def _run(way: UnitWay) -> Read | None:
    unit = way.ran
    if unit is None:
        return None
    if unit.failed:
        return Read(Standing(FAILED, word="Failed"))
    # systemd answers "no" for a unit it has not started since boot, with no
    # time: only a condition it checked was not met.
    if unit.condition == "no" and unit.condition_at:
        return Read(
            Standing(FAILED, f"{unit.named} was skipped because a condition it needs was not met", word="Skipped")
        )
    if unit.active == "activating":
        return Read(Standing(RUNNING, since=moment(unit.started_at), word="Starting"), as_of=moment(unit.read_at))
    if unit.active == "active":
        return Read(Standing(DONE, since=moment(unit.active_at or unit.started_at), word="Active"))
    if unit.ended_at:
        return Read(Standing(DONE, since=moment(unit.ended_at), word="Ran"))
    return Read(Standing(IDLE, word="Not run"))


SCHEDULE = StepSpec("Schedule", _schedule, HOST, stalls_after=OVERDUE_AFTER)
RUN = StepSpec("Run", _run, HOST, waiting="Once it is due", stalls_after=STARTING_TOO_LONG)


def _rows() -> dict[str, UnitState]:
    inventory = ProviderInventory.objects.filter(kind=UNIT_KIND).first()
    rows = (unit_state(record) for record in (inventory.records if inventory else ()))
    return {row.unit: row for row in rows if row.unit}


def _subject(key: str) -> UnitWay:
    name = str((ManagedResource.objects.get(key=key, kind=UNIT_KIND).spec or {}).get("unit", ""))
    rows = read_once("unit_flow.rows", _rows)
    unit = rows.get(name) or unit_state({"unit": name})
    return UnitWay(unit, rows.get(unit.activates) if unit.activates else None)


def _subjects() -> tuple[str, ...]:
    return tuple(ManagedResource.objects.filter(kind=UNIT_KIND, enabled=True).values_list("key", flat=True))


UNIT_WAY = SequenceSpec(
    "unit",
    (SCHEDULE, RUN),
    about=lambda way: way.unit.label,
    subject=_subject,
    subjects=_subjects,
    record=UNIT_KIND,
    examples={
        "due": Example("standard", "severino-hq-backup-timer", SCHEDULE, IDLE),
        "failed": Example("worker-image-missing", "severino-hq-automation-timer", RUN, FAILED),
    },
)


def sequences() -> tuple[SequenceSpec, ...]:
    """The workflows HQ's machines declare."""

    return (UNIT_WAY,)
