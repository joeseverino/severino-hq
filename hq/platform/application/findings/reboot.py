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
from ..reading_facts import OnEachMachine, ReadingRow
from ..tone import Tone
from ..topology_model import TopologyNode
from ..ui import counted, ended
from .model import Finding, FindingEstate, FindingRule
from .steps import ByHand, Do, Plays, Why, Yours
lazy from ..sequences import named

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


def _restarts(estate: FindingEstate) -> tuple[Finding, ...]:
    """One finding per machine. A controller can run on an edge of its own,
    so one machine can hold both readings: what it says comes from the newer,
    under the controller's reading's scope, so its identity holds while the
    two are read in turn."""

    kept: dict[str, Finding] = {}
    for finding in (*_waiting(estate), *_edge_waiting(estate)):
        held = kept.get(finding.subject)
        if held is None:
            kept[finding.subject] = finding
            continue
        at, held_at = finding.observed_at, held.observed_at
        newer = finding if at is not None and (held_at is None or at > held_at) else held
        kept[finding.subject] = replace(newer, scope=REBOOT_KIND)
    return tuple(_spoken(finding) for finding in kept.values())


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
