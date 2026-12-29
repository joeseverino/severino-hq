"""Findings about the systemd units a machine runs for HQ: failed, not
installed or enabled, not started, restarting, or unread; and a unit failed
on a machine no controller reads, as the host health reading names it.

A failed unit stays failed in its journal and nothing else notices. The rules
name no unit, so one added to ``deploy/systemd`` is covered once installed.
"""

import shlex
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.utils.text import get_text_list

from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.host import (
    CONTROLLER_UNIT,
    KEPT_ACTIVE,
    PROVIDER as HOST,
    RENDER_STATUS_KIND,
    SECRETS_UNIT,
    STARTERS,
    UNIT_KIND,
    HostUnitRecord,
    SystemdName,
)

from ..action_links import READ_NOW_CAPABILITY, ActionLink, Press
from ..connections.credential_sight import standing
from ..display_words import Code
from ..facts import snapshots_of
from ..figured import Figure
from ..freshness import behind, last_read
from ..labels import capfirst, dotted, prose, say
from ..moments import Span, moment, when
from ..quoted import Quoted
from ..reading_facts import OnEachMachine, ReadingRow, placed, read, stated, unjudged, vault_nodes
from ..security import Capability
from ..tone import Phrase, Tone
from ..topology_model import TopologyNode, TopologyRecord
from ..ui import agreed, counted, ended
from ..unit_flow import OVERDUE_AFTER, STALLED_RULE, STARTING_TOO_LONG, UNIT_WAY, UnitWay
from . import render_status as render_status_findings
from .health import HostHealth
from .model import (
    Finding,
    FindingEstate,
    FindingRule,
    Follows,
    Level,
    LookInto,
    matter_key,
)
from .steps import Advice, ByHand, Do, Fix, Why, Yours, on_unit, unit_key

# ``LoadState`` when systemd holds the unit's configuration, and
# ``UnitFileState`` when the file is there and nothing starts it at boot.
LOADED = "loaded"
NOT_ENABLED = frozenset({"disabled", "masked", "masked-runtime", "invalid", "bad"})
# How often systemd must have restarted a service on its own for HQ to call it
# a loop. HQ's own services have no start limit
# (``severino-hq-.service.d/10-start-limit.conf``), so systemd never ends a
# loop of theirs; another service restarting faster than systemd's default
# StartLimitBurst of 5 allows is stopped and failed, ``unit-failed``'s to say.
# A start or ``systemctl reset-failed`` sets the count back to zero.
RESTARTING_FROM = 10
# How long a restarted service must have been active, when it was read, to
# have settled: longer than a loop's RestartSec and one run before it stops.
SETTLED_AFTER = timedelta(minutes=10)

# The host's own program, as a unit runs it.
HQ_HOST = "/usr/local/lib/severino-hq/deploy/bin/hq-host"

FAILED = "unit-failed"
NOT_INSTALLED = "unit-not-installed"

# Why the reading holds no state for a machine, as its item says it.
UNREAD_REASONS = {
    "unread": "HQ could not read them",
    "refused": "their answer could not be understood",
}


_UNNAMED = SystemdName()


