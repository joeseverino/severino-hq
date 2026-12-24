"""The brakes on agents, on /mcp/ and on the machine API: the switch that pauses
every agent, a person's block on one client, and the approval and block of
each tailnet device an agent calls from (``agent_devices``), and what each
agent's client may ask for, as HQ declares its API in Pocket ID. The Agents
domain's commands, a session's sign-out among them, are declared here."""

import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from itertools import chain
from typing import Annotated, Any, Literal, NamedTuple, TypedDict
from urllib.parse import quote

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from pydantic import Field, ValidationError

from hq.domains.control_plane.models import CapabilityRule, ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import (
    API_KIND,
    API_RECORD,
    DEFAULT_SIGNING,
    PocketIDAPIStatus,
    PocketIDClient,
    in_words,
    listed,
)
from hq.domains.control_plane.providers import reported, validate_spec
from hq.platform.application.security import (
    AGENT_SURFACES,
    DEVICE_INTERFACE,
    NEEDS_A_PERSON,
    Capability,
    Principal,
    agent_grantable,
    person,
    subject_of,
)
from hq.platform.core.models import AgentAccess, AgentIdentity
lazy from hq.platform.core import sign_in_key
lazy from hq.platform.core.audit import say_on_delete, say_on_save

from . import agent_devices
from .agent_devices import DeviceStanding
from .agent_registry import identities, identity_of
from .capability_policy import SET_POLICY, PolicyCommand, apply_changes
from .checks import Need, require
from .command_fields import REGISTERED, Describe
from .command_target import Target
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .moments import moment
from .projection import projected
from .record_errors import InputError
from .records.saves import held
from .refusal_codes import Code
from .refusal_status import Refusal
from .sessions import SIGN_OUT, SignOutCommand, sign_out
from .titled import Titled
from .tokens import Ungranted
from .ui import ended
lazy from .capabilities import capability_registry
lazy from .derived_inputs import Blocked, blocked as derived_blocked
lazy from .infrastructure import ManagedResourceCommand, declaration, save_sourced
lazy from .tables import Cell, Fact

logger = logging.getLogger("severino.agents")


SET_AGENT_ACCESS = "agent.access.set"
SET_AGENT_BLOCK = "agent.block.set"
REMOVE_AGENT = "agent.remove"

# Every interface a token reaches HQ through, where a client can be blocked.
TOKEN_INTERFACES = AGENT_SURFACES | {DEVICE_INTERFACE}


def paused_interfaces(*, drawn: bool = False) -> frozenset[str]:
    """The interfaces the Agents pause refuses right now: every agent's, or none.

    The one reading of the pause. The doors ask it through ``refusal``, and
    approving what an agent asked for and the controller's claim of what it
    queued through ``held_askers``, so pausing agents stops every agent on
    every surface at once, and a person's interface is never in it.
    ``drawn`` reads it as a page draws it (``pause_drawn``), which decides nothing.
    """

    return AGENT_SURFACES if (pause_drawn() if drawn else agents_paused()) else frozenset()


def blocks() -> Blocked:
    """Read through ``derived_inputs.blocked``, whose answer moves only with a block."""

    clients = _blocked_clients().values_list("client_id", "person_key")
    return Blocked(tuple(sorted(clients)), agent_devices.blocked_devices())


def held_askers(*, drawn: bool = False) -> Q:
    """The rows asked for by a caller the brakes hold now, over ``requested_actor``,
    ``requested_person_key``, ``requested_device`` and ``requested_interface``.

    What an agent already asked for stops with it, a pending hold and queued
    work alike: approving a hold and the controller's claim exclude these. A
    query rather than a check per row, so the claim stays one statement, its
    brakes read in the same transaction. Lifting the brake releases the rows
    as they stand. ``drawn`` is for what a page says of its
    rows alone (``paused_interfaces``).
    """

    found = derived_blocked()
    held = Q(pk__in=())
    for client, person_key in found.clients:
        held |= Q(requested_actor=client, requested_person_key=person_key, requested_interface__in=TOKEN_INTERFACES)
    for client, node in found.devices:
        held |= Q(requested_actor=client, requested_device=node, requested_interface__in=AGENT_SURFACES)
    if paused := paused_interfaces(drawn=drawn):
        held |= Q(requested_interface__in=paused)
    return held


