"""Taking on what HQ found: which records it may adopt, and adopting them.

``unmanaged`` lists live records no declaration claims; ``adopt`` turns one
into a declaration, and ``adopt_service`` does so for every record a name has.
Which connections may adopt, and the ``NotManaged`` row a declaration an
operator stops managing leaves, are docs/Derived-Facts.md#adoption.
"""

import logging
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from functools import cached_property
from typing import Annotated, Any, Final, Literal, NoReturn, TypedDict, final

from django.db import transaction
from pydantic import Field
lazy from django.core.exceptions import ValidationError
lazy from django.utils import timezone
lazy from django.utils.text import get_text_list

from hq.domains.control_plane.models import ManagedResource, NotManaged, ProviderConnection
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.providers import (
    PROVIDERS,
    observation,
    record_spec,
    registry_label,
    reported_asks,
)
lazy from hq.domains.control_plane.connection_kinds import CONNECTION_KINDS, connection_credential

from .answer_fields import CallMessage
from .approval_subjects import Change
from .checks import Need, Reading
from .command_fields import Describe, Names, stored_in
from .command_target import Addressed
from .conditions import READY, stamped
from .inventory import live_spec, record_identity, record_token, service_hostnames
from .labels import prose
from .record_errors import PolicyError, Sentence, worded
from .sealing import Sealed, sealer
from .security import Principal
from .tone import Tone
lazy from .connections.catalog import EVIDENCE_DETAILS, PROVEN_EVIDENCE, grant_evidence
lazy from .connections.contracts import ConnectionAbility, ConnectionInstance
lazy from .connections.rows import offered_rows
lazy from .connections.setup import MANAGES_FIELD
lazy from .entity_links import record_name
lazy from .facts import every_snapshot
lazy from .infrastructure import (
    save_adopted,
    suggest_key,
)
lazy from .page_reads import setup_url
lazy from .resource_operations import ResourceSaved
lazy from .service_facets import facets_here
lazy from .ui import ended

# The capabilities that adopt, by name, for the pages that offer them.
logger = logging.getLogger("severino.adoption")

ADOPT = "infrastructure.resource.adopt"
ADOPT_SERVICE = "infrastructure.service.adopt"

# What every adoption says of the live record, which it only reads.
NOTHING_LIVE_CHANGED: Final = "Nothing live was changed."

NO_CONNECTION: Final = (
    "No connection for this change has reported, so HQ cannot make it. The Connections page says how to set one up."
)
ONLY_READS: Final = (
    "The connection for this change only lets HQ read: its 1Password item allows no changes. "
    "The Connections page says how to allow them and which permissions a change needs."
)


@dataclass(frozen=True, slots=True)
class WriteGap:
    """Why HQ cannot make a change through a declaration's connection, and where that is fixed.

    Every page that would offer the change offers this instead, and every
    write path refuses with its ``refusal``, so the two cannot disagree.
    """

    # Whole sentences: what is missing, then what a change needs beside it.
    reason: str
    # What is missing, in words HQ wrote alone, for a refusal to carry: the
    # reason names a connection and permissions, which a refusal may not.
    refusal: Sentence
    # The same in a few words, for a row: "Needs manages: 1 and Zone Write".
    needs: str
    # The Connections page, at how to set the connection up to make changes.
    setup_url: str

    def refuse(self) -> NoReturn:
        """Refuse the change it holds back, saying what is missing."""

        raise PolicyError(self.refusal)


def manages_through(
    connections: Iterable[ProviderConnection] | None = None,
) -> _Management:
    """A test of whether a record of ``kind`` read through ``ref`` may be adopted.

    A record naming its connection needs that connection to manage. A record
    naming none needs every connection of the kind's providers to manage, and
    at least one to exist: which of them read it is not known.
    """

    return _Management(connections)


