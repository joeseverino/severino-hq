"""The join engine: what HQ knows about a subject, and where from.

A subject is a set of typed keys: DNS names, machine names, addresses and
zones (a service name, a machine, a domain). Every kind a sweep reads joins
through the members its record types as keys (``observations.join_keys``), so
nothing else parses a record to find one. How a page uses it is
docs/Derived-Facts.md#facts-about-a-subject.
"""

from collections.abc import Iterable, Iterator, Mapping, Set
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import reduce
from operator import or_
from typing import TYPE_CHECKING, Any, cast

lazy from django.db.models import Q

from hq.domains.control_plane.names import certificate_covers, in_zone, normalized_hostname
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord, ObservationSpec
from hq.domains.control_plane.observations.join_keys import JOIN_KEYS, JoinKey, Keys, joins_by, keys_of, spelled
from hq.domains.control_plane.provider_spec import ProviderSpec, expiry_phrase
from hq.domains.control_plane.providers import KIND_OF_RECORD, PROVIDERS, observed, record_spec, record_type
from hq.domains.control_plane.reading_parts import RefusedPart, refused_connections, refused_parts
lazy from hq.domains.control_plane import models, provider_inventory

from .entity_links import kind_label
from .freshness import CURRENT, DUE, freshness
from .projection import projected, read_once
from .ui import ended
lazy from .problems import grouped

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ManagedResource
    from hq.domains.control_plane.provider_inventory import ProviderInventory


@dataclass(frozen=True, slots=True)
class Subject:
    """The join keys of whatever the facts are about, normalized once.

    ``hostnames`` are DNS names and ``machines`` machine names: a typed
    reference, as a Kubernetes kind and name is, so a reading about a DNS
    name never joins a machine spelled the same, nor the other way round.
    ``zones`` names every hostname under each zone, the zone included;
    ``containers`` each container it is, by ``container_key``; ``keys``
    each public key it holds the private half of; ``devices`` the tailnet
    devices it is, by id, so two that share a hostname stay two.
    """

    hostnames: frozenset[str] = frozenset()
    addresses: frozenset[str] = frozenset()
    machines: frozenset[str] = frozenset()
    zones: frozenset[str] = frozenset()
    containers: frozenset[str] = frozenset()
    keys: frozenset[str] = frozenset()
    devices: frozenset[str] = frozenset()

    @classmethod
    def of(
        cls,
        hostnames: Iterable[str] = (),
        addresses: Iterable[str] = (),
        machines: Iterable[str] = (),
        zones: Iterable[str] = (),
        containers: Iterable[str] = (),
        keys: Iterable[str] = (),
        devices: Iterable[str] = (),
    ) -> Subject:
        given: dict[JoinKey, Iterable[str]] = {
            "hostnames": hostnames,
            "machines": machines,
            "addresses": addresses,
            "containers": containers,
            "keys": keys,
            "devices": devices,
        }
        held = {str(key): frozenset(spelled(key, values)) for key, values in given.items() if values}
        return cls(**held, zones=frozenset(spelled("hostnames", zones) if zones else ()))

    def __bool__(self) -> bool:
        return self != _NOTHING

    def held(self, key: JoinKey) -> frozenset[str]:
        """The values of ``key`` that name this subject, a zone's names apart.
        Something forwards to it by any name or address it has."""

        if key == "upstreams":
            return self.hostnames | self.machines | self.addresses
        return getattr(self, key)

    def reached_by(self, key: JoinKey) -> bool:
        """Whether a record's ``key`` could name this subject."""

        return bool(self.held(key) or (key in _DNS_NAMES and self.zones))

    def matches(self, name: str) -> bool:
        """Whether one hostname key names this subject: exactly, by wildcard, or by zone."""

        key = normalized_hostname(str(name))
        if not key:
            return False
        if key in self.hostnames:
            return True
        if key.startswith("*.") and any(certificate_covers(hostname, frozenset({key})) for hostname in self.hostnames):
            return True
        return any(in_zone(key, zone) for zone in self.zones)

    def joined_on(self, keys: Keys) -> Keys:
        """Those of a record's ``keys`` that name this subject: a resolver
        list names other machines too."""

        return Keys(
            **{key: tuple([value for value in held if self._named(key, value)]) for key, held in keys.each() if held}
        )

    def _named(self, key: JoinKey, value: str) -> bool:
        return value in self.held(key) or (key in _DNS_NAMES and self.matches(value))


