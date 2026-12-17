"""A machine's restart for an update that waits on one, declared as a
sequence (``sequences.SequenceSpec``) from "needs a restart" to "restarted
and verified": HQ's check that nothing blocks it, the person's schedule, the
time logind holds, the machine back, and HQ's check that it came back.

One waiting period is one restart, keyed by the machine's node and when its
flag was first written (the reading's ``since``), which a restart clears
from tmpfs: a reading that no longer shows that flag is the machine back,
and one that shows it with nothing scheduled after a schedule ran is a
cancel, which stands at Schedule again. Each step reads a record HQ already
keeps: the machine's restart reading, the runs filed under the restart, and
the host.boot reading the check states, whose uptime says the start it
judges came after the flag. The ``reboot-pending`` finding is its row."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any

from hq.domains.control_plane.models import Filing, OperationRequest
from hq.domains.control_plane.observations.host import BOOT_KIND, EDGE_REBOOT_KIND, PROVIDER as HOST, REBOOT_KIND

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .findings.reboot import EdgeRebootState, RebootState
from .findings.steps import Do, Does, Yours
from .instances import HELD, held_in
from .labels import dotted, lower_first
from .moments import moment
from .projection import projected
from .quoted import Quoted
from .references import Kind
from .sequences import PERSON, UNLESS_STALLED, Example, Read, SequenceSpec, StepSpec
from .ui import ended
from .unit_flow import UNIT_WAY
lazy from .automation_runs import capability_name, operation_registry, queue_read
lazy from .automation_sources import HEAD
lazy from .facts import snapshots_of, stored_snapshots
lazy from .findings.model import opens
lazy from .playbook_reach import reachable
lazy from .reading_facts import placed
lazy from .routes import reverse
lazy from .run_evidence import run_events
lazy from .topology_estate import machine_nodes
lazy from .work_runs import run_url, standing

if TYPE_CHECKING:
    from .automation_manifest import OperationManifest
    from .findings.model import Finding
    from .integration_specs import Named
    from .security import Principal
    from .workflow_contracts import ActionLink

NAME = "restart"
# The finding a machine that waits on a restart raises, which is its restart's row.
RULE = "reboot-pending"
# How a check of logind's locks words those that refuse a shutdown, as the
# result of its run says it: "0 blocking and 1 delaying shutdown locks".
_BLOCKING = re.compile(r"\b(\d+) blocking\b")
# When HQ asks a restart's checks: as its machine first waits, and once it is back.
_READY, _BACK = "ready", "back"


@dataclass(frozen=True)
class Restart:
    """One machine's restart for one waiting period: its node, when its flag
    was first written, and the machine's restart reading now."""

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
    def back(self) -> datetime | None:
        """When the reading that shows the flag gone was taken, the machine started since; None while it shows it."""

        return moment(self.reading.read_at) if self.reading is not None and not self.waiting else None

    @property
    def scheduled_at(self) -> datetime | None:
        return moment(self.reading.scheduled_at) if self.waiting and self.reading and self.reading.scheduled else None

    @cached_property
    def runs(self) -> tuple[OperationRequest, ...]:
        """The runs filed under it, newest first."""

        return RESTART.filed().get(self.key, ())

    def _of(self, kind: str) -> tuple[OperationRequest, ...]:
        found = operation_registry()
        return tuple(
            run for run in self.runs if RULE in getattr(found.get(str((run.input or {}).get("operation"))), kind, ())
        )

    @property
    def checks(self) -> tuple[OperationRequest, ...]:
        return self._of("investigates")

    @property
    def schedules(self) -> tuple[OperationRequest, ...]:
        return self._of("fixes")

    @property
    def rechecks(self) -> tuple[OperationRequest, ...]:
        """The checks HQ asked once its machine was back (``ask_due``)."""

        return tuple(run for run in self.checks if (run.idempotency_key or "").startswith(_once(self.key, _BACK)))

    def checkers(self, *, boot: bool) -> tuple[OperationManifest, ...]:
        """The adopted reads that look into a waiting restart and reach the
        machine now, that state its start where ``boot`` (else every one),
        else that state none."""

        found = [each for each in operation_registry().values() if RULE in each.investigates]
        reach = [each for each in found if self.host in reachable(each)]
        stating = [each for each in reach if (BOOT_KIND in each.readings) == boot]
        return tuple(stating or (reach if boot else ()))

    @property
    def asked(self) -> str:
        """The held request asking to schedule it, by its id, while one waits for a person; "" for none."""

        return next(iter(held_in().get(f"{NAME}:{self.key}", ())), "")

    def speaks(self, finding: Finding) -> Finding:
        """``finding``, the machine's that waits on it, as it stands (``findings.reboot``)."""

        return _speaks(self, finding)

    @property
    def boot(self) -> dict[str, Any] | None:
        """The host.boot record of the machine's start after the flag, None until a check states one."""

        since = moment(self.since)
        for snapshot in stored_snapshots().get(BOOT_KIND, ()):
            for record in snapshot.records or ():
                read = moment(record.get("read_at"))
                started = read - timedelta(seconds=int(record.get("uptime_seconds") or 0)) if read else None
                if record.get("machine") == self.host and started and since and started > since:
                    return dict(record)
        return None


