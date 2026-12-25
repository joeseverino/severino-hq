"""When the controller should sweep, and how it hears that there is work.

Applying a queued operation should happen the moment it is asked for, and
sweeping records that change monthly should not, so the two run on different
clocks. HQ records when each provider was last swept and answers "is one
due?"; the controller pulls and executes, so the web process holds no provider
credential and a compromise of it reaches no provider and opens no shell.
"""

import os
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from threading import local
from typing import Annotated, Any, Final, Literal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone
from django.utils.text import get_text_list
from pydantic import Field, GetJsonSchemaHandler
from pydantic_core import CoreSchema

from hq.domains.control_plane.models import (
    OPERATION_LAPSE,
    DashboardRefreshRequest,
    ManagedResource,
    OperationRequest,
    ProviderConnection,
    ReadRequest,
)
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND, SOURCE_KIND
from hq.platform.core.duties import Duty, earliest
lazy from hq.domains.control_plane.bridge_contract import declared_names
lazy from hq.domains.control_plane.connection_kinds import LOGS_IN
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.observations.github import REPOSITORY_KIND
lazy from hq.domains.control_plane.provider_adapters.github import KIND as GITHUB_KIND
lazy from hq.domains.control_plane.providers import (
    PROVIDERS,
    STORED_KINDS,
    enabled_controller_actions,
    record_fingerprint,
    record_type,
    registry_label,
)
lazy from hq.platform.core.attribution import queued_in
lazy from hq.platform.core.audit import say_on_save
lazy from hq.platform.core.database import newest

from . import readings, unit_timers
from .absence import NOT_SET_UP
from .action_links import READ_NOW_CAPABILITY
from .answer_clock import reached
from .asks import Asked, AskedAnswer, Standing, asked_read
from .command_fields import AmongNow, Choices, Describe, Names
from .contracts import Effect
from .derivations import asked_ahead
from .doors import hq_asks
from .freshness import CONTROLLER, READ_AGAIN, Freshness, freshness
from .integration_specs import CapabilitySpec, requested
from .labels import say
from .moments import Age
from .projection import projected
from .read_requests import connection_providers, forced_kinds
from .record_errors import Sentence, worded
from .refusal_codes import Code
from .security import Capability
from .tone import Tone, Toned
lazy from . import derived_inputs, outbound_work, reading_due, release_snapshots
lazy from .automation_runs import READ_PROFILE, claimant
lazy from .controller import claimable, schedules
lazy from .facts import stored_snapshots
lazy from .inbound_events import SILENT_AFTER as CHANNEL_SILENT_AFTER, covers, falls_silent
lazy from .page_reads import here
lazy from .sweep_verdict import asked as rows_asked, oldest_sweep, sweep_due

# A kind HQ stores readings of. Read as a schema is first built, so declaring
# the command loads no registry.
type SweptKind = Annotated[str, Choices([(kind, registry_label(kind)) for kind in sorted({*OBSERVATIONS, *PROVIDERS})])]


def _kinds_here() -> Iterable[str]:
    return (kind for kind in STORED_KINDS if here((kind,)))


@dataclass(frozen=True, slots=True)
class ControllerSweepCommand:
    """A wake-up request; with subjects, those are read on the next pull.

    Each of ``connection_refs`` forces every kind its credential reads, each of
    ``kinds`` that kind, and ``every_connection`` the whole sweep, alone. A
    page's Refresh names every subject its problems rest on, in one call.
    """

    connection_refs: Annotated[
        tuple[str, ...],
        Names("connections"),
        Field(title="Connections"),
        Describe("The connections to read now, every type each one's credential reads."),
    ] = ()
    kinds: Annotated[
        tuple[SweptKind, ...],
        Names("readings"),
        AmongNow(_kinds_here),
        Field(title="Types of reading"),
        Describe("The types of reading to read now, from every connection."),
    ] = ()
    every_connection: Annotated[bool, Describe(api="Read every connection now.")] = False

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        # The rule ``_read_refs`` holds, which no field can say alone:
        # every connection names no connection or type besides.
        declared: dict[str, Any] = handler(schema)
        handler.resolve_ref_schema(declared)["anyOf"] = [
            {"properties": {"every_connection": {"const": False}}},
            {"properties": {"connection_refs": {"maxItems": 0}, "kinds": {"maxItems": 0}}},
        ]
        return declared