_NOTHING = Subject()

# The keys a DNS name is one of, which a wildcard and a zone reach too.
_DNS_NAMES: frozenset[JoinKey] = frozenset({"hostnames", "upstreams"})


@dataclass(frozen=True, slots=True)
class Joined[R: ObservationRecord = ObservationRecord]:
    """One reading record joined to a subject, ``on`` those of its ``keys`` that joined it."""

    spec: ObservationSpec
    record: R = field(compare=False)
    connection_ref: str
    observed_at: datetime | None
    controller_id: str
    on: Keys
    keys: Keys

    @property
    def kind(self) -> str:
        return self.spec.kind

    @property
    def label(self) -> str:
        return self.spec.label

    @property
    def facet(self) -> str:
        return self.spec.facet

    @property
    def relation(self) -> str:
        """The phrase of the first kind of key it joined on: by name before address."""

        return self.spec.relation_to(next((key for key, _value in self.on), "hostnames"))

    @property
    def title(self) -> str:
        return self.spec.title(self.record)

    def part_of(self, about: str) -> str:
        """Its title led by the paths it covers, as a page about ``about``
        says it; "" where it covers whole sites, which its title alone says."""

        name = next((name for name in self.on.hostnames if name != about), about)
        paths = self.spec.paths_on(self.record, name) if self.spec.paths_on is not None else None
        if not paths:
            return ""
        where = ", ".join(path if name == about else f"{name}{path}" for path in paths)
        return f"{where}: {self.title}" if self.title else where

    @property
    def expires(self) -> datetime | None:
        return self.spec.expires(self.record)

    @property
    def issuer(self) -> str:
        return self.spec.issuer(self.record)

    @property
    def expiry(self) -> str:
        """The expiry as a person reads it (``expiry_phrase``)."""

        return expiry_phrase(self.expires) if self.expires else ""

    @property
    def stale(self) -> bool:
        return freshness(self.kind, self.observed_at).stale

    @property
    def unread(self) -> str:
        """Why part of the record could not be read, as one line."""

        unread = getattr(self.record, "unread", None)
        if isinstance(unread, Mapping):
            return "; ".join(f"{part}: {reason}" for part, reason in unread.items())
        return str(unread or "")


@dataclass(frozen=True, slots=True)
class Unread:
    """A reading kind whose last read was refused, and why."""

    spec: ObservationSpec
    error: str

    @property
    def detail(self) -> str:
        because = self.error or "The last read failed and gave no reason."
        requires = ", ".join(self.spec.requires)
        return ended(f"{because} Requires: {requires}") if requires else because


@dataclass(frozen=True, slots=True)
class _Entry:
    kind: str
    # None for a record of a kind HQ declares, whose relations its declaration draws.
    spec: ObservationSpec | None
    snapshot: ProviderInventory
    record: ObservationRecord
    keys: Keys

    def joined(self, spec: ObservationSpec, on: Keys) -> Joined:
        return Joined(
            spec=spec,
            record=self.record,
            connection_ref=self.record.through,
            observed_at=self.snapshot.read_of(self.record),
            controller_id=self.snapshot.controller_id,
            on=on,
            keys=self.keys,
        )