@dataclass(frozen=True, slots=True)
class UnitState(ReadingRow):
    """One unit as its record says it: words and instants."""

    KIND = UNIT_KIND

    unit: SystemdName = _UNNAMED
    load: str = ""
    file_state: str = ""
    active: str = ""
    sub: str = ""
    result: str = ""
    main_status: str = ""
    started_at: str = ""
    ended_at: str = ""
    condition: str = ""
    condition_at: str = ""
    last_trigger_at: str = ""
    next_elapse_at: str = ""
    activates: SystemdName = _UNNAMED
    read_at: str = ""
    # What the unit is, in its unit file's words; "" when systemd gave none.
    title: str = ""
    # How often systemd restarted it on its own, "" for none, and when it
    # last became active.
    restarts: str = ""
    active_at: str = ""
    # "yes" for a service HQ does not ship, read because systemd restarted it
    # or holds it as failed.
    foreign: str = ""
    # The units it cannot start without, and what the program of a unit HQ
    # ships or the operator wrote last told systemd, such as why its run failed.
    requires: tuple[SystemdName, ...] = ()
    status: str = ""

    @classmethod
    def record(cls, record: HostUnitRecord, snapshot: Any) -> UnitState:
        return unit_state(record)

    @property
    def label(self) -> str:
        """The unit as a person reads it: its title, else its name."""

        return self.title or self.unit.said

    @property
    def named(self) -> str:
        """The unit in a sentence: its title quoted, since a unit file's title
        reads as a phrase of its own, else its name."""

        return f"“{self.title}”" if self.title else self.unit.said

    @property
    def failed(self) -> bool:
        return self.active == "failed"

    @property
    def failed_here(self) -> bool:
        """Whether it failed and is still a unit the machine has: one whose
        file is gone is only systemd's memory of a run, with nothing to start."""

        return self.failed and self.installed

    @property
    def rests(self) -> bool:
        """Whether it was read between runs, so its start and end are one run's."""

        return self.active in ("inactive", "failed")

    @property
    def reads_itself(self) -> bool:
        """Whether it is the controller seen under way: its own run takes the
        reading, so it always is, and what stands is its last run to end."""

        return self.unit == CONTROLLER_UNIT and self.active in ("activating", "active") and bool(self.ended_at)

    @property
    def skipped(self) -> bool:
        """Whether systemd last skipped its start for a condition it needs. It
        answers "no" for a unit it has not started since boot too, with no time."""

        return self.condition == "no" and bool(self.condition_at)

    @property
    def unrun(self) -> bool:
        """Whether it has not run since its machine started, whose systemd
        calls the result of no run a success."""

        return self.active == "inactive" and not (self.skipped or self.started_at or self.ended_at)

    @property
    def installed(self) -> bool:
        return self.load == LOADED

    @property
    def starter(self) -> bool:
        return self.unit.endswith(STARTERS)

    @property
    def kept_active(self) -> bool:
        return self.unit.endswith(KEPT_ACTIVE)

    @property
    def looping(self) -> bool:
        """Whether systemd keeps restarting the service and it has not stayed up.

        A failed one is ``unit-failed``'s, so one failure is one finding."""

        if int(self.restarts or 0) < RESTARTING_FROM or self.failed:
            return False
        if self.active == "active":
            return bool(self.active_at) and not behind(moment(self.active_at), moment(self.read_at), SETTLED_AFTER)
        return self.sub == "auto-restart" or self.active == "activating"

    @property
    def absent(self) -> str:
        """Why the unit cannot do its work, or "" when nothing says so."""

        if not self.installed:
            return "Not installed"
        if self.file_state in NOT_ENABLED:
            return "Disabled"
        if self.kept_active and self.active not in ("active", "failed"):
            return "Not started"
        return ""


def unit_state(record: HostUnitRecord) -> UnitState:
    """One `host.unit` record as the rules read it."""

    return UnitState(
        unit=SystemdName(record.unit),
        load=record.load,
        file_state=record.file_state,
        active=record.active,
        sub=record.sub,
        result=record.result,
        main_status=str(record.main_status or ""),
        started_at=record.started_at,
        ended_at=record.ended_at,
        condition=record.condition,
        condition_at=record.condition_at,
        last_trigger_at=record.last_trigger_at,
        next_elapse_at=record.next_elapse_at,
        activates=SystemdName(record.activates),
        read_at=record.read_at,
        title=record.title,
        restarts=str(record.restarts or ""),
        active_at=record.active_at,
        foreign="yes" if record.foreign else "",
        requires=tuple(SystemdName(name) for name in record.requires),
        status=record.status,
    )


def machine_units(estate: FindingEstate) -> Iterator[tuple[TopologyNode, tuple[UnitState, ...]]]:
    """Each machine's units, without the rows that say the reading failed."""

    for node, rows in stated(estate, UnitState):
        units = tuple(row for row in rows if row.unit)
        if units:
            yield node, units


# Who is told a worker on HQ's machine stopped reporting: whoever may read
# HQ. It is about no record or reading, so no subject or scope gates it.
WORKER_READ = (str(Capability.READ),)


def unit_machine(estate: FindingEstate, unit: str) -> str:
    """The machine whose units include ``unit``, by its name; "" where none read does."""

    return next((node.label for node, units in machine_units(estate) if any(each.unit == unit for each in units)), "")