def _seconds(name: str) -> int:
    return max(0, int(getattr(settings, name)))


def _path(name: str, filename: str) -> Path:
    configured = getattr(settings, name).strip()
    if configured:
        return Path(configured)
    # Beside the database, which is the volume both sides share. Anywhere else
    # is visible in the container and invisible from the host, which is the one
    # place the watcher runs.
    return Path(settings.DATABASES["default"]["NAME"]).parent / filename


# When this process last served a person, on HQ's clock. Held in memory,
# since a GET has no effect and the process that serves is the one that asks
# (``derived_inputs``, the bridge's ``pass-due``): a restart forgets use until
# the next request.
_used: datetime | None = None
# What the controller's arrival is noted as (``readings.note``): a row, so
# every process on the database sees it.
_CONTROLLER = "controller"
# A worker claims until nothing waits, so one pass claims several times, and
# a write a minute says all an age is worded in.
_NOTED_EVERY = timedelta(minutes=1)


def _active_window() -> timedelta:
    return timedelta(seconds=_seconds("SEVERINO_ACTIVE_WINDOW_SECONDS"))


def note_activity() -> None:
    """Record that somebody is using HQ, on every request."""

    global _used
    last, _used = _used, timezone.now()
    if last is None or reached(last + _active_window()):
        # Somebody arrived after a quiet spell: the sweep's interval shortens.
        wake()


def recently_used() -> bool:
    """Whether HQ has been used inside the active window."""

    if asked_ahead():
        # Asked on behalf of the next request, which is itself use.
        return True
    last = _used
    # On the derivations' clock, which holds the answer until the window closes.
    return last is not None and not reached(last + _active_window())


def note_controller() -> None:
    """Record that the controller reached HQ, on the call every real run makes.

    It shows what no sweep record can: a controller that stopped arriving,
    which otherwise looks like a quiet estate.
    """

    readings.note(_CONTROLLER, every=_NOTED_EVERY)


# The host also starts a pass this long after the last one ended, to catch a
# doorbell rung while the host was off, a claim whose controller died, and the
# day's automatic work.
CONTROLLER_FLOOR = unit_timers.span("severino-hq-controller.timer", "OnUnitInactiveSec")

# A healthy controller arrives at least once per floor; the second floor allows
# for a long pass.
CONTROLLER_SILENT_AFTER: timedelta = 2 * CONTROLLER_FLOOR


# What each worker that pulls HQ's work is called in a sentence about it.
CONTROLLER_NAMED: Final = "controller"
PLAYBOOK_WORKER_NAMED: Final = "playbook worker"


class WorkerState(Toned):
    """Whether a worker that pulls HQ's work arrives, as its one state says it."""

    ONLINE = "online", Tone.GOOD
    SILENT = "silent", Tone.ATTENTION
    # Never run is known to be neither online nor silent.
    NOT_CONFIGURED = NOT_SET_UP.why, Tone.NEUTRAL
    # Never heard from, though it is always there: one that speaks only when
    # something happens.
    UNHEARD = "nothing yet", Tone.NEUTRAL


