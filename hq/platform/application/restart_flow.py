"""A machine's restart for an update that waits on one, declared as a
sequence (``sequences.SequenceSpec``): HQ's check that nothing blocks it,
the person's schedule, the time logind holds, the machine back, and HQ's
check of how it came back. One waiting period is one restart, keyed by the
machine's node and when its flag was written (``since``); only the
``host.boot`` reading of a start after that moment says it restarted, since
a flag removed by hand looks the same. Its row is the ``reboot-pending``
finding (``findings.reboot``)."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any

from hq.domains.control_plane.observations.host import BOOT_KIND, EDGE_REBOOT_KIND, PROVIDER as HOST, REBOOT_KIND

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .findings.reboot import RebootState, states
from .findings.steps import Do, Does, Yours
from .instances import HELD, held_in
from .labels import dotted, lower_first
from .moments import moment
from .projection import projected
from .quoted import Quoted
from .references import Kind
from .sequences import PERSON, UNLESS_STALLED, Example, Read, SequenceSpec, StepSpec, held_step
from .tone import Tone
from .ui import counted, ended
lazy from .automation_runs import capability_name, manifest_of, operation_registry, playbook_named, queue_read
lazy from .automation_sources import HEAD
lazy from .facts import stored_snapshots
lazy from .findings.derived import read_gate
lazy from .findings.model import Finding, opens
lazy from .playbook_reach import reachable
lazy from .run_evidence import run_events
lazy from .topology import derive_topology
lazy from .unit_flow import UNIT_WAY
lazy from .work_runs import run_url, standing

if TYPE_CHECKING:
    from hq.domains.control_plane.models import OperationRequest

    from .automation_manifest import OperationManifest
    from .integration_specs import Named
    from .security import Principal
    from .workflow_contracts import ActionLink

NAME = "restart"
RULE = "reboot-pending"
# How a check of logind's locks words those that refuse a shutdown, as its
# run's result says it: "0 blocking and 1 delaying shutdown locks".
_BLOCKING = re.compile(r"\b(\d+) blocking\b")
# How long a step HQ moves may stand before it reads stalled: a check runs in
# a minute, and a restart takes minutes past its time.
_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Restart:
    """One machine's restart for one waiting period: its node, when its flag
    was written, and the machine's restart reading now."""

    node: str
    since: str
    reading: RebootState | None

    @property
    def key(self) -> str:
        return f"{self.node}@{self.since}"

    @property
    def host(self) -> str:
        return Kind.MACHINE.identity_in(self.node)

    @property
    def waiting(self) -> bool:
        """Whether the reading still shows this period's flag."""

        return self.reading is not None and self.reading.pending and self.reading.since == self.since

    @property
    def scheduled_at(self) -> datetime | None:
        return moment(self.reading.scheduled_at) if self.waiting and self.reading and self.reading.scheduled else None

    @cached_property
    def runs(self) -> tuple[OperationRequest, ...]:
        """The runs filed under it, newest first."""

        return RESTART.filed().get(self.key, ())

    def _of(self, kind: str) -> tuple[OperationRequest, ...]:
        return tuple(run for run in self.runs if RULE in getattr(manifest_of(run.input), kind, ()))

    @cached_property
    def checks(self) -> tuple[OperationRequest, ...]:
        return self._of("investigates")

    @cached_property
    def schedules(self) -> tuple[OperationRequest, ...]:
        return self._of("fixes")

    def checkers(self, *, boot: bool) -> tuple[OperationManifest, ...]:
        """The adopted reads that look into a restart and reach its machine
        now: those that state its start where ``boot`` (else every one),
        else those that state none."""

        reach = [each for each in operation_registry().values() if self.host in _checkers().get(each.id, ())]
        stating = [each for each in reach if (BOOT_KIND in each.readings) == boot]
        return tuple(stating or (reach if boot else ()))

    @property
    def checked(self) -> str:
        """The page of its newest check, "" before any."""

        return run_url(str(self.checks[0].pk)) if self.checks else ""

    @property
    def asked(self) -> str:
        """The held request asking to schedule it, by its id, while one waits for a person; "" for none."""

        return next(iter(held_in().get(f"{NAME}:{self.key}", ())), "")

    @cached_property
    def boot(self) -> dict[str, Any] | None:
        """The machine's newest ``host.boot`` record, None before any."""

        return _boots().get(self.host)

    @cached_property
    def started(self) -> datetime | None:
        """When the machine last started, as its newest ``host.boot`` record says, None before any."""

        boot = self.boot or {}
        read = moment(boot.get("read_at"))
        return read - timedelta(seconds=int(boot.get("uptime_seconds") or 0)) if read else None

    @property
    def restarted(self) -> bool:
        """Whether the machine started since the flag was written."""

        return (since := moment(self.since)) is not None and self.started is not None and self.started > since

    @cached_property
    def ready(self) -> Read | None:
        return _ready(self)

    @property
    def unchecked(self) -> bool:
        """Whether its flag is gone and HQ has yet to see how the machine came back."""

        return not self.waiting and RESTART.of(self, self.key).at is not None

    def speaks(self, finding: Finding) -> Finding:
        """``finding``, the machine's that waits on it, as it stands (``findings.reboot``)."""

        return _speaks(self, finding)


