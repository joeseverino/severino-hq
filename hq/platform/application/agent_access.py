"""The brakes on agents, on /mcp/ and on the machine API: the switch that pauses
every agent, a person's block on one client, and the approval and block of
each tailnet device an agent calls from (``agent_devices``), and what each
agent's client may ask for, as HQ declares its API in Pocket ID. The Agents
domain's commands, a session's sign-out among them, are declared here."""

import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, Literal, TypedDict

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from pydantic import Field, ValidationError

from hq.domains.control_plane.models import CapabilityRule, ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import (
    API_KIND,
    API_RECORD,
    DEFAULT_SIGNING,
    PocketIDAPIStatus,
    listed,
)
from hq.domains.control_plane.providers import reported, validate_spec
from hq.platform.application.security import (
    AGENT_SURFACES,
    DEVICE_INTERFACE,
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
from .agent_registry import identity_of
from .capability_policy import SET_POLICY, PolicyCommand, apply_changes
from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .moments import moment
from .own_devices import REGISTERED, SET_OWN_DEVICE, OwnDeviceCommand, set_own_device
from .projection import read_once
from .record_errors import PolicyError, RecordNotFound
from .refusal_codes import Code
from .refusal_status import Refusal
from .sessions import SIGN_OUT, SignOutCommand, sign_out
from .titled import Titled
from .tokens import Ungranted
from .ui import ended
lazy from .capabilities import capability_registry
lazy from .infrastructure import ManagedResourceCommand, declaration, save_sourced

logger = logging.getLogger("severino.agents")


SET_AGENT_ACCESS = "agent.access.set"
SET_AGENT_BLOCK = "agent.block.set"
REMOVE_AGENT = "agent.remove"

# Every interface a token reaches HQ through, where a client can be blocked.
TOKEN_INTERFACES = AGENT_SURFACES | {DEVICE_INTERFACE}


def paused_interfaces() -> frozenset[str]:
    """The interfaces the Agents pause refuses right now: every agent's, or none.

    The one reading of the pause. The doors ask it through ``refusal``, and
    approving what an agent asked for and the controller's claim of what it
    queued through ``held_askers``, so pausing agents stops every agent on
    every surface at once, and a person's interface is never in it.
    """

    return AGENT_SURFACES if agents_paused() else frozenset()


def held_askers() -> Q:
    """The rows asked for by a caller the brakes hold now, over ``requested_actor`` and ``requested_interface``.

    What an agent already asked for stops with it, a pending hold and queued
    work alike: approving a hold and the controller's claim exclude these. A
    query rather than a check per row, so the claim stays one statement and the
    block is read in the same one. Lifting the brake releases the rows as they
    stand.
    """

    blocked = _blocked_clients().filter(
        client_id=OuterRef("requested_actor"), person_key=OuterRef("requested_person_key")
    )
    held = Q(Exists(blocked)) & Q(requested_interface__in=TOKEN_INTERFACES)
    held |= agent_devices.blocked_askers()
    if paused := paused_interfaces():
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


def set_agent_blocked(command: AgentBlockCommand, *, principal: Principal, current_key: str) -> AgentBlocked:
    """Block or allow one agent HQ has seen, by its subject (``security.agent_subject``). Set, not toggled. People only."""

    user = person(principal)
    blocking = command.blocked
    with transaction.atomic():
        row = identity_of(current_key).select_for_update().first()
        if row is None:
            raise RecordNotFound("No agent with that client has called HQ.")
        answer: AgentBlocked = {"ok": True, "client_id": row.client_id, "subject": current_key, "blocked": blocking}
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


def remove_agent(_command: AgentRemoveCommand, *, principal: Principal, current_key: str) -> AgentRemoved:
    """Remove one agent HQ has seen, by its subject, with its devices and its own rules. People only.

    Removal grants nothing: a client that signs in again is a new identity
    whose devices are judged again. It never lifts a block, which only a
    person's allow ends. The audit log and held changes stay.
    """

    person(principal)
    with transaction.atomic():
        row = identity_of(current_key).select_for_update().first()
        if row is None:
            raise RecordNotFound("No agent with that client has called HQ.")
        if row.blocked_at is not None:
            raise PolicyError("Allow this agent before you remove it. A blocked agent stays listed so its block holds.")
        rules, _ = CapabilityRule.objects.filter(subject=subject_of(row.client_id, row.person_key)).delete()
        devices = row.devices.count()
        say_on_delete(row, f"Removed {row}")
        row.delete()
        _withdraw(row.client_id, principal=principal)
    return {"ok": True, "client_id": row.client_id, "subject": current_key, "devices": devices, "rules": rules}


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
    """The name each agent named by a metadata document gives itself, by its
    client id, as the last apply found them; none where it cannot be read.
    Read once however many agents a page names."""

    def load() -> Mapping[str, str]:
        try:
            record = declared()
            return applied(record).names if record else {}
        except DatabaseError, ValidationError:
            return {}

    return read_once("agent_access.client_names", load)


type GrantStanding = Literal["granted", "granting", "none", ""]


def grant_standing(identity: AgentIdentity) -> GrantStanding:
    """Whether HQ grants ``identity``'s client what its kind of token asks
    for: a person's agent on their behalf, a machine's as itself. Granted
    once Pocket ID holds it, granting while HQ declared it and Pocket ID has
    not, none while HQ declares nothing for it, and "" while HQ manages no API
    there to know. A metadata document's agents share the grant Pocket ID
    gives every document."""

    found = _grants()
    if found is None:
        return ""
    held, granted, documents = found
    client = identity.client_id
    if not REGISTERED.fullmatch(client):
        return "granted" if documents and identity.person_key else "none"
    grant = held.get(client) or {}
    if not (grant.get("delegated") if identity.person_key else grant.get("machine")):
        return "none"
    return "granted" if client in granted else "granting"


def machine_grant(client_id: str) -> tuple[str, ...]:
    """The permissions HQ declares ``client_id`` holds as itself."""

    found = _grants()
    return tuple((found[0].get(client_id) or {}).get("machine") or ()) if found else ()


def _grants() -> tuple[Mapping[str, Any], frozenset[str], bool] | None:
    """The grants HQ declares by client, the clients Pocket ID holds a grant
    for, and whether it admits metadata documents; None while HQ manages no
    API there. Read once however many agents a page names."""

    def load() -> tuple[Mapping[str, Any], frozenset[str], bool] | None:
        try:
            record = declared()
            if record is None:
                return None
            status = applied(record)
            return record.spec.get("grants") or {}, frozenset(status.granted), status.documents
        except DatabaseError, ValidationError:
            return None

    return read_once("agent_access.grants", load)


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

        allowed = self._grant(principal.actor, principal.person_key)
        if allowed is None:
            return principal
        held = frozenset(capability for capability in principal.capabilities if str(capability) in allowed)
        if not held:
            raise Ungranted(replace(principal, capabilities=frozenset()))
        return replace(principal, capabilities=held)

    def _grant(self, client_id: str, person_key: str) -> frozenset[str] | None:
        """What the declaration lets ``client_id`` hold, for a person or as
        itself; None while there is none, where the token's scope is the only
        grant there is, as for a client HQ declares nothing for until it has
        adopted what Pocket ID holds (``declare``). A client named by a
        metadata document holds the ceiling every such client is admitted at."""

        if self.unread:
            return frozenset()
        if self.spec is None:
            return None
        listed = frozenset(self.spec.get("permissions") or ())
        if not REGISTERED.fullmatch(client_id):
            return listed if person_key else frozenset()
        grants = self.spec.get("grants") or {}
        if client_id not in grants and not self.spec.get("adopted"):
            return None
        grant = grants.get(client_id) or {}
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
    """What a person reads an agent as: the name its metadata document gives
    it, where its client is named by one (``client_names``), else its client
    id."""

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


def declare(*, principal: Principal, grants: dict[str, dict[str, Any]] | None = None) -> bool:
    """Write HQ's API as the catalog and ``grants`` (else the grants held) say
    now, as ``principal``. False while HQ names no issuer or no resource, so it
    declares none; unchanged, it writes nothing."""

    if not (settings.OIDC_ISSUER and settings.SEVERINO_API_RESOURCE):
        return False
    current = ManagedResource.objects.select_for_update().filter(key=API_RECORD).first()
    permissions = catalog()
    held = (current.spec.get("grants") or {} if current else {}) if grants is None else grants
    adopted = bool(current and current.spec.get("adopted"))
    # Once, after an apply first reads what Pocket ID holds for the clients HQ
    # declares nothing for, HQ declares that too, so a grant given only there
    # keeps working once admission holds every token to the declaration.
    undeclared = (current.status or {}).get("undeclared") if current and grants is None else None
    if not adopted and undeclared is not None:
        held, adopted = {**undeclared, **held}, True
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
            "adopted": adopted,
        },
    )
    if current is None or current.spec != spec:
        save_sourced(
            ManagedResourceCommand(key=API_RECORD, kind=API_KIND, spec=spec),
            principal=principal,
            current_key=API_RECORD if current else None,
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
        tuple[str, ...], Field(title="As itself"), Describe(api="The permissions it holds as itself, each by its key.")
    ] = ()