@dataclass(frozen=True, slots=True)
class WorkerStanding:
    """When a worker that pulls HQ's work (the controller, or HQ's playbook
    worker) last reached HQ, and whether that is too long ago."""

    # When it last arrived, once that matters to the answer reading it
    # (``readings.Heard``): withheld while it reports, in an answer keyed on
    # whether it does.
    seen_at: datetime | None
    silent: bool
    known: bool = False
    named: Sentence = worded(CONTROLLER_NAMED)
    # What never heard from means of it.
    unheard: WorkerState = WorkerState.NOT_CONFIGURED
    # When it last took work, for a worker that claims it.
    claimed_at: datetime | None = None

    @classmethod
    def heard(
        cls, seen_at: datetime | None, silent_after: timedelta, *, holding: bool = False, **said: Any
    ) -> WorkerStanding:
        """A worker last seen at ``seen_at``, silent once ``silent_after``
        passes with no arrival unless it is ``holding`` work it took. One never
        seen is never silent."""

        silent = seen_at is not None and not holding and reached(seen_at + silent_after)
        return cls(seen_at=seen_at, silent=silent, known=seen_at is not None, **said)

    @classmethod
    def beat(cls, heard: readings.Heard, **said: Any) -> WorkerStanding:
        """A worker by its heartbeat, judged by its own window (``silent_after``)."""

        return cls(seen_at=heard.at, silent=heard.overdue, known=True, **said)

    @property
    def heartbeat(self) -> Freshness:
        """Its arrival as the controller's heartbeat, whose moment its fact says."""

        return freshness(CONTROLLER, self.seen_at)

    @property
    def state(self) -> WorkerState:
        if self.silent:
            return WorkerState.SILENT
        return WorkerState.ONLINE if self.known else self.unheard

    @property
    def takes_reads(self) -> bool:
        """Whether a read asked for now will be read: a controller reaches
        this HQ, and has lately."""

        return self.known and not self.silent

    @property
    def absent(self) -> bool:
        """Whether work asked of it now would wait: ``cannot``'s question,
        asked without wording how late it is, so it holds until it next
        changes and never only until the wording does."""

        return not self.takes_reads

    def cannot(self, doing: Sentence) -> Sentence:
        """Why work asked of it now would wait for nothing, as the sentence
        a refusal says ("Cannot refresh: no controller reports to this HQ."),
        or, with ``doing`` empty, what work already queued for it waits for:
        nothing expires a queued run, so it starts once one reports ("Starts
        when a playbook worker reports; 3 hours since one last did."). "" while it
        reports. The one wording of an absent or late worker, whichever
        worker it is."""

        if not self.absent:
            return worded("")
        named = self.named
        if self.seen_at is None:
            if not doing:
                return worded(say(t"Starts when a {named} reports; none ever has."))
            return worded(say(t"Cannot {doing}: no {named} reports to this HQ."))
        # Kept as the moment it was, worded as an age wherever it is drawn.
        late = Age("length", self.seen_at)
        if not doing:
            return worded(say(t"Starts when a {named} reports; {late} since one last did."))
        return worded(say(t"Cannot {doing}: {late} since a {named} last reported."))


def controller_standing() -> WorkerStanding:
    """The controller's last arrival, by the heartbeat only its own calls write:
    HQ takes readings too, so none of those says a controller has run. Never
    seen is unknown, not silent: an installation with no controller has
    nothing to be late."""

    beat = heard(_CONTROLLER)
    return WorkerStanding(seen_at=None, silent=False) if beat is None else WorkerStanding.beat(beat)


def heard(name: str) -> readings.Heard | None:
    """When the worker or channel noted as ``name`` last arrived, judged
    overdue or not; None for never."""

    return readings.heard_once(_judged).get(name)


def _judged(withheld: bool) -> tuple[readings.Heard, ...]:
    return derived_inputs.judgment() if withheld else readings.judged(silent_after)


def silent_after(name: str) -> timedelta:
    """How long after its last arrival a worker or channel noted as ``name``
    (``readings.note``) is overdue: two of its own intervals."""

    if name == _CONTROLLER:
        return CONTROLLER_SILENT_AFTER
    if name.startswith(f"{AUTOMATION}."):
        return AUTOMATION_SILENT_AFTER
    return CHANNEL_SILENT_AFTER


# HQ's playbook workers' arrivals, one per privilege profile, each a reading
# rather than a file beside the controller's: the findings and the queue that
# say one is absent are derived from rows (``derivations``), so a row is what
# moves them when it arrives.
AUTOMATION = "automation"
# The host starts the workers this long after the last ended, as well as at
# its doorbell.
AUTOMATION_FLOOR = unit_timers.span("severino-hq-automation.timer", "OnUnitInactiveSec")
# A worker that arrives arrives at least once per floor; the second floor
# allows for one that started late. One holding a run renews its lease instead.
AUTOMATION_SILENT_AFTER = 2 * AUTOMATION_FLOOR
# The work only HQ's playbook workers claim, by its record's kind, each with
# a page of its own: a playbook's runs and the tries of the logins they play
# as, and the source's scans. The controller takes the rest.
WORKER_WORK = (
    (OPERATION_KIND, OperationRequest.Action.RUN),
    (OPERATION_KIND, OperationRequest.Action.TRY_LOGINS),
    (SOURCE_KIND, OperationRequest.Action.SCAN),
)
AUTOMATION_WORK = tuple(action for _kind, action in WORKER_WORK)


def _automation(profile: str) -> str:
    """What the arrival of the worker lent ``profile``'s logins is noted as (``readings.note``)."""

    return f"{AUTOMATION}.{profile}"