class Readings:
    """Every stored record, indexed by the keys its members are typed as."""

    def __init__(self, entries: Iterable[_Entry], unread: Iterable[Unread] = ()):
        self._entries = tuple(entries)
        self._unread = tuple(unread)
        self._fronted: dict[str, frozenset[str]] = {}
        self._about: dict[Subject, tuple[int, ...]] = {}
        self._of_kind: dict[str, list[_Entry]] = {}
        self._index: dict[JoinKey, dict[str, list[int]]] = {key: {} for key in JOIN_KEYS}
        for index, entry in enumerate(self._entries):
            self._of_kind.setdefault(entry.kind, []).append(entry)
            for key, value in entry.keys:
                self._index[key].setdefault(value, []).append(index)

    def about(
        self,
        subject: Subject,
        *,
        kinds: Iterable[str] | None = None,
        facets: Iterable[str] | None = None,
    ) -> tuple[Joined, ...]:
        """The readings joined to ``subject``, in registry and record order."""

        wanted = _Wanted.of(kinds, facets)
        admitted = {
            kind
            for kind in (self._of_kind if wanted.kinds is None else wanted.kinds & self._of_kind.keys())
            if (spec := self._of_kind[kind][0].spec) is not None and wanted.admits(spec)
        }
        return tuple(
            [entry.joined(entry.spec, on) for entry, on in self._joined(subject, admitted) if entry.spec is not None]
        )

    def of[R: ObservationRecord](self, shape: type[R]) -> tuple[Joined[R], ...]:
        """Every record of one reading, joined to all it names."""

        held = self._of_kind.get(KIND_OF_RECORD[shape], ())
        found = tuple([entry.joined(entry.spec, entry.keys) for entry in held if entry.spec is not None])
        return cast("tuple[Joined[R], ...]", found)

    def records[R: ObservationRecord](self, shape: type[R], subject: Subject) -> tuple[R, ...]:
        """The records of one class joined to ``subject``, a reading's or a kind's HQ declares."""

        found = self._joined(subject, {KIND_OF_RECORD[shape]})
        return tuple([entry.record for entry, _on in found if isinstance(entry.record, shape)])

    def joins(self, kind: str, subject: Subject) -> bool:
        """Whether any record of ``kind`` names ``subject``."""

        return any(True for _found in self._joined(subject, {kind}))

    def _joined(self, subject: Subject, kinds: Set[str]) -> Iterator[tuple[_Entry, Keys]]:
        """The entries of ``kinds`` that name ``subject``, each on the keys that do."""

        if subject not in self._about:
            self._about[subject] = tuple(sorted(self._indexes_about(subject)))
        for index in self._about[subject]:
            entry = self._entries[index]
            if entry.kind not in kinds:
                continue
            on = subject.joined_on(entry.keys)
            if entry.spec is not None and entry.spec.fronted_by and on.hostnames:
                on = replace(on, hostnames=self._fronted_names(entry.spec.fronted_by, on.hostnames, subject))
            if on:
                yield entry, on

    def _indexes_about(self, subject: Subject) -> set[int]:
        """The entries any of ``subject``'s keys reach through the indexes: a
        DNS name by the wildcard over it and by its zone too."""

        found: set[int] = set()
        for key, index in self._index.items():
            for value in subject.held(key):
                found.update(index.get(value, ()))
            if key not in _DNS_NAMES:
                continue
            for hostname in subject.hostnames:
                if parent := hostname.partition(".")[2]:
                    found.update(index.get(f"*.{parent}", ()))
            if subject.zones:
                for name, indexes in index.items():
                    if any(in_zone(name, zone) for zone in subject.zones):
                        found.update(indexes)
        return found

    def hostnames(self, *, names_services: bool = False, fronted_as: str = "") -> tuple[str, ...]:
        """Every hostname the stored readings hold; with ``names_services``,
        only those of kinds whose names are services; with ``fronted_as``, only
        those served as a proxied record of that kind."""

        return tuple(
            dict.fromkeys(
                name
                for entry in self._entries
                if entry.spec is not None
                and (entry.spec.names_services or not names_services)
                and (entry.spec.fronted_as == fronted_as or not fronted_as)
                for name in entry.keys.hostnames
            )
        )

    def _fronted_names(self, kind: str, names: tuple[str, ...], subject: Subject) -> tuple[str, ...]:
        """Those of ``names`` that apply: under a subject zone, or naming a
        subject hostname that a record of ``kind`` puts its provider in front of."""

        if kind not in self._fronted:
            provider = PROVIDERS[kind]
            self._fronted[kind] = frozenset(self.hostnames(fronted_as=kind)).union(
                *(
                    entry.keys.hostnames
                    for entry in self._entries
                    if entry.kind == kind and provider.in_front(vars(entry.record))
                )
            )
        served = subject.hostnames & self._fronted[kind]
        return tuple(
            name
            for name in names
            if any(in_zone(name, zone) for zone in subject.zones)
            or any(certificate_covers(hostname, frozenset({name})) for hostname in served)
        )

    def unread(
        self,
        *,
        kinds: Iterable[str] | None = None,
        facets: Iterable[str] | None = None,
    ) -> tuple[Unread, ...]:
        """Kinds whose last read was refused. Not connected kinds are not here."""

        wanted = _Wanted.of(kinds, facets)
        return tuple(item for item in self._unread if wanted.admits(item.spec))