def _locks(run: OperationRequest) -> tuple[int, str] | None:
    """The locks that refuse a shutdown and what the run said of them, where it said."""

    said = str(((run.result or {}).get("outcome") or {}).get("message") or "")
    found = _BLOCKING.search(said)
    return (int(found[1]), said) if found else None


def _ready(restart: Restart) -> Read | None:
    if restart.back or restart.scheduled_at or any(standing(run).state == DONE for run in restart.schedules):
        return Read(Standing(DONE))
    checks = restart.checks
    if checks and (newest := standing(checks[0])).state in (QUEUED, RUNNING):
        return Read(newest)
    said = next(((run, locks) for run in checks if (locks := _locks(run)) is not None), None)
    if said is not None:
        run, (blocking, words) = said
        state = FAILED if blocking else DONE
        return Read(Standing(state, word="Blocked" if blocking else "", stated=Quoted(words), url=run_url(str(run.pk))))
    return Read(standing(checks[0])) if checks else Read(Standing(IDLE))


def _schedule(restart: Restart) -> Read | None:
    if restart.back or restart.scheduled_at:
        return Read(Standing(DONE))
    if asked := restart.asked:
        return Read(Standing(IDLE, word="Asked", url=reverse("core:approval_entry", kwargs={"approval_id": asked})))
    ready = not _readied(restart) or ((read := _ready(restart)) is not None and read.standing.state == DONE)
    run = restart.schedules[0] if restart.schedules else None
    if run is None:
        return Read(Standing(IDLE), yours=ready)
    said = standing(run)
    if said.state == FAILED:
        # What the playbook's failed task said, in its own words.
        told = next((each["message"] for each in run_events(run.result or {}) if each.get("outcome") == "failed"), "")
        return Read(Standing(FAILED, said.note, word="Refused", stated=Quoted(told), url=said.url), yours=ready)
    read_at = moment(restart.reading.read_at) if restart.reading else None
    if said.state == DONE and run.completed_at and (read_at is None or read_at < run.completed_at):
        return Read(Standing(RUNNING, since=run.completed_at, word="Waiting on a reading", url=said.url))
    # Ended well with a reading since that holds nothing: cancelled, so it is the person's again.
    return Read(said) if said.state != DONE else Read(Standing(IDLE), yours=ready)


def _scheduled(restart: Restart) -> Read | None:
    if restart.back:
        return Read(Standing(DONE))
    if (at := restart.scheduled_at) is not None:
        return Read(Standing(RUNNING, since=at, word="Restarting"), until=at)
    return Read(Standing(IDLE))


def _back(restart: Restart) -> Read | None:
    return Read(Standing(DONE if restart.back else IDLE))


def _verified(restart: Restart) -> Read | None:
    if restart.back is None:
        return Read(Standing(IDLE))
    after = restart.rechecks
    url = run_url(str(after[0].pk)) if after else ""
    if (boot := restart.boot) is not None:
        if boot.get("came_back"):
            return Read(Standing(DONE, word="Came back", url=url))
        units = ", ".join(boot.get("units_failed") or ())
        return Read(Standing(FAILED, units, word=f"systemd says {boot.get('system_state')}", url=url))
    said = [standing(run) for run in after]
    if (live := next((each for each in said if each.state in (QUEUED, RUNNING)), None)) is not None:
        return Read(live)
    # Every check since it came back ended, and none stated how it started.
    failed = next((each for each in said if each.state == FAILED), None)
    return Read(failed or Standing(FAILED, word="No boot reading", url=url)) if said else Read(Standing(IDLE))