def automation_heartbeat(profile: str) -> str:
    """The reading that holds when the worker lent ``profile``'s logins last arrived."""

    return readings.heartbeat(_automation(profile))


def note_automation(profile: str) -> None:
    """Record that the playbook worker lent ``profile``'s logins reached HQ,
    as each of its claims arrives, so a worker that finds nothing to take
    still counts as seen.

    Written only by the bridge's claim over the root-only socket, never by a
    page. It holds a moment and nothing else, so it names no secret.
    """

    readings.note(_automation(profile), every=_NOTED_EVERY)


@projected
def _automation_claims() -> dict[str, tuple[datetime | None, datetime | None]]:
    """Each profile's worker's newest claim, and the last of its live leases
    to run out, read with every other profile's in one query a projection."""

    found: dict[str, tuple[datetime | None, datetime | None]] = {}
    rows = (
        OperationRequest.objects.filter(
            Q(pk__in=newest(OperationRequest, "resource", "action", where="claimed_at IS NOT NULL"))
            # Work no worker ever claimed names its profile too.
            | Q(pk__in=newest(OperationRequest, "resource", "action"))
            | Q(state=OperationRequest.State.CLAIMED),
            action__in=AUTOMATION_WORK,
        )
        .values("resource__spec__privilege")
        .annotate(
            newest=Max("claimed_at"),
            leased=Max("lease__expires_at", filter=Q(state=OperationRequest.State.CLAIMED)),
        )
    )
    for row in rows:
        profile = claimant(row["resource__spec__privilege"])
        held = found.get(profile, (None, None))
        found[profile] = (_later(held[0], row["newest"]), _later(held[1], row["leased"]))
    return found


def _later(one: datetime | None, other: datetime | None) -> datetime | None:
    return max((moment for moment in (one, other) if moment is not None), default=None)


def automation_profiles() -> tuple[str, ...]:
    """Every profile HQ has asked a scan or run of, the read profile's first."""

    return (READ_PROFILE, *sorted(set(_automation_claims()) - {READ_PROFILE}))


def automation_standing(profile: str) -> WorkerStanding:
    """The last arrival of the playbook worker lent ``profile``'s logins: its
    heartbeat, or its newest claim of the scans or runs it takes. Silent once
    two of its timer's floors pass with no arrival, unless it still holds a
    run's lease. Unlike the controller, one never seen is absent: a scan or
    run asked of it waits for nothing, so each is refused while it stands
    (``cannot``)."""

    # The read profile's worker always runs once automation is set up; another
    # runs once a connection lends its profile a login.
    # A profile's name is the operator's, so a refusal says "its profile".
    read = profile == READ_PROFILE
    claimed, leased = _automation_claims().get(profile, (None, None))
    said: dict[str, Any] = {
        "named": worded(PLAYBOOK_WORKER_NAMED if read else f"{PLAYBOOK_WORKER_NAMED} for its privilege profile"),
        "unheard": WorkerState.NOT_CONFIGURED if read else WorkerState.UNHEARD,
        "claimed_at": claimed,
    }
    beat = heard(_automation(profile))
    if beat is not None and not beat.overdue:
        return WorkerStanding.beat(beat, **said)
    return WorkerStanding.heard(
        _later(beat.at if beat is not None else None, claimed),
        AUTOMATION_SILENT_AFTER,
        holding=leased is not None and not reached(leased),
        **said,
    )


def sweep_interval() -> timedelta:
    """How stale a sweep may be before another is worth the calls.

    Adaptive, because the answer depends on whether anybody is looking. In use,
    a view of the estate a few minutes old is the point of having one, and the
    interval stays longer than a sweep takes so the controller is idle, and
    answers its doorbell, between them. Idle, twelve hours of staleness costs
    nothing and saves the calls.
    """

    return quickest_sweep_interval() if recently_used() else slowest_sweep_interval()


def quickest_sweep_interval() -> timedelta:
    """The gap between sweeps while somebody uses HQ."""

    return timedelta(seconds=_seconds("SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS"))


def slowest_sweep_interval() -> timedelta:
    """The longest gap between sweeps the policy permits, whoever is watching.

    The ceiling rather than the current value, for anything that needs a stable
    number: a staleness threshold derived from the live interval moves with
    the thing it is measuring.
    """

    return timedelta(seconds=_seconds("SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS"))