@dataclass(frozen=True, slots=True)
class _Wanted:
    """The kinds and facets a caller narrowed a reading to; None admits every one."""

    kinds: frozenset[str] | None
    facets: frozenset[str] | None

    @classmethod
    def of(cls, kinds: Iterable[str] | None, facets: Iterable[str] | None) -> _Wanted:
        return cls(
            frozenset(kinds) if kinds is not None else None,
            frozenset(facets) if facets is not None else None,
        )

    def admits(self, spec: ObservationSpec) -> bool:
        return (self.kinds is None or spec.kind in self.kinds) and (self.facets is None or spec.facet in self.facets)


@projected
def readings() -> Readings:
    """Every connected kind a sweep reads, indexed once per projection."""

    entries: list[_Entry] = []
    unread: list[Unread] = []
    for kind in _swept_kinds():
        spec = OBSERVATIONS.get(kind)
        for snapshot in _inventory(kind):
            if stands(snapshot):
                entries.extend(_Entry(kind, spec, snapshot, record, keys_of(record)) for record in snapshot.loaded)
            if not snapshot.reachable and spec is not None:
                unread.append(Unread(spec, snapshot.error))
    return Readings(entries, unread)


def could_join(kind: str, subject: Subject) -> bool:
    """Whether a record of ``kind`` could say anything about ``subject``."""

    return any(subject.reached_by(key) for key in joins_by(record_type(kind)))


def part_refusals(kinds: Iterable[str] | None = None) -> tuple[RefusedPart, ...]:
    """Every part refused on a connected snapshot that otherwise read; one
    the service does not offer there hides nothing."""

    def load() -> tuple[RefusedPart, ...]:
        return tuple(
            refused
            for rows in _stored().values()
            for snapshot in rows
            if snapshot.connected and snapshot.reachable
            for refused in refused_parts(snapshot)
            if not refused.unoffered
        )

    wanted = frozenset(kinds) if kinds is not None else None
    return tuple(
        refused for refused in read_once("facts.part_refusals", load) if wanted is None or refused.kind in wanted
    )


def refusals_about(subject: Subject, kinds: Iterable[str] | None = None) -> tuple[RefusedPart, ...]:
    """The refused parts that could hide something about ``subject``."""

    return tuple(refused for refused in part_refusals(kinds) if _refusal_about(refused, subject))


def _refusal_about(refused: RefusedPart, subject: Subject) -> bool:
    if not refused.scope:
        if refused.kind in OBSERVATIONS:
            return could_join(refused.kind, subject)
        return readings().joins(refused.kind, subject)
    return (
        refused.holds(subject.addresses)
        or any(refused.covers(name) for name in subject.hostnames)
        or any(in_zone(refused.scope, zone) or in_zone(zone, refused.scope) for zone in subject.zones)
    )


