"""One pass of the automation worker: claim a run or a scan, hold a run's lease while it runs, and report how it ended.

The runner and the scan are handed in, so a test runs the whole pass with
fakes. The worker stops when HQ answers that the run is no longer to go on, and
never for want of an answer; past the timeout, ansible-runner stops it.
"""

import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Protocol

from hq_bridge.protocol import STATED_PART

from . import contract, logins, tracing
from .bridge import BridgeError, BridgeRefused
from .claim import (
    SCAN_ACTION,
    TRY_LOGINS_ACTION,
    Claimed,
    Installed,
    Reach,
    Refused,
    Run,
    bind,
    capabilities,
    claimed,
)
from .events import (
    LOGIN_REFUSED,
    MESSAGE_LIMIT,
    STARTED,
    Event,
    Stated,
    Stopped,
    Tasks,
    bounded,
    from_ansible,
    learned,
    stated,
    strike,
    struck_all,
    struck_event,
)
from .journal import Journal
from .preview import Preview, kept

# How long HQ leases a claim and each renewal, how often a running run renews
# it, and how soon a call HQ did not answer is made again.
LEASE_SECONDS = contract.limit("LeaseSeconds", "default")
RENEW_EVERY_SECONDS = 40
RETRY_SECONDS = 5

# How a run ended (the contract's ``RunOutcome``), which HQ words its result from.
SUCCEEDED = "succeeded"
TASK_FAILED = "task_failed"
UNREACHABLE = "unreachable"
KEY_REFUSED = "key_refused"
ERRORED = "errored"
TIMED_OUT = "timed_out"
CANCELLED = "cancelled"
PAUSED = "paused"
LEASE_LOST = "lease_lost"
REFUSED = "refused"
UNKNOWN = "unknown"


def ending(kind: str, *, task: str = "", host: str = "", message: str = "") -> dict[str, str]:
    """A ``RunOutcome``: how a run ended, with the task and machine it failed
    on and the ending's own words where it has them."""

    # Cut to the contract's bound as ``events`` cuts a task's message.
    said = message if len(message) <= MESSAGE_LIMIT else message[: MESSAGE_LIMIT - 1] + "…"
    return {"ending": kind, "task": task, "host": host, "message": said}


class Bridge(Protocol):
    def claim(self, controller_id: str, *, profile: str, capabilities: Sequence[str], attempt: str) -> dict[str, Any]:
        """Claim the next queued run of ``profile`` this worker can do, under a lease."""

    def renew(self, controller_id: str, operation: str, *, progress: Mapping[str, Any]) -> dict[str, Any]:
        """Extend the lease on a claimed run, with its tasks so far (``RunProgress``)."""

    def report(self, controller_id: str, operation: str, report: Mapping[str, Any]) -> dict[str, Any]:
        """Send how a claimed run or scan ended."""


@dataclass(frozen=True, slots=True)
class Ran:
    """How a run ended: ansible-runner's final status (``successful``,
    ``failed``, ``timeout``, ``canceled``), and each file its playbook wrote
    of what it changes (``preview.handed``)."""

    status: str
    preview: Mapping[str, bytes | None] = field(default_factory=dict)


class Runner(Protocol):
    """Runs one bound run, passing each Ansible event to ``on_event`` and asking
    ``should_stop`` as it goes, and stopping it once its procedure's timeout
    passes."""

    def __call__(
        self, run: Run, *, on_event: Callable[[Mapping[str, Any]], None], should_stop: Callable[[], bool]
    ) -> Ran:
        """Run ``run`` and answer how it ended."""