def ssh_probe_interval() -> timedelta:
    """How long a working SSH connection's last answer stays good enough.

    A probe of an SSH connection is a real login: a certificate minted or a key
    offered, a session opened, a command run. That is fine twice a day and not
    fine every minute, which is what the active sweep cadence would make it,
    and a shared host counts those logins, and may act on them. Everything else
    a sweep reads is cheap enough to keep on the sweep's own clock.
    """

    return timedelta(seconds=_seconds("SEVERINO_SSH_PROBE_INTERVAL_SECONDS"))


def carried_connections(controller_id: str, *, failing: bool = False) -> list[str]:
    """Connections that log in to a machine (``ConnectionKind.logs_in``)
    this controller should report without probing again.

    Only ones whose last probe succeeded within ``ssh_probe_interval``, so a
    recovery shows as soon as it happens. ``failing`` carries the failing ones
    too, for a sweep run only because somebody asked for a reading: a host
    refusing a login counts every further attempt, and opening pages must not
    become a login every few minutes against it.
    """

    fresh_since = timezone.now() - ssh_probe_interval()
    probes = ProviderConnection.objects.filter(
        controller_id=controller_id,
        provider__in=LOGS_IN,
        probed=True,
        unreported_at=None,
        observed_at__gte=fresh_since,
    )
    if not failing:
        probes = probes.filter(reachable=True)
    return sorted(probes.values_list("connection_ref", flat=True))


def swept(kind: str) -> bool:
    """Whether the controller's sweep is what reads ``kind``.

    The one place that says so: the sweep's own clock and a page asking for a
    reading both go by it. A kind nothing declares is not swept.
    """

    reading = OBSERVATIONS.get(kind)
    if reading is not None:
        return reading.read_by == "controller" and not reading.on_open
    declared = PROVIDERS.get(kind)
    return declared is not None and declared.sweeps


def own_clock(kind: str) -> timedelta | None:
    """How often ``kind`` is read on a clock of its own, slower than the
    sweep's, or None for a kind every sweep reads: its declaration's, else the
    idle sweep's while events keep it current (``inbound_events.covers``),
    which returns to every sweep on its own once their channel goes silent."""

    reading = OBSERVATIONS.get(kind)
    if reading is not None and reading.every is not None:
        return reading.every
    return slowest_sweep_interval() if swept(kind) and covers(kind) else None


def every_sweep(kind: str) -> bool:
    """Whether every sweep reads ``kind``: swept, and on no slower clock of its
    own. A kind on its own clock is carried by the sweeps between its reads, so
    its age says nothing about whether a sweep is due or has happened."""

    return swept(kind) and own_clock(kind) is None


def _read_refs(command: ControllerSweepCommand) -> tuple[str, ...]:
    """The connections the command forces a read of.

    Fails closed: a ref no controller reported. The command's type holds each
    kind to one HQ stores.
    """

    refs = tuple(dict.fromkeys(ref.strip() for ref in command.connection_refs if ref.strip()))
    if command.every_connection and (refs or command.kinds):
        raise ValidationError({"every_connection": "Name connections and types of reading, or every connection."})
    if unknown := [ref for ref in refs if not connection_providers(ref)]:
        raise ValidationError(
            {"connection_refs": ValidationError(f"No such connection: {', '.join(unknown)}.", code=Code.NOT_FOUND)}
        )
    return refs


def pass_due() -> str:
    """Why the controller should run a pass now, or "" when a pass would find nothing.

    The keeper (`hq.platform.core.ahead`) asks this as a write to what it
    reads commits and when ``next_due`` comes (``ring_when_due``). A
    dashboard reading is the glance pass's, on its own doorbell, so it starts
    no pass here.
    """

    now, verdict = timezone.now(), sweep_due()
    reading_due.TOLD.send_robust(None, asked="pass-due", verdict=verdict)
    # What a controller's claim would take: a playbook's run, work an agent
    # held back, or an apply waiting on a read is no controller's to start.
    if claimable(enabled_controller_actions()).exists():
        return "Work is queued."
    if OperationRequest.objects.filter(OPERATION_LAPSE.q(now)).exists():
        return "Work a controller took did not finish in time."
    if schedules():
        return "The controller has work of its own to queue."
    return str(verdict["reason"]) if verdict["due"] else ""