class _Management:
    """Whether each connection manages, by provider, read on first use so a
    caller with nothing to ask costs no query."""

    def __init__(self, connections: Iterable[ProviderConnection] | None) -> None:
        self._connections = connections

    @cached_property
    def _by_provider(self) -> dict[str, list[tuple[str, bool]]]:
        rows = offered_rows() if self._connections is None else self._connections
        found: dict[str, list[tuple[str, bool]]] = {}
        for row in rows:
            found.setdefault(row.provider, []).append((row.connection_ref, row.manages))
        return found

    def __call__(self, kind: str, connection_ref: str = "") -> bool:
        return self._named_manages(connection_ref) if connection_ref else self._every_of_kind_manages(kind)

    def _named_manages(self, connection_ref: str) -> bool:
        return any(ref == connection_ref and flag for rows in self._by_provider.values() for ref, flag in rows)

    def gap(self, kind: str, connection_ref: str) -> WriteGap:
        """What is missing for a change of ``kind`` through ``connection_ref``
        (or, unnamed, through every connection of its providers)."""

        providers = PROVIDERS[kind].connection_providers
        found = [
            (provider, ref, flag)
            for provider, rows in self._by_provider.items()
            for ref, flag in rows
            if (ref == connection_ref if connection_ref else provider in providers)
        ]
        provider = found[0][0] if found else providers[0]
        label = CONNECTION_KINDS[provider].label
        if not found:
            named = f" named {connection_ref}" if connection_ref else ""
            said = [f"No {label} connection{named} has reported, so HQ cannot make this change."]
            needs = [f"a {label} connection"]
            refusal = worded(NO_CONNECTION)
        else:
            reading = get_text_list(sorted(ref for _, ref, flag in found if not flag), "and")
            unset = f"its 1Password item does not let HQ make changes through it ({MANAGES_FIELD})."
            said = [f"HQ only reads through {label} connection {reading}: {unset}"]
            needs = [f"{MANAGES_FIELD}: 1"]
            refusal = worded(ONLY_READS)
        permissions = CONNECTION_KINDS[provider].writes
        evidence = _write_evidence(kind, provider, permissions, connection_ref)
        if permissions and evidence not in PROVEN_EVIDENCE:
            also = ended(f"A change through it also needs {get_text_list([*permissions], 'and')}")
            said.append(f"{also} {EVIDENCE_DETAILS[evidence]}")
            needs.extend(permissions)
        return WriteGap(prose(*said), refusal, f"Needs {get_text_list(needs, 'and')}", setup_url(provider))

    def _every_of_kind_manages(self, kind: str) -> bool:
        provider = PROVIDERS.get(kind)
        if provider is None:
            return False
        # A kind that acts through no connection acts on HQ's own machine,
        # through the controller HQ runs.
        if not provider.connection_providers:
            return True
        found = [flag for name in provider.connection_providers for _, flag in self._by_provider.get(name, ())]
        return bool(found) and all(found)


def observes_only(kind: str, spec, manages=None) -> bool:
    """Whether a declaration of ``kind`` acts through a connection that only observes.

    ``manages`` is a ``manages_through()`` test, shared by a caller asking about
    many declarations; left as None it is built here. A kind that acts through
    no connection, or never acts (declaration-only), never observes only.
    """

    provider = PROVIDERS.get(kind)
    if provider is None or not provider.connection_providers or provider.declaration_only:
        return False
    test = manages or manages_through()
    return not test(kind, str((spec or {}).get("connection_ref", "")))


def _write_evidence(kind: str, provider: str, permissions: tuple[str, ...], connection_ref: str) -> str:
    """What proves the credential holds the permissions a change needs, by the
    rule the Connections page judges every ability by. A connection reports
    reach and its ``manages`` flag, never its grants."""

    if not permissions:
        return "not_applicable"
    ability = ConnectionAbility(name=kind, label=kind, summary="", grant="scoped", required_scopes=permissions)
    instance = ConnectionInstance(
        id=connection_ref or provider,
        label=connection_ref or provider,
        kind=provider,
        status=Tone.NEUTRAL,
        credential_model=connection_credential(provider),
    )
    return grant_evidence(ability, instance)[0]


def write_gap(kind: str, spec, manages: _Management | None = None) -> WriteGap | None:
    """Why a change to a declaration of ``kind`` cannot be made through its
    connection, or None when it can: ``observes_only`` decides, this says
    what is missing and where it is set up."""

    test = manages or manages_through()
    if not observes_only(kind, spec, test):
        return None
    return test.gap(kind, str((spec or {}).get("connection_ref", "")))


def require_writable(kind: str, spec, manages=None) -> None:
    """Refuse a change its connection cannot make, saying ``write_gap``'s why."""

    if gap := write_gap(kind, spec, manages):
        gap.refuse()


