"""A machine's restart for an update that waits on one, declared as a
sequence (``sequences.SequenceSpec``): HQ's check that nothing blocks it,
the person's schedule, the time logind holds, the machine back, and HQ's
check of how it came back. One waiting period is one restart, keyed by the
machine's node and when its flag was written (``since``); only the
``host.boot`` reading of a start after that moment says it restarted, since
a flag removed by hand looks the same. Its row is the ``reboot-pending``
finding, which says beside it what restarts and since when it waits, before
either surprises anyone (docs/Derived-Facts.md says how they are read)."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any, override

from django.utils.text import get_text_list

from hq.domains.control_plane.observations.host import (
    BOOT_KIND,
    EDGE_REBOOT_KIND,
    PROVIDER as HOST,
    REBOOT_KIND,
    HostBootRecord,
)

from .action_links import Press
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .findings.model import Finding, FindingEstate, opens
from .findings.steps import ByHand, Do, Plays, Why, Yours
from .integration_specs import Offer
from .labels import dotted, lower_first, prose, say
from .moments import moment, since_when, when_at
from .projection import projected
from .quoted import Quoted
from .reading_facts import OnEachMachine, ReadingRow, placed
from .references import Kind
from .sequence_steps import PERSON, UNLESS_STALLED
from .sequences import Example, Filed, Finds, Read, SequenceSpec, StepSpec
from .topology_model import TopologyNode
from .ui import counted, ended
lazy from .automation_adoption import operation_registry
lazy from .automation_heads import HEAD
lazy from .automation_runs import capability_name, manifest_of, playbook_named, queue_read
lazy from .facts import last_held, snapshots_of
lazy from .findings.derived import read_gate
lazy from .playbook_reach import reachable
lazy from .topology import derive_topology
lazy from .unit_flow import UNIT_WAY
lazy from .work_runs import of_run, standing

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ApprovalRequest, OperationRequest

    from .automation_procedures import AdoptedProcedure
    from .security import Principal
    from .workflow_contracts import ActionLink

NAME = "restart"
# The rule a machine's waiting restart is raised by.
RULE = "reboot-pending"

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
    """Another server's restart state, with the connection its receiver answered through."""

    KIND = EDGE_REBOOT_KIND

    connection_ref: str = ""

    @property
    @override
    def through(self) -> str:
        return self.connection_ref


def _claim(rows: tuple[RebootState, ...]) -> str:
    (row, *_) = rows
    if not row.pending:
        return f"Scheduled to {row.action} at {row.scheduled}"
    if row.scheduled:
        return f"Needs a restart, scheduled for {row.scheduled}"
    return "Needs a restart"


def _waited(rows: tuple[RebootState, ...]) -> str:
    """Since when it has waited, and what updated, where the reading says."""

    (row, *_) = rows
    since = moment(row.since)
    waited = say(t"Waiting {since_when(since)}") if row.pending and since else ""
    packages = (
        f"for {get_text_list(list(row.packages[:3]) + ([counted(len(row.packages) - 3, 'more', 'more')] if len(row.packages) > 3 else []), 'and')}"
        if row.packages
        else ""
    )
    return ended(prose(waited, packages))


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
    )


# A scheduled restart happens on its own, so nothing offers to schedule another.
_ON_ITS_OWN = Yours(
    Do("Nothing, unless the restart is not wanted: then cancel it.", label="Cancel restart"),
    "It restarts on its own at the time scheduled.",
)


# A machine that waits on a restart, or has one scheduled, when it was read.
_flagged = OnEachMachine(
    row=RebootState,
    picked=lambda row: row.pending or bool(row.scheduled),
    claim=_claim,
    gist=_waited,
    evidence=_evidence,
    fixes=_steps,
    remedy=lambda rows: _ON_ITS_OWN if rows[0].scheduled else None,
    until=lambda rows: moment(rows[0].scheduled_at) if rows[0].scheduled else None,
)
# The same, of each server read through its receiver.
_edge_flagged = replace(_flagged, row=EdgeRebootState)


@projected
def states() -> dict[str, RebootState]:
    """Each machine's restart state by its node. A machine one controller runs
    on may be read by another's too: the newer says it."""

    found: dict[str, RebootState] = {}
    for row in (RebootState, EdgeRebootState):
        for snapshot in snapshots_of(row.KIND):
            for item in row.rows(snapshot):
                if item.reason:
                    continue
                node = placed({}, snapshot.controller_id, item.through).id
                if (held := found.get(node)) is None or item.read_at > held.read_at:
                    found[node] = item
    return found