@dataclass(frozen=True, slots=True)
class AgentRefusal:
    """Why a caller may do nothing right now: a code a client keys on, and a sentence for it."""

    code: Code
    reason: str
    # What the thing that refused said, which its audit row keeps as well.
    detail: str = ""

    @property
    def refusal(self) -> Refusal:
        """What every door answers."""

        return Refusal(self.code, self.reason)


AGENTS_PAUSED = AgentRefusal(Code.AGENTS_PAUSED, "An operator paused all agents in HQ. Try again later.")
AGENT_BLOCKED = AgentRefusal(Code.AGENT_BLOCKED, "An operator blocked this client in HQ.")
DEVICE_AWAITING_APPROVAL = AgentRefusal(
    Code.DEVICE_AWAITING_APPROVAL,
    "This client is not approved on this device yet. Once it is approved on HQ's Agents page, the next call runs.",
)
DEVICE_BLOCKED = AgentRefusal(
    Code.DEVICE_BLOCKED,
    "An operator blocked this client on this device. It can be allowed again on HQ's Agents page.",
)
DEVICE_UNKNOWN = AgentRefusal(
    Code.DEVICE_UNKNOWN,
    "No tailnet device sent this call, so HQ refused it. Call HQ over the tailnet from the agent's device, "
    "then approve that device on HQ's Agents page.",
)
TAILNET_UNAVAILABLE = AgentRefusal(
    Code.TAILNET_UNAVAILABLE,
    "HQ could not ask tailscaled which device sent this call, so HQ refused it. "
    "Try again. If it keeps failing, check tailscaled on HQ's host.",
)
_DEVICE_REFUSALS = {
    DeviceStanding.AWAITING: DEVICE_AWAITING_APPROVAL,
    DeviceStanding.BLOCKED: DEVICE_BLOCKED,
}
_UNPLACED_REFUSALS = {Code.DEVICE_UNKNOWN: DEVICE_UNKNOWN, Code.TAILNET_UNAVAILABLE: TAILNET_UNAVAILABLE}


def unplaced(refused: Code, detail: str = "") -> AgentRefusal:
    """The refusal of a call the tailnet could not place, with the daemon's own words where it has any."""

    refusal = _UNPLACED_REFUSALS[refused]
    if not detail:
        return refusal
    said = ended(f"tailscaled said: {detail}")
    return AgentRefusal(refusal.code, f"{refusal.reason} {said}", said)


def refusal(principal: Principal) -> AgentRefusal | None:
    """The refusal that applies to this caller now, or None when it may act.

    The one question both doors ask of the principal they authenticated,
    never of the surface they serve, so a person's own device runs while every
    agent beside it is refused. Every brake on a caller answers here, so a new
    one changes neither door.
    """

    if principal.interface in TOKEN_INTERFACES and blocked(principal):
        return AGENT_BLOCKED
    standing = agent_devices.standing(principal)
    if (device := _DEVICE_REFUSALS.get(standing)) is not None:
        row = agent_devices.where(principal)
        return AgentRefusal(device.code, f"{device.reason} Its row there: {row}") if row else device
    if principal.interface in paused_interfaces():
        return AGENTS_PAUSED
    return None


def blocked(principal: Principal) -> bool:
    """Whether a person blocked this one client as this person, read on every call. Fails closed.

    Asked of every token, a person's own device included, so a lost phone
    stops with its client while the rest go on, and a client one person
    blocked still runs for another who signed it in.
    """

    try:
        return _blocked_clients().filter(client_id=principal.actor, person_key=principal.person_key).exists()
    except DatabaseError:
        logger.warning(
            "Agent block unreadable; refusing %s.", principal.actor, extra={"event": "agents.block.unreadable"}
        )
        return True


