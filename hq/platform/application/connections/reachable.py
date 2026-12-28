"""What HQ can reach, and what each of those things can act on.

HQ holds no credential, only each connection's report: the controller is
handed the credentials its machine keeps, and reports whether each endpoint
answers and what it sees. So this module reads a cache, never a secret, and the
page is a view of what is kept with no second list to drift from it.
"""

from collections.abc import Mapping
from typing import Annotated, Any, NotRequired, TypedDict

from pydantic import Field, create_model

from hq.domains.control_plane.connection_kinds import (
    CONNECTION_LABELS,
    connection_credential,
    connection_kinds,
    unread_kinds,
)
from hq.domains.control_plane.models import ManagedResource, ProviderConnection
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.provider_adapters import USES
from hq.domains.control_plane.providers import PROVIDERS, ProviderSpec, registry_label, resource_home
lazy from hq.domains.control_plane.names import normalized_hostname

from ..answer_fields import Permitted, RequiredPermissions, SchemaVersion, WebRoute
from ..cadence import CONTROLLER_REFRESH
from ..contracts import Effect
from ..describe import Describe, listed
from ..entity_links import entity_link, record_names
from ..integration_specs import CapabilitySpec, DetailRead, ListRead, ResourceSpec, typed_keys
from ..integration_validation import required_capability_names
from ..integrations import held_graph
from ..projection import projected
from ..record_errors import RecordNotFound
from ..references import Kind
from ..resources import BoundedQuery, EmptyQuery, one_of
from ..security import Capability, Principal
from ..ui import ended
from ..visit_refresh import VISIT_REFRESH, VisitRefreshCommand, request_visit_refresh
from .catalog import CONTROLLER_CONNECTIONS

# Declared next to the domains that emit them, so a gateway can import the
# record without importing this reader. Re-exported here as the one name
# callers already use.
from .contracts import (
    GRANT_MODELS,
    KEPT_HERE,
    ConnectionAbility,
    ConnectionFact,
    ConnectionInstance,
    ConnectionLink,
    ConnectionSpec,
)
from .lifecycle import WORKING, connection_standing, connection_uses, last_seen, probed
from .setup import GUIDE, documentation
lazy from .. import derived_reads
lazy from ..answers.path import HopRow
lazy from ..answers.reading import ReadingItem, ReadingRow, RecordItem, RecordQuery
lazy from ..infrastructure import enabled_resources
lazy from ..machines import machine_catalog, machine_index
lazy from ..resource_refusals import READINGS
lazy from ..zones import zone_names
lazy from . import context as connection_context
lazy from .answers import ConnectionStandingRecord, ConnectionStandingRow, CredentialRecord, CredentialRow
lazy from .credential_mint import credential_fixes
lazy from .credential_sight import fed_kinds, sight_by_connection
lazy from .rows import VAULT, connection_rows, forget_capability, from_vault, offered_rows


def _machines_reached(row: Any) -> tuple[ConnectionLink, ...]:
    """The machines one connection opens, each linked to its page.

    Tried in order of how directly the credential says so: the machines it
    reports reaching, its own name when that is a machine, and last the address
    it points at. None when nothing lands, so the endpoint column says only
    what HQ knows.
    """

    index = machine_index()
    by_url = {found.url: name for name in row.reaches if (found := index.named(name))}
    # And every machine the catalog says this connection reaches, such as the
    # devices a tailnet connection read.
    for item in machine_catalog():
        if row.connection_ref in item.reached_by:
            by_url.setdefault(item.url, item.name)
    if not by_url and (found := index.named(row.connection_ref) or index.at(row.endpoint)):
        by_url[found.url] = found.name
    return tuple(ConnectionLink(name, url) for url, name in by_url.items())


def _one_name(resource) -> str:
    """The one name a declaration stands for, or "" when it is not one thing.

    Read from the provider: its hostnames, else the words for its identity,
    else an identity of a single value.
    """

    provider = PROVIDERS.get(resource.kind)
    if provider is None:
        return ""
    spec = resource.spec or {}
    try:
        if provider.hostnames is not None:
            names = tuple(provider.hostnames(spec))
        elif provider.worded_fields:
            names = tuple(spec[field] for field in provider.worded_fields)
        elif provider.identity is not None:
            names = tuple(provider.identity(spec))
        else:
            return ""
    except KeyError, TypeError, ValueError:
        return ""
    return normalized_hostname(str(names[0])) if len(names) == 1 else ""


def _domain_page(name: str) -> str:
    """The page of the domain ``name`` is, where HQ knows it as one; else ""."""

    zone = normalized_hostname(name)
    return entity_link(Kind.ZONE, zone).url if zone in zone_names() else ""