def _readied(restart: Restart) -> bool:
    """Whether a check before it looks into the restart: one adopted for its machine, or one that counted its locks."""

    return bool(restart.checkers(boot=False)) or any(_locks(run) for run in restart.checks)


def _verifies(restart: Restart) -> bool:
    return bool(restart.checkers(boot=True) or restart.rechecks)


# HQ asks it as the machine's reading first shows the flag (``ask_due``), and a check runs in a minute.
READY = StepSpec("Ready", _ready, HOST, waiting="Once HQ checks", stalls_after=timedelta(hours=1), applies=_readied)
SCHEDULE = StepSpec("Schedule", _schedule, HOST, asked=PERSON)
# A restart that has not started an hour past its time has stalled.
SCHEDULED = StepSpec("Scheduled", _scheduled, HOST, asked=SCHEDULE, stalls_after=timedelta(hours=1))
BACK = StepSpec("Back", _back, HOST, asked=SCHEDULED)
VERIFIED = StepSpec("Verified", _verified, HOST, waiting="Once HQ checks", asked=BACK, applies=_verifies)


@projected
def _states() -> dict[str, RebootState]:
    """Each machine's restart state by its node: the newer of its readings,
    as the finding about it says (``findings.reboot``)."""

    machine = machine_nodes()
    found: dict[str, RebootState] = {}
    for row in (RebootState, EdgeRebootState):
        for snapshot in snapshots_of(row.KIND):
            for item in row.rows(snapshot):
                node = placed({}, machine, snapshot.controller_id, item.through).id
                if (held := found.get(node)) is None or item.read_at > held.read_at:
                    found[node] = item
    return found


@projected
def _filed_keys() -> frozenset[str]:
    return frozenset(Filing.objects.filter(sequence=NAME).values_list("key", flat=True))


def _subjects() -> dict[str, Restart]:
    """Each machine's restart while its reading shows the flag, and each one work was filed under."""

    states = _states()
    found = {
        each.key: each
        for node, state in states.items()
        if state.pending and state.since
        for each in (Restart(node, state.since, state),)
    }
    for key in _filed_keys():
        node, _, since = key.rpartition("@")
        found.setdefault(key, Restart(node, since, states.get(node)))
    return found


def _offering(capability: str, _reader: Principal, key: str = "") -> dict[str, Named]:
    """Each restart offering a run of ``capability`` now, with the machine
    its form opens holding: an adopted check of it while its machine waits,
    and an adopted fix while its schedule is the person's."""

    found = next((each for each in operation_registry().values() if capability_name(each.id) == capability), None)
    if found is None or RULE not in (*found.fixes, *found.investigates):
        return {}
    return {
        name: {"hosts": (restart.host,)}
        for name, restart in RESTART.now().items()
        if key in ("", name) and restart.waiting and restart.host in reachable(found)
        if RULE in found.investigates
        or ((yours := RESTART.of(restart, name).yours) is not None and yours.title == SCHEDULE.title)
    }


def _row_of(finding: Finding) -> str:
    state = _states().get(finding.subject) if finding.rule == RULE else None
    return Restart(finding.subject, state.since, state).key if state and state.pending and state.since else ""


def _about(restart: Restart) -> str:
    """Its row's title: the machine's restart, and once its check found it back, that it ended well."""

    verified = restart.back is not None and bool((restart.boot or {}).get("came_back"))
    return f"{restart.host}: {'Restarted and verified' if verified else 'Restart'}"


# The example estate's machine, waiting since the moment its restart sets name (``example_estate.automation``).
_WAITING = "machine:docker-host-01@2026-12-01T03:00:00Z"