class AgentGranted(TypedDict):
    """One client's grant on HQ's API, as the call declared it."""

    ok: Literal[True]
    client_id: Annotated[str, Describe("The client the call granted, by its client id.")]
    delegated: Annotated[bool, Describe("Whether it may ask on a signed-in person's behalf now.")]
    machine: Annotated[list[str], Describe("The permissions it holds as itself now.")]


@transaction.atomic
def set_agent_grant(command: AgentGrantCommand, *, principal: Principal, current_client_id: str) -> AgentGranted:
    """Declare one client's grant on HQ's API, which the controller writes to
    Pocket ID. Set, not toggled. It never gives ``own_device``: a device's
    standing is its administrator's to give in Pocket ID."""

    machine = sorted(set(command.machine))
    if unknown := set(machine) - agent_grantable():
        raise PolicyError("Name only permissions an agent may hold.", details={"refused": sorted(unknown)})
    current = declared()
    grants = {**(current.spec.get("grants") or {} if current else {})}
    grants.pop(current_client_id, None)
    if command.delegated or machine:
        grants[current_client_id] = {"delegated": command.delegated, "machine": machine}
    if not declare(principal=principal, grants=dict(sorted(grants.items()))):
        raise PolicyError("HQ signs in through no Pocket ID, so it declares no API there.")
    return {"ok": True, "client_id": current_client_id, "delegated": command.delegated, "machine": machine}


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
            "key",
            target_label="Client",
            target_help="The client id of an agent HQ has seen.",
            execution_notes=(
                "Refuse a client HQ has never seen.",
                "Set the state rather than toggle it, so asking twice changes nothing.",
            ),
            label="Block or allow an agent",
            variants=(("on", "Block"), ("off", "Allow")),
            reached_from="agent_policy",
            state=blocked,
        ),
        CapabilitySpec(
            REMOVE_AGENT,
            "Remove one agent HQ has seen, with its devices, its own rules and its client's last grant, so it is listed no more.",
            Effect.DESTRUCTIVE,
            Capability.GOVERN_AGENTS,
            AgentRemoveCommand,
            remove_agent,
            "key",
            target_label="Client",
            target_help="The client id of an agent HQ has seen.",
            execution_notes=(
                "Refuse a client HQ has never seen.",
                "Refuse a blocked agent, so removing it never lifts its block.",
                "Keeps its audit log and requests. A client that signs in again becomes a new agent.",
                "Withdraw its client's grant on HQ's API once no agent of that client is left.",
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
            "key",
            target_label="Device",
            target_help="The record of a device an agent has called HQ from.",
            execution_notes=(
                "Refuse a device no agent has called from.",
                "Only the user an agent acts for approves the device it called from.",
                "Set the state rather than toggle it, so asking twice changes nothing.",
            ),
            label="Approve an agent's device",
            variants=(("on", "Approve"), ("off", "Withdraw")),
            reached_from="agent_policy",
            state=agent_devices.device_approved,
        ),
        CapabilitySpec(
            agent_devices.BLOCK_AGENT_DEVICE,
            "Block one tailnet device an agent calls from, on MCP and the machine API, or let it back in.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            agent_devices.AgentDeviceBlockCommand,
            agent_devices.set_device_blocked,
            "key",
            target_label="Device",
            target_help="The record of a device an agent has called HQ from.",
            execution_notes=(
                "Refuse a device no agent has called from.",
                "Set the state rather than toggle it, so asking twice changes nothing.",
            ),
            label="Block or allow an agent's device",
            variants=(("on", "Block"), ("off", "Allow")),
            reached_from="agent_policy",
            state=agent_devices.device_blocked,
        ),
        CapabilitySpec(
            SET_OWN_DEVICE,
            "Register a client as one of your own devices, so its token acts as you, or remove it.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            OwnDeviceCommand,
            set_own_device,
            "client_id",
            target_label="Client",
            target_help="The client id Pocket ID registered for your device.",
            execution_notes=(
                "Register the device only as your own, never as another user's.",
                "Refuse a client id Pocket ID could not have registered.",
                "Set the state rather than toggle it, so asking twice changes nothing.",
            ),
            label="Register or remove your device",
            variants=(("on", "Register"), ("off", "Remove")),
            reached_from="agent_policy",
        ),
        CapabilitySpec(
            SET_AGENT_GRANT,
            "Declare what one agent's client may ask HQ's API for in Pocket ID, or remove its grant.",
            Effect.REMOTE_WRITE,
            Capability.GOVERN_AGENTS,
            AgentGrantCommand,
            set_agent_grant,
            "client_id",
            target_label="Client",
            target_help="The client id Pocket ID registered for the agent.",
            execution_notes=(
                "For a signed-in person, grant every permission but own_device, each one a release adds included.",
                "As itself, grant exactly the permissions named; refuse one no agent may hold.",
                "Never give own_device, and keep it where an administrator gave it.",
                "Set the grant rather than add to it, so asking twice changes nothing; neither removes it.",
            ),
            label="Grant an agent",
            verb="Grant",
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
