"""Findings about the systemd units a machine runs for HQ: failed, not
installed or enabled, not started, restarting, or unread; and a unit failed
on a machine no controller reads, as the host health reading names it.

A failed unit stays failed in its journal and nothing else notices. The rules
name no unit, so one added to ``deploy/systemd`` is covered once installed.
"""

import shlex
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from django.utils.text import capfirst, get_text_list

from hq.domains.control_plane.observations.host import UNIT_KIND, SystemdName

from ..action_links import ActionLink
from ..freshness import behind
from ..moments import Span, moment, when
from ..quoted import Quoted
from ..reading_facts import OnEachMachine, ReadingRow, read, stated, unjudged
from ..security import Capability
from ..tone import Tone
from ..topology_model import TopologyNode
from ..ui import agreed, counted, ended
from ..unit_flow import OVERDUE_AFTER, STALLED_RULE, STARTING_TOO_LONG, UNIT_WAY, UnitWay
from . import render_status as render_status_findings
from .health import HostHealth
from .model import (
    Finding,
    FindingEstate,
    FindingRule,
    LookInto,
    cannot_run_commands,
    matter_key,
)
from .steps import ByHand, Do, Fix, Why, on_unit

# ``LoadState`` when systemd holds the unit's configuration, and
# ``UnitFileState`` when the file is there and nothing starts it at boot.
LOADED = "loaded"
NOT_ENABLED = frozenset({"disabled", "masked", "masked-runtime", "invalid", "bad"})
# The unit types that start another unit on their own. A socket is active
# while it listens ("listening") or while its service holds the connection
# ("running"); inactive, nothing answers it.
STARTERS = (".timer", ".path", ".socket")
# The unit types that do their work only while active: each starter, and a
# mount, whose files are not there while it is inactive.
KEPT_ACTIVE = (*STARTERS, ".mount")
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
    # The units it cannot start without, and what HQ's own program last told
    # systemd of it, such as why its run failed.
    requires: tuple[SystemdName, ...] = ()
    status: str = ""

    @classmethod
    def record(cls, record: dict[str, Any], snapshot: Any) -> UnitState:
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
    def rests(self) -> bool:
        """Whether it was read between runs, so its start and end are one run's."""

        return self.active in ("inactive", "failed")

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
            return "Switched off"
        if self.kept_active and self.active not in ("active", "failed"):
            return "Not started"
        return ""