def next_due() -> datetime | None:
    """The earliest moment a pass comes due with time alone, None when none
    can: the next sweep, a controller's lease running out, a channel going
    silent, which returns what it kept current to every sweep, or a release
    settling (``release_snapshots.settles_at``). What the
    schedule comes due for with time (a renewal window opening, a recheck)
    is queued by the pass the next sweep starts."""

    oldest, now = oldest_sweep(), timezone.now()
    settles = release_snapshots.settles_at()
    return earliest(
        None if oldest is None else oldest + sweep_interval(),
        OPERATION_LAPSE.next(OperationRequest.objects.all(), now),
        falls_silent(),
        settles if settles is not None and settles > now else None,
    )


def ring_when_due() -> datetime | None:
    """Ring the controller if a pass is due, so `pass_due` alone decides, and
    when to ask again with nothing written: now once it rang, which the
    keeper takes as a while, else when one comes due with time alone."""

    if pass_due() and _ring("controller"):
        return timezone.now()
    return next_due()


# Who is asked: the controller (its pass), the glance pass that reads only the
# dashboard's panels, so a refresh never waits behind a sweep under way, and
# HQ's playbook worker, which claims a run over the bridge.
type Doorbell = Literal["controller", "glance", "automation"]


def _ring(doorbell: Doorbell) -> bool:
    """Touch ``doorbell``'s file, telling the host there is work and nothing else.

    HQ is told where the controller's is; each other is ``<doorbell>-doorbell``
    beside it, as the host's ``severino-hq-ring@.path`` waits for it. The
    worker it starts pulls the work its usual way, so forged, deleted or
    replayed, the worst a ring causes is a run that finds nothing. Best effort:
    asking never depends on the host filesystem.
    """

    path = _path("SEVERINO_CONTROLLER_DOORBELL", "controller-doorbell")
    try:
        _touch(path if doorbell == "controller" else path.with_name(f"{doorbell}-doorbell"))
    except OSError:
        return False
    return True


class _Rung:
    """What rings ``doorbell`` as asks commit: the controller's on the keeper's
    thread, so whether a pass is due is asked off the request. Registered once
    for each ask, it rings at the first of them that runs."""

    def __init__(self, doorbell: Doorbell) -> None:
        self.doorbell = doorbell
        self.rung = False

    def __call__(self) -> None:
        if self.rung:
            return
        self.rung = True
        if self.doorbell == "controller":
            ask_soon()
        elif self.doorbell != "glance" or not PANELS.ask():
            _ring(self.doorbell)


# Each doorbell's ring that waits on this thread's transaction to commit.
_waiting = local()


def _ring_once_committed(doorbell: Doorbell) -> None:
    """Ring ``doorbell`` as the caller's transaction commits, or at once
    outside one; asks that commit together are one ring, which matters where
    no keeper runs (a management command, a seed): each ring then asks
    ``pass_due``, which reads the whole estate, itself.

    Every ask registers the ring that waits, so a savepoint rolled back with
    one of them leaves the others to ring it.
    """

    rings = _Rung(doorbell)
    if transaction.get_connection().in_atomic_block:
        waiting: dict[Doorbell, _Rung] = _waiting.__dict__.setdefault("rings", {})
        if (pending := waiting.get(doorbell)) is not None and not pending.rung:
            rings = pending
        waiting[doorbell] = rings
    transaction.on_commit(rings, robust=True)


# The doorbells the capability running now has asked for, which the runner
# rings once each as it returns (``ringing``); None outside one.
_asked: ContextVar[set[Doorbell] | None] = ContextVar("asked_doorbells", default=None)


@contextmanager
def ringing() -> Iterator[set[Doorbell]]:
    """Ring each doorbell the work inside asks for once, as it returns.

    Around every capability, so a handler's asks are one ring, rung once they
    commit so the worker never arrives to find nothing. Work that raised rings
    nothing.
    """

    if (asked := _asked.get()) is not None:
        yield asked
        return
    asked = set()
    with _asked.set(asked):
        yield asked
    for doorbell in sorted(asked):
        _ring_once_committed(doorbell)


def _ring_on_commit(doorbell: Doorbell) -> None:
    if (asked := _asked.get()) is not None:
        asked.add(doorbell)
    else:
        # Outside a capability (the boot, the controller's report).
        _ring_once_committed(doorbell)