@projected
def _declared_through() -> dict[str, list[ManagedResource]]:
    """The declarations that name each connection, by its ref and in key order."""

    found: dict[str, list[ManagedResource]] = {}
    for resource in sorted(enabled_resources(), key=lambda resource: resource.key):
        if ref := str(resource.spec.get("connection_ref", "")).strip():
            found.setdefault(ref, []).append(resource)
    return found


def _depends(row: Any) -> tuple[tuple[ConnectionLink, ...], tuple[ConnectionLink, ...]]:
    """Targets and dependencies, with a declaration that is a target shown once.

    What a credential says it can act on is the only source of its targets, so
    adding a VPS is registering it with Portainer, never an edit here. A
    declaration naming the same thing a target names folds into the target:
    the name stays, linked to the target's page or else the declaration's home,
    and carries the declaration's key.
    """

    targets = _machines_reached(row) or tuple(ConnectionLink(name, _domain_page(name)) for name in row.reaches)
    declared = _declared_through().get(row.connection_ref, [])
    by_name = {name: resource for resource in declared if (name := _one_name(resource))}
    folded: set[str] = set()
    merged = []
    for link in targets:
        match = by_name.get(normalized_hostname(link.label))
        if match is None or match.key in folded:
            merged.append(link)
            continue
        folded.add(match.key)
        merged.append(ConnectionLink(link.label, link.url or resource_home(match), resource_key=match.key))
    dependencies = tuple(
        ConnectionLink(
            record_names().get(each.key, each.key), entity_link("resource", each.key).url, resource_key=each.key
        )
        for each in declared
        if each.key not in folded
    )
    return tuple(merged), dependencies


@projected
def connection_names() -> Mapping[str, str]:
    """What a person calls each reported connection, by its ref.

    The ref is the credential's own name, so a connection is called by the
    service it reaches; the ref is added only where two share a service, the
    one place it tells them apart.
    """

    refs: dict[str, set[str]] = {}
    for row in connection_rows():
        if row.provider in CONNECTION_LABELS:
            refs.setdefault(row.provider, set()).add(row.connection_ref)
    return {
        ref: CONNECTION_LABELS[provider] if len(shared) == 1 else f"{CONNECTION_LABELS[provider]} ({ref})"
        for provider, shared in refs.items()
        for ref in shared
    }


def _failing_steps(row) -> tuple[tuple[str, str], ...]:
    return tuple(
        (str(item.get("step", "")), str(item.get("reason", "")))
        for item in (row.failing_steps or ())
        if isinstance(item, dict) and item.get("step")
    )


def unfinished_work() -> dict[tuple[str, str], tuple[str, ...]]:
    """``(controller id, connection ref)`` to each step the last pass could not
    finish through that connection, as "step (reason)"."""

    found = {}
    for row in connection_rows():
        steps = _failing_steps(row)
        if steps:
            found[(row.controller_id, row.connection_ref)] = tuple(f"{step} ({reason})" for step, reason in steps)
    return found


def _change_grant(kind: str, spec: ProviderSpec) -> dict:
    """How a change of ``kind`` proves its authority, from the credentials of
    the providers it acts through: what a scoped one is issued with to change
    things (``ConnectionKind.writes``), else the whole account. A kind that is
    only declared changes nothing at them, so it asks a scoped one for nothing."""

    held = [connection_kinds()[provider] for provider in (*spec.connection_providers, spec.issued_by) if provider]
    writes = {each.writes for each in held if each.credential == "scoped"}
    if len(writes) > 1:
        raise ValueError(f"{kind} acts through scoped credentials that need different permissions to change it.")
    if writes:
        needed = tuple(writes.pop())
        return {"grant": "scoped", "required_scopes": needed, "asks_no_scope": spec.declaration_only and not needed}
    return {"grant": "coarse"}


def _needs_writes(kind: str, provider: str) -> bool:
    """Whether ``kind`` cannot be done with ``provider``'s credential holding
    reads alone: a change that asks it for permissions, or a reading that asks
    for a write no read stands for."""

    if connection_credential(provider) != "scoped":
        return False
    if spec := PROVIDERS.get(kind):
        return bool(_change_grant(kind, spec).get("required_scopes"))
    return kind in OBSERVATIONS and any(name.reading is None for name in OBSERVATIONS[kind].requires)