def _blocked_clients() -> QuerySet[AgentIdentity]:
    return AgentIdentity.objects.filter(blocked_at__isnull=False)


def agents_paused() -> bool:
    """The switch itself, read on every call, never cached. Fails closed."""

    try:
        row = AgentAccess.objects.filter(pk=1).only("paused").first()
    except DatabaseError:
        logger.warning("Agent access unreadable; refusing agents.", extra={"event": "agents.access.unreadable"})
        return True
    return bool(row and row.paused)


@projected
def pause_drawn() -> bool:
    """The switch as a page draws it, its menu and its control from one read. No door asks this."""

    return agents_paused()


@dataclass(frozen=True, slots=True)
class AgentAccessCommand:
    """Whether every agent is paused."""

    paused: Annotated[bool, Describe(api="Whether every agent is paused.")]


class AgentsPaused(TypedDict):
    """Whether agents are paused, as the call left it."""

    ok: Literal[True]
    paused: Annotated[bool, Describe("Whether every agent is paused now.")]


def set_agents_paused(command: AgentAccessCommand, *, principal: Principal) -> AgentsPaused:
    """Set, not toggle, so a repeated request cannot undo itself. People only."""

    user = person(principal)
    paused = command.paused
    with transaction.atomic():
        row = AgentAccess.objects.select_for_update().filter(pk=1).first() or AgentAccess(pk=1)
        if row.paused == paused:
            return {"ok": True, "paused": paused}
        row.paused = paused
        row.changed_by = user
        row.changed_at = timezone.now()
        say_on_save(row, "Agents paused" if paused else "Agents resumed")
        row.save()
    return {"ok": True, "paused": paused}


@dataclass(frozen=True, slots=True)
class AgentBlockCommand:
    """Whether this one agent is blocked."""

    blocked: Annotated[bool, Describe(api="Whether the agent is blocked.")]


class AgentBlocked(TypedDict):
    """One agent's block, as the call left it."""

    ok: Literal[True]
    client_id: Annotated[str, Describe("The client the call blocked or allowed, by its client id.")]
    subject: Annotated[str, Describe("The agent the call blocked or allowed: its client and the account it acts for.")]
    blocked: Annotated[bool, Describe("Whether the agent is blocked now.")]


AGENT = Target(
    noun="agent",
    find=lambda subject: identity_of(str(subject)).first(),
    shared=lambda subject: identities().get(str(subject)),
    named_by="client ID",
)
# A client is registered in Pocket ID, so HQ may not have seen the one a grant names.
CLIENT = Target(noun="client", find=str, sent_as="client_id")


def _subject(row: AgentIdentity) -> str:
    return subject_of(row.client_id, row.person_key)


def _kept_in_pocket_id(row: AgentIdentity) -> tuple[Fact, ...]:
    """The client a removal leaves in Pocket ID, linked there, since HQ deletes none."""

    if not (page := client_page(row.client_id)):
        return ()
    name = agent_name(row, client_names())
    return (Fact("Stays in Pocket ID", Cell(name, page, external=True), "Delete it there to end its sign-in"),)


def set_agent_blocked(command: AgentBlockCommand, *, principal: Principal, current: AgentIdentity) -> AgentBlocked:
    """Block or allow one agent HQ has seen, by its subject (``security.agent_subject``). Set, not toggled. People only."""

    user = person(principal)
    blocking = command.blocked
    with transaction.atomic():
        row = held(current)
        answer: AgentBlocked = {"ok": True, "client_id": row.client_id, "subject": _subject(row), "blocked": blocking}
        if (row.blocked_at is not None) == blocking:
            return answer
        row.blocked_at = timezone.now() if blocking else None
        row.blocked_by = user if blocking else None
        say_on_save(row, f"{'Blocked' if blocking else 'Allowed'} {row}")
        row.save(update_fields=["blocked_at", "blocked_by"])
    return answer


@dataclass(frozen=True, slots=True)
class AgentRemoveCommand:
    """Removing one agent names nothing but the agent."""