# Reads the source at the tip of its default branch and answers its catalog
# (``catalog.scan``); it may refuse.
Scan = Callable[[], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class Outcome:
    """How one pass ended: the operation it reported on and what it said."""

    operation: str
    report: dict[str, Any]
    # Why HQ refused the report, which ended the operation; empty once it took it.
    refused: str = ""


class _Hold:
    """The run's lease, renewed as it runs with its tasks so far, and why it was told to stop.

    ansible-runner asks ``should_stop`` every few seconds on the thread that
    passes each event, so a task's start or outcome reaches HQ by the next
    ask, carried by a renewal: the one call a worker makes about a run under way.
    """

    def __init__(
        self, bridge: Bridge, controller_id: str, run: Run, clock: Callable[[], float], secrets: frozenset[str]
    ) -> None:
        self._bridge = bridge
        self._controller_id = controller_id
        self._run = run
        self._clock = clock
        self._secrets = secrets
        # When it next renews with no task to tell of, and before when it asks nothing.
        self._due = clock() + RENEW_EVERY_SECONDS
        self._quiet_until = clock()
        self.tasks = Tasks()
        # How the run ended once it was told to stop (``ending``).
        self.stopped: dict[str, str] | None = None
        # The run's span, which ansible-runner's thread asks this on.
        self.span: Any = None

    def should_stop(self) -> bool:
        if self.stopped is not None:
            return True
        now = self._clock()
        if now >= self._quiet_until and (self.tasks.changed or now >= self._due):
            self._renew(now)
        return self.stopped is not None

    def told(self) -> None:
        """Tell HQ the tasks it has yet to hear once the playbook has ended;
        whether it may go on no longer matters."""

        if self.tasks.changed:
            self._say()

    def _say(self) -> dict[str, Any]:
        return self._bridge.renew(self._controller_id, self._run.operation, progress=self.tasks.progress())

    def _renew(self, now: float) -> None:
        try:
            answer = self._say()
        except BridgeRefused as exc:
            self.stopped = ending(LEASE_LOST, message=strike(str(exc), self._secrets))
            return
        except BridgeError:
            # HQ restarting: the playbook goes on, since stopping it leaves a
            # machine half changed.
            self._quiet_until = now + RETRY_SECONDS
            return
        self._due = now + RENEW_EVERY_SECONDS
        tracing.event(self.span, "lease renewed")
        if answer.get("continue") is not True:
            self.stopped = ending(CANCELLED if answer.get("reason") == "Cancelled" else PAUSED)


def _scanned(generation: int, *, message: str, reason: str = "") -> dict[str, Any]:
    """A scan's report: whether it read the source (a refusal's ``reason`` where not), in a line."""

    report: dict[str, Any] = {"success": not reason, "observed_generation": generation, "message": message}
    if reason:
        report["conditions"] = [{"type": "Degraded", "status": True, "reason": reason, "message": message}]
    return report


def _ran(
    generation: int,
    outcome: dict[str, str],
    *,
    left_out: str = "",
    stated: Mapping[str, Any] | None = None,
    preview: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """A run's report: how it ended, what the report leaves out, what its
    playbook stated and what it wrote of each machine's changes."""

    report: dict[str, Any] = {
        "success": outcome["ending"] == SUCCEEDED,
        "observed_generation": generation,
        "message": left_out,
        "outcome": outcome,
    }
    if stated:
        report["stated"] = dict(stated)
    if preview:
        report["preview"] = dict(preview)
    return report


def _left_out(left_out: Mapping[str, int], one: str, many: str) -> str:
    """What a run's report says of the parts it leaves out, each ``one`` part or ``many``, and why."""

    if not left_out:
        return ""
    total = sum(left_out.values())
    said = ", ".join(f"{count} {why}" for why, count in left_out.items())
    parts = f"1 {one} is" if total == 1 else f"{total} {many} are"
    return f"{parts} not reported: {said}."


# The task outcomes that say why a failed run failed, so a run with none of
# them failed before any task did.
_FAILED = {"failed": TASK_FAILED, "unreachable": UNREACHABLE, LOGIN_REFUSED: KEY_REFUSED}


def _ended(run: Run, status: str, result: str | None, events: Sequence[Event], stopped: str | None) -> dict[str, str]:
    """How a run ansible-runner ended as ``status`` ended (``ending``).

    One that succeeded ran a task on each of its machines, which Ansible
    does not ask of a playbook whose plays match none of them, and carries the
    result its playbook stated, if any; one that failed names its first task to fail, or machine unreached or that
    refused the key of the login it names, else the error Ansible stopped it
    with (``events.Stopped``).
    """

    if status == "successful":
        ran = {name for event in events for name in (event.host, event.play_host)}
        if idle := [host for host in run.hosts if host not in ran]:
            return ending(ERRORED, message=f"No task ran on {', '.join(idle)}.")
        return ending(SUCCEEDED, message=result or "")
    if status == "timeout":
        return ending(TIMED_OUT)
    failed = next((event for event in events if event.outcome in _FAILED), None)
    if failed is not None:
        kind = _FAILED[failed.outcome]
        login = run.logins.get(failed.host)
        return ending(
            kind,
            task=failed.task if kind == TASK_FAILED else "",
            host=failed.host,
            message=login.user if kind == KEY_REFUSED and login is not None else "",
        )
    return ending(ERRORED, message=stopped or f"ansible-runner ended it as {status}.")


def _finish(
    run: Run, status: str, hold: _Hold, said: Stated | None, stopped: str | None, preview: Preview
) -> dict[str, Any]:
    events = hold.tasks.every
    unlisted = bounded(events)[1]
    outcome = hold.stopped or _ended(run, status, said.result if said else None, events, stopped)
    left_out = " ".join(
        line
        for line in (
            f"{unlisted} task outcomes that were fine or skipped are not listed." if unlisted else "",
            _left_out(said.left_out, *_STATED_PARTS) if said is not None else "",
            _left_out(preview.left_out, *_PREVIEW_PARTS),
        )
        if line
    )
    return _ran(
        run.generation, outcome, left_out=left_out, stated=said.as_report() if said else None, preview=preview.texts
    )


# What a part left out of a report is, one and many.
_STATED_PARTS = (f"part {STATED_PART}", f"parts {STATED_PART}")
_PREVIEW_PARTS = ("file of what the playbook changes", "files of what the playbook changes")


def run_claimed(
    bridge: Bridge,
    controller_id: str,
    run: Run,
    runner: Runner,
    clock: Callable[[], float],
    secrets: Collection[str] = (),
) -> tuple[dict[str, Any], _Hold]:
    """Run ``run`` under its held lease and answer the report it ends with, and its hold,
    struck of ``secrets``, of its secret parameters and of its key paths, and
    stating and handing over what it wrote only about ``run``'s own machines
    (``events.stated``, ``preview.kept``)."""

    secrets = learned(run.parameters) | frozenset(secrets) | {str(target.identity) for target in run.logins.values()}
    hold = _Hold(bridge, controller_id, run, clock, secrets)
    said: list[Stated] = []
    stopped = Stopped(run.procedure.project_dir)

    def on_event(event: Mapping[str, Any]) -> None:
        event = struck_event(event, secrets)
        stopped.read(event)
        if (found_stated := stated(event, run.hosts)) is not None:
            said.append(found_stated)
        found = from_ansible(event, run.logins)
        if found is not None:
            hold.tasks.add(found)
            # The outcome's host, task and outcome; never its message.
            if found.outcome != STARTED:
                tracing.event(hold.span, found.outcome, **{"ansible.host": found.host, "ansible.task": found.task})

    with tracing.span("ansible-runner", **{"hq.procedure": run.procedure_id, "hq.hosts": len(run.hosts)}) as ran:
        hold.span = ran
        ran = runner(run, on_event=on_event, should_stop=hold.should_stop)
        tracing.note(**{"ansible.status": ran.status})
    preview = kept(ran.preview, run.hosts, secrets)
    report = _finish(run, ran.status, hold, said[-1] if said else None, stopped.message, preview)
    if hold.stopped is not None:
        tracing.note(**{"hq.stopped": hold.stopped["ending"]})
    return report, hold


def scan_claimed(claim: Claimed, scan: Scan, secrets: Collection[str] = ()) -> dict[str, Any]:
    """Read the source ``claim`` asks about and answer the report carrying its
    catalog, struck of ``secrets``.

    A scan changes nothing, so a scan a crash cut short is read again rather
    than reported unknown: the journal never records one as started.
    """

    with tracing.span("scan source"):
        try:
            catalog = scan()
        except Refused as refused:
            message = strike(refused.message, secrets)
            return _scanned(claim.generation, message=message, reason=refused.reason)
        tracing.note(**{"hq.procedures": len(catalog["procedures"])})
    message = f"Read commit {catalog['revision'][:12]} on {catalog['branch']}: {len(catalog['procedures'])} playbooks."
    report = _scanned(claim.generation, message=strike(message, secrets))
    report["catalog"] = struck_all(dict(catalog), secrets)
    return report


def logins_claimed(claim: Claimed, profile: str, reach: Reach, secrets: Collection[str] = ()) -> dict[str, Any]:
    """Try ``profile``'s login to each machine ``claim`` names, and answer the
    report carrying what each did with its key. Nothing runs on a machine, so
    a try a crash cut short is asked again rather than reported unknown."""

    with tracing.span("try logins"):
        try:
            found = logins.tried(logins.machines(claim), profile, reach, secrets)
        except Refused as refused:
            return _scanned(claim.generation, message=strike(refused.message, secrets), reason=refused.reason)
    # HQ words what it found from the logins themselves (``automation_logins.record_logins``).
    report = _scanned(claim.generation, message="")
    report["logins"] = found
    return report


def _until_heard(
    call: Callable[[], object], clock: Callable[[], float], sleep: Callable[[float], None], *, again: bool = False
) -> None:
    """Make ``call`` until HQ answers it, for as long as a lease stands. One
    HQ refuses after a try whose answer was lost, or made ``again``, it may
    have taken then."""

    until = clock() + LEASE_SECONDS
    while True:
        try:
            call()
        except BridgeRefused:
            if not again:
                raise
        except BridgeError:
            if clock() >= until:
                raise
            again = True
            sleep(RETRY_SECONDS)
            continue
        return


def work_once(
    bridge: Bridge,
    *,
    controller_id: str,
    profile: str,
    installed: Installed,
    reach: Reach,
    journal: Journal,
    runner: Runner,
    scan: Scan,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    secrets: Collection[str] = (),
) -> Outcome | None:
    """Claim one run or scan and see it through to its report; None when nothing waits.

    Only runs of ``profile``, the one whose logins this worker is lent, are
    claimed. ``installed`` resolves the procedure a run names and ``reach`` the
    connection to each of its machines; ``scan`` reads the source a scan asks
    about. ``secrets`` are struck from the report wherever they appear, as a
    run's own secrets are.
    """

    with tracing.span("automation pass", **{"hq.capabilities": ",".join(capabilities(profile))}):
        outcome = _pass(
            bridge,
            controller_id=controller_id,
            profile=profile,
            installed=installed,
            reach=reach,
            journal=journal,
            runner=runner,
            scan=scan,
            clock=clock,
            sleep=sleep,
            secrets=secrets,
        )
        if outcome is not None:
            tracing.note(**{"hq.operation.id": outcome.operation, "hq.ok": outcome.report["success"] is True})
        return outcome


def _pass(
    bridge: Bridge,
    *,
    controller_id: str,
    profile: str,
    installed: Installed,
    reach: Reach,
    journal: Journal,
    runner: Runner,
    scan: Scan,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    secrets: Collection[str],
) -> Outcome | None:
    entry = journal.begin()
    if entry.report is not None:
        # A run that ended and HQ never heard of: its report, before anything else is
        # claimed. One HQ fails on while it answers claims gives way to the next run.
        with suppress(BridgeError):
            _until_heard(partial(bridge.report, controller_id, entry.operation, entry.report), clock, sleep, again=True)
            journal.clear()
            return Outcome(entry.operation, entry.report)
    pending = bridge.claim(
        controller_id,
        profile=profile,
        capabilities=capabilities(profile),
        attempt=entry.attempt,
    )
    try:
        claim: Claimed | None = claimed(pending)
    except Refused:
        journal.clear()
        raise
    if claim is None:
        journal.clear()
        return None
    if claim.action == SCAN_ACTION:
        report = scan_claimed(claim, scan, secrets)
    elif claim.action == TRY_LOGINS_ACTION:
        report = logins_claimed(claim, profile, reach, secrets)
    elif entry.operation == claim.operation:
        report = entry.report or _ran(claim.generation, ending(UNKNOWN))
    else:
        try:
            run = bind(claim, installed, reach)
        except Refused as refused:
            report = _ran(claim.generation, ending(REFUSED, message=strike(refused.message, secrets)))
        else:
            entry = journal.started(entry, claim.operation)
            report, hold = run_claimed(bridge, controller_id, run, runner, clock, secrets)
            journal.finished(entry, report)
            _until_heard(hold.told, clock, sleep, again=True)
    refusal = ""
    try:
        _until_heard(partial(bridge.report, controller_id, claim.operation, report), clock, sleep)
    except BridgeRefused as refused:
        # HQ ended this one with why, so the next is claimed.
        refusal = strike(str(refused), secrets)
    journal.clear()
    return Outcome(claim.operation, report, refusal)