@projected
def _boots() -> dict[str, dict[str, Any]]:
    """Each machine's newest ``host.boot`` record, by its name."""

    found: dict[str, dict[str, Any]] = {}
    for snapshot in stored_snapshots().get(BOOT_KIND, ()):
        for record in snapshot.records or ():
            held = found.get(machine := str(record.get("machine") or ""))
            if held is None or str(record.get("read_at")) > str(held.get("read_at")):
                found[machine] = dict(record)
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
    if not restart.waiting or restart.scheduled_at or any(standing(run).state == DONE for run in restart.schedules):
        return Read(Standing(DONE))
    readiers = {each.id for each in restart.checkers(boot=False)}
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


def _readied(restart: Restart) -> bool:
    return bool(restart.checkers(boot=False)) or any(_locks(run) for run in restart.checks)


def _schedule(restart: Restart) -> Read | None:
    if not restart.waiting or restart.scheduled_at:
        return Read(Standing(DONE))
    if asked := restart.asked:
        return held_step(asked)
    ready = not _readied(restart) or (restart.ready is not None and restart.ready.standing.state == DONE)
    run = restart.schedules[0] if restart.schedules else None
    said = standing(run) if run is not None else Standing(IDLE)
    if said.state == FAILED and run is not None:
        # What the playbook's failed task said, in its own words.
        told = next((each["message"] for each in run_events(run.result or {}) if each.get("outcome") == "failed"), "")
        return Read(Standing(FAILED, said.note, word="Refused", stated=Quoted(told), url=said.url), yours=ready)
    read_at = moment(restart.reading.read_at) if restart.reading else None
    if said.state == DONE and run and run.completed_at and (read_at is None or read_at < run.completed_at):
        return Read(Standing(RUNNING, since=run.completed_at, word="Waiting on a reading", url=said.url))
    # Ended well with a reading since that holds nothing: cancelled, so it is the person's again.
    return Read(said) if said.state in (QUEUED, RUNNING) else Read(Standing(IDLE), yours=ready)


def _scheduled(restart: Restart) -> Read | None:
    if not restart.waiting:
        return Read(Standing(DONE))
    if (at := restart.scheduled_at) is not None:
        return Read(Standing(RUNNING, since=at, word="Restarting"), until=at)
    return Read(Standing(IDLE))


def _back(restart: Restart) -> Read | None:
    if restart.waiting:
        return Read(Standing(IDLE))
    if restart.restarted:
        return Read(Standing(DONE, url=restart.checked))
    if not restart.checkers(boot=True):
        return Read(Standing(FAILED, f"No check that reads a start reaches {restart.host}", word="Not checked"))
    newest = restart.checks[0] if restart.checks else None
    if newest is not None and (said := standing(newest)).state in (QUEUED, RUNNING):
        return Read(said)
    if newest is not None and (read := moment((restart.boot or {}).get("read_at"))) and read > newest.created_at:
        # A start read after its check, from before the flag: the flag went without a restart.
        return Read(
            Standing(
                FAILED, "The flag went, and the machine did not start again", word="Not restarted", url=restart.checked
            )
        )
    last = max((run.completed_at or run.created_at for run in restart.runs), default=None)
    return Read(Standing(IDLE, since=last))


def _verified(restart: Restart) -> Read | None:
    if not restart.restarted:
        return Read(Standing(IDLE))
    boot = restart.boot or {}
    killed = int(boot.get("oom_kills") or 0)
    note = str(
        dotted(
            ", ".join(boot.get("units_failed") or ()),
            counted(killed, "process killed for memory", "processes killed for memory") if killed else "",
        )
    )
    if boot.get("came_back"):
        return Read(Standing(DONE, note, word="Came back", url=restart.checked))
    return Read(Standing(FAILED, note, word=f"systemd says {boot.get('system_state')}", url=restart.checked))


def _verifies(restart: Restart) -> bool:
    return bool(restart.checkers(boot=True)) or restart.boot is not None


# HQ asks it as the machine's reading first shows the flag (``ask_due``).
READY = StepSpec("Ready", _ready, HOST, waiting="Once HQ checks", stalls_after=_HOUR, applies=_readied)
SCHEDULE = StepSpec("Schedule", _schedule, HOST, asked=PERSON)
SCHEDULED = StepSpec("Scheduled", _scheduled, HOST, asked=SCHEDULE, stalls_after=_HOUR)
# HQ asks its check each sweep until it reads a start (``ask_due``); a day with none is stalled.
BACK = StepSpec("Back", _back, HOST, waiting="Once HQ checks", asked=SCHEDULED, stalls_after=timedelta(days=1))
VERIFIED = StepSpec("Verified", _verified, HOST, asked=BACK, applies=_verifies)


def _subjects() -> dict[str, Restart]:
    """Each machine's one restart: the one its reading shows the flag of,
    else the newest any work was filed under; an older one ended with it."""

    found = {
        node: Restart(node, state.since, state) for node, state in states().items() if state.pending and state.since
    }
    for key in sorted(RESTART.filed_keys()):
        node, _, since = key.rpartition("@")
        if node not in found or (not found[node].waiting and since > found[node].since):
            found[node] = Restart(node, since, states().get(node))
    return {restart.key: restart for restart in found.values()}