def kept_out() -> frozenset[tuple[str, str]]:
    """``(kind, token)`` for every record an operator said HQ does not manage."""

    return frozenset(NotManaged.objects.values_list("kind", "token"))


def keep_out(kind: str, token: str, label: str, *, principal) -> None:
    """Record that HQ does not manage this record. Idempotent."""

    NotManaged.objects.get_or_create(
        kind=kind,
        token=token,
        defaults={
            "label": label[:300],
            "actor": principal.actor[:160],
        },
    )


def keep_out_declaration(kind: str, spec: dict, *, principal) -> None:
    """Keep out the record a forgotten declaration described.

    Only kinds a sweep can adopt; anything else has nothing to re-adopt.
    """

    provider = PROVIDERS.get(kind)
    if provider is None or not provider.sweeps:
        return
    identity = record_identity(kind, spec)
    if not identity:
        return
    keep_out(
        kind,
        record_token(kind, identity),
        " ".join(str(part) for part in identity),
        principal=principal,
    )


def let_in(kind: str, token: str) -> None:
    """Clear an operator's earlier choice, so the record is managed again."""

    for row in NotManaged.objects.filter(kind=kind, token=token):
        # Deleted per row so the audit signal records each.
        row.delete()


@final
class Live(Sealed):
    """A record's spec as HQ's last read of its provider found it: the only
    thing ``infrastructure.save_adopted`` writes down (``sealing``).

    Writing one asks no consent, since HQ's copy then equals what is live. Only
    this module's two reads of the stored sweep (``unmanaged``, ``found_live``)
    seal one, so a spec a caller wrote cannot be written down as adopted. The
    one thing added is ``keeping``, the fields no sweep can observe.
    """

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class LiveRead:
    """What a ``Live`` carries. ``spec`` is a copy, so changing what a caller
    is handed changes nothing it writes down."""

    kind: str
    found: dict[str, Any]

    @property
    def spec(self) -> dict[str, Any]:
        """What the read found."""

        return deepcopy(self.found)


_seal, live_read = sealer(Live, LiveRead)


def _live(kind: str, spec: dict[str, Any]) -> Live:
    return _seal(LiveRead(kind, deepcopy({**spec, **reported_asks(kind)})))


def keeping(live: Live, declared: dict[str, Any]) -> Live:
    """``live``, with each field no sweep can observe as ``declared`` has it."""

    read = live_read(live)
    return _live(read.kind, with_unobserved(read.kind, read.spec, declared))


def with_unobserved(kind: str, live: Mapping[str, Any], declared: Mapping[str, Any]) -> dict[str, Any]:
    """A live record's spec, with each field no sweep can observe as ``declared`` has it."""

    unobservable = PROVIDERS[kind].uncompared_fields
    return {**live, **{field: declared[field] for field in unobservable if field in declared}}


def found_live(kind: str, declared: dict[str, Any]) -> Live | None:
    """What the last sweep found for the record ``declared`` describes, or None."""

    found = live_spec(kind, declared)
    return None if found is None else _live(kind, found)


@dataclass(frozen=True, slots=True)
class Unmanaged:
    """One record a provider holds that no HQ declaration accounts for.

    ``identity`` is what makes it that record; ``hostnames`` is what it serves.
    They are the same for a rewrite or a proxy host and deliberately different
    for a DNS record, which may be one of nine on a single name and may serve
    nothing at all.
    """

    kind: str
    identity: tuple[str, ...]
    hostnames: tuple[str, ...]
    live: Live
    # The record as the sweep read it, whose observation adopting it records.
    record: dict[str, Any]
    observed_at: Any
    # False when the provider will not take this record on unasked: it stays
    # here, and a finding says so, until a person adopts or removes it.
    adoptable: bool = True
    # The connection that read it, when the record names one.
    connection_ref: str = ""
    # True unless it was read through a connection that manages and its kind
    # takes found records on. An observed record is shown and never adopted.
    # See ``application.adoption``.
    observed_only: bool = True

    @property
    def spec(self) -> dict[str, Any]:
        return live_read(self.live).spec

    @property
    def label(self) -> str:
        return registry_label(self.kind)

    @property
    def hostname(self) -> str:
        return self.hostnames[0] if self.hostnames else ""

    @property
    def token(self) -> str:
        """A short, stable handle for this exact record, safe to put in a URL.

        Derived rather than stored because nothing persists an unmanaged record
        it exists only in the last sweep. Hashed rather than joined because
        an identity contains a DNS value, and a TXT record's value is neither
        short nor URL-safe.
        """

        return record_token(self.kind, self.identity)

    @property
    def readout(self) -> tuple[tuple[str, str], ...]:
        """What this record does, described by its own provider.

        Nothing outside a provider reads its spec fields: record kinds differ in
        shape, so each provider says how to describe itself.
        """

        provider = PROVIDERS[self.kind]
        if provider.readout is None:
            return ()
        try:
            rows = provider.readout(self.spec, {})
        except KeyError, TypeError, ValueError:
            return ()
        return tuple((row.label, str(row.desired)) for row in rows if row.desired)


