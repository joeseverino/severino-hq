"""The reads somebody asked for that HQ has not had yet, as pages name them.

``cadence.ask`` moves the row of each thing it asks for (``reading_due``), and
a row asked for stands until a read that began after the ask has ended, well
or not: a pass that read before an ask and stored after it never answers it.
Everything said here of what waits, since when and for what is read back from
those rows.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Max

from hq.domains.control_plane.models import ManagedResource, ProviderConnection
from hq.domains.control_plane.observations import OBSERVATIONS, read_together
from hq.domains.control_plane.observations.github import REPOSITORY_KIND, RepositoryRecord
from hq.domains.control_plane.observations.glance import PANEL_KINDS
lazy from hq.domains.control_plane.providers import PROVIDERS
lazy from hq.domains.jobs.models import Job, JobState

from . import reading_due
from .derived_inputs import owed
from .projection import projected
lazy from . import entity_links, outbound_work
lazy from .cadence import own_clock, swept
lazy from .connections.credential_sight import fed_kinds
lazy from .facts import kinds_read, last_held, stored_snapshot
lazy from .references import Kind
lazy from .sweep_verdict import SweepStep

# The kind of a row that stands for an ask of one connection, by its ref, or
# of every one, with none: no pass takes it, and it goes once all it asked for is read.
ASKED_OF = "connection"


def read_request_lifetime() -> timedelta:
    """How long a read asked for may go unanswered before a page says so."""

    return timedelta(seconds=max(0, int(settings.SEVERINO_READ_REQUEST_SECONDS)))


@dataclass(frozen=True, slots=True)
class AskedRead:
    """One read asked for, as whoever asked named it, and the kinds it reads: none for every kind."""

    connection_ref: str
    kind: str
    # What of the kind it asks for, "" for all of it.
    subject: str
    requested_at: datetime
    kinds: tuple[str, ...]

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


def asked_reads() -> tuple[AskedRead, ...]:
    """Each read asked of the controller's pass and not answered yet, the
    oldest first. The rows one ask moved share its moment, so what a connection's ask reads is that
    ask, and kinds read together are the one they are read with."""

    rows = [row for row in owed() if row.kind not in SweepStep and row.kind not in PANEL_KINDS and row.waits()]
    named = {(row.kind, row.subject, row.asked_at) for row in rows}
    whole = {row.asked_at for row in rows if row.kind == ASKED_OF}
    found = []
    for row in rows:
        ref, kind, subject = ("", row.kind, row.subject) if row.kind != ASKED_OF else (row.subject, "", "")
        beside = OBSERVATIONS[kind].read_with if kind in OBSERVATIONS else ""
        if row.asked_at is None or (kind and (row.asked_at in whole or (beside, subject, row.asked_at) in named)):
            continue
        found.append(AskedRead(ref, kind, subject, row.asked_at, forced_kinds(ref, kind) or ()))
    return tuple(found)


def waits(kinds: Iterable[str], since: datetime, connection_ref: str = "") -> bool:
    """Whether a read of ``kinds`` asked for at ``since``, of all
    ``connection_ref`` reads, or, with neither, of every kind, is not in yet."""

    wanted = set(kinds)
    if connection_ref or not wanted:
        return any((row.kind, row.subject) == (ASKED_OF, connection_ref) for row in owed())
    return any(row.kind in wanted and row.owes(since) for row in owed())


@projected
def _providers() -> dict[str, tuple[str, ...]]:
    """The providers each connection ref is reported as, by any controller."""

    found: dict[str, set[str]] = {}
    reported = ProviderConnection.objects.filter(unreported_at=None).exclude(provider="")
    for ref, provider in reported.values_list("connection_ref", "provider"):
        found.setdefault(ref, set()).add(provider)
    return {ref: tuple(sorted(each)) for ref, each in found.items()}


def connection_providers(connection_ref: str) -> tuple[str, ...]:
    """The providers a connection ref is reported as, by any controller."""

    return _providers().get(connection_ref, ())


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


@projected
def landed() -> dict[tuple[str, str], datetime]:
    """When each kind, "" its subject, was last read with an answer, "nothing
    newer" among them, whoever reads it: a try that failed ends an ask and
    moves nothing here. What is read apart from its kind is here by its own
    name too, since another's answer says nothing of it."""

    found = _reconciled() | kinds_read()
    # Only a kind on a clock of its own is ever reported as having nothing newer.
    for kind, at in reading_due.ended(kind for kind in OBSERVATIONS if swept(kind) and own_clock(kind)).items():
        if (snapshot := stored_snapshot(kind)) is not None and snapshot.reachable:
            found[kind] = max(at, found.get(kind, at))
    kinds = {(kind, ""): at for kind, at in (_own_reads() | found).items()}
    held = [(record.repository, at) for at, record in last_held(RepositoryRecord) if at is not None]
    return kinds | {(kind, name): at for kind in read_together((REPOSITORY_KIND,)) for name, at in held}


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


def askers(kinds: Iterable[str]) -> dict[str, str]:
    """The creation context of the newest ask of each of ``kinds``, by kind,
    read before a sweep stores them, so what the sweep writes of a kind joins
    the chain that asked for it."""

    wanted = set(kinds)
    return {row.kind: row.traceparent for row in owed() if row.kind in wanted}