def unreadable_labels(subject: Subject | None = None) -> tuple[str, ...]:
    """The labels of joined kinds whose last read was refused, and of refused
    parts.

    With ``subject``, only kinds that could say something about it: a refused
    kind that joins nothing a page is about cannot change that page.
    """

    labels = {item.spec.label for item in readings().unread() if subject is None or could_join(item.spec.kind, subject)}
    labels.update(refused.part.label for refused in (part_refusals() if subject is None else refusals_about(subject)))
    for kind, provider in PROVIDERS.items():
        if not provider.sweeps or (subject is not None and not could_join(kind, subject)):
            continue
        if any(not snapshot.reachable for snapshot in _inventory(kind)):
            labels.add(kind_label(kind))
    return tuple(sorted(labels))


def loaded[R](snapshot: ProviderInventory | None, shape: type[R]) -> tuple[R, ...]:
    """A stored snapshot's records as its column's load reads them, its kind's
    record shape; ``shape`` is the type the reader takes, refused where the
    kind's is another. None for no snapshot."""

    if snapshot is None:
        return ()
    declared = record_type(snapshot.kind)
    if declared is None or not issubclass(declared, shape):
        raise TypeError(f"{snapshot.kind!r} is read as {declared and declared.__name__}, not {shape.__name__}.")
    return cast("tuple[R, ...]", snapshot.loaded)


def records_of[R: ObservationRecord](shape: type[R]) -> tuple[R, ...]:
    """Every record of ``shape`` its kind's snapshot holds while that ``stands``."""

    held = _stored().get(KIND_OF_RECORD[shape], ())
    return tuple([record for snapshot in held if stands(snapshot) for record in loaded(snapshot, shape)])


def last_held[R: ObservationRecord](
    shape: type[R], *, connected: bool = False
) -> tuple[tuple[datetime | None, R], ...]:
    """Every record of ``shape`` with when it was read, whether or
    not its last read answered; ``connected`` leaves out a kind nothing reads
    any more."""

    return tuple(
        [
            (snapshot.read_of(record), record)
            for snapshot in _stored().get(KIND_OF_RECORD[shape], ())
            if snapshot.connected or not connected
            for record in loaded(snapshot, shape)
        ]
    )


@dataclass(frozen=True, slots=True)
class Sighting[R: ObservationRecord]:
    """One record HQ holds and when it was read, ``now`` while that is said
    of the present, else only as last read (``speaks_now``)."""

    record: R
    read_at: datetime | None
    now: bool


def sightings[R: ObservationRecord](shape: type[R]) -> tuple[Sighting[R], ...]:
    """Every record of ``shape`` a connected kind holds: what any reader of a
    present state (a container's, a device's) takes it from."""

    return tuple(
        [
            Sighting(record, snapshot.read_of(record), speaks_now(snapshot, record.through, record.part))
            for snapshot in _inventory(KIND_OF_RECORD[shape])
            for record in loaded(snapshot, shape)
        ]
    )


def speaks_now(snapshot: ProviderInventory, connection_ref: str, within: str = "") -> bool:
    """Whether what a snapshot holds of a connection, or of one part of it,
    is said of the present: the last try answered for it, and that answer is
    not out of date (``freshness``)."""

    read_at = snapshot.read_through(connection_ref, within)
    return snapshot.answered(connection_ref, within) and not freshness(snapshot.kind, read_at).stale


def read_through(kind: str, connection_ref: str) -> datetime | None:
    """When ``kind`` was last read through ``connection_ref``, None for never."""

    return max(filter(None, (each.read_through(connection_ref) for each in _inventory(kind))), default=None)


def read_now(kind: str, connection_ref: str) -> bool:
    """Whether what HQ holds of ``kind`` through ``connection_ref`` is said of
    the present (``speaks_now``), or no sweep reads it."""

    return all(speaks_now(snapshot, connection_ref) for snapshot in _inventory(kind))