class AgentRemoved(TypedDict):
    """One agent's removal, and what went with it."""

    ok: Literal[True]
    client_id: Annotated[str, Describe("The client the call removed, by its client id.")]
    subject: Annotated[str, Describe("The agent the call removed: its client and the account it acts for.")]
    devices: Annotated[int, Describe("How many of its tailnet devices were removed with it.")]
    rules: Annotated[int, Describe("How many of its own rules were removed with it.")]


UNBLOCKED = Need(
    "agent-unblocked",
    lambda agent: agent.blocked_at is None,
    "Allow this agent before you remove it. A blocked agent stays listed so its block holds",
)


def remove_agent(_command: AgentRemoveCommand, *, principal: Principal, current: AgentIdentity) -> AgentRemoved:
    """Remove one agent HQ has seen, by its subject, with its devices and its own rules. People only.

    Removal grants nothing: a client that signs in again is a new identity
    whose devices are judged again. It never lifts a block, which only a
    person's allow ends. The audit log and held changes stay.
    """

    person(principal)
    with transaction.atomic():
        row = held(current)
        require((UNBLOCKED,), row)
        rules, _ = CapabilityRule.objects.filter(subject=_subject(row)).delete()
        devices = row.devices.count()
        say_on_delete(row, f"Removed {row}")
        row.delete()
        _withdraw(row.client_id, principal=principal)
    return {"ok": True, "client_id": row.client_id, "subject": _subject(row), "devices": devices, "rules": rules}


def _withdraw(client_id: str, *, principal: Principal) -> None:
    """Take ``client_id``'s grant out of HQ's API once no agent of it is
    left, so nothing in Pocket ID outlives the last row that shows it."""

    if AgentIdentity.objects.filter(client_id=client_id).exists():
        return
    current = declared()
    grants = {**(current.spec.get("grants") or {} if current else {})}
    if grants.pop(client_id, None) is not None:
        declare(principal=principal, grants=grants)


SET_AGENT_GRANT = "agent.grant.set"
# The operation a sweep's declaration is written under, as HQ.
DECLARE = Titled("pocket_id.api.declare", "Declared HQ's API in Pocket ID")


# HQ's API in Pocket ID is declared here and nowhere else: as HQ at each sweep,
# so a release that adds a command reaches Pocket ID with no hand step, and as
# the person who changes an agent's grant. Its reconcile is automatic, so each
# new generation is applied once it is written (docs/Security.md#agents).


def catalog() -> dict[str, dict[str, str]]:
    """The permission list: every capability an agent's token could carry, each
    described by the commands it permits."""

    commands: dict[str, list[str]] = defaultdict(list)
    for spec in capability_registry():
        for needed in spec.required_capabilities:
            commands[str(needed)].append(spec.title)
    return listed(sorted(agent_grantable()), commands)


def declared() -> ManagedResource | None:
    return declaration(API_KIND, API_RECORD)


def applied(api: ManagedResource) -> PocketIDAPIStatus:
    """What the last apply left in Pocket ID, as the controller reported it."""

    return reported(api, PocketIDAPIStatus)


def client_names() -> Mapping[str, str]:
    """The name Pocket ID lists each client by, by its client id, as the last apply found it."""

    api = _granted()
    return api.status.names if api is not None else {}


def client_read(client_id: str) -> PocketIDClient | None:
    """``client_id`` as the last apply found it in Pocket ID; None where it read none."""

    api = _granted()
    return next((each for each in api.status.agents if each.client == client_id), None) if api else None


def client_page(client_id: str) -> str:
    """The page of ``client_id`` in Pocket ID, or "" where the last apply found none."""

    api = _granted()
    if api is None or client_id not in api.status.names:
        return ""
    return f"{api.issuer}/settings/admin/clients/{quote(client_id, safe='')}"


def machine_clients() -> frozenset[str]:
    """Each client that signs in to HQ as itself, called yet or not: those
    Pocket ID lists, and those HQ grants, which it may list no more."""

    if (api := _granted()) is None:
        return frozenset()
    granted = (client for client, grant in api.grants.items() if grant.get("machine"))
    return frozenset(chain((client.client for client in api.status.agents if client.itself), granted))