def _offering(capability: str, reader: Principal, key: str = "") -> dict[str, Named]:
    """Each restart on a machine ``reader`` sees that offers a run of
    ``capability`` now, with the machine its form opens holding: an adopted
    check while it is open, and an adopted fix while its schedule is the person's."""

    found = playbook_named(capability)
    if found is None or RULE not in (*found.fixes, *found.investigates):
        return {}
    hosts = _checkers().get(found.id) or reachable(found)
    return {
        name: {"hosts": (restart.host,)}
        for name, restart in RESTART.now().items()
        if key in ("", name) and restart.host in hosts and _sees(reader, restart.node)
        if (way := RESTART.of(restart, name)).at is not None
        and (RULE in found.investigates or (way.yours is not None and way.yours.title == SCHEDULE.title))
    }


def _sees(reader: Principal, node_id: str) -> bool:
    """Whether ``reader`` is told a waiting restart of the machine ``node_id``, as its findings narrow it (``read_gate``)."""

    node = next((each for each in derive_topology(principal=reader).nodes if each.id == node_id), None)
    told = Finding(rule=RULE, subject=node_id, scope=REBOOT_KIND, claim=RULE, severity=Tone.ATTENTION)
    return node is not None and (gate := read_gate(told, node)) is not None and reader.permits(*gate)


def _row_of(finding: Finding) -> str:
    return (
        next((key for key, each in RESTART.now().items() if each.node == finding.subject), "")
        if finding.rule == RULE
        else ""
    )


def _about(restart: Restart) -> str:
    verified = restart.restarted and bool((restart.boot or {}).get("came_back"))
    return f"{restart.host}: {'Restarted and verified' if verified else 'Restart'}"


# The example estate's machine, waiting since the moment its restart sets (``example_estate.automation``).
_WAITING = "machine:docker-host-01@2026-12-01T03:00:00Z"

RESTART = SequenceSpec(
    NAME,
    (READY, SCHEDULE, SCHEDULED, BACK, VERIFIED),
    about=_about,
    subjects=_subjects,
    offering=_offering,
    row_of=_row_of,
    # A schedule asked for waits only while its machine waits on a restart none has scheduled.
    needs=lambda restart: restart.waiting and restart.scheduled_at is None,
    examples={
        "unread": Example("restart-unread", _WAITING, READY, IDLE, row="waiting"),
        "ready": Example("restart-ready", _WAITING, SCHEDULE, IDLE, SCHEDULE, row="run"),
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

# Why HQ checks a restart, and what the person does while that is under way, once one failed, or once asked.
_WHY = "A restart takes down everything on the machine, so HQ checks it before and after."
_UNDER_WAY = Yours(UNLESS_STALLED, _WHY)
_FAILED = Yours(Do("Read what its check said, then run the check again.", label="Refresh"), _WHY)
_ASKED = Yours(Do("Approve or reject the restart asked for.", label="Open request"), HELD)


def _speaks(restart: Restart, finding: Finding) -> Finding:
    """``finding`` as ``restart`` stands: the press of the step that is the
    person's, the work moving it while HQ's is under way, and what failed
    where a step did, in the words its work said."""

    way = RESTART.of(restart, restart.key)
    if (at := way.at) is None or at.title == SCHEDULED.title:
        return finding
    if at.standing.state == FAILED:
        lead = _host_change(restart.host) if at.title == SCHEDULE.title else None
        again = () if way.yours else _again(restart, boot=at.title != READY.title)
        return replace(
            finding,
            gist=ended(dotted(at.said, at.detail)),
            primary=lead or (opens(f"Open {lower_first(at.title)}", at.standing.url) if at.standing.url else None),
            remedy=None if way.yours else _FAILED,
            fixes=finding.fixes if way.yours else again,
        )
    if way.yours:
        return finding
    if restart.asked:
        return replace(finding, remedy=_ASKED, fixes=())
    return replace(finding, under_way=at.standing, remedy=_UNDER_WAY, fixes=())


def _again(restart: Restart, *, boot: bool) -> tuple[Does, ...]:
    """The press of each check of the step that failed, filed under the restart."""

    names = (capability_name(each.id) for each in restart.checkers(boot=boot))
    return tuple(Does(name, url=RESTART.press_url(restart.key, name, hosts=(restart.host,))) for name in names)


def _host_change(host: str) -> ActionLink | None:
    """The preview of a merged change that waits for a person to apply it on ``host``, where one does."""

    for key, way in HEAD.now().items():
        if way.manifest is None or not way.manifest.admits("machine", host):
            continue
        if (yours := HEAD.of(way, key).yours) is not None and yours.standing.url:
            return opens(f"Open {lower_first(yours.title)}", yours.standing.url)
    return None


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
            queue_read(manifest, principal=principal, once=once, hosts=(restart.host,), flows=(RESTART.flow(key),))


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows HQ's machines declare."""

    return (UNIT_WAY, RESTART)