# Where HQ's start keeps each kind's ``providers.record_fingerprint`` as
# of the last release that booted.
RECORD_CONTRACTS = "record-contracts"
_STARTED = timezone.now()


def boot_reads_due() -> bool:
    """Whether this process has yet to ask (``request_boot_reads``), which
    stores what it asked from only once it has."""

    reading = readings.stored(RECORD_CONTRACTS)
    return reading is None or reading.observed_at < _STARTED


def request_boot_reads() -> tuple[str, ...]:
    """Ask for what a new image needs read before HQ's readings are current; the kinds asked.

    A deploy moves which commit each extension runs and what the repositories'
    deployments say, and a kind whose fingerprint moved holds readings let
    through under another contract. Asked once HQ serves, on a job of its own
    (``host_work``), so the idle cadence is untouched. The contracts are stored
    after the ask, so a process that stops between the two asks again.
    """

    current = {kind: record_fingerprint(kind, declared_names()) for kind in sorted(STORED_KINDS) if record_type(kind)}
    reading = readings.stored(RECORD_CONTRACTS)
    stored = reading.value if reading is not None and isinstance(reading.value, dict) else {}
    held = set(stored_snapshots())
    delivery = GITHUB_KIND in held or ManagedResource.objects.filter(kind=GITHUB_KIND).exists()
    moved = sorted(kind for kind in held if kind in current and stored.get(kind) != current[kind] and swept(kind))
    deployed = (REPOSITORY_KIND,) if REPOSITORY_KIND in held else ()
    asked = tuple(dict.fromkeys(((GITHUB_KIND,) if delivery else ()) + deployed + tuple(moved)))
    if asked:
        ask(reads=asked)
    readings.record(RECORD_CONTRACTS, current)
    return asked


@transaction.atomic
def ask(
    *,
    reads: Iterable[str] = (),
    connection: str = "",
    every: bool = False,
    panels: Mapping[str, str] | None = None,
    doorbell: Doorbell = "controller",
    activity: bool = False,
    subject: str = "",
) -> datetime:
    """Ask a worker outside this process for work, the one way HQ does: store
    what is asked, in the caller's transaction, and ring ``doorbell`` once
    it commits. When it was asked.

    ``activity`` notes that a person asked, so the active cadence decides the
    sweep and a panel says its reading is under way. ``subject`` narrows a
    read of ``reads`` to what of them the provider names so, as an event
    asks for its own repository. A kind HQ reads itself starts the
    host job that declares it (``OutboundWork.reads``) once this commits
    instead, which reads what of it is due. Any other kind HQ stores no
    reading of is refused, since nothing would answer it and it
    would force sweeps until it expired.
    """

    now = timezone.now()
    kinds = tuple(dict.fromkeys(reads))
    read_here = {kind: work for kind in kinds if (work := outbound_work.reader_of(kind))}
    if unknown := [
        kind for kind in kinds if kind not in OBSERVATIONS and kind not in PROVIDERS and kind not in read_here
    ]:
        raise ValidationError({"kind": ValidationError(f"No such type: {', '.join(unknown)}.", code="invalid_choice")})
    if read_here:
        kinds = tuple(kind for kind in kinds if kind not in read_here)
        for work in dict.fromkeys(read_here.values()):
            transaction.on_commit(partial(outbound_work.start_reading, work), robust=True)
    if activity:
        note_activity()
    latest, by_hq = {"requested_at": now, "traceparent": queued_in()}, hq_asks()
    for kind in kinds or (("",) if connection or every else ()):
        ReadRequest.objects.update_or_create(
            connection_ref=connection,
            kind=kind,
            subject=subject if kind else "",
            # Asked again by HQ, a person's or an agent's ask is still theirs.
            defaults=latest if by_hq else {**latest, "by_hq": False},
            create_defaults={**latest, "by_hq": by_hq},
        )
    rows_asked(kinds, now, connection=connection, every=every, subject=subject)
    if panels:
        asked = DashboardRefreshRequest.objects.select_for_update().in_bulk(list(panels), field_name="panel_id")
        for panel_id, said in panels.items():
            request = asked.get(panel_id) or DashboardRefreshRequest(panel_id=panel_id)
            request.requested_at, request.completed_at, request.awaited = now, None, activity
            say_on_save(request, said)
            request.save()
    if kinds or connection or every or panels or not read_here:
        _ring_on_commit(doorbell)
    return now