type GrantStanding = Literal["granted", "granting", "absent", "none", ""]


def grant_standing(identity: AgentIdentity) -> GrantStanding:
    """Whether HQ grants ``identity``'s client what its kind of token asks
    for: a person's agent on their behalf, a machine's as itself. Granted
    once Pocket ID holds it, granting while HQ declared it and Pocket ID has
    not, absent where a machine's client is gone from there, none while HQ
    declares nothing for it, and "" while HQ manages no API there to know. A metadata document's agents share the grant Pocket ID
    gives every document."""

    if (api := _granted()) is None:
        return ""
    client = identity.client_id
    if not REGISTERED.fullmatch(client):
        return "granted" if api.status.documents and identity.person_key else "none"
    grant = api.grants.get(client) or {}
    if not (grant.get("delegated") if identity.person_key else grant.get("machine")):
        return "none"
    read = client_read(client)
    if not identity.person_key and api.status.read:
        if read is None:
            return "absent"
        if read.itself:
            return "granted" if set(grant["machine"]) <= set(read.holds) else "granting"
    return "granted" if client in api.status.granted else "granting"


def machine_grant(client_id: str) -> tuple[str, ...]:
    """The permissions HQ declares ``client_id`` holds as itself."""

    api = _granted()
    return tuple((api.grants.get(client_id) or {}).get("machine") or ()) if api else ()


class _Granted(NamedTuple):
    """What HQ declares of its agents' clients, and what the last apply found of them."""

    issuer: str
    grants: Mapping[str, Any]
    status: PocketIDAPIStatus


@projected
def _granted() -> _Granted | None:
    """None while HQ manages no API in Pocket ID. Read once however many
    agents a page names."""

    try:
        if (record := declared()) is None:
            return None
        return _Granted(record.spec["issuer"], record.spec.get("grants") or {}, applied(record))
    except DatabaseError, ValidationError:
        return None


def machine_grantable() -> frozenset[str]:
    """Every permission a machine's agent could use: one that keeps something
    of a person's is refused it whatever its grant."""

    return agent_grantable() - NEEDS_A_PERSON


class Permission(NamedTuple):
    """A permission as a person chooses it: its key, its title, and what it acts on."""

    key: str
    title: str
    group: str


READ_ONLY = "Read only"


def machine_permissions() -> tuple[Permission, ...]:
    """Every permission a machine's agent may be granted: what only reads,
    then the rest under what each acts on."""

    effects: dict[str, set[Effect]] = defaultdict(set)
    for spec in capability_registry():
        for needed in spec.required_capabilities:
            effects[str(needed)].add(spec.effect)
    found = []
    for key in machine_grantable():
        # HQ's own name the verb first (write_assets), an extension's last (example.write).
        acts_on, dotted, verb = key.rpartition(".")
        if not dotted:
            verb, _, acts_on = key.partition("_")
        reads = verb == "read" or (effects[key] and effects[key] <= {Effect.READ, Effect.READ_REQUEST})
        found.append(Permission(key, in_words(key), READ_ONLY if reads else in_words(acts_on or key)))
    return tuple(
        sorted(found, key=lambda each: (each.group != READ_ONLY, each.group, each.key != Capability.READ, each.key))
    )


