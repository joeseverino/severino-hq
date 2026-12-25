"""The reads somebody asked for and HQ has not yet stored: which are pending,
what each forces, and which a sweep answered.

``cadence.ask`` stores a request, and the sweep's verdict
(``sweep_verdict.sweep_due``) reads them here. A request is answered only by
readings read after it (``answered``), whenever they were stored: a pass that
read before an ask and stored after it never answers that ask. A burst of asks
coalesces on the pass itself, since the controller runs one pass at a time and
every ask during one is answered by the next.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.conf import settings
from django.db.models import Max

from hq.domains.control_plane.models import ManagedResource, ProviderConnection, ReadRequest
from hq.domains.control_plane.observations import read_together
lazy from hq.domains.control_plane.providers import PROVIDERS
lazy from hq.domains.jobs.models import Job, JobState
lazy from hq.platform.core.attribution import continuing
lazy from hq.platform.core.audit import say_on_delete

from .derivations import derivation
from .projection import projected
lazy from . import entity_links, outbound_work
lazy from .answer_clock import reached
lazy from .cadence import controller_standing, every_sweep, swept
lazy from .connections.credential_sight import fed_kinds
lazy from .facts import kinds_read, kinds_tried
lazy from .references import Kind
lazy from .sweep_verdict import SweepStep, kinds_unchanged, step_tried

if TYPE_CHECKING:
    from .cadence import WorkerStanding


def read_request_lifetime() -> timedelta:
    """How long an unanswered read request keeps forcing sweeps."""

    return timedelta(seconds=max(0, int(settings.SEVERINO_READ_REQUEST_SECONDS)))


@dataclass(frozen=True, slots=True)
class ForcedRead:
    """One pending read request and the kinds it forces; ``None`` is every kind."""

    connection_ref: str
    kind: str
    requested_at: datetime
    kinds: tuple[str, ...] | None
    # The creation context of its latest ask, which its answer continues.
    traceparent: str = ""
    # What of the kind it asks for, "" for all of it.
    subject: str = ""

    @property
    def label(self) -> str:
        return " ".join(filter(None, (self.connection_ref or self.kind or "every connection", self.subject)))

    @property
    def reads(self) -> entity_links.EntityLink:
        """What it reads: its connection's page, its kind, or every connection."""

        if self.connection_ref:
            return entity_links.entity_link(Kind.CONNECTION, self.connection_ref)
        if self.kind:
            return entity_links.EntityLink(label=entity_links.kind_label(self.kind), kind=self.kind, title=self.kind)
        return entity_links.EntityLink(label="Every connection")


def connection_providers(connection_ref: str) -> tuple[str, ...]:
    """The providers a connection ref is reported as, by any controller."""

    return ReadMoments.now().providers.get(connection_ref, ())


def forced_kinds(connection_ref: str, kind: str) -> tuple[str, ...] | None:
    """The kinds a read of one connection or one kind forces, with every kind
    read in the same pass as one (``read_together``); None is every kind.
    Only a kind the sweep reads (``swept``): one no pass reads forces none,
    so its ask is answered at once rather than by a pass that never comes."""

    if kind:
        found: Iterable[str] = sorted(read_together((kind,)))
    elif connection_ref:
        found = (each for provider in connection_providers(connection_ref) for each in fed_kinds(provider))
    else:
        return None
    return tuple(dict.fromkeys(each for each in found if swept(each)))


@dataclass(frozen=True, slots=True)
class ReadMoments:
    """When each kind was last read, answered or not, or found to have nothing
    newer, each connection last probed, and a pass last probed them all: the
    moments every answer to a read is judged by."""

    read: Mapping[str, datetime]
    probed: Mapping[str, datetime]
    # When a pass was last told to probe the connections, which answers an
    # ask of one whether the probe reached it, failed, or no longer finds it.
    probing: datetime | None
    # The providers each connection ref is reported as, by any controller.
    providers: Mapping[str, tuple[str, ...]]
    # The controller's last arrival, which says whether a read not yet
    # answered is under way, waiting, or waits for nothing.
    controller: WorkerStanding
    # When each kind was last read with an answer, "nothing newer" among them,
    # which a try that failed never moves.
    landed: Mapping[str, datetime]

    @staticmethod
    def now() -> ReadMoments:
        """Derived once per change, so a page whose controls judge a pending
        read costs what it does with none to judge."""

        return _moments()

    def answered(self, asked: datetime, kinds: tuple[str, ...] | None, connection_ref: str = "") -> bool:
        """Whether a read of ``kinds`` (None: every kind a sweep reads), and
        of ``connection_ref`` where one is named, asked at ``asked`` was
        answered: each read after it, never only stored after it."""

        if connection_ref and max(self.probed.get(connection_ref, asked), self.probing or asked) <= asked:
            return False
        if kinds is None:
            swept_at = [at for kind, at in self.read.items() if every_sweep(kind)]
            return bool(swept_at) and min(swept_at) > asked
        return all(self.read.get(kind, asked) > asked for kind in kinds)

    def that_landed(self) -> ReadMoments:
        """These by the reads that answered alone, HQ's own work's among them:
        a try that failed settles a read request, and one never waits on HQ's
        own work (``cadence.ask`` starts it instead), but an event's way waits
        for the reading itself (``inbound_flow``)."""

        return replace(self, read={**_own_reads(), **self.landed})