def unmanaged() -> tuple[Unmanaged, ...]:
    """Records a provider holds that no declaration accounts for.

    A switched-off declaration counts, since taking its record on again would
    undo the switch-off. Matched on identity, as the reconcilers find their own
    records, and on the provider's id a declaration was observed holding
    (``ProviderSpec.provider_id``), so a record read before its declaration's
    change applied is still that declaration's.
    """

    declared: dict[str, set[tuple[str, ...]]] = {}
    bound: dict[str, set[str]] = {}
    rows = ManagedResource.objects.filter(kind__in=tuple(PROVIDERS)).values_list("kind", "spec", "status")
    for kind, spec, status in rows:
        declared.setdefault(kind, set()).add(record_identity(kind, spec))
        if (field := PROVIDERS[kind].provider_id) and isinstance(status, dict) and status.get(field):
            bound.setdefault(kind, set()).add(str(status[field]))

    manages = manages_through()
    found: list[Unmanaged] = []
    for snapshot in every_snapshot():
        provider = PROVIDERS.get(snapshot.kind)
        if provider is None or not provider.sweeps:
            continue
        known = declared.get(snapshot.kind, set())
        ids = bound.get(snapshot.kind, set())
        for record in snapshot.loaded:
            spec = record_spec(snapshot.kind, record)
            if spec is None or (provider.provider_id and str(vars(record).get(provider.provider_id) or "") in ids):
                continue
            identity = record_identity(snapshot.kind, spec)
            if not identity or identity in known:
                continue
            connection_ref = record.through
            found.append(
                Unmanaged(
                    kind=snapshot.kind,
                    identity=identity,
                    hostnames=service_hostnames(snapshot.kind, spec),
                    live=_live(snapshot.kind, spec),
                    record=record.stored(),
                    observed_at=snapshot.observed_at,
                    adoptable=not provider.adoption_gap and (provider.adopts is None or provider.adopts(record)),
                    connection_ref=connection_ref,
                    observed_only=bool(provider.adoption_gap) or not manages(snapshot.kind, connection_ref),
                )
            )
    return tuple(sorted(found, key=lambda item: (item.identity, item.kind)))


@dataclass(frozen=True, slots=True)
class UnmanagedService:
    """Every unmanaged record sharing one hostname, seen as one thing.

    Grouped because a hostname is the unit an operator thinks in, and because
    the managed table beside this one is already per-hostname: one service is
    one row and one adoption.
    """

    hostname: str
    items: tuple[Unmanaged, ...]

    @property
    def observed_only(self) -> bool:
        """Whether every record behind the name is read only to observe."""

        return all(item.observed_only for item in self.items)

    @property
    def observed_at(self):
        return max(item.observed_at for item in self.items)

    @property
    def facets(self) -> tuple[tuple[str, str, str], ...]:
        """``(id, label, value)`` per facet, lining up with the managed table.

        The value only. Each readout row carries its own label: "Answers with",
        "Forwards to", which is right on a detail card that has no column
        headings, and pure noise in a table whose column already says DNS. The
        secondary rows go the same way: what a list is for is scanning where a
        name points, and the rest is one click away.
        """

        by_facet = {
            PROVIDERS[item.kind].facet: item.readout
            for item in self.items
            if PROVIDERS[item.kind].facet and item.readout
        }
        return tuple(
            (
                facet_id,
                label,
                by_facet[facet_id][0][1] if facet_id in by_facet else "",
            )
            for facet_id, label in facets_here()
        )