@dataclass(frozen=True, slots=True)
class DeclaredAPI:
    """HQ's API in Pocket ID as one admission reads it, once: what HQ declares
    (``spec``, None while it declares no API at the issuer that signs its
    tokens) and what the last apply found there (``status``). One that could
    not be read admits nothing."""

    spec: Mapping[str, Any] | None = None
    status: Mapping[str, Any] = field(default_factory=dict)
    unread: bool = False

    def signed_with(self, issued: float | None) -> tuple[str, ...]:
        """The algorithm Pocket ID signed HQ's API's tokens with at ``issued``.

        A token issued before an apply changed it was signed with the one
        before, and lives no longer than its lifetime; near the change, by
        the clock skew HQ allows, either. So no token is refused across the
        switch, and none is verified by an algorithm Pocket ID was not
        signing with when it was issued.
        """

        if self.unread:
            return ()
        now = str(self.status.get("signing") or DEFAULT_SIGNING)
        before = str(self.status.get("signed_before") or DEFAULT_SIGNING)
        since = self.switched
        if since is None or issued is None:
            return (now,)
        skew = settings.SEVERINO_API_LEEWAY_SECONDS
        if issued >= since + skew:
            return (now,)
        if issued < since - skew:
            return (before,)
        return tuple(dict.fromkeys((now, before)))

    @property
    def switched(self) -> float | None:
        """When an apply last changed the algorithm, as a POSIX time; None while none has."""

        since = moment(self.status.get("signing_since"))
        return since.timestamp() if since is not None else None

    def held(self, principal: Principal) -> Principal:
        """``principal`` holding no more than HQ declares its client may hold
        now, or ``Ungranted`` when that leaves it nothing.

        Pocket ID can revoke no access token, so a grant narrowed on the
        Agents page would otherwise live in a token minted before it for the
        token's whole life.
        """

        allowed = self.allowed(principal.actor, principal.person_key)
        if allowed is None:
            return principal
        held = frozenset(capability for capability in principal.capabilities if str(capability) in allowed)
        if not held:
            raise Ungranted(replace(principal, capabilities=frozenset()))
        return replace(principal, capabilities=held)

    def allowed(self, client_id: str, person_key: str) -> frozenset[str] | None:
        """What the declaration lets ``client_id`` hold, for a person or as
        itself; None while there is none, where the token's scope is the only
        grant there is. A client named by a metadata document holds the
        ceiling every such client is admitted at."""

        if self.unread:
            return frozenset()
        if self.spec is None:
            return None
        listed = frozenset(self.spec.get("permissions") or ())
        if not REGISTERED.fullmatch(client_id):
            return listed if person_key else frozenset()
        grant = (self.spec.get("grants") or {}).get(client_id) or {}
        if person_key:
            return listed if grant.get("delegated") else frozenset()
        return listed.intersection(grant.get("machine") or ())


def declared_api() -> DeclaredAPI:
    """HQ's API in Pocket ID as it stands, read on every admission, never cached. Fails closed."""

    try:
        found = ManagedResource.objects.filter(key=API_RECORD, kind=API_KIND).values_list("spec", "status").first()
    except DatabaseError:
        logger.warning("HQ's API unreadable; refusing tokens.", extra={"event": "agents.grant.unreadable"})
        return DeclaredAPI(unread=True)
    # A declaration at another issuer says nothing of the tokens this one signs.
    if found is None or found[0].get("issuer") != settings.OIDC_ISSUER:
        return DeclaredAPI()
    return DeclaredAPI(found[0], found[1] or {})


def agent_name(identity: AgentIdentity, names: Mapping[str, str]) -> str:
    """What a person reads an agent as: its client's name (``client_names``), else its client id."""

    return names.get(identity.client_id, identity.client_id)


def agent_label(identity: AgentIdentity, names: Mapping[str, str]) -> str:
    """An agent as a person reads it among others: its name, and the person it acts for."""

    name = agent_name(identity, names)
    return name if identity.person is None else f"{name} for {identity.person.get_username()}"


def accepted() -> frozenset[str] | None:
    """The keys Pocket ID accepted at the last apply, or None while HQ declares
    no API there, where the catalog is all HQ knows of. Fails closed: a record
    that cannot be read accepted nothing."""

    try:
        record = declared()
        if record is None:
            return None
        return frozenset(applied(record).accepted)
    except DatabaseError, ValidationError:
        return frozenset()


def _declares() -> bool:
    return bool(settings.OIDC_ISSUER and settings.SEVERINO_API_RESOURCE)