@projected
def _own_reads() -> dict[str, datetime]:
    """When HQ's own work last ended a read of each kind it reads, with an answer."""

    readers = outbound_work.readers()
    ended = dict(
        Job.objects.filter(kind__in=set(readers.values()), state=JobState.SUCCEEDED, finished_at__isnull=False)
        .values("kind")
        .annotate(at=Max("finished_at"))
        .values_list("kind", "at")
    )
    return {kind: ended[name] for kind, name in readers.items() if name in ended}


_MOMENTS_READS = (
    "control_plane.ProviderConnection",
    "control_plane.ManagedResource",
    "control_plane.ProviderInventory",
    "core.UpstreamReading",
)


@derivation("read_requests.moments", reads=_MOMENTS_READS)
def _moments() -> ReadMoments:
    probed: dict[str, datetime] = {}
    providers: dict[str, set[str]] = {}
    for ref, observed_at, provider in ProviderConnection.objects.filter(unreported_at=None).values_list(
        "connection_ref", "observed_at", "provider"
    ):
        probed[ref] = max(observed_at, probed.get(ref, observed_at))
        if provider:
            providers.setdefault(ref, set()).add(provider)
    reconciled, unchanged = _reconciled(), kinds_unchanged()
    return ReadMoments(
        _latest(reconciled | kinds_tried(), unchanged),
        probed,
        step_tried(SweepStep.CONNECTIONS),
        {ref: tuple(sorted(found)) for ref, found in providers.items()},
        controller_standing(),
        _latest(reconciled | kinds_read(), unchanged),
    )


def _latest(read: dict[str, datetime], unchanged: dict[str, datetime]) -> dict[str, datetime]:
    return read | {kind: max(at, read.get(kind, at)) for kind, at in unchanged.items()}


def _reconciled() -> dict[str, datetime]:
    """When each kind only its reconcile reads again (``rechecked_every``) was
    last read, by its resources' latest reading: no snapshot holds it."""

    rechecked = [kind for kind, provider in PROVIDERS.items() if provider.rechecked_every]
    return dict(
        ManagedResource.objects.filter(kind__in=rechecked, last_observed_at__isnull=False)
        .values("kind")
        .annotate(at=Max("last_observed_at"))
        .values_list("kind", "at")
    )


def asked_at(kind: str) -> datetime | None:
    """When a read of this kind was asked for and has not been tried yet."""

    return next((read.requested_at for read in forced_reads() if read.kind == kind), None)


def forced_reads(asked: Iterable[ReadRequest] | None = None) -> tuple[ForcedRead, ...]:
    """Read requests not yet answered and not yet expired, oldest first: of
    ``asked`` where a caller holds every request already, else of all."""

    return _pending() if asked is None else _forced(asked)


@derivation("read_requests.pending", reads=(*_MOMENTS_READS, "control_plane.ReadRequest"))
def _pending() -> tuple[ForcedRead, ...]:
    # Derived whether or not a read waits, so a page costs the same either way.
    return _forced(ReadRequest.objects.all())


def _forced(asked: Iterable[ReadRequest]) -> tuple[ForcedRead, ...]:
    return unanswered(
        ForcedRead(
            request.connection_ref,
            request.kind,
            request.requested_at,
            forced_kinds(request.connection_ref, request.kind),
            request.traceparent,
            request.subject,
        )
        for request in asked
    )


def unanswered(reads: Iterable[ForcedRead]) -> tuple[ForcedRead, ...]:
    """Of ``reads``, those not yet answered and not yet expired, oldest first."""

    # Each stands until it expires, which is when the answer next changes.
    lifetime = read_request_lifetime()
    pending = sorted(
        (read for read in reads if not reached(read.requested_at + lifetime)), key=lambda read: read.requested_at
    )
    if not pending:
        return ()
    moments = ReadMoments.now()
    return tuple(read for read in pending if not moments.answered(read.requested_at, read.kinds, read.connection_ref))


def askers(kinds: Iterable[str]) -> dict[str, str]:
    """The creation context of the newest pending read that forces each of
    ``kinds``, by kind, read before a sweep stores them, so what the sweep
    writes of a kind joins the chain that asked for it."""

    found: dict[str, str] = {}
    for read in reversed(forced_reads()):
        for kind in kinds if read.kinds is None else read.kinds:
            found.setdefault(kind, read.traceparent)
    return found


def settle_read_requests() -> int:
    """Forget read requests that were answered or expired; how many went."""

    every = list(ReadRequest.objects.all())
    pending = {(read.connection_ref, read.kind, read.subject) for read in forced_reads(every)}
    settled = [request for request in every if (request.connection_ref, request.kind, request.subject) not in pending]
    for request in settled:
        named = " ".join(filter(None, (request.connection_ref or request.kind or "every connection", request.subject)))
        say_on_delete(request, f"Read of {named} answered")
        with continuing(request.traceparent):
            request.delete()
    return len(settled)