def _controller_contract() -> tuple[tuple[ConnectionAbility, ...], Mapping[str, tuple[str, ...]]]:
    """Every ability a controller's connection may have, and each provider's
    by name (``provider_adapters.USES``); none that serves only a section that is disabled."""

    unread, carrying = unread_kinds(), connection_kinds()
    abilities = [
        ConnectionAbility(
            name=kind,
            label=registry_label(kind),
            summary=spec.summary,
            effect=Effect.INFRASTRUCTURE_CHANGE,
            governs_kinds=(kind,),
            subject_resource="records",
            **_change_grant(kind, spec),
        )
        for kind, spec in sorted(PROVIDERS.items())
        if kind not in unread and (spec.connection_providers or spec.issued_by)
    ]
    # Readers, which derive from no kind: a kind says what a credential may
    # change, an observer what it may look at.
    abilities.extend(
        ConnectionAbility(
            name=observer.name,
            label=observer.label,
            summary=observer.summary,
            effect=Effect.READ,
            subject_resource=observer.subject_resource,
            required_scopes=observer.requires,
            asks_no_scope=observer.asks_no_scope,
            grant=carried.credential,
        )
        for carried in carrying.values()
        for observer in carried.observes
    )
    # Every reading a provider feeds is something its credential lets HQ see.
    abilities.extend(
        ConnectionAbility(
            name=kind,
            label=reading.label,
            summary=ended(f"Reads {reading.label}"),
            effect=Effect.READ,
            required_scopes=tuple(reading.requires),
            asks_no_scope=reading.asks_no_scope,
            grant=reading.credential or carrying[reading.provider].credential,
        )
        for kind, reading in sorted(OBSERVATIONS.items())
        if reading.provider and kind not in unread
    )
    known = {ability.name for ability in abilities}
    return tuple(abilities), {
        provider: tuple(name for name in names if name in known) for provider, names in USES.items()
    }


def _controller_instances(
    ability_names: Mapping[str, tuple[str, ...]],
) -> tuple[ConnectionInstance, ...]:
    instances = []
    rows = connection_rows()
    name_controller = len({item.controller_id for item in rows}) > 1
    sights = sight_by_connection()
    uses = connection_uses()
    fixes = credential_fixes()
    vaulted = from_vault()
    for row in rows:
        targets, dependencies = _depends(row)
        sight = sights.get(row.connection_ref)
        fix = fixes.get(row.connection_ref)
        held = fix.held if fix else None
        instances.append(
            ConnectionInstance(
                id=f"{row.controller_id}:{row.connection_ref}",
                label=row.connection_ref,
                kind=row.provider,
                status=probed(reachable=row.reachable, was_probed=row.probed).tone,
                # One no probe reads says what proves it works: HQ's last use of it.
                detail=used.said if (used := uses.get((row.controller_id, row.connection_ref))) else row.detail,
                endpoint=row.endpoint,
                observed_at=last_seen(row),
                # A kind its provider's sweeps read through each connection
                # (a reading, an edge's Caddy routes) is the connection's only
                # where its own sweep read it, so a shell into shared hosting
                # is never said to change an edge's routes. One that manages
                # nothing is asked for no write (``credential_permissions``),
                # so it does none of what needs one.
                ability_names=tuple(
                    name
                    for name in ability_names.get(row.provider, ())
                    if (row.manages or not _needs_writes(name, row.provider))
                    and (
                        sight is None
                        or name not in fed_kinds(row.provider)
                        or any(seen.kind == name for seen in sight.sights)
                    )
                ),
                targets=targets,
                dependencies=dependencies,
                facts=tuple(
                    fact
                    for fact in (
                        ConnectionFact("Controller", row.controller_id)
                        if name_controller and row.controller_id
                        else None,
                        *(
                            ConnectionFact("Could not finish", f"{step} ({reason})")
                            for step, reason in _failing_steps(row)
                        ),
                    )
                    if fact is not None
                ),
                controller_id=row.controller_id,
                connection_ref=row.connection_ref,
                # The controller reports reach, not permission. What kind of
                # credential this is comes from the provider's own model,
                # declared once beside the providers.
                credential_model=connection_credential(row.provider),
                # What a read through it proves it holds, and what its stated
                # grants give, which are then the whole of what it holds.
                granted_scopes=tuple(dict.fromkeys((*(sight.granted if sight else ()), *(held or ())))),
                scopes_known=held is not None,
                # What it lacks, the one judgment its row's fix says too: what
                # its service refused and what its listed grants fall short of.
                refused_scopes=fix.missing if fix else (),
                surplus_scopes=fix.surplus if fix else (),
                secret_store=VAULT if row.controller_id in vaulted else KEPT_HERE,
            )
        )
    return tuple(instances)