def _waiting(estate: FindingEstate) -> dict[str, Finding]:
    """One finding per machine, by its node, from its newer reading, under the
    controller's reading's scope, so its identity holds while the two are
    read in turn."""

    newest = states()
    return {
        finding.subject: replace(finding, scope=REBOOT_KIND)
        for finding in (*_flagged(estate), *_edge_flagged(estate))
        if (row := newest.get(finding.subject)) is not None and finding.scope == row.KIND
    }


# How a check of logind's locks words those that refuse a shutdown, as its
# run's result says it: "0 blocking and 1 delaying shutdown locks".
_BLOCKING = re.compile(r"\b(\d+) blocking\b")
# How long a step HQ moves may stand before it reads stalled: a check runs in
# a minute, and a restart takes minutes past its time.
_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Restart:
    """One machine's restart for one waiting period: its node, when its flag
    was written, the machine's restart reading now, and the request to
    schedule it that waits for a person, where its reader may read one."""

    node: str
    since: str
    reading: RebootState | None
    asked: ApprovalRequest | None = None
    # The runs filed in it, newest first.
    runs: tuple[OperationRequest, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.node}@{self.since}"

    @property
    def host(self) -> str:
        return Kind.MACHINE.identity_in(self.node)

    @property
    def waiting(self) -> bool:
        """Whether this period's flag still stands: only a reading without it, or a start since, says it went."""

        if self.reading is None:
            return not self.restarted
        return self.reading.pending and self.reading.since == self.since

    @property
    def scheduled_at(self) -> datetime | None:
        return moment(self.reading.scheduled_at) if self.waiting and self.reading and self.reading.scheduled else None

    @property
    def replaced(self) -> bool:
        """Whether a later update wrote the flag again before the machine started, so another restart is waited on."""

        return bool(self.reading and self.reading.pending) and not self.waiting and not self.restarted

    def _of(self, kind: str) -> tuple[OperationRequest, ...]:
        return tuple(run for run in self.runs if RULE in getattr(manifest_of(run.input), kind, ()))

    @cached_property
    def checks(self) -> tuple[OperationRequest, ...]:
        return self._of("investigates")

    @cached_property
    def schedules(self) -> tuple[OperationRequest, ...]:
        return self._of("fixes")

    def checkers(self, *, boot: bool) -> tuple[AdoptedProcedure, ...]:
        """The adopted reads that look into a restart and reach its machine
        now: those that state its start where ``boot`` (else every one),
        else those that state none."""

        reach = [each for each in operation_registry().values() if self.host in _checkers().get(each.id, ())]
        stating = [each for each in reach if (BOOT_KIND in each.readings) == boot]
        return tuple(stating or (reach if boot else ()))

    @property
    def checked(self) -> Standing:
        """What a step that rests on its newest check starts from (``of_run``)."""

        return of_run(next(iter(self.checks), None))

    @cached_property
    def boot(self) -> HostBootRecord | None:
        """The machine's newest ``host.boot`` record, None before any."""

        return _boots().get(self.host)

    @cached_property
    def started(self) -> datetime | None:
        """When the machine last started, as its newest ``host.boot`` record says, None before any."""

        boot = self.boot
        return boot.read_at - timedelta(seconds=boot.uptime_seconds) if boot is not None and boot.read_at else None

    @property
    def restarted(self) -> bool:
        """Whether the machine started since the flag was written."""

        return (since := moment(self.since)) is not None and self.started is not None and self.started > since

    @cached_property
    def ready(self) -> Read | None:
        return _ready(self)

    @property
    def unchecked(self) -> bool:
        """Whether its flag is gone, as a reading still current says, and HQ has yet to see how the machine came back."""

        way = RESTART.of(self, self.key)
        return not self.waiting and way.at is not None and not way.unread


@projected
def _boots() -> dict[str, HostBootRecord]:
    """Each machine's newest ``host.boot`` record, by its name."""

    found: dict[str, HostBootRecord] = {}
    for _snapshot, record in last_held(HostBootRecord):
        held = found.get(record.machine)
        if held is None or (record.read_at and (held.read_at is None or record.read_at > held.read_at)):
            found[record.machine] = record
    return found


@projected
def _checkers() -> dict[str, tuple[str, ...]]:
    """The machines each adopted read that looks into a restart reaches now, by its id."""

    return {each.id: reachable(each) for each in operation_registry().values() if RULE in each.investigates}