def kept_by[R: ObservationRecord](shape: type[R], key: str) -> dict[str, R]:
    """Each record of a reading kept per subject (one machine, one address),
    by its ``key`` field (``inventory.keep``)."""

    return {str(getattr(record, key)): record for _snapshot, record in last_held(shape)}


def _swept_kinds() -> tuple[str, ...]:
    """The kinds joined here: every reading, then every kind HQ declares that a sweep reads."""

    declared = (kind for kind, provider in PROVIDERS.items() if provider.sweeps)
    return tuple(dict.fromkeys((*OBSERVATIONS, *declared)))


def connection_facts(connection_ref: str, provider: str) -> tuple[tuple[str, str], ...]:
    """What the readings this connection took say about it, through ``ObservationSpec.facts``.

    A record naming no connection speaks for every connection of its provider.
    """

    found: list[tuple[str, str]] = []
    for spec in OBSERVATIONS.values():
        if spec.provider != provider:
            continue
        for record in records_for_connection(spec.record, connection_ref):
            found.extend(fact for fact in spec.facts(record) if fact not in found)
    return tuple(found)


def records_for_connection[R: ObservationRecord](shape: type[R], connection_ref: str) -> tuple[R, ...]:
    """The records of one class that speak for ``connection_ref``
    (``records_through``), while their snapshot ``stands``."""

    return tuple(
        [
            record
            for snapshot in _stored().get(KIND_OF_RECORD[shape], ())
            if stands(snapshot)
            for record in records_through(snapshot, shape, connection_ref)
        ]
    )


def records_through[R: ObservationRecord](
    snapshot: ProviderInventory, shape: type[R], connection_ref: str
) -> tuple[R, ...]:
    """A snapshot's records that speak for ``connection_ref``: its own, and
    those naming no connection, which speak for every connection of their
    provider; every record for a blank ref, the provider as a whole."""

    if not connection_ref:
        return loaded(snapshot, shape)

    def by_connection() -> dict[str, tuple[R, ...]]:
        records = [(record.through, record) for record in loaded(snapshot, shape)]
        return {ref: tuple([record for through, record in records if through in ("", ref)]) for ref in dict(records)}

    held = read_once(f"facts.through.{snapshot.kind}.{snapshot.controller_id}", by_connection)
    return held.get(connection_ref, held.get("", ()))


def stands(snapshot: ProviderInventory) -> bool:
    """Whether what a snapshot holds is still said of what it was read of: its
    last read answered, or failed with what it kept not out of date yet. What
    it does not list is known gone only where the read answered
    (``paths.reads_whole``)."""

    return snapshot.connected and (
        snapshot.reachable or freshness(snapshot.kind, snapshot.observed_at, failed=True).state in (CURRENT, DUE)
    )


def snapshots_of(kind: str) -> tuple[ProviderInventory, ...]:
    """Connected snapshots of one kind the engine reads, from its one read."""

    return _inventory(kind)


def stored_snapshots() -> Mapping[str, tuple[ProviderInventory, ...]]:
    """Every stored snapshot by kind, connected or not, from the same read."""

    return _stored()


@projected
def routes_read() -> tuple[tuple[ProviderSpec, dict[str, Any]], ...]:
    """Each route in a proxy's own files, as its kind's settings say it, for a
    kind HQ never holds a record of (``read_only``): what an enabled record
    says of any other. The last read stands where a newer one failed."""

    held = ((PROVIDERS.get(kind), kind, snapshots) for kind, snapshots in _stored().items())
    return tuple(
        (provider, spec)
        for provider, kind, snapshots in held
        if provider is not None and provider.read_only
        for snapshot in snapshots
        for record in snapshot.loaded
        if (spec := record_spec(kind, record)) is not None
    )


def stored_snapshot(kind: str) -> ProviderInventory | None:
    """The stored snapshot of ``kind``, connected or not, from the same read."""

    return next(iter(_stored().get(kind, ())), None)