def _controller_connection_spec() -> ConnectionSpec:
    abilities, ability_names = _controller_contract()
    return ConnectionSpec(
        name=CONTROLLER_CONNECTIONS,
        label="Infrastructure",
        summary="What HQ connects to.",
        required_capability=Capability.READ,
        instance_provider=lambda: _controller_instances(ability_names),
        abilities=abilities,
        # The one family fed by sweeps rather than by its own configuration,
        # so the one whose emptiness means a report has not arrived.
        empty_message="The controller has not reported yet.",
        documentation_url=GUIDE,
    )


def connection_specs() -> tuple[ConnectionSpec, ...]:
    """The controller-observed family emitted by the Connections domain."""

    return (_controller_connection_spec(),)


# The shape describe_connections answers in; it moves when that shape does.
CONNECTIONS_SCHEMA_VERSION = 1


class AbilityDescription(TypedDict):
    """One ability a connection family offers, as ``describe_connections``
    names it: what it is, and with the family named, what it needs and acts on."""

    name: Annotated[str, Describe("The name of what it lets HQ do, unique within its type of connection.")]
    label: Annotated[str, Describe("What it lets HQ do, in a few words.")]
    effect: Effect
    summary: NotRequired[Annotated[str, Describe("What it lets HQ do, in a sentence.")]]
    required_scopes: NotRequired[
        Annotated[list[str], Describe("The permissions the credential must carry for it, in the service's own names.")]
    ]
    grant: NotRequired[
        Annotated[
            str,
            Describe(
                f"How HQ proves the credential allows it: {listed(GRANT_MODELS)}, where `scoped` is checked against "
                "`required_scopes`."
            ),
        ]
    ]
    capability: NotRequired[Annotated[str | None, Describe("The command that uses it, by name; null for none.")]]
    governs_kinds: NotRequired[Annotated[list[str], Describe("The types of record it lets HQ manage; empty for none.")]]
    subject_resource: NotRequired[
        Annotated[
            str | None,
            Describe("The list those records are read from, by the name `describe_resources` gives it; null for none."),
        ]
    ]


class ConnectionDescription(TypedDict):
    """One connection family as every adapter describes it."""

    name: Annotated[str, Describe("The name of this type of connection.")]
    label: Annotated[str, Describe("The name a page gives this type of connection.")]
    summary: Annotated[str, Describe("What this type of connection lets HQ reach, in a sentence.")]
    required_capabilities: RequiredPermissions
    web_route: WebRoute
    management_route: Annotated[
        str | None, Describe("The page where its settings are changed, by its route name; null for none.")
    ]
    setup_route: Annotated[str | None, Describe("The page where one is set up, by its route name; null for none.")]
    documentation_url: Annotated[str | None, Describe("The service's own documentation for it; null for none.")]
    secret_store: Annotated[
        str | None,
        Describe("Where each one's credential is kept; null for one that needs none, or whose connections each say."),
    ]
    abilities: Annotated[list[AbilityDescription], Describe("What it lets HQ do, one entry for each thing.")]
    permitted: NotRequired[Permitted]


class ConnectionCatalog(TypedDict):
    """What ``describe_connections`` answers."""

    schema_version: SchemaVersion
    connections: Annotated[
        list[ConnectionDescription],
        Describe("Each type of connection asked for: every one HQ knows, or the one named."),
    ]


def _ability(ability: ConnectionAbility, *, whole: bool) -> AbilityDescription:
    described: AbilityDescription = {"name": ability.name, "label": ability.label, "effect": ability.effect}
    if whole:
        described |= {
            "summary": ability.summary,
            "required_scopes": list(ability.required_scopes),
            "grant": ability.grant,
            "capability": ability.capability or None,
            "governs_kinds": list(ability.governs_kinds),
            "subject_resource": ability.subject_resource or None,
        }
    return described


def _connection(spec: ConnectionSpec, principal: Principal | None, *, whole: bool) -> ConnectionDescription:
    described: ConnectionDescription = {
        "name": spec.name,
        "label": spec.label,
        "summary": spec.summary,
        "required_capabilities": list(required_capability_names(spec)),
        "web_route": spec.web_route or None,
        "management_route": spec.management_route or None,
        "setup_route": spec.setup_route or None,
        "documentation_url": documentation(spec) or None,
        "secret_store": spec.secret_store or None,
        "abilities": [_ability(ability, whole=whole) for ability in spec.abilities],
    }
    if principal is not None:
        described["permitted"] = spec.permitted_to(principal)
    return described


