"""Where a connection is in its life: the one vocabulary every view says it in.

Every surface that says how a connection stands reads it from
``connection_standing`` here, which composes the evidence through
``standing``, once per projection.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

lazy from hq.domains.control_plane.connection_kinds import CONNECTION_KINDS, LOGS_IN
lazy from hq.domains.control_plane.models import InboundSource, ManagedResource
lazy from hq.domains.control_plane.providers import PROVIDERS

from ..freshness import OUT_OF_DATE, freshness
from ..labels import say
from ..moments import moment, when
from ..projection import read_once
from ..references import Kind
from ..tone import Phrase, Tone, TonedChoices
lazy from ..automation_logins import refusing_machines
lazy from ..cadence import heard
lazy from ..inbound_events import channel
lazy from ..locate import host_of, machines_index
lazy from .credential_sight import credential_refusals, sight_by_connection, stale_readings, unread
lazy from .rows import connection_rows


class Lifecycle(TonedChoices):
    """Each state with its tone and the one word the State column shows:
    working is good, out of date is to be noticed, a failure is serious, and a
    connection never tested is neither. A person has to act on any state drawn
    above neutral (``Tone.acted_on``)."""

    UNPROBED = "unprobed", Tone.NEUTRAL, "Not tested"
    REACHABLE = "reachable", Tone.GOOD, "Working"
    UNREACHABLE = "unreachable", Tone.SERIOUS, "Not answering"
    UNAUTHORIZED = "unauthorized", Tone.SERIOUS, "Permission missing"
    STALE = "stale", Tone.ATTENTION, OUT_OF_DATE
    REVOKED = "revoked", Tone.SERIOUS, "Credential refused"
    # It answers, and a reading through it failed or listed none of a
    # machine's records it listed before (``credential_sight.unread``).
    READ_FAILED = "read_failed", Tone.SERIOUS, "Read failed"
    # Its controller's report came with no connections, and the row is what
    # HQ kept of it.
    UNREPORTED = "unreported", Tone.SERIOUS, "No longer reported"


# The states in which the connection works: the ones drawn good.
WORKING = frozenset(state for state in Lifecycle if state.tone is Tone.GOOD)
# The states HQ cannot read through: the failures, but a credential that
# answers without one permission, which reads all the rest.
UNREADABLE = frozenset(state for state in Lifecycle if state.tone is Tone.SERIOUS) - {Lifecycle.UNAUTHORIZED}

# The unreported state as other records carry it, with the values they already
# stored: the fact a topology node holds when it was reported (its value the
# moment), and the id prefix of the node that stands in for a connection no
# controller reports.
UNREPORTED_FACT = f"connection-{Lifecycle.UNREPORTED}"
# The fact a connection's topology node carries its state in, for the findings
# that read the node.
STATE_FACT = "connection-state"
UNREPORTED_NODE = Kind.CONNECTION.of(f"{Lifecycle.UNREPORTED}:")


def probed(*, reachable: bool, was_probed: bool) -> Lifecycle:
    """What a controller's probe of a connection found."""

    if not reachable:
        return Lifecycle.UNREACHABLE
    return Lifecycle.REACHABLE if was_probed else Lifecycle.UNPROBED


@dataclass(frozen=True, slots=True)
class Use:
    """HQ's last use of a connection no probe reads, which proves it works
    as a read proves a credential: when, in the words its use is said in,
    and whether it has since stopped."""

    # None while a derived answer withholds the moment (``readings.Heard``).
    at: datetime | None
    verb: str
    stopped: bool = False

    @property
    def proves(self) -> Lifecycle:
        return Lifecycle.UNREACHABLE if self.stopped else Lifecycle.REACHABLE

    @property
    def said(self) -> str:
        return say(t"Last {Phrase(self.verb)} {when(self.at)}") if self.at else ""


def _use(provider: str) -> Use | None:
    """HQ's last use of a ``provider`` connection where it records one: the
    newest certificate issued through the authority its kinds name
    (``ProviderSpec.issued_by``), or the last heartbeat of the event channel
    it opens (``ConnectionKind.hears``), silent past that channel's cadence."""

    issues = [kind for kind, spec in PROVIDERS.items() if spec.issued_by == provider]
    if issues:
        statuses = ManagedResource.objects.filter(kind__in=issues).values_list("status", flat=True)
        issued = (moment(str((status or {}).get("not_before") or "")) for status in statuses)
        newest = max(filter(None, issued), default=None)
        return Use(newest, "issued") if newest else None
    held = CONNECTION_KINDS.get(provider)
    if held is None or not held.hears:
        return None
    beat = heard(channel(InboundSource(held.hears)))
    return Use(beat.at, "heard", stopped=beat.overdue) if beat else None


