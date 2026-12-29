"""A unit of HQ's machine on its way through a run, declared as a sequence
(``sequences.SequenceSpec``): the schedule its timer keeps, then the run of
the job it starts. Each step is read from the ``host.unit`` reading and
judged as of when that was read, so the page of a unit's record, the API and
the finding about a timer that is not starting its job (``findings.unit``)
read one judgment of when a schedule is overdue and a run has gone on too
long."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from hq.domains.control_plane.models import InboundEvent, ManagedResource
from hq.domains.control_plane.observations.host import PROVIDER as HOST, UNIT_KIND, WENT_WRONG

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .moments import moment
from .projection import projected, read_once
from .sequences import Example, Read, SequenceSpec, StepSpec
lazy from .facts import stored_snapshots
lazy from .findings import unit as units
lazy from .findings.backup import BACKUP_UNIT

if TYPE_CHECKING:
    from .findings.unit import UnitState

# The rule that raises a timer whose step failed or stalled, which groups
# them by machine (``findings.unit``).
STALLED_RULE = "timer-stalled"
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
        return Read(Standing(FAILED, "Nothing more is scheduled", word="Ended"))
    due = moment(timer.next_elapse_at)
    if timer.sub == "waiting" and due is not None:
        return Read(Standing(QUEUED, since=due, word="Due"), until=due, as_of=moment(timer.read_at))
    last = moment(timer.last_trigger_at)
    return Read(Standing(DONE, since=last, word="On schedule", ended=last))


def backup_waits() -> bool:
    """Whether HQ's backup is skipped until someone sets it up, which is its
    one condition (docs/Backup.md)."""

    unit = _rows().get(BACKUP_UNIT)
    return unit is not None and unit.skipped


def _run(way: UnitWay) -> Read | None:
    unit = way.ran
    if unit is None:
        return None
    if unit.failed or (unit.reads_itself and went_wrong(unit.unit, unit.ended_at)):
        return Read(Standing(FAILED, word="Failed"))
    if unit.skipped and unit.unit == BACKUP_UNIT:
        return Read(Standing(IDLE, word="Not set up"))
    if unit.skipped:
        return Read(Standing(FAILED, "A condition it needs was not met", word="Skipped"))
    if unit.active == "activating" and not unit.reads_itself:
        return Read(Standing(RUNNING, since=moment(unit.started_at), word="Starting"), as_of=moment(unit.read_at))
    if unit.active == "active":
        since = moment(unit.active_at or unit.started_at)
        return Read(Standing(DONE, since=since, word="Active", ended=since))
    if at := moment(unit.ended_at):
        return Read(Standing(DONE, since=at, word="Finished", ended=at))
    return Read(Standing(IDLE, word="Not started"))


SCHEDULE = StepSpec("Schedule", _schedule, HOST, stalls_after=OVERDUE_AFTER, until_said="Next run")
RUN = StepSpec("Run", _run, HOST, stalls_after=STARTING_TOO_LONG)


def _held(snapshots: Iterable[Any]) -> dict[str, UnitState]:
    rows = (row for snapshot in snapshots for row in units.UnitState.rows(snapshot))
    return {row.unit: row for row in rows if row.unit}


def _rows() -> dict[str, UnitState]:
    return _held(stored_snapshots().get(UNIT_KIND, ()))


@projected
def went_wrong(unit: str, ended_at: str = "") -> bool:
    """Whether the last run of ``unit`` to end went wrong, as the event last
    told of it says: one is told only where a run went wrong or the next
    recovered. The controller's own recovery is told by none, so its run is
    named by when it ``ended_at``: an event from before it is an earlier run's."""

    told = InboundEvent.objects.filter(provider=HOST, subject=unit).values_list("event", "received_at").first()
    if told is None or not told[0].endswith(tuple(f".{result}" for result in WENT_WRONG)):
        return False
    over = moment(ended_at)
    return over is None or told[1] >= over


def changed_by_done(unit: str) -> bool:
    """Whether a job of ``unit`` that ended done changes what HQ holds of it: it
    is held running or failed, which a read then clears, or it works only
    while active, which the job started or stopped. The stored ``host.unit`` reading says so,
    whatever state it holds a unit kept active in, which may be from before
    the machine restarted; or the last event told of it does, whose read may
    be under way."""

    row = _rows().get(unit)
    if row is not None and (row.active != "inactive" or row.kept_active):
        return True
    return went_wrong(unit)


def _way(record: ManagedResource) -> UnitWay:
    rows = read_once("unit_flow.rows", _rows)
    name = str((record.spec or {}).get("unit", ""))
    unit = rows.get(name) or units.UnitState(unit=units.SystemdName(name))
    return UnitWay(unit, rows.get(unit.activates) if unit.activates else None)


UNIT_WAY = SequenceSpec(
    "unit",
    (SCHEDULE, RUN),
    about=lambda way: way.unit.label,
    record=UNIT_KIND,
    subject=lambda filed: _way(filed.record),
    stands_on=lambda way: (way.unit.age, way.started.age if way.started is not None else None),
    finds=STALLED_RULE,
    clocked=True,
    examples={
        "due": Example("standard", "severino-hq-backup-timer", SCHEDULE, IDLE),
        "failed": Example("worker-image-missing", "severino-hq-automation-timer", RUN, FAILED),
    },
)