def describe_connections(*, principal: Principal | None = None, name: str | None = None) -> ConnectionCatalog:
    """Every connection family and what each of its abilities is; or, given
    ``name``, that family with what each ability needs and acts on. Given
    ``principal``, each entry says whether it is ``permitted``: whether the
    principal's capabilities admit the family."""

    families = held_graph().connections
    if name is not None and name not in families:
        raise RecordNotFound("No type of connection has that name; describe_connections names each.")
    asked = families.values() if name is None else [families[name]]
    return {
        "schema_version": CONNECTIONS_SCHEMA_VERSION,
        "connections": [_connection(spec, principal, whole=name is not None) for spec in asked],
    }


def connections_for(provider: str) -> tuple[ProviderConnection, ...]:
    """The connections that are one of these, working ones first.

    Ordering is the whole contract: a menu built from this offers a working
    credential before a broken one, and never silently omits the broken one,
    an operator whose token expired needs to see the connection they already
    have, marked, rather than an empty list that reads as "you never set it up".
    One no controller reports now is offered nowhere.
    """

    return tuple(
        sorted(
            (row for row in offered_rows() if row.provider == provider),
            key=lambda row: (connection_standing(row) not in WORKING, row.connection_ref),
        )
    )


def reachable_through(provider: str) -> tuple[tuple[str, str], ...]:
    """Everything the connections of one kind can act on, as (name, connection).

    A machine behind two Portainers is listed once, under the first that can
    reach it, because the question a form is asking is "where does this run",
    not "by which route".
    """

    seen: dict[str, str] = {}
    for connection in connections_for(provider):
        for name in connection.reaches:
            seen.setdefault(name, connection.connection_ref)
    return tuple(sorted(seen.items()))


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            VISIT_REFRESH,
            "Ask again for the readings one page is made of, where they are due.",
            Effect.READ_REQUEST,
            Capability.MANAGE_INFRASTRUCTURE,
            VisitRefreshCommand,
            request_visit_refresh,
            execution_notes=(
                "Find what the page is made of from what it is about; the request names no reading or connection.",
                "Ask only for what is due, read on a schedule, and read without logging in to a machine.",
                "Ask nothing while no controller will come to read it.",
            ),
            label="Read a page again",
            reached_from="control_plane:connections",
        ),
        CONTROLLER_REFRESH,
        forget_capability(),
    )


ReadingQuery = create_model(
    "ReadingQuery",
    __base__=BoundedQuery,
    provider=(
        one_of(sorted({spec.provider for spec in OBSERVATIONS.values() if spec.provider is not None})) | None,
        Field(default=None, description="Only the readings from this service; absent, every service's."),
    ),
)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "request.path",
            "Request path",
            "How the calling request reached HQ, hop by hop, and the request standard's checks decided at each.",
            Capability.READ,
            listing=ListRead(derived_reads.list_request_path, EmptyQuery, HopRow),
            web_route="connection",
            pass_principal=True,
        ),
        ResourceSpec(
            READINGS,
            "Readings",
            "Each type of reading, when it was last read, and the records it holds.",
            Capability.READ,
            listing=ListRead(derived_reads.list_readings, ReadingQuery, ReadingItem, fields=typed_keys(ReadingRow)),
            detail=DetailRead(derived_reads.get_reading, example="cloudflare.edge_certificate"),
            identifier="kind",
            web_route="control_plane:connections",
        ),
        ResourceSpec(
            "reading.records",
            "Reading records",
            "Each record a reading holds, of one type or every type, filtered by its own fields.",
            Capability.READ,
            listing=ListRead(derived_reads.list_reading_records, RecordQuery, RecordItem),
            web_route="control_plane:connections",
        ),
        ResourceSpec(
            "credentials",
            "Credential access",
            "What each connection's credential can read, and what it would need to read more.",
            Capability.READ,
            listing=ListRead(
                derived_reads.list_credentials, EmptyQuery, CredentialRecord, fields=typed_keys(CredentialRow)
            ),
            detail=DetailRead(derived_reads.get_credential, example="adguard"),
            identifier="provider",
            web_route="control_plane:connections",
        ),
        ResourceSpec(
            "connections",
            "Connection status",
            "Each connection with what its credential sees, how fresh each reading is, what "
            "was refused and the fix. It also gives the counts and the security checks.",
            Capability.READ,
            listing=ListRead(
                connection_context.list_connection_standing,
                EmptyQuery,
                ConnectionStandingRecord,
                fields=typed_keys(ConnectionStandingRow),
            ),
            detail=DetailRead(connection_context.get_connection_standing, example="adguard"),
            identifier="connection_ref",
            web_route="control_plane:connections",
            pass_principal=True,
        ),
    )