def _locks(run: OperationRequest) -> tuple[int, str] | None:
    """The locks that refuse a shutdown and what the run said of them, where it said."""

    said = str(((run.result or {}).get("outcome") or {}).get("message") or "")
    found = _BLOCKING.search(said)
    return (int(found[1]), said) if found else None


def _ready(restart: Restart) -> Read | None:
    readiers = {each.id for each in restart.checkers(boot=False)}
    if not restart.waiting or restart.scheduled_at or any(standing(run).state == DONE for run in restart.schedules):
        return Read(_by(run for run in restart.checks if getattr(manifest_of(run.input), "id", "") in readiers))
    # The newest check before it decides: one that ran well and counted no locks is no such check.
    for run in (run for run in restart.checks if getattr(manifest_of(run.input), "id", "") in readiers):
        said, locks = standing(run), _locks(run)
        if said.state != DONE:
            return Read(said)
        if locks is not None:
            blocking, words = locks
            return Read(
                replace(
                    said,
                    state=FAILED if blocking else DONE,
                    note="",
                    word="Blocked" if blocking else "",
                    stated=Quoted(words),
                )
            )
    return Read(Standing(IDLE))


def _by(runs: Iterable[OperationRequest]) -> Standing:
    """A step behind the restart: done by the newest of ``runs``, linked to it, where HQ ran one."""

    run = next(iter(runs), None)
    return replace(of_run(run), state=DONE, ended=run.completed_at if run is not None else None)


def _readied(restart: Restart) -> bool:
    return bool(restart.checkers(boot=False)) or any(_locks(run) for run in restart.checks)


def _schedule(restart: Restart) -> Read | None:
    if restart.replaced:
        return Read(Standing(FAILED, "A later update waits on a restart of its own", word="Replaced"))
    if not restart.waiting or restart.scheduled_at:
        return Read(_by(restart.schedules))
    if restart.asked is not None:
        return Read.asked_of(restart.asked)
    ready = not _readied(restart) or (restart.ready is not None and restart.ready.standing.state == DONE)
    run = restart.schedules[0] if restart.schedules else None
    said = standing(run) if run is not None else Standing(IDLE)
    if said.state == FAILED:
        return Read(replace(said, word="Refused"), yours=ready)
    read_at = moment(restart.reading.read_at) if restart.reading else None
    if said.state == DONE and run and run.completed_at and (read_at is None or read_at < run.completed_at):
        return Read(replace(of_run(run), state=RUNNING, since=run.completed_at, word="Waiting on a reading"))
    # Ended well with a reading since that holds nothing: cancelled, so it is the person's again.
    return Read(said) if said.state in (QUEUED, RUNNING) else Read(Standing(IDLE), yours=ready)


def _scheduled(restart: Restart) -> Read | None:
    if not restart.waiting:
        return Read(Standing(DONE, ended=restart.started if restart.restarted else None))
    if (at := restart.scheduled_at) is not None:
        return Read(Standing(RUNNING, since=at, word="Restarting"), until=at)
    return Read(Standing(IDLE))


def _back(restart: Restart) -> Read | None:
    if restart.waiting:
        return Read(Standing(IDLE))
    if restart.restarted:
        return Read(replace(restart.checked, state=DONE, ended=restart.started))
    if not restart.checkers(boot=True):
        return Read(Standing(FAILED, f"No check that reads a start reaches {restart.host}", word="Not checked"))
    newest = restart.checks[0] if restart.checks else None
    if newest is not None and (said := standing(newest)).state in (QUEUED, RUNNING):
        return Read(said)
    if newest is not None and (boot := restart.boot) and boot.read_at and boot.read_at > newest.created_at:
        # A start read after its check, from before the flag: the flag went without a restart.
        return Read(
            replace(
                restart.checked,
                state=FAILED,
                note="The flag went, and the machine did not start again",
                word="Not restarted",
            )
        )
    last = max((run.completed_at or run.created_at for run in restart.runs), default=None)
    return Read(Standing(IDLE, since=last))


def _verified(restart: Restart) -> Read | None:
    boot = restart.boot
    if boot is None or not restart.restarted:
        return Read(Standing(IDLE))
    killed = boot.oom_kills
    note = str(
        dotted(
            ", ".join(boot.units_failed),
            counted(killed, "process killed for memory", "processes killed for memory") if killed else "",
        )
    )
    if boot.came_back:
        return Read(replace(restart.checked, state=DONE, note=note or "Healthy", word="Came back", ended=boot.read_at))
    said = f"systemd says {boot.system_state}"
    return Read(replace(restart.checked, state=FAILED, note=note, word=said, ended=boot.read_at))