class ControllerSweepRequested(AskedAnswer):
    """The controller, woken to read the estate, and why a full read is due or not."""

    due: Annotated[bool, Describe("Whether a read of every connection was due.")]
    reason: Annotated[str, Describe("Why a full read is due or not, in a sentence.")]
    read_now: Annotated[
        str,
        Describe("What the controller reads at once, by its connection or kind; empty when the call named nothing."),
    ]


def request_controller_sweep(command: ControllerSweepCommand) -> ControllerSweepRequested:
    """Wake the pull-based controller; with subjects, have it read those now."""

    refs = _read_refs(command)
    kinds = tuple(dict.fromkeys(command.kinds))
    every = command.every_connection
    bare = not (refs or kinds or every)
    # Noted before policy is read, so the active cadence (not the twelve-hour
    # idle economy) decides the sweep.
    at = min(
        [ask(connection=ref, activity=True) for ref in refs]
        + ([ask(reads=kinds, every=every, activity=True)] if kinds or every or not refs else [])
    )
    verdict = sweep_due()
    said = _sweep_message(refs, kinds, current=bare and not verdict["due"])
    # A bare wake-up names nothing to wait for; every connection waits on every kind.
    forced = (*kinds, *(kind for ref in refs for kind in forced_kinds(ref, "") or ()))
    asked = (
        Asked(Standing(note=said), message=said)
        if bare
        else asked_read(
            dict.fromkeys(forced), at, connection_ref=refs[0] if len(refs) == 1 and not kinds else "", message=said
        )
    )
    return {
        **asked.answer(),
        "due": bool(verdict["due"]),
        "reason": str(verdict["reason"]),
        "read_now": "" if bare else ", ".join((*refs, *kinds)) or "every connection",
    }


# Named, so prose that tells a person which button to press reads its words.
CONTROLLER_REFRESH = CapabilitySpec(
    READ_NOW_CAPABILITY,
    "",
    Effect.READ_REQUEST,
    Capability.MANAGE_INFRASTRUCTURE,
    ControllerSweepCommand,
    request_controller_sweep,
    execution_notes=(
        "Mark HQ as in use, so readings are taken more often.",
        "Wake the controller. HQ's web process has no credential for any service.",
        "The controller reads what HQ says is due, with its own credentials.",
    ),
    label="Refresh HQ's readings",
    verb=READ_AGAIN,
    variants=(("all", "Refresh all"),),
)


def _sweep_message(refs: tuple[str, ...], kinds: tuple[str, ...], *, current: bool) -> str:
    """What asking says, in the refresh command's own words."""

    if refs or kinds:
        return CONTROLLER_REFRESH.requested(get_text_list([*refs, *map(registry_label, kinds)], "and"))
    asked = requested(CONTROLLER_REFRESH.words("all"))
    return f"{asked} What HQ shows is already up to date." if current else asked


def _touch(path: Path) -> None:
    """Replace a marker, so a watcher sees an event it cannot coalesce away.

    `Path.touch` on an existing file is a bare utime, which inotify may fold
    into nothing. A replacement is a create, and `os.replace` is atomic, so a
    reader never catches the file absent.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".marker-")
    os.close(handle)
    Path(temporary).replace(path)


# Rings the controller when a pass is due, settled on the keeper's turn. A
# write that can make a pass due before ``next_due``: work queued or taken, a
# record the schedule would act on, a reading asked for. A sweep's readings,
# which make held work claimable, are stored by the pass that then takes it;
# every other write ``pass_due`` reads (a channel heard) makes the next pass
# later.
RINGS = Duty(
    ("control_plane.OperationRequest", "control_plane.ManagedResource", "control_plane.ReadRequest"), ring_when_due
)


def _ring_glance() -> None:
    if DashboardRefreshRequest.objects.filter(completed_at__isnull=True).exists():
        _ring("glance")


# Rings the glance pass as a panel is asked for, whoever wrote the ask.
PANELS = Duty(("control_plane.DashboardRefreshRequest",), _ring_glance)


def ask_soon() -> None:
    """Have the keeper ask whether a pass is due, off the caller's thread;
    where none runs the caller asks itself, so a write made there still starts
    its pass at once."""

    if not RINGS.ask():
        ring_when_due()


def wake() -> None:
    """Have the keeper ask whether a pass is due, if it runs."""

    RINGS.ask()