# What HQ must hold for a client's grant to be written.
DECLARES_API = Need(
    "api-declared", lambda _client: _declares(), "HQ signs in through no Pocket ID, so it declares no API there"
)


@transaction.atomic
def declare(*, principal: Principal, grants: dict[str, dict[str, Any]] | None = None) -> bool:
    """Write HQ's API as the catalog and ``grants`` (else the grants held) say
    now, as ``principal``. False while HQ names no issuer or no resource, so it
    declares none; unchanged, it writes nothing."""

    if not _declares():
        return False
    current = ManagedResource.objects.select_for_update().filter(key=API_RECORD).first()
    permissions = catalog()
    held = (current.spec.get("grants") or {} if current else {}) if grants is None else grants
    spec = validate_spec(
        API_KIND,
        {
            "issuer": settings.OIDC_ISSUER,
            "origin": sign_in_key.issuer(),
            "sign_in": settings.OIDC_RP_CLIENT_ID,
            "resource": settings.SEVERINO_API_RESOURCE,
            "permissions": permissions,
            # A permission a release took out of the catalog is no longer held.
            "grants": {
                client: {**grant, "machine": [key for key in grant.get("machine") or () if key in permissions]}
                for client, grant in held.items()
            },
        },
    )
    if current is None or current.spec != spec:
        save_sourced(
            ManagedResourceCommand(key=API_RECORD, kind=API_KIND, spec=spec),
            principal=principal,
            current=current,
        )
    return True


@dataclass(frozen=True, slots=True)
class AgentGrantCommand:
    """What one agent's client may ask HQ's API for. Neither removes its grant."""

    delegated: Annotated[
        bool,
        Field(title="On behalf of people"),
        Describe(api="Whether it may ask for every permission but own_device on a signed-in person's behalf."),
    ] = False
    machine: Annotated[
        tuple[str, ...],
        Field(title="What it may do"),
        Describe(api="The permissions it holds as itself, each by its key."),
    ] = ()


class AgentGranted(TypedDict):
    """One client's grant on HQ's API, as the call declared it."""

    ok: Literal[True]
    client_id: Annotated[str, Describe("The client the call granted, by its client id.")]
    delegated: Annotated[bool, Describe("Whether it may ask on a signed-in person's behalf now.")]
    machine: Annotated[list[str], Describe("The permissions it holds as itself now.")]


