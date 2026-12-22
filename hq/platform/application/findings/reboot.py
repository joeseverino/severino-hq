"""Findings about a machine that waits on a restart, or has one scheduled.

A waiting update runs the old code until a restart, and the restart takes down
everything on the machine, so this says both before either surprises anyone
(docs/Derived-Facts.md says how they are read).
"""

from dataclasses import dataclass, replace

from django.utils.text import get_text_list

from hq.domains.control_plane.observations.host import EDGE_REBOOT_KIND, REBOOT_KIND

from ..labels import say
from ..moments import moment, since_when, when_at
from ..projection import projected
from ..reading_facts import OnEachMachine, ReadingRow, placed
from ..tone import Tone
from ..topology_model import TopologyNode
from ..ui import counted, ended
from .model import Finding, FindingEstate, FindingRule
from .steps import ByHand, Do, Plays, Why, Yours
lazy from ..facts import snapshots_of
lazy from ..sequences import named
lazy from ..topology_estate import machine_nodes

# The workflow a machine's waiting restart is, whose row its finding is.
RESTART = "restart"

# What logind's scheduled action does, as a sentence says it.
_ACTIONS = {"reboot": "restart", "poweroff": "power off", "halt": "halt"}


@dataclass(frozen=True, slots=True)
class RebootState(ReadingRow):
    """A machine's restart state as its record says it."""

    KIND = REBOOT_KIND

    pending: bool = False
    since: str = ""
    packages: tuple[str, ...] = ()
    scheduled_action: str = ""
    scheduled_at: str = ""
    read_at: str = ""

    @property
    def scheduled(self) -> str:
        """When logind will act, as HQ writes a moment; "" when nothing is scheduled."""

        at = moment(self.scheduled_at) if self.scheduled_action else None
        return when_at(at) if at else ""

    @property
    def action(self) -> str:
        return _ACTIONS.get(self.scheduled_action, self.scheduled_action)


@dataclass(frozen=True, slots=True)
class EdgeRebootState(RebootState):
    """An edge's restart state, with the connection its receiver answered through."""

    KIND = EDGE_REBOOT_KIND

    connection_ref: str = ""

    @property
    def through(self) -> str:
        return self.connection_ref


def _claim(rows: tuple[RebootState, ...]) -> str:
    (row, *_) = rows
    if not row.pending:
        return f"Scheduled to {row.action} at {row.scheduled}"
    if row.scheduled:
        return f"Needs a restart, scheduled for {row.scheduled}"
    return "Needs a restart"


def _waiting(rows: tuple[RebootState, ...]) -> str:
    """Since when it has waited, and what updated, where the reading says."""

    (row, *_) = rows
    since = moment(row.since)
    waited = say(t"Waiting {since_when(since)}") if row.pending and since else ""
    packages = (
        f"for {get_text_list(list(row.packages[:3]) + ([counted(len(row.packages) - 3, 'more', 'more')] if len(row.packages) > 3 else []), 'and')}"
        if row.packages
        else ""
    )
    return ended(" ".join(part for part in (waited, packages) if part)) if waited or packages else ""


def _evidence(row: RebootState) -> tuple[tuple[str, str], ...]:
    since = moment(row.since)
    return (
        *((("Waiting", since_when(since)),) if row.pending and since else ()),
        *((("Packages", ", ".join(row.packages)),) if row.packages else ()),
        *((("Scheduled", f"To {row.action} at {row.scheduled}"),) if row.scheduled else ()),
    )


def _steps(node: TopologyNode, row: RebootState) -> tuple[ByHand, ...]:
    # What waits on it and when it is due are its evidence already.
    if row.scheduled:
        return ByHand.on(node.label, "Cancel restart", "shutdown -c", Why.NOT_GRANTED)
    return ByHand.on(
        node.label,
        "Schedule restart",
        "shutdown -r 03:00",
        Why.NOT_GRANTED,
        ("HQ reads the time back and shows it here.",),
    )


# A scheduled restart happens on its own, so nothing offers to schedule another.
_SCHEDULED = Yours(
    Do("Nothing, unless the restart is not wanted: then cancel it.", label="Cancel restart"),
    "It restarts on its own at the time scheduled.",
)


# A machine that waits on a restart, or has one scheduled, when it was read.
_waiting = OnEachMachine(
    rule="reboot-pending",
    row=RebootState,
    picked=lambda row: row.pending or bool(row.scheduled),
    severity=lambda _rows: Tone.ATTENTION,
    claim=_claim,
    gist=_waiting,
    evidence=_evidence,
    fixes=_steps,
    remedy=lambda rows: _SCHEDULED if rows[0].scheduled else None,
    until=lambda rows: moment(rows[0].scheduled_at) if rows[0].scheduled else None,
)
# The same, of each edge.
_edge_waiting = replace(_waiting, row=EdgeRebootState)


def _spoken(finding: Finding) -> Finding:
    """``finding`` as the machine's restart stands, where it is one's row (``restart_flow``)."""

    spec = named(RESTART)
    restart = spec.now().get(key) if spec is not None and (key := spec.row_key(finding)) else None
    return restart.speaks(finding) if restart is not None else finding


@projected
def states() -> dict[str, RebootState]:
    """Each machine's restart state by its node. A controller can run on an
    edge of its own, so one machine can hold both readings: the newer says it."""

    machine = machine_nodes()
    found: dict[str, RebootState] = {}
    for row in (RebootState, EdgeRebootState):
        for snapshot in snapshots_of(row.KIND):
            for item in row.rows(snapshot):
                node = placed({}, machine, snapshot.controller_id, item.through).id
                if (held := found.get(node)) is None or item.read_at > held.read_at:
                    found[node] = item
    return found


def _restarts(estate: FindingEstate) -> tuple[Finding, ...]:
    """One finding per machine, from its newer reading, under the
    controller's reading's scope, so its identity holds while the two are
    read in turn; and one of each machine whose restart HQ has yet to see
    it come back from, so a restart is never left unchecked unsaid."""

    newest = states()
    kept = {
        finding.subject: replace(finding, scope=REBOOT_KIND)
        for finding in (*_waiting(estate), *_edge_waiting(estate))
        if (row := newest.get(finding.subject)) is not None and finding.scope == row.KIND
    }
    spec = named(RESTART)
    for restart in spec.now().values() if spec is not None else ():
        if restart.node not in kept and restart.unchecked:
            kept[restart.node] = Finding(
                rule="reboot-pending",
                subject=restart.node,
                scope=REBOOT_KIND,
                claim="Restart flag cleared",
                severity=Tone.ATTENTION,
            )
    return tuple(map(_spoken, kept.values()))


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "reboot-pending",
        "Waiting on a restart",
        Tone.ATTENTION,
        _restarts,
        gathered=True,
        remedy=Plays(Do("Schedule the restart for a quiet hour.", label="Schedule restart")),
        bars={Tone.ATTENTION: "an update waits on a restart to take effect"},
    ),
)