def _verifies(restart: Restart) -> bool:
    return bool(restart.checkers(boot=True)) or restart.boot is not None


# HQ asks it as the machine's reading first shows the flag (``ask_due``).
READY = StepSpec("Check", _ready, HOST, waiting="Once HQ checks", stalls_after=_HOUR, retried=True, applies=_readied)
SCHEDULE = StepSpec("Schedule", _schedule, HOST, asked=PERSON)
SCHEDULED = StepSpec("Restart", _scheduled, HOST, asked=SCHEDULE, stalls_after=_HOUR)
# HQ asks its check each sweep until it reads a start (``ask_due``); a day with none is stalled.
BACK = StepSpec("Start up", _back, HOST, waiting="Once HQ checks", asked=SCHEDULED, stalls_after=timedelta(days=1))
VERIFIED = StepSpec("Health check", _verified, HOST, asked=BACK, applies=_verifies)


def _flagged_now(_filed: Filed | None) -> dict[str, RebootState]:
    """Each machine's restart state whose reading shows its flag, by the restart that waits."""

    return {f"{node}@{state.since}": state for node, state in states().items() if state.pending and state.since}


def _restart(filed: Filed) -> Restart:
    node, _, since = filed.key.rpartition("@")
    return Restart(node, since, states().get(node), filed.held, filed.runs)


def _offering(capability: str, reader: Principal, key: str = "") -> dict[str, tuple[Offer, ...]]:
    """Each restart on a machine ``reader`` sees that offers a run of
    ``capability`` now, on that machine: an adopted
    check while it is open, and an adopted fix while its schedule is the person's."""

    found = playbook_named(capability)
    if found is None or RULE not in (*found.fixes, *found.investigates):
        return {}
    hosts = _checkers().get(found.id) or reachable(found)
    return {
        name: (Offer(capability, {"hosts": (restart.host,)}),)
        for name, restart in RESTART.now().items()
        if key in ("", name) and restart.host in hosts and _sees(reader, restart.node)
        if (way := RESTART.of(restart, name)).at is not None
        and (RULE in found.investigates or (way.yours is not None and way.yours.title == SCHEDULE.title))
    }


def _sees(reader: Principal, node_id: str) -> bool:
    """Whether ``reader`` is told a waiting restart of the machine ``node_id``, as its findings narrow it (``read_gate``)."""

    node = next((each for each in derive_topology(principal=reader).nodes if each.id == node_id), None)
    told = Finding(
        rule=RULE,
        subject=node_id,
        scope=REBOOT_KIND,
        claim=RULE,
    )
    return node is not None and (gate := read_gate(told, node)) is not None and reader.permits(*gate)


# Why HQ checks a restart, and what the person does while that is under way, once one failed, or once asked.
_WHY = "A restart takes down everything on the machine, so HQ checks it before and after."
_UNDER_WAY = Yours(UNLESS_STALLED, _WHY)
_FAILED = Yours(Do("Read what its check said, then run the check again.", label="Refresh"), _WHY)


def _pending(estate: FindingEstate) -> tuple[Finding, ...]:
    """The finding of each machine that waits on a restart, as that restart
    stands, and of each whose restart HQ has yet to see it come back from, so
    none is left unchecked unsaid."""

    found = _waiting(estate)
    restarts: dict[str, Restart] = {}
    for restart in RESTART.now().values():
        restarts.setdefault(node := restart.node, restart)
        if node not in found and restart.unchecked:
            found[node] = Finding(
                subject=node,
                scope=REBOOT_KIND,
                reads=restart.reading.KIND if restart.reading else "",
                claim="Restart flag cleared",
            )
    return tuple(_said(restarts[node], each) if node in restarts else each for node, each in found.items())


def _said(restart: Restart, finding: Finding) -> Finding:
    """``finding`` as ``restart`` stands: the press of the step that is the
    person's, none while HQ's is under way, and what failed where a step did,
    in the words its work said. It opens the restart's page."""

    way = RESTART.of(restart, restart.key)
    finding = replace(finding, primary=RESTART.opens(restart.key), instance=way.key)
    if (at := way.at) is None or at.title == SCHEDULED.title:
        return finding
    if at.standing.state == FAILED:
        lead = _host_change(restart.host) if at.title == SCHEDULE.title else None
        finding = replace(finding, gist=ended(dotted(at.said, at.detail)), primary=lead or finding.primary, remedy=None)
    if way.yours:
        return finding
    if at.standing.state == FAILED:
        return replace(finding, remedy=_FAILED, steps=_again(restart, boot=at.title != READY.title))
    return replace(finding, remedy=_UNDER_WAY, steps=())