def unmanaged_services() -> tuple[UnmanagedService, ...]:
    """Unmanaged records grouped by the service they serve.

    Records that serve no hostname are deliberately absent. A DMARC policy and a
    CAA record are real, unmanaged and worth adopting, but they are not services
    and grouping them here would file every one of them under a service whose
    name is the empty string.
    """

    grouped: dict[str, list[Unmanaged]] = {}
    for item in unmanaged():
        if not item.hostname:
            continue
        grouped.setdefault(item.hostname, []).append(item)
    return tuple(UnmanagedService(hostname=hostname, items=tuple(items)) for hostname, items in sorted(grouped.items()))


def find_unmanaged(kind: str, hostname: str = "", *, token: str = "") -> Unmanaged | None:
    """One unmanaged record, found by exact identity or by the name it serves.

    Both, because both questions are asked. "Adopt this service" means every
    record behind a hostname; "adopt this record" means one row of a zone, which
    may share its hostname with eight others and may serve nothing at all.
    """

    candidates = [item for item in unmanaged() if item.kind == kind]
    if token:
        return next((item for item in candidates if item.token == token), None)
    wanted = normalized_hostname(hostname)
    return next((item for item in candidates if wanted in item.hostnames), None)


@dataclass(frozen=True, slots=True)
class AdoptServiceCommand:
    hostname: Annotated[str, Names("services"), Describe(api="The hostname whose live records to manage in HQ.")]


class ServiceAdopted(TypedDict):
    """The records behind one hostname, taken under HQ's management."""

    ok: Literal[True]
    hostname: Annotated[str, Describe("The name whose records were adopted.")]
    adopted: Annotated[list[str], Describe("The keys of the records adopted.")]
    message: CallMessage


def _found_service(named: Mapping[str, Any]) -> UnmanagedService | None:
    wanted = normalized_hostname(named.get("hostname", ""))
    return next((service for service in unmanaged_services() if service.hostname == wanted), None)


FOUND_SERVICE = Addressed(
    find=_found_service,
    missing="HQ found nothing new to manage for that name. It may be managed already, or gone.",
    by=("hostname",),
)
SERVICE_MANAGED = Need(
    "service-managed",
    lambda found: not found.observed_only,
    "HQ reads that name only through connections that only read",
)


@transaction.atomic
def adopt_service(
    _command: AdoptServiceCommand,
    *,
    principal: Principal,
    current: UnmanagedService,
) -> ServiceAdopted:
    """Adopt every unmanaged record behind one hostname, or none of them.

    A hostname is the unit an operator is thinking about: its DNS record and
    the proxy host in front of it are one decision, not two. Atomic because a
    half-adopted service is worse than an unadopted one: HQ would manage the
    name's ingress while its DNS answer stayed outside, and the service page
    would show a gap that is not really there.
    """

    adopted = [
        take_on(item, principal=principal)["resource"]["key"] for item in current.items if not item.observed_only
    ]
    return {
        "ok": True,
        "hostname": current.hostname,
        "adopted": adopted,
        "message": f"HQ now manages {current.hostname} as {ended(', '.join(adopted))} {NOTHING_LIVE_CHANGED}",
    }


# The key and the type are the adopted record's own columns.
@stored_in(ManagedResource)
@dataclass(frozen=True, slots=True)
class AdoptCommand:
    kind: Annotated[str, Field(title="Type"), Describe(api="The type of record to bring under HQ's management.")]
    hostname: Annotated[str, Describe(api="The hostname whose record to adopt.")] = ""
    key: Annotated[str, Describe("The key the managed record is stored under; blank derives one.")] = ""
    # Set when adopting one specific record rather than everything a hostname
    # answers with. Takes precedence: it identifies exactly one row, where a
    # hostname may match several.
    token: Annotated[str, Describe("The token HQ gave the one live record when it read it.")] = ""


FOUND = Addressed(
    find=lambda named: find_unmanaged(named.get("kind", ""), named.get("hostname", ""), token=named.get("token", "")),
    missing="HQ found no new record of that type to manage. It may be managed already, or gone.",
    by=("kind",),
)


def _taken(found: Unmanaged) -> Reading:
    provider = PROVIDERS[found.kind]
    return Reading.unmet(detail=provider.why_not_adoptable()) if provider.adoption_gap else Reading.met()