@transaction.atomic
def set_agent_grant(command: AgentGrantCommand, *, principal: Principal, current: str) -> AgentGranted:
    """Declare one client's grant on HQ's API, which the controller writes to
    Pocket ID. Set, not toggled. It never gives ``own_device``: a device's
    standing is its administrator's to give in Pocket ID."""

    machine = sorted(set(command.machine))
    if unknown := set(machine) - machine_grantable():
        raise InputError("Name only permissions an agent may hold as itself.", details={"refused": sorted(unknown)})
    api = declared()
    grants = {**(api.spec.get("grants") or {} if api else {})}
    grants.pop(current, None)
    if command.delegated or machine:
        grants[current] = {"delegated": command.delegated, "machine": machine}
    declare(principal=principal, grants=dict(sorted(grants.items())))
    return {"ok": True, "client_id": current, "delegated": command.delegated, "machine": machine}


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        # Who may act as an agent, decided by a person (security.HELD_ONLY_AT), so
        # no credential widens or frees itself.
        CapabilitySpec(
            SET_AGENT_ACCESS,
            "Pause every agent, on MCP and the machine API, or let them back in.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            AgentAccessCommand,
            set_agents_paused,
            execution_notes=("Set the state rather than toggle it, so asking twice changes nothing.",),
            label="Pause or resume agents",
            variants=(("on", "Pause all agents"), ("off", "Resume agents")),
            state=agents_paused,
        ),
        CapabilitySpec(
            SET_AGENT_BLOCK,
            "Block one agent's client on MCP and the machine API, or let it back in.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            AgentBlockCommand,
            set_agent_blocked,
            AGENT,
            execution_notes=("Set the state rather than toggle it, so asking twice changes nothing.",),
            label="Block or allow an agent",
            variants=(("on", "Block"), ("off", "Allow")),
            reached_from="agent_policy",
            state=lambda agent: agent.blocked_at is not None,
        ),
        CapabilitySpec(
            REMOVE_AGENT,
            "Remove one agent HQ has seen, with its devices, its own rules and its client's last grant.",
            Effect.DESTRUCTIVE,
            Capability.GOVERN_AGENTS,
            AgentRemoveCommand,
            remove_agent,
            replace(AGENT, beside=_kept_in_pocket_id),
            needs=(UNBLOCKED,),
            execution_notes=(
                "Keeps its audit log and requests. A client that signs in again becomes a new agent.",
                "Withdraw its client's grant on HQ's API once no agent of that client is left.",
                "Keep its client in Pocket ID, which stays listed until it is deleted there.",
            ),
            label="Remove an agent",
            verb="Remove",
            reached_from="agent_policy",
        ),
        CapabilitySpec(
            agent_devices.APPROVE_AGENT_DEVICE,
            "Approve a tailnet device an agent called from, so its calls from there run, or withdraw the approval.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            agent_devices.AgentDeviceApprovalCommand,
            agent_devices.set_device_approved,
            agent_devices.DEVICE,
            execution_notes=(
                "Only the user an agent acts for approves the device it called from.",
                "Set the state rather than toggle it, so asking twice changes nothing.",
            ),
            label="Approve an agent's device",
            variants=(("on", "Approve"), ("off", "Withdraw")),
            reached_from="agent_policy",
            state=lambda device: device.approved_at is not None,
            tools=("tailscale",),
        ),
        CapabilitySpec(
            agent_devices.BLOCK_AGENT_DEVICE,
            "Block one tailnet device an agent calls from, on MCP and the machine API, or let it back in.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            agent_devices.AgentDeviceBlockCommand,
            agent_devices.set_device_blocked,
            agent_devices.DEVICE,
            execution_notes=("Set the state rather than toggle it, so asking twice changes nothing.",),
            label="Block or allow an agent's device",
            variants=(("on", "Block"), ("off", "Allow")),
            reached_from="agent_policy",
            state=lambda device: device.blocked_at is not None,
            tools=("tailscale",),
        ),
        CapabilitySpec(
            SET_AGENT_GRANT,
            "Declare what one agent's client may ask HQ's API for in Pocket ID, or remove its grant.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            AgentGrantCommand,
            set_agent_grant,
            CLIENT,
            needs=(DECLARES_API,),
            execution_notes=(
                "For a signed-in person, grant every permission but own_device, each one a release adds included.",
                "As itself, grant exactly the permissions named; refuse one no agent may hold.",
                "Never give own_device, and keep it where an administrator gave it.",
                "Set the grant rather than add to it, so asking twice changes nothing; neither removes it.",
            ),
            label="Grant an agent",
            verb="Grant",
            variants=(("change", "Change"),),
            reached_from="agent_policy",
        ),
        CapabilitySpec(
            SET_POLICY,
            "Set whether one agent's call to one action runs, waits for approval, or is refused.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            PolicyCommand,
            apply_changes,
            execution_notes=(
                "Change only the rules that differ from the current ones, each recorded on its own.",
                "Narrow only what Pocket ID granted: refuse a rule for an action the agent's grant does not carry.",
                "Refuse a rule for an action taken only in the browser, and approval for a read.",
            ),
            label="Set the agent policy",
        ),
        CapabilitySpec(
            SIGN_OUT,
            "Sign a user out of HQ when Pocket ID ends one of their sessions or all of them.",
            Effect.REMOTE_WRITE,
            Capability.END_SESSIONS,
            SignOutCommand,
            sign_out,
            execution_notes=(
                "Find the user who signed in as Pocket ID's subject; if none did, there is nothing to do.",
                "End their live sessions from the Pocket ID session named, and any that recorded none.",
                "With no session named, end every one, leaving the account and any local password alone.",
            ),
            label="Sign a user out",
        ),
    )