def kinds_tried() -> dict[str, datetime]:
    """When each stored kind's provider was last asked, answered or not, from the same read."""

    return {row.kind: row.read_at for rows in _stored().values() for row in rows}


def kinds_read() -> dict[str, datetime]:
    """When each kind was last read with an answer, from its stored snapshots.

    A read that failed, or stopped at a provider's limit, stores no moment and
    keeps the records it could not replace, so it moves nothing here.
    """

    return {
        kind: max(read)
        for kind, rows in sorted(_stored().items())
        if (read := [row.observed_at for row in rows if row.observed_at is not None])
    }


def last_read() -> datetime | None:
    """When anything was last read with an answer, whoever read it: the one
    moment every page that says HQ has read, or has not, goes by."""

    return max(kinds_read().values(), default=None)


def every_snapshot() -> Iterator[ProviderInventory]:
    """Every stored snapshot, connected or not, from the same read."""

    for rows in _stored().values():
        yield from rows


@projected
def _stored() -> dict[str, tuple[ProviderInventory, ...]]:
    """One read of every stored snapshot, shared by the joins and credential sight."""

    return grouped((each.kind, each) for each in provider_inventory.ProviderInventory.objects.all())


def _inventory(kind: str) -> tuple[ProviderInventory, ...]:
    """Connected snapshots of one kind the engine joins, from the one read."""

    if not observed(kind):
        return ()
    return tuple(snapshot for snapshot in _stored().get(kind, ()) if snapshot.connected)


# A kind its sweep lists whole (``ProviderSpec.listed_whole``) lists every
# record of a part, its machine, in one answer. One that answers with none of
# a machine's records where it listed them before says the listing failed
# there, never that each record left at once, so a connection's state, a
# reading's sight and the machine's containers all read it from here.


@dataclass(frozen=True, slots=True)
class Emptied:
    """One part a listing of ``kind`` through ``connection_ref`` held records
    of, the declarations it last listed there, and when it last listed one."""

    kind: str
    connection_ref: str
    part: str
    resources: tuple[ManagedResource, ...]
    listed_at: datetime


@projected
def emptied() -> tuple[Emptied, ...]:
    """Every emptied part, read once per projection."""

    listings = {}
    for kind, provider in PROVIDERS.items():
        part = provider.listed_whole
        row = stored_snapshot(kind) if part is not None else None
        if part is None or row is None or not (row.connected and row.reachable) or row.observed_at is None:
            continue
        specs = [spec for record in row.loaded if (spec := record_spec(kind, record)) is not None]
        listed = {(str(spec.get("connection_ref", "")), part(spec)) for spec in specs}
        listings[kind] = (part, row.observed_at, listed, refused_connections(row.refused_parts))
    if not listings:
        return ()
    # The declarations each listing last saw before it, read in one query for every kind.
    held: dict[tuple[str, str, str], list[ManagedResource]] = {}
    before = models.ManagedResource.objects.filter(
        reduce(or_, (Q(kind=kind, last_observed_at__lt=at) for kind, (_part, at, *_listed) in listings.items())),
        enabled=True,
    )
    for resource in before:
        if (within := listings[resource.kind][0](resource.spec)) is not None:
            held.setdefault((resource.kind, resource.connection_ref, within), []).append(resource)
    return tuple(
        Emptied(
            kind,
            ref,
            within,
            tuple(sorted(resources, key=lambda resource: resource.key)),
            max(resource.last_observed_at for resource in resources if resource.last_observed_at),
        )
        for (kind, ref, within), resources in sorted(held.items())
        if (ref, within) not in listings[kind][2] and ref not in listings[kind][3]
    )


def emptied_through(kind: str, connection_ref: str) -> tuple[Emptied, ...]:
    """The parts a listing of ``kind`` emptied through ``connection_ref``, or
    through any connection for a blank one."""

    return tuple(found for found in emptied() if found.kind == kind and connection_ref in ("", found.connection_ref))