# What a record found live must be for HQ to manage it.
ADOPTABLE = (
    Need("kind-taken-on", _taken, "HQ does not manage this type of record"),
    Need(
        "read-to-manage",
        lambda found: not found.observed_only,
        "This record is read through a connection that only reads. "
        "Its setup guide says how to let HQ make changes through it, which adopting needs",
    ),
)


def adopting(command: Any, found: Unmanaged) -> Change:
    """What managing ``found`` writes down: what is live, so nothing there moves."""

    key = getattr(command, "key", "") or found.hostname
    return Change(kind=found.kind, key=key, before={}, after=found.spec, label="Would be managed")


def adopting_service(_command: object, found: UnmanagedService) -> Change:
    """Each record of a name that managing it takes on."""

    return Change(kind="", key="", read={"records": [item.token for item in found.items]}, again=True)


def adopt(command: AdoptCommand, *, principal: Principal, current: Unmanaged) -> ResourceSaved:
    """Bring a record the provider already holds under HQ's management.

    The spec is the live record, never one posted by a form that could carry
    a stale or edited copy, so adopting asserts nothing new: the resource is
    born in sync and its first reconciliation is a no-op.
    """

    return take_on(current, principal=principal, key=command.key)


def take_on(found: Unmanaged, *, principal: Principal, key: str = "", enabled: bool = True) -> ResourceSaved:
    """Write down ``found`` as it is live, switched on or off."""

    # Every other write's capability check, spec validation, fingerprint and
    # audit record, rather than a row created here.
    result = save_adopted(found.live, key=key or suggested_key(found), enabled=enabled, principal=principal)
    key = result.get("resource", {}).get("key", "")
    _record_as_observed(key, found)
    # Adopting is the operator managing it again.
    let_in(found.kind, found.token)
    named = record_name(found.kind, result.get("resource", {}).get("spec") or {}, key)
    return {**result, "message": f"HQ now manages “{named}”. {NOTHING_LIVE_CHANGED}"}


def _record_as_observed(key: str, found: Unmanaged) -> None:
    """Mark an adopted resource as seen, because it just was.

    A typed declaration is born unobserved; an adopted one was read from the
    live record moments ago. Left unmarked it would say "never reported"
    forever, since nothing queues a reconcile for a resource that has not
    drifted, and a service assembled from it would read as incomplete.
    """

    resource = ManagedResource.objects.filter(key=key).first()
    if resource is None:
        return
    resource.observed_generation = resource.generation
    resource.last_observed_at = timezone.now()
    resource.status = observation(found.kind, found.spec, found.record)
    resource.conditions = stamped(
        resource.conditions,
        [
            {
                "type": READY,
                "status": True,
                "reason": "Adopted",
                "message": "Adopted from the live record.",
            }
        ],
    )
    resource.save(
        update_fields=[
            "observed_generation",
            "last_observed_at",
            "status",
            "conditions",
        ]
    )


def suggested_key(item: Unmanaged) -> str:
    """A free key an operator would recognize on a list of declarations."""

    return suggest_key(item.kind, item.spec)


def adopt_discovered(kind: str, *, principal) -> dict[str, Any]:
    """Take on every record of one kind that no declaration accounts for.

    Only through a connection that manages. A kind behind access
    (``requires_approval``) is taken on switched off: a report says what
    exists, never that anybody agreed to HQ acting on it.
    """

    excluded = kept_out()
    adopted: list[str] = []
    for item in unmanaged():
        if item.kind != kind or not item.adoptable or item.observed_only:
            continue
        if (item.kind, item.token) in excluded:
            continue
        try:
            result = take_on(item, principal=principal, enabled=not PROVIDERS[item.kind].requires_approval)
        except (ValidationError, ValueError) as error:
            # One record that cannot be adopted must not stop the rest, and the
            # next sweep tries again. A record that never can is said each time.
            logger.warning(
                "HQ could not take on the %s record %s: %s",
                item.kind,
                ", ".join(item.identity),
                error,
                extra={"event": "adoption.refused", "kind": item.kind},
            )
            continue
        adopted.append(result.get("resource", {}).get("key", ""))
    return {"adopted": [key for key in adopted if key]}
