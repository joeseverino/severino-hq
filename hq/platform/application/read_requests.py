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
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Max
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, ProviderConnection, ReadRequest
from hq.domains.control_plane.observations import read_together
lazy from hq.domains.control_plane.providers import PROVIDERS
lazy from hq.domains.jobs.models import Job
lazy from hq.platform.core.attribution import continuing
lazy from hq.platform.core.audit import say_on_delete

lazy from . import entity_links, outbound_work
lazy from .answer_clock import reached
lazy from .cadence import every_sweep, swept
lazy from .connections.credential_sight import fed_kinds
lazy from .facts import kinds_tried
lazy from .projection import read_once
lazy from .references import Kind
lazy from .sweep_verdict import SweepStep, step_tried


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

    return read_once("read_requests.connection_providers", _providers).get(connection_ref, ())


def _providers() -> dict[str, tuple[str, ...]]:
    # Every ref's at once, so a page of Read now controls reads them in one query.
    found: dict[str, set[str]] = {}
    for ref, provider in ProviderConnection.objects.exclude(provider="").values_list("connection_ref", "provider"):
        found.setdefault(ref, set()).add(provider)
    return {ref: tuple(sorted(providers)) for ref, providers in found.items()}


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
    """When each kind was last read, answered or not, each connection last
    probed, and a pass last probed them all: the moments every answer to a
    read is judged by."""

    read: Mapping[str, datetime]
    probed: Mapping[str, datetime]
    # When a pass was last told to probe the connections, which answers an
    # ask of one whether the probe reached it, failed, or no longer finds it.
    probing: datetime | None = None

    @classmethod
    def now(cls) -> ReadMoments:
        """Read once for every answer a page judges, each container's update among them."""

        return read_once("read_requests.moments", cls._read)

    @classmethod
    def _read(cls) -> ReadMoments:
        probed: dict[str, datetime] = {}
        for ref, observed_at in ProviderConnection.objects.values_list("connection_ref", "observed_at"):
            probed[ref] = max(observed_at, probed.get(ref, observed_at))
        return cls({**_read_elsewhere(), **kinds_tried()}, probed, step_tried(SweepStep.CONNECTIONS))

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


def _read_elsewhere() -> dict[str, datetime]:
    """When each kind no snapshot holds was last read: one only its reconcile
    reads again (``rechecked_every``), by its resources' latest reading, and
    one HQ's own work reads, by when that work last ended."""

    rechecked = [kind for kind, provider in PROVIDERS.items() if provider.rechecked_every]
    reconciled = (
        ManagedResource.objects.filter(kind__in=rechecked, last_observed_at__isnull=False)
        .values("kind")
        .annotate(at=Max("last_observed_at"))
        .values_list("kind", "at")
    )
    readers = outbound_work.readers()
    ended = dict(
        Job.objects.filter(kind__in=set(readers.values()), finished_at__isnull=False)
        .values("kind")
        .annotate(at=Max("finished_at"))
        .values_list("kind", "at")
    )
    return {**dict(reconciled), **{kind: ended[name] for kind, name in readers.items() if name in ended}}


def asked_at(kind: str) -> datetime | None:
    """When a read of this kind was asked for and has not been tried yet."""

    return next((read.requested_at for read in forced_reads() if read.kind == kind), None)


def forced_reads(asked: Iterable[ReadRequest] | None = None) -> tuple[ForcedRead, ...]:
    """Read requests not yet answered and not yet expired, oldest first: of
    ``asked`` where a caller holds every request already, else of all."""

    if asked is None:
        since = timezone.now() - read_request_lifetime()
        # Read once for every caller a page draws, each container's plan among them.
        asked = read_once("read_requests.pending", lambda: tuple(ReadRequest.objects.filter(requested_at__gte=since)))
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
