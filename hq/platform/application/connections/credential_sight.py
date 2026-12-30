"""What each connection provider's credential can see, as the last sweep found it.

Derived from ``providers.provider_reads``, the one index of what reads what; the
states a kind can be in are docs/Derived-Facts.md#what-a-credential-can-see. A
record that names its ``connection_ref`` belongs to that connection alone, so
two connections of one provider never show each other's readings.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, NamedTuple

from django.utils.text import get_text_list

from hq.domains.control_plane.connection_kinds import CONNECTION_CREDENTIALS, CONNECTION_LABELS, unread_kinds
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord
from hq.domains.control_plane.observations.public_registry import LookedUp
from hq.domains.control_plane.provider_adapters.contracts import (
    CREDENTIAL_REFUSAL,
    PERMISSION_REFUSAL,
    REFUSALS,
)
from hq.domains.control_plane.providers import PROVIDERS, Read, keyless_reads, provider_reads, record_type
from hq.domains.control_plane.reading_parts import RefusedPart, refused_connections, refused_parts

from ..freshness import STALE, Freshness, freshness
from ..labels import capfirst, lower_first, say
from ..moments import since_when
from ..projection import projected, projection_scope
from ..tone import Phrase, Tally, Tone, TonedChoices
lazy from ..automation_runs import readers
lazy from ..facts import emptied_through, loaded, records_through, stored_snapshots
lazy from .rows import connection_rows

if TYPE_CHECKING:
    from hq.domains.control_plane.provider_inventory import ProviderInventory

    from ..facts import Emptied


class SightState(TonedChoices):
    """How a kind's last read went, in the tone its word is drawn in beside
    the kind; one nothing tried (never read, not connected) is said quietly."""

    READABLE = "readable", Tone.GOOD, "Readable"
    # Read, with a declared part of it refused.
    PARTIAL = "partial", Tone.ATTENTION, "Partly read"
    REFUSED = "refused", Tone.SERIOUS, "Refused"
    UNREADABLE = "unreadable", Tone.SERIOUS, "Could not be read"
    # Read, and listed none of a machine's records it listed before
    # (``emptied``): the listing failed there.
    EMPTIED = "emptied", Tone.SERIOUS, "None found"
    NOT_CONNECTED = "not_connected", Tone.NEUTRAL, "Not connected"
    NEVER_SWEPT = "never_swept", Tone.NEUTRAL, "Never read"


READABLE, PARTIAL, REFUSED, UNREADABLE, EMPTIED, NOT_CONNECTED, NEVER_SWEPT = SightState


def asked_when(kind: str) -> str:
    """What asks for a kind read only when asked ("Read when an address is
    looked up"), or "" for one read on a sweep or a clock."""

    spec = OBSERVATIONS.get(kind)
    return capfirst(f"read {spec.on_open}") if spec is not None and spec.on_open else ""


@dataclass(frozen=True, slots=True)
class Sight:
    """One reading or resource kind, and whether the credential can read it."""

    kind: str
    label: str
    # "reading" or "resource".
    source: str
    state: str
    records: int = 0
    observed_at: datetime | None = None
    # When it was last tried, read or not: a failed try leaves ``observed_at``
    # at the last read that answered, or unset where none has.
    tried_at: datetime | None = None
    error: str = ""
    # The cause's own text behind ``error``, a click deeper.
    detail: str = ""
    requires: str = ""
    # One of REFUSALS when the provider refused the read.
    refusal: str = ""
    # The permissions ``requires`` names, one each.
    permissions: tuple[str, ...] = ()
    # The declared parts refused while the rest read.
    parts: tuple[RefusedPart, ...] = ()
    # The machines it listed records on before and listed none on now.
    emptied: tuple[Emptied, ...] = ()

    @property
    def state_label(self) -> str:
        """Its state in words; a kind read only when asked that nobody has
        asked for says what asks for it, since it is owed nothing yet."""

        return asked_when(self.kind) if self.asked_only else SightState(self.state).label

    @property
    def asked_only(self) -> bool:
        """Whether it is read only when asked and nobody has: owed nothing yet."""

        return self.state == NEVER_SWEPT and bool(asked_when(self.kind))

    @property
    def tone(self) -> Tone:
        return SightState(self.state).tone

    @property
    def missing(self) -> tuple[str, ...]:
        """The permissions to add: the kind's, or its refused parts'."""

        # A resource kind's permissions are its parts', which a refusal of the
        # whole kind does not name.
        if self.state == REFUSED and self.refusal == PERMISSION_REFUSAL:
            return self.permissions if self.source == "reading" else ()
        return tuple(dict.fromkeys(name for part in self.parts for name in part.missing))

    @property
    def unseen(self) -> tuple[str, ...]:
        """What adding ``missing`` would let HQ see."""

        if not self.missing:
            return ()
        if self.state == PARTIAL:
            return tuple(dict.fromkeys(part.part.label for part in self.parts if part.missing))
        return (self.label,)

    @property
    def failure(self) -> str:
        """What went wrong with it, said under its connection's state: the
        machines it listed none on and since when, else its error."""

        if self.state == EMPTIED:
            parts = get_text_list([found.part for found in self.emptied if found.part], "and")
            since = max(found.listed_at for found in self.emptied)
            return say(t"{Phrase(self.label)}: none found{t' on {Phrase(parts)}' if parts else ''} {since_when(since)}")
        return f"{self.label}: {lower_first(self.error) if self.error else 'could not be read'}"

    @property
    def more_scope(self) -> str:
        """What the credential would also see, and with which permissions; else ""."""

        if not self.missing:
            return ""
        return f"Would also see {', '.join(self.unseen)} with {', '.join(self.missing)}"

    @property
    def remedy(self) -> str:
        if self.missing:
            return f"Add {', '.join(self.missing)} to see {', '.join(self.unseen)}"
        if self.parts:
            return "; ".join(self.part_reasons)
        return ""

    @property
    def why(self) -> tuple[tuple[str, str], ...]:
        """What keeps it from being read whole, each line in HQ's words with
        the cause's own text behind it, which a page keeps a click deeper:
        the permissions to add, else each refused part's reason, then the
        error that stopped the read."""

        if self.missing:
            return ((self.remedy, ""),)
        return (*self.part_refusals, *(((self.error, self.detail),) if self.error else ()))

    @property
    def part_reasons(self) -> tuple[str, ...]:
        return tuple(line for line, _cause in self.part_refusals)

    @property
    def part_refusals(self) -> tuple[tuple[str, str], ...]:
        """Why the refused parts were not read, where no permission opens them:
        one line per reason, naming every part and everything it was refused
        on ("Code scanning alerts, Branch rules not read on app, site: ..."),
        each with the provider's own words behind it. A part the service
        does not offer there was never there to read, so says only why."""

        if self.missing:
            return ()
        grouped: dict[tuple[str, bool], tuple[dict[str, None], dict[str, None], dict[str, None]]] = {}
        for part in self.parts:
            labels, scopes, causes = grouped.setdefault((part.said, part.unoffered), ({}, {}, {}))
            labels[part.part.label] = None
            if part.scope:
                scopes[part.scope.rsplit("/", 1)[-1]] = None
            if part.detail:
                causes[part.detail] = None
        return tuple(
            (
                f"{', '.join(labels)}{'' if unoffered else ' not read'}{' on ' + ', '.join(scopes) if scopes else ''}: "
                + reason,
                "; ".join(causes),
            )
            for (reason, unoffered), (labels, scopes, causes) in grouped.items()
        )

    @property
    def listed(self) -> bool:
        """Whether the connection's list names it: not for a clean read of nothing."""

        return self.state != READABLE or self.records > 0


@dataclass(frozen=True, slots=True)
class ProviderSight:
    provider: str
    label: str
    sights: tuple[Sight, ...]
    # Labels of the resource kinds this provider's credential acts on.
    manages: tuple[str, ...] = ()
    # Why the provider refused the credential itself, or "" when it did not,
    # and the provider's own words behind it.
    credential_refusal: str = ""
    credential_refusal_detail: str = ""

    @property
    def states(self) -> Tally:
        return Tally(sight.state for sight in self.sights)

    @property
    def tally(self) -> tuple[tuple[int, str], ...]:
        """(count, state label) for each state present, in ``SightState``'s order."""

        return tuple((count, state.label) for count, state in self.states.drawn(SightState))

    @property
    def answered_at(self) -> datetime | None:
        """When a read of its own kinds, never a part of another's, last answered through it."""

        read = (seen.observed_at for seen in self.sights if seen.source != "part" and Standing.of(seen).read)
        return max(filter(None, read), default=None)

    @property
    def listed(self) -> tuple[Sight, ...]:
        """The sights the row names, see ``Sight.listed``."""

        return tuple(sight for sight in self.sights if sight.listed)

    @property
    def sees(self) -> tuple[str, ...]:
        return tuple(sight.label for sight in self.sights)

    @property
    def refused_permission(self) -> tuple[Sight, ...]:
        """The readings, or parts of them, the credential is valid for and not
        permitted to read."""

        return tuple(sight for sight in self.sights if sight.missing)

    @property
    def missing(self) -> tuple[str, ...]:
        """Each permission a refused reading or part declares, once, sorted."""

        return tuple(sorted({name for sight in self.refused_permission for name in sight.missing}))

    @property
    def granted(self) -> tuple[str, ...]:
        """Each permission a read through it proves its credential holds, sorted."""

        read = (sight for sight in self.sights if Standing.of(sight).read)
        return tuple(sorted({name for sight in read for name in sight.permissions if name not in sight.missing}))

    @property
    def more_scope(self) -> tuple[str, ...]:
        """One ``Sight.more_scope`` line per reading a permission would open."""

        return tuple(sight.more_scope for sight in self.refused_permission)

    @property
    def unseen(self) -> tuple[str, ...]:
        """What those permissions would let HQ see."""

        return tuple(dict.fromkeys(label for sight in self.refused_permission for label in sight.unseen))


def unread(found: ProviderSight | None) -> tuple[Sight, ...]:
    """The readings through a connection that failed or came back empty,
    which its state is held to (``lifecycle.standing``). A refusal is its
    credential's or a permission's, which the connection's state says itself."""

    return tuple(seen for seen in (found.sights if found else ()) if seen.state in (UNREADABLE, EMPTIED))


def stale_readings(found: ProviderSight | None) -> tuple[Sight, ...]:
    """The readings through a connection whose last answer is out of date."""

    return tuple(seen for seen in (found.sights if found else ()) if Standing.of(seen).stale)


def lapsed(found: ProviderSight | None) -> tuple[Sight, ...]:
    """The readings through a connection that failed until what they last
    answered was out of date, so HQ judges nothing by them (``facts.stands``)."""

    return tuple(seen for seen in unread(found) if Standing.of(seen).lapsed)


def _taken(kind: str) -> bool:
    """Whether anything here would take ``kind``: a reading only a playbook's
    run states waits for no sweep, so with none adopted it is owed nothing."""

    spec = OBSERVATIONS.get(kind)
    return spec is None or spec.read_by != "run" or bool(readers(kind))


class Failure(NamedTuple):
    """Why a kind's whole read failed: what was refused (``REFUSALS``, or ""),
    HQ's words, and the cause's own behind them."""

    refusal: str
    error: str
    detail: str


def _failure(row: ProviderInventory, connection_ref: str) -> Failure | None:
    """Why the whole read of ``row``'s kind failed at a connection, or at any
    for a blank one; None where only others refused it. A read that names no
    connection is any connection's."""

    named = refused_connections(row.refused_parts)
    if not connection_ref or not named:
        return Failure(row.refusal, row.error, row.detail)
    if (part := named.get(connection_ref)) is None:
        return None
    return Failure(part["refusal"] if part["refusal"] in REFUSALS else "", part["reason"], part["detail"])


def sight(
    kind: str,
    label: str,
    source: str,
    row: ProviderInventory | None,
    *,
    permissions: tuple[str, ...] = (),
    credential_valid: bool = False,
    records: int | None = None,
    parts: tuple[RefusedPart, ...] | None = None,
    emptied: tuple[Emptied, ...] = (),
    failure: Failure | None = None,
) -> Sight:
    """One kind's standing. ``credential_valid`` turns a credential refusal of
    this kind into a permission refusal: the same credential read something.
    ``parts`` are its refused parts, every stored one when not given, and
    ``failure`` why its read failed, the kind's own when not given."""

    requires = ", ".join(permissions)
    if row is None:
        state = NEVER_SWEPT if _taken(kind) else NOT_CONNECTED
        return Sight(kind, label, source, state, requires=requires, permissions=permissions)
    if not row.connected:
        return Sight(
            kind,
            label,
            source,
            NOT_CONNECTED,
            observed_at=row.observed_at,
            tried_at=row.read_at,
            requires=requires,
            permissions=permissions,
        )
    if not row.reachable:
        refusal, error, detail = failure or Failure(row.refusal, row.error, row.detail)
        if refusal == CREDENTIAL_REFUSAL and credential_valid:
            refusal = PERMISSION_REFUSAL
        return Sight(
            kind,
            label,
            source,
            REFUSED if refusal else UNREADABLE,
            observed_at=row.observed_at,
            tried_at=row.read_at,
            # A refused credential is said once for the provider, not per kind.
            error="" if refusal == CREDENTIAL_REFUSAL else error,
            detail="" if refusal == CREDENTIAL_REFUSAL else detail,
            requires=requires,
            refusal=refusal,
            permissions=permissions,
        )
    refused = refused_parts(row) if parts is None else parts
    return Sight(
        kind,
        label,
        source,
        EMPTIED if emptied else PARTIAL if any(not part.unoffered for part in refused) else READABLE,
        records=len(row.records or ()) if records is None else records,
        observed_at=row.observed_at,
        tried_at=row.read_at,
        requires=requires,
        permissions=permissions,
        parts=refused,
        emptied=emptied,
    )


@dataclass(frozen=True, slots=True)
class Standing:
    """A kind's last read and its age: the one state every surface names it by,
    a ``SightState`` or freshness's ``STALE`` once what was read is out of date."""

    sight: Sight
    age: Freshness

    @classmethod
    def of(cls, seen: Sight) -> Standing:
        return cls(seen, freshness(seen.kind, seen.observed_at))

    @property
    def read(self) -> bool:
        # A listing that came back empty still answered, as of when it was taken.
        return self.sight.state in (READABLE, PARTIAL, EMPTIED)

    @property
    def failed(self) -> bool:
        return self.sight.state in (REFUSED, UNREADABLE)

    @property
    def stale(self) -> bool:
        # Only a reading that was taken can be out of date; a refused one says so.
        return self.read and self.age.stale

    @property
    def lapsed(self) -> bool:
        """Whether it failed until its last answer was out of date."""

        return self.failed and self.age.stale

    @property
    def state(self) -> str:
        return STALE if self.stale else self.sight.state

    @property
    def label(self) -> str:
        return self.age.label if self.stale else self.sight.state_label

    @property
    def tone(self) -> Tone:
        return Tone.ATTENTION if self.stale else self.sight.tone


def standing(
    kind: str,
    row: ProviderInventory | None,
    *,
    label: str = "",
    permissions: tuple[str, ...] = (),
) -> Standing:
    """One stored kind's standing, every surface's. A credential refused for
    it that read something else is missing a permission, as the credential's
    own sight says (``credential_sight``)."""

    refused = row is not None and not row.reachable and row.refusal == CREDENTIAL_REFUSAL
    found = sight(
        kind, label, "reading", row, permissions=permissions, credential_valid=refused and _credential_valid(kind)
    )
    return Standing.of(found)


def _credential_valid(kind: str) -> bool:
    inventory = _inventory()
    return any(kind in fed_kinds(provider) and not _refused(provider, inventory) for provider in CONNECTION_CREDENTIALS)


def _refused(
    provider: str, inventory: dict[str, ProviderInventory], connection_ref: str = ""
) -> tuple[str, str] | None:
    """HQ's sentence for a credential refused outright, with the provider's
    own words behind it, or None: one connection's, or any for a blank ref.

    Outright only when nothing it feeds was read: a credential that read one
    kind is valid, and its refusals elsewhere are missing permissions.
    """

    rows = tuple(inventory[read.kind] for read in _fed(provider) if read.kind in inventory and read.source != "part")
    if any(row.reachable for row in rows):
        return None
    return next(
        (
            (failure.error or "The service refused the credential.", failure.detail)
            for row in rows
            if (failure := _failure(row, connection_ref)) is not None and failure.refusal == CREDENTIAL_REFUSAL
        ),
        None,
    )


@projected
def _inventory() -> dict[str, ProviderInventory]:
    return {row.kind: row for rows in stored_snapshots().values() for row in rows}


def _attributed(
    read: Read,
    row: ProviderInventory | None,
    connection_ref: str,
    *,
    credential_valid: bool,
    provider: str,
) -> Sight | None:
    """One kind's sight through one connection, or None when it read nothing
    there and nothing was refused.

    Blank ``connection_ref`` is the provider as a whole. A ``part`` read is
    only the parts of another provider's kind this credential reads.
    """

    part = read.source == "part"
    if row is not None:
        parts = _parts_for(row, provider, connection_ref, own=not part, name=read.part)
    said = partial(
        sight, read.kind, read.label, read.source, row, permissions=read.permissions, credential_valid=credential_valid
    )
    if row is None or not row.connected:
        return None if part else said()
    if not row.reachable:
        failure = _failure(row, connection_ref)
        return None if part or failure is None else said(failure=failure)
    if part:
        return said(parts=parts)
    through = records_through(row, ObservationRecord, connection_ref)
    emptied = emptied_through(read.kind, connection_ref)
    if row.records and not through and not emptied and not parts:
        return None
    return said(records=len(through), parts=parts, emptied=emptied)


def _parts_for(
    row: ProviderInventory, provider: str, connection_ref: str, *, own: bool, name: str = ""
) -> tuple[RefusedPart, ...]:
    """The row's refused parts this provider's credential read: its own kind's
    parts no other provider reads, or the one part ``name`` it reads of another's."""

    return tuple(
        refused
        for refused in refused_parts(row)
        if (refused.part.provider in ("", provider) if own else refused.part.provider == provider)
        and (not name or refused.part.name == name)
        and not (connection_ref and refused.connection_ref not in ("", connection_ref))
    )


def credential_sight(
    connection_ref: str = "",
    *,
    inventory: dict[str, ProviderInventory] | None = None,
) -> tuple[ProviderSight, ...]:
    """Every credential-holding provider and what its credential can see.

    With ``connection_ref``, only what that connection read: a record naming
    another connection is not counted, and a kind with none of its records is
    left out.
    """

    with projection_scope():
        held = _inventory() if inventory is None else inventory
        return tuple(_sight(provider, connection_ref, held) for provider in sorted(CONNECTION_CREDENTIALS))


def _sight(provider: str, connection_ref: str, inventory: dict[str, ProviderInventory]) -> ProviderSight:
    refused = _refused(provider, inventory, connection_ref)
    sights = (
        _attributed(read, inventory.get(read.kind), connection_ref, credential_valid=not refused, provider=provider)
        for read in _fed(provider)
    )
    return ProviderSight(
        provider,
        CONNECTION_LABELS[provider],
        tuple(
            sorted(
                (seen for seen in sights if seen is not None),
                key=lambda seen: (seen.source, seen.label),
            )
        ),
        tuple(
            sorted(
                {
                    spec.label
                    for kind, spec in PROVIDERS.items()
                    if provider in spec.connection_providers and kind not in unread_kinds()
                }
            )
        ),
        *(refused or ()),
    )


def fed_kinds(provider: str) -> tuple[str, ...]:
    """Every stored kind ``provider``'s credential reads, whole or in part."""

    return tuple(dict.fromkeys(read.kind for read in _fed(provider)))


def _fed(provider: str) -> tuple[Read, ...]:
    """What a credential-holding provider's credential reads from the inventory."""

    if provider not in CONNECTION_CREDENTIALS:
        return ()
    return provider_reads().get(provider, ())


@projected
def _as_answered(seen: Sight, row: ProviderInventory | None) -> Sight:
    """``seen`` as its service last answered. A kind HQ looks up a subject at a
    time is stored whenever its list is checked, with nothing to look up too,
    so only its lookups say whether the service was asked and what came of it."""

    if (
        row is None
        or seen.state not in (READABLE, PARTIAL)
        or not issubclass(record_type(seen.kind) or object, LookedUp)
    ):
        return seen
    lookups = loaded(row, LookedUp)
    refused = max(filter(None, (each.refused_at for each in lookups)), default=None)
    answered = max(filter(None, (each.read_at for each in lookups if each.read_at != each.refused_at)), default=None)
    if refused is not None and (answered is None or refused > answered):
        return replace(seen, state=UNREADABLE, observed_at=answered, tried_at=refused)
    return replace(seen, observed_at=answered, tried_at=answered)


def read_through(provider: str, label: str) -> ProviderSight | None:
    """What came through a connection HQ reaches itself, with no credential:
    each reading taken through it, as stored. None when none is."""

    inventory = _inventory()
    sights = [
        _as_answered(sight(read.kind, read.label, "reading", row), row)
        for read in keyless_reads().get(provider, ())
        for row in (inventory.get(read.kind),)
    ]
    return ProviderSight(provider, label, tuple(sorted(sights, key=lambda seen: seen.label))) if sights else None


@projected
def sight_by_connection() -> dict[str, ProviderSight]:
    """What each reported connection sees, by ref, once per projection."""

    inventory = _inventory()
    return {
        row.connection_ref: _sight(row.provider, row.connection_ref, inventory)
        for row in connection_rows()
        if row.provider in CONNECTION_CREDENTIALS
    }