RESTART = SequenceSpec(
    NAME,
    (READY, SCHEDULE, SCHEDULED, BACK, VERIFIED),
    about=_about,
    subjects=_subjects,
    offering=_offering,
    row_of=_row_of,
    examples={
        "unread": Example("restart-unread", _WAITING, READY, IDLE, row="waiting"),
        "ready": Example("restart-ready", _WAITING, SCHEDULE, IDLE, SCHEDULE, row="run"),
        "blocked": Example("restart-blocked", _WAITING, READY, FAILED, row="run"),
        "asked": Example("restart-asked", _WAITING, SCHEDULE, IDLE, row="approve"),
        "refused": Example("restart-refused", _WAITING, SCHEDULE, FAILED, SCHEDULE, row="run"),
        "scheduled": Example("restart-scheduled", _WAITING, SCHEDULED, IDLE, row="waiting"),
        "cancelled": Example("restart-cancelled", _WAITING, SCHEDULE, IDLE, SCHEDULE, row="run"),
        "verifying": Example("restart-verifying", _WAITING, VERIFIED, RUNNING, row="waiting"),
        "verified": Example("restart-verified", _WAITING, row="yours"),
    },
)


# What the person does while HQ's work moves a restart on, and about a lock that blocks one.
_UNDER_WAY = Yours(UNLESS_STALLED, "A restart takes down everything on the machine, so HQ checks it before and after.")
_BLOCKED = Yours(
    Do("Release each lock that refuses a shutdown, then run its check again.", label="Refresh"),
    "A restart takes down everything on the machine, so HQ checks it before and after.",
)
_ASKED = Yours(Do("Approve or reject the restart asked for.", label="Open request"), HELD)


def _speaks(restart: Restart, finding: Finding) -> Finding:
    """``finding``, of a machine that waits on ``restart``, as that restart
    stands: the press of the step that is the person's, the work moving it
    while HQ's is under way, and what failed where a step did, in the words
    its work said it in."""

    way = RESTART.of(restart, restart.key)
    if (at := way.at) is None or at.title == SCHEDULED.title:
        return finding
    if at.standing.state == FAILED:
        lead = _host_change(restart.host) if at.title == SCHEDULE.title else None
        return replace(
            finding,
            gist=ended(dotted(at.said, at.detail)),
            primary=lead or (opens(f"Open {lower_first(at.title)}", at.standing.url) if at.standing.url else None),
            remedy=None if way.yours else _BLOCKED,
            fixes=finding.fixes if way.yours else _again(restart),
        )
    if way.yours:
        return finding
    if at.standing.word == "Asked":
        return replace(finding, remedy=_ASKED, fixes=())
    return replace(finding, under_way=at.standing, remedy=_UNDER_WAY, fixes=())


def _again(restart: Restart) -> tuple[Does, ...]:
    """The press of each check whose run found a lock, filed under the restart, to check again once it is released."""

    blocked = dict.fromkeys(str((run.input or {}).get("operation", "")) for run in restart.checks if _locks(run))
    return tuple(
        Does(name, url=RESTART.press_url(restart.key, name, hosts=(restart.host,)))
        for name in map(capability_name, blocked)
    )


def _host_change(host: str) -> ActionLink | None:
    """The preview of a merged change that waits for a person to apply it on ``host``, where one does."""

    for key, way in HEAD.now().items():
        if way.manifest is None or not way.manifest.admits("machine", host):
            continue
        if (yours := HEAD.of(way, key).yours) is not None and yours.standing.url:
            return opens(f"Open {lower_first(yours.title)}", yours.standing.url)
    return None


def swept(kinds: Iterable[str], *, principal: Principal) -> None:
    """Ask each check a restart waits on once a sweep stored a machine's restart reading."""

    if {REBOOT_KIND, EDGE_REBOOT_KIND} & set(kinds):
        ask_due(principal=principal)


def ask_due(*, principal: Principal) -> None:
    """Ask, as HQ, ``principal``, each check a restart waits on: once its
    machine's reading first shows the flag, and again once it shows it gone,
    each check once for each, filed under its restart."""

    for key, restart in RESTART.now().items():
        if restart.waiting and not restart.checks:
            phase, checks = _READY, restart.checkers(boot=False)
        elif restart.back is not None and not restart.rechecks:
            phase, checks = _BACK, restart.checkers(boot=True)
        else:
            continue
        for manifest in checks:
            once = f"{_once(key, phase)}{manifest.id}"
            queue_read(manifest, principal=principal, once=once, hosts=(restart.host,), flows=(RESTART.flow(key),))


def _once(key: str, phase: str) -> str:
    """What HQ's checks of the restart ``key`` in ``phase`` are each queued once for, before the check's id."""

    return f"{NAME}:{key}:{phase}:"


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows HQ's machines declare."""

    return (UNIT_WAY, RESTART)