def connection_uses() -> Mapping[tuple[str, str], Use]:
    """HQ's last use of each reported connection its controller has no probe
    for, by ``(controller id, connection ref)``, read once per projection."""

    def build() -> dict[tuple[str, str], Use]:
        uses = {provider: _use(provider) for provider in {row.provider for row in connection_rows() if not row.probed}}
        return {
            (row.controller_id, row.connection_ref): used
            for row in connection_rows()
            if not row.probed and (used := uses[row.provider]) is not None
        }

    return read_once("connections.uses", build)


def connection_use(connection: Any) -> Use | None:
    """HQ's last use of a connection no probe reads (``connection_uses``);
    None for one a probe reads, or one HQ has not used yet."""

    return connection_uses().get((connection.controller_id, connection.connection_ref))


def standing(
    found: Lifecycle | None,
    *,
    stale: bool = False,
    authority: str = "none",
    unreported: bool = False,
    refused: bool = False,
    unread: bool = False,
) -> Lifecycle:
    """One state from everything known of a connection, most telling first.

    ``found`` is what its last probe found (``probed``), None when nothing ever
    answered through it, which is a connection not tested yet. A connection its controller no longer reports has no current
    reading at all, and a credential the service refused is refused whatever a
    probe found. An old observation is stale before it is anything else,
    because every later claim rests on it, and missing access
    (``connections.catalog.connection_authority``) fails closed ahead of
    reachability. A connection that answers, with a reading through it that
    failed or came back empty (``unread``), is only as good as that reading.
    """

    if unreported:
        return Lifecycle.UNREPORTED
    if refused:
        return Lifecycle.REVOKED
    if found is None:
        return Lifecycle.UNPROBED
    if stale:
        return Lifecycle.STALE
    if authority == "missing":
        return Lifecycle.UNAUTHORIZED
    return Lifecycle.READ_FAILED if unread and found is Lifecycle.REACHABLE else found


def connection_standings() -> Mapping[tuple[str, str], Lifecycle]:
    """How each reported connection stands, by ``(controller id, connection ref)``,
    read once per projection. A permission it lacks is said beside its state,
    since the credential still reads the rest, and one no probe reads is as
    HQ's last use of it proves (``Use``)."""

    def build() -> dict[tuple[str, str], Lifecycle]:
        refused, logins = credential_refusals(), _refusing_logins()
        sights, uses = sight_by_connection()[0], connection_uses()
        return {
            (row.controller_id, row.connection_ref): standing(
                used.proves
                if row.reachable and (used := uses.get((row.controller_id, row.connection_ref)))
                else probed(reachable=row.reachable, was_probed=row.probed),
                stale=freshness(row.provider, last_seen(row)).stale or bool(stale_readings(found)),
                unreported=row.unreported_at is not None,
                refused=row.provider in refused or row.connection_ref in logins,
                unread=bool(unread(found)),
            )
            for row in connection_rows()
            for found in (sights.get(row.connection_ref),)
        }

    return read_once("connections.standings", build)


def last_seen(row: Any) -> datetime:
    """When a reported connection was last heard from: its last report, or a
    later reading that answered through it, which proves its credential worked."""

    found = sight_by_connection()[0].get(row.connection_ref)
    reported: datetime = row.reported_at or row.observed_at
    return max(filter(None, (reported, found.answered_at if found else None)))


def _refusing_logins() -> frozenset[str]:
    """Each connection that logs in to a machine refusing a login a playbook
    runs as there, by ref: the connection to that machine is only as good as
    the weakest login HQ needs of it."""

    named = refusing_machines()
    if not named:
        return frozenset()
    # The address index, never the machine catalog: the catalog reads how
    # each connection stands, which reads this.
    index = machines_index()
    machines = {index.resolve(name) or name for name in named}
    return frozenset(
        row.connection_ref
        for row in connection_rows()
        if row.provider in LOGS_IN and (index.resolve(row.endpoint) or host_of(row.endpoint)) in machines
    )


def refusal(connection: Any) -> str:
    """Why a connection stands refused: its provider's words, else the
    playbook login its machine refused (``_refusing_logins``)."""

    return credential_refusals().get(connection.provider) or "Its machine refuses a playbook's login"


def connection_standing(connection: Any) -> Lifecycle:
    """How a reported connection stands: the one state every page, count,
    finding and answer says it in. ``connection`` is anything naming one by
    ``controller_id`` and ``connection_ref``: its row, instance or topology node."""

    return connection_standings().get((connection.controller_id, connection.connection_ref), Lifecycle.UNPROBED)