def _again(restart: Restart, *, boot: bool) -> tuple[Press, ...]:
    """The press of each check of the step that failed, filed under the restart."""

    names = (capability_name(each.id) for each in restart.checkers(boot=boot))
    return tuple(Press(name, given={"hosts": (restart.host,), **RESTART.naming(restart.key)}) for name in names)


def _host_change(host: str) -> ActionLink | None:
    """The preview of a merged change that waits for a person to apply it on ``host``, where one does."""

    for key, way in HEAD.now().items():
        if way.manifest is None or not way.manifest.admits("machine", host):
            continue
        if (yours := HEAD.of(way, key).yours) is not None and yours.standing.url:
            return opens(f"Open {lower_first(yours.title)}", yours.standing.url)
    return None


# The example estate's machine, waiting since the moment its restart sets (``example_estate.automation``).
_WAITING = "machine:docker-host-01@2026-12-01T03:00:00Z"

PENDING = Finds(
    RULE,
    "Waiting on a restart",
    Plays(Do("Schedule the restart for a quiet hour.", label="Schedule restart")),
    clears="",
    under_way="an update waits on a restart to take effect",
    failed="",
    detects=_pending,
)
RESTART = SequenceSpec(
    NAME,
    (READY, SCHEDULE, SCHEDULED, BACK, VERIFIED),
    about=lambda restart: f"Restart {restart.host}",
    subject=_restart,
    # A start is a moment the machine's boot record holds for good, so only its flag's reading ages.
    stands_on=lambda restart: (restart.reading.age if restart.reading is not None else None,),
    records=_flagged_now,
    offering=_offering,
    finds=PENDING,
    # A schedule asked for waits only while its machine waits on a restart none has scheduled.
    needs=lambda restart, _capability: restart.waiting and restart.scheduled_at is None,
    # A later restart of its machine.
    again=lambda failed, later: failed.key.rpartition("@")[0] == later.key.rpartition("@")[0],
    examples={
        "unread": Example("restart-unread", _WAITING, READY, IDLE, row="waiting"),
        "ready": Example("restart-ready", _WAITING, SCHEDULE, IDLE, SCHEDULE, row="run"),
        # The machine read no more since: the step waits on HQ's next read, and no row asks for it.
        "unread-since": Example("restart-unread-since", _WAITING, SCHEDULE, IDLE),
        "blocked": Example("restart-blocked", _WAITING, READY, FAILED, row="run"),
        "asked": Example("restart-asked", _WAITING, SCHEDULE, IDLE, row="approve"),
        # The flag went while an agent's schedule waited: nothing needs it, and HQ checks the machine came back.
        "cleared": Example("restart-cleared", _WAITING, BACK, QUEUED, row="waiting"),
        "refused": Example("restart-refused", _WAITING, SCHEDULE, FAILED, SCHEDULE, row="run"),
        "scheduled": Example("restart-scheduled", _WAITING, SCHEDULED, IDLE, row="waiting"),
        "cancelled": Example("restart-cancelled", _WAITING, SCHEDULE, IDLE, SCHEDULE, row="run"),
        "verifying": Example("restart-verifying", _WAITING, BACK, RUNNING, row="waiting"),
        "verified": Example("restart-verified", _WAITING, row="yours"),
    },
)

RULES = RESTART.rules()


def ask_due(kinds: Iterable[str], *, principal: Principal) -> None:
    """Ask, as HQ, ``principal``, once a sweep stored ``kinds`` with a
    machine's restart reading among them, each check a restart waits on:
    those before it once its flag stands, and those that read a start once
    the flag is gone, until one reads it; each once for each, filed under it."""

    if not {REBOOT_KIND, EDGE_REBOOT_KIND} & set(kinds):
        return
    for key, restart in RESTART.now().items():
        if restart.waiting and not restart.checks:
            phase, checks = "ready", restart.checkers(boot=False)
        elif not restart.waiting and not restart.restarted:
            phase, checks = "back", restart.checkers(boot=True)
        else:
            continue
        for manifest in checks:
            once = f"{NAME}:{key}:{phase}:{manifest.id}"
            queue_read(manifest, principal=principal, once=once, hosts=(restart.host,), flow=RESTART.flow(key))


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows HQ's machines declare."""

    return (UNIT_WAY, RESTART)