def unit_causes(estate: FindingEstate, unit: str) -> tuple[str, ...]:
    """The findings a worker's silence follows from, on the machine whose
    units include ``unit``, the one that runs it: that unit failed, or it or
    what starts it is not set up."""

    causes = []
    for node, units in machine_units(estate):
        starts = tuple(each for each in units if unit in (each.unit, each.activates))
        if any(each.unit == unit and each.failed_here for each in starts):
            causes.append(matter_key(FAILED, node.id, unit))
        causes.extend(_set_up_key(node.id, each) for each in starts if each.absent and not each.foreign)
    return tuple(causes)


def follows_unit(unit: Callable[[Finding], str]) -> tuple[Follows, ...]:
    """What a worker's silence follows from (``unit_causes``), for a rule each
    of whose findings is about the work ``unit`` names the unit of."""

    def names(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
        return unit_causes(estate, unit(finding))

    return (Follows(FAILED, names), Follows(NOT_INSTALLED, names))


def stopped_reporting(
    estate: FindingEstate,
    seen_at: datetime,
    *,
    unit: str,
    claim: str,
    primary: ActionLink,
    crossed: Level | None = None,
    part: str = "",
) -> Finding:
    """The one finding for a worker on HQ's machine, run by ``unit``, that
    stopped reporting: when it was last seen, and the unit's start. A worker that reported before is installed, so
    starting its unit is what brings it back."""

    # A worker silent while its unit runs is hung, so it is restarted; one
    # whose unit stopped is started.
    runs = any(each.unit == unit and each.active == "active" for _, units in machine_units(estate) for each in units)
    verb = "restart" if runs else "start"

    return Finding(
        part=part,
        read_capabilities=WORKER_READ,
        claim=claim,
        crossed=crossed,
        gist=say(t"Last seen {when(seen_at)}."),
        evidence=(("Last seen", when(seen_at)),),
        steps=on_unit(f"infrastructure.resource.{verb}", unit, None, intent="Start worker"),
        primary=primary,
        look_into=LookInto(machine=unit_machine(estate, unit), service_unit=unit),
    )


def _ended(unit: UnitState) -> str:
    """How the last run ended, in systemd's words."""

    result = unit.result or "unknown"
    return f"{result}, status {unit.main_status}" if unit.main_status else result


def _failed_when(machine: str, unit: UnitState) -> Figure | Phrase:
    return when(unit.ended_at) if unit.ended_at else say(t"before {Code(machine)} last started")


def _not_run_since(machine: str, unit: UnitState) -> str:
    """Since when a failed unit has not run: its failure."""

    return say(t"Ended {Quoted(_ended(unit))}, {_failed_when(machine, unit)}.")


def _starts_again(unit: SystemdName, *, shipped: bool = False) -> bool:
    """Whether starting a failed ``unit`` again is known to be right. A unit of
    its own file is a service or job, which a start runs as its file says. An
    instance of a template names its one run's input (a commit to apply, a
    connection to serve), so starting it again repeats that old run, unless a
    unit HQ ships names it as a service of its own."""

    return not unit.instance or shipped


# Said beside the reset of a failure HQ knows no start for, which hides it.
_READ_RUN = Do("Read the run's log on the machine, then clear its failure.", label="Read run log")


def _kept(estate: FindingEstate, node: TopologyNode, unit: UnitState) -> tuple[Advice, ...]:
    """How to find the file that keeps the credentials refresh from starting
    on a machine that keeps its own: starting it again changes nothing until
    that connection is given again or removed."""

    if unit.unit != SECRETS_UNIT or node.id in vault_nodes(estate):
        return ()
    note = "It names each connection that does not open, and the command that repairs it."
    return (ByHand("Check the connections HQ's machine keeps", "sudo hq-host connect", Why.SUDO, notes=(note,)),)


_STAYS_DOWN = Level(Tone.SERIOUS, "a job failed, and nothing is known to start it again")
_RUNS_AGAIN = Level(
    Tone.ATTENTION, "a scheduled job failed, which its timer runs again, or one run of a template failed"
)


def _failed(estate: FindingEstate) -> tuple[Finding, ...]:
    """A unit systemd holds as failed."""

    found: list[Finding] = []
    for node, units in machine_units(estate):
        failed = tuple(unit for unit in units if unit.failed_here)
        if not failed:
            continue
        # A unit a timer, path or socket starts runs again on its own; one nothing
        # starts again stays down until someone does.
        scheduled = {unit.activates for unit in units if unit.starter}
        # One for each unit, its row titled by it with its own start, so no
        # row offers two starts its words cannot tell apart.
        found.extend(
            Finding(
                subject=node.id,
                part=unit.unit,
                scope=UNIT_KIND,
                claim=f"{unit.named} failed",
                crossed=_RUNS_AGAIN if unit.unit in scheduled or not again else _STAYS_DOWN,
                # What the unit's program said as the run failed, where the reading keeps it.
                gist=_why(unit) if unit.status else _not_run_since(node.label, unit),
                evidence=(
                    ("Job", unit.unit.said),
                    ("Exit status", _ended(unit)),
                    ("Failed", _failed_when(node.label, unit)),
                ),
                steps=(*_kept(estate, node, unit), *on_unit("infrastructure.resource.start", unit.unit, node.label))
                if again
                else (_READ_RUN, *on_unit("infrastructure.resource.reset_failed", unit.unit, node.label)),
                look_into=LookInto(service_unit=unit.unit),
            )
            for unit in sorted(failed, key=lambda each: f"{each.named} failed")
            for again in (_starts_again(unit.unit, shipped=not unit.foreign),)
        )
    return tuple(found)


# A unit systemd holds as failed on a machine as a run of the host health
# playbook read it: names alone, so neither whether something starts it again
# nor when it failed is known, only that the run found it failed.
_failed_by_name = OnEachMachine(
    row=HostHealth,
    picked=lambda row: bool(row.failed),
    crossed=lambda rows: _STAYS_DOWN if any(map(_starts_again, rows[0].failed)) else _RUNS_AGAIN,
    claim=lambda rows: (
        f"{rows[0].failed[0].said} failed"
        if len(rows[0].failed) == 1
        else f"{counted(len(rows[0].failed), 'unit')} failed"
    ),
    gist=lambda rows: ended(last_read(rows[0].read_at)) if rows[0].read_at else "",
    evidence=lambda row: tuple(("Job", unit.said) for unit in row.failed),
    fixes=lambda node, row: tuple(step for unit in row.failed for step in _by_hand(node.label, unit)),
)


def _by_hand(machine: str, unit: SystemdName) -> tuple[Advice, ...]:
    """A failed unit of a machine whose units HQ only reads the names of, started again or its failure cleared."""

    if _starts_again(unit):
        return ByHand.on(machine, "Restart", f"systemctl restart {shlex.quote(unit)}", Why.NOT_GRANTED)
    clear = ByHand.on(machine, "Clear failure", f"systemctl reset-failed {shlex.quote(unit)}", Why.NOT_GRANTED)
    return (_READ_RUN, *clear)


def _any_failed(estate: FindingEstate) -> tuple[Finding, ...]:
    """A failed unit, from the controller's unit reading where it reads the
    machine, else from the host health reading's names."""

    read_units = {found.node.id for found in read(estate, UnitState)}
    return (*_failed(estate), *(each for each in _failed_by_name(estate) if each.subject not in read_units))


def _why(unit: UnitState) -> Quoted:
    """Why the unit's last run failed, as its program told systemd."""

    return Quoted(ended(capfirst(unit.status)))


def unit_failure(estate: FindingEstate, record: TopologyRecord) -> Finding | None:
    """The finding that says the unit ``record`` declares failed, with why and
    how to start it again; None for any other record."""

    if record.kind_key != UNIT_KIND:
        return None
    return next((each for each in _any_failed(estate) if each.part and unit_key(each.part) == record.label), None)


def _set_up_first(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The findings that each unit a failed one requires and its machine holds
    as not set up are, by their keys: a job cannot start without them."""

    units = next((units for node, units in machine_units(estate) if node.id == finding.subject), ())
    absent = {unit.unit: unit for unit in units if unit.absent and not unit.foreign}
    requires = (name for unit in units if unit.unit == finding.part for name in unit.requires)
    return tuple(dict.fromkeys(_set_up_key(finding.subject, absent[name]) for name in requires if name in absent))


def _set_up_key(node: str, unit: UnitState) -> str:
    """The finding that says ``unit`` on ``node`` is not set up: the
    machine's own where installing HQ's release sets it up, since that one
    step sets up every unit it ships, else the unit's."""

    return matter_key(NOT_INSTALLED, node, "" if unit.absent == INSTALLED_BY_RELEASE else unit.unit)


@dataclass(frozen=True, slots=True)
class Setup:
    """How a shipped unit in one of ``UnitState.absent``'s states is set up:
    the act its item's sentence names and the command its step runs, so the
    two never name different remedies."""

    sentence: str
    label: str
    command: Callable[[UnitState], str]
    # The verbs HQ asks of the unit that do what the command does, in order;
    # none where only a person can.
    verbs: tuple[str, ...]


# Installing the release installs, enables and starts every unit it ships
# (``hq-host install``); a unit it installed that is off or idle needs only
# turning on or starting, each a verb HQ asks of its own units.
INSTALLED_BY_RELEASE = "Not installed"

SETUP = {
    INSTALLED_BY_RELEASE: Setup(
        "Installing HQ's release sets {it} up.", "Install HQ's release", lambda _unit: f"{HQ_HOST} install", ()
    ),
    "Disabled": Setup(
        "Enabling {it} sets {it} up.",
        "Enable",
        lambda unit: f"systemctl enable --now {shlex.quote(unit.unit)}",
        ("infrastructure.resource.enable", "infrastructure.resource.start"),
    ),
    "Not started": Setup(
        "Starting {it} sets {it} up.",
        "Start",
        lambda unit: f"systemctl start {shlex.quote(unit.unit)}",
        ("infrastructure.resource.start",),
    ),
}


def _set_up(node: TopologyNode, absent: tuple[UnitState, ...]) -> tuple[str, tuple[Fix, ...]]:
    """What sets ``absent`` up on ``node``: a sentence per state and each
    distinct step once, both from ``SETUP``. A verb HQ asks of the unit is a
    press, its command shown by hand beside the first."""

    states = {unit.absent: [each for each in absent if each.absent == unit.absent] for unit in absent}
    sentence = prose(
        *(SETUP[state].sentence.format(it=agreed(len(units), "it", "them")) for state, units in states.items())
    )
    steps: dict[str, tuple[Fix, ...]] = {}
    for unit in absent:
        setup = SETUP[unit.absent]
        command = setup.command(unit)
        if command in steps:
            continue
        if not setup.verbs:
            steps[command] = ByHand.on(node.label, setup.label, command, Why.NOT_GRANTED)
            continue
        first, *rest = setup.verbs
        key = unit_key(unit.unit)
        steps[command] = (
            *on_unit(first, unit.unit, node.label, command=command, intent=setup.label),
            *(Press(verb, key) for verb in rest if key),
        )
    return sentence, tuple(fix for fixes in steps.values() for fix in fixes)


def _absent(estate: FindingEstate) -> tuple[Finding, ...]:
    """A shipped unit the machine does not have, has disabled, or has not
    started: a timer, path or socket that is not active starts nothing, and a
    mount that is not active holds nothing."""

    found = []
    for node, units in machine_units(estate):
        # A service another package installs is read only for its restarts
        # and failures; deploying HQ sets up none of it.
        absent = tuple(unit for unit in units if unit.absent and not unit.foreign)
        if not absent:
            continue
        # Installing HQ's release sets up every unit it ships, so those it
        # would install are the machine's one finding; each unit that only
        # needs turning on or starting is its own, titled by it with its own
        # press, so no row offers two its words cannot tell apart.
        installed = tuple(unit for unit in absent if unit.absent == INSTALLED_BY_RELEASE)
        groups = [(installed, "")] if installed else []
        groups += [((unit,), unit.unit) for unit in absent if unit.absent != INSTALLED_BY_RELEASE]
        mine = []
        for group, part in groups:
            sentence, steps = _set_up(node, group)
            mine.append(
                Finding(
                    subject=node.id,
                    part=part,
                    scope=UNIT_KIND,
                    claim=f"{group[0].named} is not set up"
                    if len(group) == 1
                    else f"{counted(len(group), 'HQ unit', 'HQ units')} are not set up",
                    gist=sentence,
                    evidence=tuple(
                        item for unit in group for item in (("Job", unit.unit.said), ("Status", unit.absent))
                    ),
                    steps=steps,
                )
            )
        found.extend(sorted(mine, key=lambda finding: str(finding.claim)))
    return tuple(found)


def _stall(way: UnitWay) -> str:
    """Why an active timer is not starting its unit, as its way says it
    (``unit_flow``): the step it stands failed at, or "". A unit that failed
    says nothing here, since its failure is ``unit-failed``'s."""

    lines = UNIT_WAY.lines(UNIT_WAY.of(way))
    return lines.explanation if lines is not None and lines.failed and lines.finds == STALLED_RULE else ""


_READ_JOB = Do("Read the job's log on the machine, then fix what stops it.", label="Read job log")


def _start_job(way: UnitWay, machine: str) -> tuple[Advice, ...]:
    """The start of the job a stalled timer left idle, beside its rule's
    words; nothing where a start would do nothing: the job is still starting,
    or a condition it needs was not met."""

    job = way.started
    if job is None or job.active != "inactive" or (job.condition == "no" and job.condition_at):
        return ()
    return (_READ_JOB, *on_unit("infrastructure.resource.start", job.unit, machine))


def _stalled(estate: FindingEstate) -> tuple[Finding, ...]:
    """A timer that is active and whose unit is still not being run.

    systemd reports none of these as a failure: a timer with nothing left
    scheduled, one behind its own next elapse, a start skipped because the
    unit's condition does not hold, and a run that never ends, which keeps the
    timer from firing again. A timer that is not active is
    ``unit-not-installed``'s to say, and a unit that failed is ``unit-failed``'s.
    """

    found = []
    for node, units in machine_units(estate):
        by_name = {unit.unit: unit for unit in units}
        stalled = tuple(
            (way, why)
            for timer in units
            if timer.unit.endswith(".timer")
            and timer.active == "active"
            and (why := _stall(way := UnitWay(timer, by_name.get(timer.activates))))
        )
        if stalled:
            found.append(_stalled_finding(node, stalled))
    return tuple(found)


def _stalled_finding(node: TopologyNode, stalled: tuple[tuple[UnitWay, str], ...]) -> Finding:
    timers = tuple(way.unit for way, _why in stalled)
    return Finding(
        subject=node.id,
        scope=UNIT_KIND,
        claim=f"{timers[0].named} is not starting its job"
        if len(timers) == 1
        else f"{counted(len(timers), 'timer')} are not starting their jobs",
        # Why one is stalled, said as its reason; each one's, beside it, where several are.
        gist=ended(stalled[0][1]) if len(stalled) == 1 else "",
        evidence=tuple(
            item
            for (way, why), timer in zip(stalled, timers, strict=True)
            for item in (
                ("Timer", timer.unit.said),
                *((("Reason", why),) if len(stalled) > 1 else ()),
                ("Last ran", when(timer.last_trigger_at)),
            )
        ),
        # The job a timer starts, whose state and log say why it is not running.
        look_into=LookInto(service_unit=timers[0].activates if len(timers) == 1 else ""),
        # Several jobs' starts would say the same words on the one row.
        steps=_start_job(stalled[0][0], node.label) if len(stalled) == 1 else (),
    )


# A service systemd keeps restarting on its own that does not stay up.
# systemd restarts a service with ``Restart=`` set for as long as its start
# limit allows, and a service slower to fail than that limit is restarted
# forever: it never reads as failed. The reading holds every such service on
# the machine, HQ's or not, so a loop in a unit nothing else watches is seen.
_restarting = OnEachMachine(
    row=UnitState,
    picked=lambda unit: bool(unit.unit) and unit.looping,
    look_into=lambda unit: LookInto(service_unit=unit.unit),
    claim=lambda looping: (
        f"{looping[0].named} keeps restarting"
        if len(looping) == 1
        else f"{counted(len(looping), 'service keeps', 'services keep')} restarting"
    ),
    gist=lambda looping: (
        _why(looping[0])
        if len(looping) == 1 and looping[0].status
        else ended(f"Restarted {counted(int(looping[0].restarts), 'time')} since it last started")
        if len(looping) == 1
        else ""
    ),
    evidence=lambda unit: (
        ("Service", unit.unit.said),
        ("Restarted", f"{counted(int(unit.restarts), 'time')} since it was last started"),
        ("Last exit status", _ended(unit)),
    ),
    fixes=lambda node, unit: on_unit(
        "infrastructure.resource.reset_failed", unit.unit, node.label, intent="Clear restart count"
    ),
)


def _lapsed(estate: FindingEstate) -> Iterator[Finding]:
    """Each other reading of the controller's own machine that failed until
    its last answer was out of date."""

    nodes = {node.id: node for node in estate.nodes()}
    for kind, spec in OBSERVATIONS.items():
        if spec.provider != HOST or kind in (UNIT_KIND, RENDER_STATUS_KIND):
            continue
        for snapshot in snapshots_of(kind):
            if (reading := standing(kind, snapshot)).lapsed:
                yield Finding(
                    subject=placed(nodes, snapshot.controller_id).id,
                    scope=kind,
                    claim=f"{spec.label} could not be read",
                    gist=ended(dotted(snapshot.error, reading.age.last_read)),
                    steps=(Press(READ_NOW_CAPABILITY),),
                    remedy=Yours(Do("Fix what the error says on the controller's machine.", label="Fix reading")),
                )


def _unread(estate: FindingEstate) -> tuple[Finding, ...]:
    """A machine whose unit state could not be read, or was read too long ago
    to say how its units stand now, or any other reading of it (``_lapsed``).

    HQ cannot say whether its units run, which is not the same as saying
    they do.
    """

    found = [aged.finding(UNIT_KIND) for aged in unjudged(estate, UnitState)]
    for node, rows in stated(estate, UnitState):
        reasons = tuple(dict.fromkeys(row.reason for row in rows if row.reason))
        if not reasons:
            continue
        found.append(
            Finding(
                subject=node.id,
                scope=UNIT_KIND,
                gist=ended(
                    capfirst(
                        get_text_list(
                            [UNREAD_REASONS.get(reason, "they could not be read") for reason in reasons], "and"
                        )
                    )
                ),
            )
        )
    return (*found, *_lapsed(estate))


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        FAILED,
        "Unit failed",
        (_STAYS_DOWN, _RUNS_AGAIN),
        _any_failed,
        gathered=True,
        reads=UNIT_KIND,
        follows=(
            Follows(NOT_INSTALLED, _set_up_first),
            # The renderer's own status says the same failure with its class.
            Follows(render_status_findings.FAILING, render_status_findings.failed_as, quiet=True),
        ),
        remedy=Yours(
            Do(
                "Read the job's log on the machine, fix the error it reports, then start it again.",
                label="Read job log",
            )
        ),
    ),
    FindingRule(
        NOT_INSTALLED,
        "HQ unit not set up",
        (Level(Tone.SERIOUS, "a job HQ needs is not installed or not enabled"),),
        _absent,
        gathered=True,
        reads=UNIT_KIND,
        remedy=Yours(Do("Install HQ's release on the machine, or start the job there.", label="Install HQ")),
    ),
    FindingRule(
        STALLED_RULE,
        "Scheduled job not running",
        (
            Level(
                Tone.SERIOUS,
                f"a timer is {Span(OVERDUE_AFTER)} overdue, or its job has been starting for {Span(STARTING_TOO_LONG)}",
            ),
        ),
        _stalled,
        gathered=True,
        reads=UNIT_KIND,
        remedy=Yours(_READ_JOB),
        clears=f"the timer runs within {Span(OVERDUE_AFTER)} of when it is due",
    ),
    FindingRule(
        "unit-restarting",
        "Service keeps restarting",
        (
            Level(
                Tone.SERIOUS,
                f"a service restarted {RESTARTING_FROM} times without staying up for {Span(SETTLED_AFTER)}",
            ),
        ),
        _restarting,
        gathered=True,
        reads=UNIT_KIND,
        remedy=Yours(
            Do(
                "Read the service's log on the machine, fix the error it reports, then clear its restart count.",
                label="Read service log",
            )
        ),
        clears=f"the service stays up for {Span(SETTLED_AFTER)}, or its restart count is cleared",
    ),
    FindingRule(
        "unit-state-unread",
        "HQ's machine not checked",
        (Level(Tone.ATTENTION, "HQ cannot read whether its units run, or another reading of its machine"),),
        _unread,
        gathered=True,
        claim="HQ cannot check its units",
        remedy=Yours(
            Do(
                "Check that systemd answers on the controller's machine. If it does and HQ still cannot read its units, deploy HQ.",
                label="Check systemd",
            )
        ),
    ),
)