def unit_state(record: dict[str, Any]) -> UnitState:
    """One `host.unit` record as the rules read it."""

    def said(name: str) -> str:
        return str(record.get(name, "") or "")

    return UnitState(
        unit=SystemdName(said("unit")),
        load=said("load"),
        file_state=said("file_state"),
        active=said("active"),
        sub=said("sub"),
        result=said("result"),
        main_status=said("main_status"),
        started_at=said("started_at"),
        ended_at=said("ended_at"),
        condition=said("condition"),
        condition_at=said("condition_at"),
        last_trigger_at=said("last_trigger_at"),
        next_elapse_at=said("next_elapse_at"),
        activates=SystemdName(said("activates")),
        read_at=said("read_at"),
        title=said("title"),
        restarts=said("restarts"),
        active_at=said("active_at"),
        foreign="yes" if record.get("foreign") else "",
        requires=tuple(SystemdName(name) for name in record.get("requires") or ()),
        status=said("status"),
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
        if any(each.unit == unit and each.failed for each in starts):
            causes.append(matter_key(FAILED, node.id))
        if any(each.absent for each in starts):
            causes.append(matter_key(NOT_INSTALLED, node.id))
    return tuple(causes)


def stopped_reporting(
    estate: FindingEstate,
    seen_at: datetime,
    *,
    rule: str,
    unit: str,
    claim: str,
    explanation: str,
    severity: Tone,
    primary: ActionLink,
    part: str = "",
) -> Finding:
    """The one finding for a worker on HQ's machine, run by ``unit``, that
    stopped reporting: when it was last seen, beneath its unit's own failure,
    and the unit's start. A worker that reported before is installed, so
    starting its unit is what brings it back."""

    # A worker silent while its unit runs is hung, so it is restarted; one
    # whose unit stopped is started.
    runs = any(each.unit == unit and each.active == "active" for _, units in machine_units(estate) for each in units)
    verb = "restart" if runs else "start"
    start = ByHand("Start the worker again", f"sudo systemctl {verb} {shlex.quote(unit)}", Why.NOT_GRANTED)

    return Finding(
        rule=rule,
        subject="",
        part=part,
        read_capabilities=WORKER_READ,
        claim=claim,
        severity=severity,
        explanation=explanation,
        evidence=(("Last seen", when(seen_at)),),
        fixes=on_unit(f"infrastructure.resource.{verb}", unit, (start,), intent="Start the worker"),
        primary=primary,
        follows=unit_causes(estate, unit),
        look_into=LookInto(machine=unit_machine(estate, unit), service_unit=unit),
    )


def _ended(unit: UnitState) -> str:
    """How the last run ended, in systemd's words."""

    result = unit.result or "unknown"
    return f"{result}, status {unit.main_status}" if unit.main_status else result


def _failed_when(machine: str, unit: UnitState) -> str:
    return when(unit.ended_at) if unit.ended_at else f"before {machine} last started"


def _not_run_since(machine: str, failed: tuple[UnitState, ...]) -> str:
    """Since when failed units have not run: the one's failure, or the last of several."""

    last = max(failed, key=lambda unit: moment(unit.ended_at) or datetime.min.replace(tzinfo=UTC))
    if len(failed) == 1:
        return ended(f"It has not run since it failed {_failed_when(machine, last)}")
    return ended(f"None has run since the last of them failed {_failed_when(machine, last)}")


def _failed(estate: FindingEstate) -> tuple[Finding, ...]:
    """A unit systemd holds as failed.

    A renderer whose own status says its run failed is ``render-failing``'s to
    say, with the class of the failure; the unit is left out here so one
    failure is one finding.
    """

    found = []
    said = render_status_findings.failed_units(estate)
    for node, units in machine_units(estate):
        failed = tuple(unit for unit in units if unit.failed and unit.unit not in said.get(node.id, ()))
        if not failed:
            continue
        # A unit a timer, path or socket starts runs again on its own; one nothing
        # starts again stays down until someone does.
        scheduled = {unit.activates for unit in units if unit.starter}
        found.append(
            Finding(
                rule=FAILED,
                subject=node.id,
                scope=UNIT_KIND,
                claim=f"{failed[0].named} failed"
                if len(failed) == 1
                else f"{counted(len(failed), 'HQ unit', 'HQ units')} failed",
                severity=Tone.ATTENTION if all(unit.unit in scheduled for unit in failed) else Tone.SERIOUS,
                # What HQ's own program said as the run failed, where one unit
                # failed and said it; each one's, beside it, where several did.
                explanation=(
                    _why(failed[0]) if len(failed) == 1 and failed[0].status else _not_run_since(node.label, failed)
                ),
                evidence=tuple(
                    item
                    for unit in failed
                    for item in (
                        ("Job", unit.unit.said),
                        ("How it ended", _ended(unit)),
                        *((("Why", _why(unit)),) if unit.status and len(failed) > 1 else ()),
                        ("Failed", _failed_when(node.label, unit)),
                    )
                ),
                fixes=tuple(
                    step
                    for unit in failed
                    for step in on_unit(
                        "infrastructure.resource.start",
                        unit.unit,
                        ByHand.on(
                            node.label,
                            f"Start {unit.named} again",
                            f"systemctl start {shlex.quote(unit.unit)}",
                            Why.NOT_GRANTED,
                        ),
                    )
                ),
                look_into=LookInto(service_unit=failed[0].unit if len(failed) == 1 else ""),
                no_help_reason=cannot_run_commands(node.label),
                # A job cannot start without a unit it requires, so its failure
                # follows from that unit not being set up.
                follows=(matter_key(NOT_INSTALLED, node.id),) if _requires_absent(failed, units) else (),
            )
        )
    return tuple(found)


# A unit systemd holds as failed on a machine as a run of the host health
# playbook read it: names alone, so whether something starts it again is not known.
_failed_by_name = OnEachMachine(
    rule=FAILED,
    row=HostHealth,
    picked=lambda row: bool(row.failed),
    severity=lambda _rows: Tone.SERIOUS,
    claim=lambda rows: (
        f"{rows[0].failed[0].said} failed"
        if len(rows[0].failed) == 1
        else f"{counted(len(rows[0].failed), 'unit')} failed"
    ),
    explanation=lambda rows: ended(
        f"{agreed(len(rows[0].failed), 'It was', 'They were')} still failed when the host health run read "
        f"{agreed(len(rows[0].failed), 'it', 'them')} {when(rows[0].read_at)}"
    ),
    evidence=lambda row: tuple(("Job", unit.said) for unit in row.failed),
    fixes=lambda node, row: tuple(
        step
        for unit in row.failed
        for step in ByHand.on(
            node.label, f"Start {unit.said} again", f"systemctl restart {shlex.quote(unit)}", Why.NOT_GRANTED
        )
    ),
)


def _any_failed(estate: FindingEstate) -> tuple[Finding, ...]:
    """A failed unit, from the controller's unit reading where it reads the
    machine, else from the host health reading's names."""

    read_units = {found.node.id for found in read(estate, UnitState)}
    return (*_failed(estate), *(each for each in _failed_by_name(estate) if each.subject not in read_units))


def _why(unit: UnitState) -> Quoted:
    """Why the unit's last run failed, as HQ's own program told systemd."""

    return Quoted(ended(capfirst(unit.status)))


def _requires_absent(failed: tuple[UnitState, ...], units: tuple[UnitState, ...]) -> bool:
    """Whether a failed unit requires one of ``units`` that is not set up."""

    absent = {unit.unit for unit in units if unit.absent and not unit.foreign}
    return any(name in absent for unit in failed for name in unit.requires)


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
SETUP = {
    "Not installed": Setup(
        "Installing HQ's release sets {it} up.", "Install HQ's release", lambda _unit: f"{HQ_HOST} install", ()
    ),
    "Switched off": Setup(
        "Turning {it} on sets {it} up.",
        "Turn on {unit}",
        lambda unit: f"systemctl enable --now {shlex.quote(unit.unit)}",
        ("infrastructure.resource.enable", "infrastructure.resource.start"),
    ),
    "Not started": Setup(
        "Starting {it} sets {it} up.",
        "Start {unit}",
        lambda unit: f"systemctl start {shlex.quote(unit.unit)}",
        ("infrastructure.resource.start",),
    ),
}


def _set_up(node: TopologyNode, absent: tuple[UnitState, ...]) -> tuple[str, tuple[Fix, ...]]:
    """What sets ``absent`` up on ``node``: a sentence per state and each
    distinct step once, both from ``SETUP``. A verb HQ asks of the unit is a
    press, its command shown by hand beside the first."""

    states = {unit.absent: [each for each in absent if each.absent == unit.absent] for unit in absent}
    sentence = " ".join(
        SETUP[state].sentence.format(it=agreed(len(units), "it", "them")) for state, units in states.items()
    )
    steps: dict[str, tuple[Fix, ...]] = {}
    for unit in absent:
        setup = SETUP[unit.absent]
        command = setup.command(unit)
        if command in steps:
            continue
        by_hand = ByHand.on(node.label, setup.label.format(unit=unit.named), command, Why.NOT_GRANTED)
        verbs = setup.verbs or ("",)
        steps[command] = tuple(
            fix
            for index, verb in enumerate(verbs)
            for fix in (on_unit(verb, unit.unit, by_hand if index == 0 else ()) if verb else by_hand)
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
        sentence, steps = _set_up(node, absent)
        found.append(
            Finding(
                rule=NOT_INSTALLED,
                subject=node.id,
                scope=UNIT_KIND,
                claim=f"{absent[0].named} is not set up"
                if len(absent) == 1
                else f"{counted(len(absent), 'HQ unit', 'HQ units')} are not set up",
                severity=Tone.SERIOUS,
                explanation=sentence,
                evidence=tuple(item for unit in absent for item in (("Job", unit.unit.said), ("State", unit.absent))),
                fixes=steps,
                no_help_reason=cannot_run_commands(node.label),
            )
        )
    return tuple(found)


def _stall(way: UnitWay) -> str:
    """Why an active timer is not starting its unit, as its way says it
    (``unit_flow``): the step it stands failed at, or "". A unit that failed
    says nothing here, since its failure is ``unit-failed``'s."""

    lines = UNIT_WAY.lines(UNIT_WAY.of(way))
    return lines.explanation if lines is not None and lines.failed and lines.finds == STALLED_RULE else ""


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
            (timer, why)
            for timer in units
            if timer.unit.endswith(".timer")
            and timer.active == "active"
            and (why := _stall(UnitWay(timer, by_name.get(timer.activates))))
        )
        if not stalled:
            continue
        timers = tuple(timer for timer, _why in stalled)
        found.append(_stalled_finding(node, stalled, timers))
    return tuple(found)


def _stalled_finding(
    node: TopologyNode,
    stalled: tuple[tuple[UnitState, str], ...],
    timers: tuple[UnitState, ...],
) -> Finding:
    return Finding(
        rule=STALLED_RULE,
        subject=node.id,
        scope=UNIT_KIND,
        claim=f"{timers[0].named} is not starting its job"
        if len(timers) == 1
        else f"{counted(len(timers), 'timer')} are not starting their jobs",
        severity=Tone.SERIOUS,
        # Why one is stalled, said as its reason; each one's, beside it, where several are.
        explanation=ended(stalled[0][1]) if len(stalled) == 1 else "None of their jobs is running on schedule.",
        evidence=tuple(
            item
            for timer, why in stalled
            for item in (
                ("Timer", timer.unit.said),
                *((("Why", why),) if len(stalled) > 1 else ()),
                ("Last ran", when(timer.last_trigger_at)),
            )
        ),
        no_help_reason=cannot_run_commands(node.label),
        # The job a timer starts, whose state and log say why it is not running.
        look_into=LookInto(service_unit=timers[0].activates if len(timers) == 1 else ""),
    )


# A service systemd keeps restarting on its own that does not stay up.
# systemd restarts a service with ``Restart=`` set for as long as its start
# limit allows, and a service slower to fail than that limit is restarted
# forever: it never reads as failed. The reading holds every such service on
# the machine, HQ's or not, so a loop in a unit nothing else watches is seen.
_restarting = OnEachMachine(
    rule="unit-restarting",
    row=UnitState,
    picked=lambda unit: bool(unit.unit) and unit.looping,
    look_into=lambda unit: LookInto(service_unit=unit.unit),
    severity=lambda _looping: Tone.SERIOUS,
    claim=lambda looping: (
        f"{looping[0].named} keeps restarting"
        if len(looping) == 1
        else f"{counted(len(looping), 'service keeps', 'services keep')} restarting"
    ),
    explanation=lambda looping: (
        _why(looping[0])
        if len(looping) == 1 and looping[0].status
        else agreed(
            len(looping), "It stops again each time systemd starts it.", "Each stops again when systemd starts it."
        )
    ),
    evidence=lambda unit: (
        ("Service", unit.unit.said),
        ("Restarted", f"{counted(int(unit.restarts), 'time')} since it was last started"),
        ("How it last ended", _ended(unit)),
    ),
    fixes=lambda node, unit: on_unit(
        "infrastructure.resource.reset_failed",
        unit.unit,
        ByHand.on(
            node.label,
            "Once it is fixed, clear its restart count",
            f"systemctl reset-failed {shlex.quote(unit.unit)}",
            Why.NOT_GRANTED,
        ),
    ),
)


def _unread(estate: FindingEstate) -> tuple[Finding, ...]:
    """A machine whose unit state could not be read, or was read too long ago
    to say how its units stand now.

    HQ cannot say whether its units run, which is not the same as saying
    they do.
    """

    found = [aged.finding("unit-state-unread", UNIT_KIND, CANNOT_CHECK) for aged in unjudged(estate, UnitState)]
    for node, rows in stated(estate, UnitState):
        reasons = tuple(dict.fromkeys(row.reason for row in rows if row.reason))
        if not reasons:
            continue
        found.append(
            Finding(
                rule="unit-state-unread",
                subject=node.id,
                scope=UNIT_KIND,
                claim=CANNOT_CHECK,
                severity=Tone.ATTENTION,
                explanation=ended(
                    capfirst(
                        get_text_list(
                            [UNREAD_REASONS.get(reason, "they could not be read") for reason in reasons], "and"
                        )
                    )
                ),
                no_help_reason=cannot_run_commands(node.label),
            )
        )
    return tuple(found)


CANNOT_CHECK = "HQ cannot check its units"


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        FAILED,
        "Unit failed",
        Tone.SERIOUS,
        _any_failed,
        gathered=True,
        # A failed unit's record reports the same failure (its ``failure``),
        # which this says with why and how to start it again.
        subsumes=("reporting-a-fault",),
        operator_action=Do(
            "Read the job's log on the machine, fix what it names, then start it again.", label="Read the job's log"
        ),
        no_help_reason=cannot_run_commands(),
        bars={
            Tone.SERIOUS: "a job failed that nothing is known to start again on its own",
            Tone.ATTENTION: "a scheduled job failed, which its timer runs again",
        },
    ),
    FindingRule(
        NOT_INSTALLED,
        "HQ unit not set up",
        Tone.SERIOUS,
        _absent,
        gathered=True,
        operator_action=Do(
            "Install HQ's release on the machine, or start the job there.", label="Install HQ's release there"
        ),
        no_help_reason=cannot_run_commands(),
        bars={Tone.SERIOUS: "a job HQ needs is not installed or not turned on"},
    ),
    FindingRule(
        STALLED_RULE,
        "Scheduled job not running",
        Tone.SERIOUS,
        _stalled,
        gathered=True,
        operator_action=Do(
            "Read the job's log on the machine, then start the job.", label="Read the job's log, then start it"
        ),
        no_help_reason=cannot_run_commands(),
        bars={
            Tone.SERIOUS: (
                f"a timer is {Span(OVERDUE_AFTER)} overdue, or its job has been starting for {Span(STARTING_TOO_LONG)}"
            )
        },
        clears=f"the timer runs within {Span(OVERDUE_AFTER)} of when it is due",
    ),
    FindingRule(
        "unit-restarting",
        "Service keeps restarting",
        Tone.SERIOUS,
        _restarting,
        gathered=True,
        operator_action=Do(
            "Read the service's log on the machine, fix what it names, then clear its restart count.",
            label="Read the service's log",
        ),
        no_help_reason=cannot_run_commands(),
        bars={
            Tone.SERIOUS: (f"a service restarted {RESTARTING_FROM} times without staying up for {Span(SETTLED_AFTER)}")
        },
        clears=f"the service stays up for {Span(SETTLED_AFTER)}, or its restart count is cleared",
    ),
    FindingRule(
        "unit-state-unread",
        "HQ units not checked",
        Tone.ATTENTION,
        _unread,
        gathered=True,
        operator_action=Do(
            "Check that systemd answers on the controller's machine. If it does and this stays, deploy HQ.",
            label="Check that systemd answers",
        ),
        no_help_reason=cannot_run_commands(),
        bars={Tone.ATTENTION: "HQ cannot read whether its units run"},
    ),
)
