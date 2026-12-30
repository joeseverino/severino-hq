"""The brakes on agents, on /mcp/ and on the machine API: the switch that pauses
every agent, a person's block on one client, and the approval and block of
each tailnet device an agent calls from (``agent_devices``), and what each
agent's client may ask for, as HQ declares its API in Pocket ID. The Agents
domain's commands, a session's sign-out among them, are declared here."""

import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import chain
from typing import Annotated, Any, Literal, NamedTuple, Self, TypedDict
from urllib.parse import quote

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q, QuerySet
from pydantic import Field, ValidationError

from hq.domains.control_plane.models import CapabilityRule, ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import (
    API_KIND,
    API_RECORD,
    DEFAULT_SIGNING,
    MANAGER_ID,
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
    agent_grant,
    agent_grantable,
    declared_capabilities,
    host_capabilities,
    person,
    subject_of,
)
from hq.platform.core.models import AgentAccess, AgentIdentity
lazy from hq.platform.core import sign_in_key
lazy from hq.platform.core.audit import say_on_delete, say_on_save

from . import agent_devices, roles
from .agent_devices import DeviceStanding
from .agent_registry import identities, identity_of
from .capability_policy import SET_POLICY, PolicyCommand, apply_changes, narrowed, widens
from .checks import Need
from .command_fields import REGISTERED, Describe
from .command_target import Target
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .linked_accounts import sign_ins
from .moments import moment
from .projection import projected
from .record_errors import InputError, Refused
from .records.commands import EDIT
from .records.saves import held
from .refusal_codes import Code
from .sessions import SIGN_OUT, SignOutCommand, sign_out
from .titled import Titled
from .tokens import Ungranted
lazy from .capabilities import capability_registry
lazy from .derived_inputs import Blocked, blocked as derived_blocked
lazy from .doors import by_name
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


AGENTS_PAUSED = Refused("An operator paused all agents in HQ. Try again later.", code=Code.AGENTS_PAUSED)
AGENT_BLOCKED = Refused("An operator blocked this client in HQ.", code=Code.AGENT_BLOCKED)
DEVICE_AWAITING_APPROVAL = Refused(
    "This client is not approved on this device yet. Approve it on HQ's Agents page, then call again.",
    code=Code.DEVICE_AWAITING_APPROVAL,
)
DEVICE_BLOCKED = Refused(
    "An operator blocked this client on this device. It can be allowed again on HQ's Agents page.",
    code=Code.DEVICE_BLOCKED,
)
DEVICE_UNKNOWN = Refused(
    "No tailnet device sent this call, so HQ refused it. Call HQ over the tailnet from the agent's device, "
    "then approve that device on HQ's Agents page.",
    code=Code.DEVICE_UNKNOWN,
)
TAILNET_UNAVAILABLE = Refused(
    "HQ could not ask tailscaled which device sent this call, so HQ refused it. "
    "Try again. If it keeps failing, check tailscaled on HQ's host.",
    code=Code.TAILNET_UNAVAILABLE,
)
_DEVICE_REFUSALS = {
    DeviceStanding.AWAITING: DEVICE_AWAITING_APPROVAL,
    DeviceStanding.BLOCKED: DEVICE_BLOCKED,
}
_UNPLACED_REFUSALS = {Code.DEVICE_UNKNOWN: DEVICE_UNKNOWN, Code.TAILNET_UNAVAILABLE: TAILNET_UNAVAILABLE}


def unplaced(code: Code, detail: str = "") -> Refused:
    """The refusal of a call the tailnet could not place, with the daemon's own words where it has any."""

    refused = _UNPLACED_REFUSALS[code]
    return replace(refused, said=f"{refused.said} {detail}") if detail else refused


def refusal(principal: Principal) -> Refused | None:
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
        return replace(device, said=f"{device.said} Its row there: {row}") if row else device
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


@transaction.atomic
def set_agents_paused(command: AgentAccessCommand, *, principal: Principal) -> AgentsPaused:
    """Set, not toggle, so a repeated request cannot undo itself. People only."""

    person(principal)
    pause_agents(paused=command.paused)
    return {"ok": True, "paused": command.paused}


def pause_agents(*, paused: bool) -> None:
    row = AgentAccess.objects.select_for_update().filter(pk=1).first() or AgentAccess(pk=1)
    if row.paused != paused:
        row.paused = paused
        say_on_save(row, "Agents paused" if row.paused else "Agents resumed")
        row.save()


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
    called=lambda row: by_name(str(row), row.client_id),
    named_by="client ID",
)


def _subject(row: AgentIdentity) -> str:
    return subject_of(row.client_id, row.person_key)


def _kept_in_pocket_id(row: AgentIdentity) -> tuple[Fact, ...]:
    """The client a removal leaves in Pocket ID, linked there, since HQ deletes none."""

    if not (page := client_page(row.client_id)):
        return ()
    name = agent_name(row, client_names())
    return (Fact("Stays in Pocket ID", Cell(name, page, external=True), "Delete it there to end its sign-in"),)


@transaction.atomic
def set_agent_blocked(command: AgentBlockCommand, *, principal: Principal, current: AgentIdentity) -> AgentBlocked:
    """Block or allow one agent HQ has seen, by its subject (``security.agent_subject``)."""

    row = agent_devices.set_blocked(current, on=command.blocked, principal=principal)
    return {"ok": True, "client_id": row.client_id, "subject": _subject(row), "blocked": command.blocked}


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


def _lifts_a_limit(_command: AgentRemoveCommand, agent: AgentIdentity) -> bool:
    """Whether removing ``agent`` would let it do more: a limit goes with it (a
    block on it or on a device of it, or a rule that asks or blocks), and its
    client keeps its grant, so it could sign in again without one."""

    api = declared_api()
    if api.spec is not None and (agent.client_id not in api.grants or not _others(agent).exists()):
        return False
    blocked = agent.blocked_at is not None or agent.devices.filter(blocked_at__isnull=False).exists()
    return blocked or _subject(agent) in narrowed()


def _others(agent: AgentIdentity) -> QuerySet[AgentIdentity]:
    """The other agents of ``agent``'s client, each another person's sign-in, whose grant is the same one."""

    return AgentIdentity.objects.filter(client_id=agent.client_id).exclude(pk=agent.pk)


def remove_agent(_command: AgentRemoveCommand, *, principal: Principal, current: AgentIdentity) -> AgentRemoved:
    """Remove one agent HQ has seen, by its subject, with its devices and its own rules. People only.

    Its client's grant goes with its last agent, so one that signs in again
    runs nothing until a person grants it anew, and its devices are judged
    again. The audit log and held changes stay.
    """

    person(principal)
    with transaction.atomic():
        row = held(current)
        rules, _ = CapabilityRule.objects.filter(subject=_subject(row)).delete()
        devices = row.devices.count()
        say_on_delete(row, f"Removed {row}")
        row.delete()
        _withdraw(row.client_id, principal=principal)
    return {"ok": True, "client_id": row.client_id, "subject": _subject(row), "devices": devices, "rules": rules}


def _withdraw(client_id: str, *, principal: Principal) -> None:
    """Take ``client_id``'s grant out of HQ's API once no agent of it is
    left, so nothing in Pocket ID outlives the last row that shows it."""

    current = declared()
    if current is None or client_id not in DeclaredAPI(current.spec).grants:
        return
    if not AgentIdentity.objects.filter(client_id=client_id).exists():
        declare(principal=principal, grants={client_id: None})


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

    return drawn_api().status.names


def app_clients() -> frozenset[str]:
    """Each client registered in Pocket ID that HQ may grant: every one but HQ's own two."""

    status = drawn_api().status
    own = {status.sign_in_client.client, status.manager_client.client}
    return frozenset(client for client in status.names if REGISTERED.fullmatch(client)) - own


# A client is registered in Pocket ID, so HQ may not have seen the one a grant names.
CLIENT = Target(
    noun="client",
    find=str,
    sent_as="client_id",
    names=app_clients,
    reads=Capability.GOVERN_AGENTS,
    called=lambda client: by_name(client, client),
    holds=lambda client: declared_api().grants.get(client, {}),
)


def client_read(client_id: str) -> PocketIDClient | None:
    """``client_id`` as the last apply found it in Pocket ID; None where it read none."""

    return next((each for each in drawn_api().status.agents if each.client == client_id), None)


def client_page(client_id: str) -> str:
    """The page of ``client_id`` in Pocket ID, or "" where the last apply found none."""

    if client_id not in client_names():
        return ""
    return f"{settings.OIDC_ISSUER}/settings/admin/clients/{quote(client_id, safe='')}"


def machine_clients() -> frozenset[str]:
    """Each client that signs in to HQ as itself, called yet or not: those
    Pocket ID lists, and those HQ grants, which it may list no more."""

    api = drawn_api()
    granted = (client for client, grant in api.grants.items() if grant.get("machine"))
    return frozenset(chain((client.client for client in api.status.agents if client.itself), granted))


def person_clients() -> frozenset[str]:
    """Each client HQ grants on behalf of the people who sign in through it, called yet or not."""

    return frozenset(client for client, grant in drawn_api().grants.items() if grant.get("delegated"))


def callers() -> dict[str, AgentIdentity]:
    """Every agent that has called HQ or may, by its subject: those seen, and,
    unsaved, each client HQ grants as itself, and each it grants for people that
    nobody has used yet as each person who may sign in, with what its grant
    would carry."""

    api, seen = drawn_api(), identities()
    may = [
        AgentIdentity(client_id=client, granted=sorted(machine_grantable().intersection(grant["machine"])))
        for client, grant in api.grants.items()
        if grant.get("machine")
    ]
    if unused := person_clients() - {identity.client_id for identity in seen.values()}:
        may += [
            AgentIdentity(
                client_id=client,
                person_key=key,
                person=user,
                granted=sorted(agent_grant(api.allowed(client, key) or (), roles.grants(roles.role_of(user)))),
            )
            for key, user in sign_ins().items()
            for client in sorted(unused)
        ]
    return {_subject(identity): identity for identity in may} | seen


type GrantStanding = Literal["granted", "granting", "absent", "none", ""]


def grant_standing(client: str, *, for_people: bool) -> GrantStanding:
    """Whether HQ grants ``client`` what its kind of token asks for: a
    person's agent on their behalf (``for_people``), a machine's as itself. Granted
    once Pocket ID holds it, granting while HQ declared it and Pocket ID has
    not, absent where a machine's client is gone from there, none while HQ
    declares nothing for it, and "" while HQ manages no API there to know. A
    metadata document's agents share the grant Pocket ID gives every document."""

    api = drawn_api()
    if api.spec is None:
        return ""
    if not REGISTERED.fullmatch(client):
        return "granted" if api.status.documents and for_people else "none"
    grant = api.grants.get(client, {})
    if not (grant.get("delegated") if for_people else grant.get("machine")):
        return "none"
    read = client_read(client)
    if not for_people and api.status.read:
        if read is None:
            return "absent"
        if read.itself:
            return "granted" if set(grant["machine"]) <= set(read.holds) else "granting"
    return "granted" if client in api.status.granted else "granting"


def machine_grant(client_id: str) -> tuple[str, ...]:
    """The permissions HQ declares ``client_id`` holds as itself."""

    return tuple(drawn_api().grants.get(client_id, {}).get("machine") or ())


def machine_grantable() -> frozenset[str]:
    """Every permission a machine's agent could use: one that keeps something
    of a person's is refused it whatever its grant."""

    return agent_grantable() - NEEDS_A_PERSON


class Permission(NamedTuple):
    """A permission as a person chooses it: its key, its title, and what it acts on."""

    key: str
    title: str
    group: str


READ_ONLY = "Read-only"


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
class Signing:
    """The three facts of the last apply's report that admission verifies a
    token by, each empty before the first apply. The report's other fields are
    not judged here, so one that another release's controller adds or drops
    locks no agent out."""

    signing: str = ""
    signed_before: str = ""
    signing_since: str = ""

    @classmethod
    def of(cls, report: Mapping[str, Any]) -> Self:
        """``report``'s, or a ValueError where it leaves one out or says one HQ cannot read."""

        if not report:
            return cls()
        said = [fact for name in cls.__slots__ if isinstance(fact := report.get(name), str)]
        if len(said) != len(cls.__slots__) or (said[-1] and moment(said[-1]) is None):
            raise ValueError("The report does not say how Pocket ID signs.")
        return cls(*said)


@dataclass(frozen=True)
class DeclaredAPI:
    """HQ's API in Pocket ID as one admission or one page reads it, once: what
    HQ declares (``spec``, None while it declares no API at the issuer that
    signs its tokens), what the last apply said of signing (``signed``), and
    its whole report (``report``). One that could not be read admits nothing."""

    spec: Mapping[str, Any] | None = None
    signed: Signing = Signing()
    report: Mapping[str, Any] = field(default_factory=dict)
    unread: bool = False

    @cached_property
    def status(self) -> PocketIDAPIStatus:
        """The report whole, for a page and for what is advertised: one whose
        shape HQ does not know says nothing of Pocket ID, so nothing is accepted."""

        try:
            return PocketIDAPIStatus.model_validate(self.report)
        except ValidationError:
            logger.warning("Pocket ID's last report unreadable.", extra={"event": "agents.report.unreadable"})
            return PocketIDAPIStatus()

    @property
    def grants(self) -> Mapping[str, Mapping[str, Any]]:
        """What HQ declares each client may ask for, by its client id."""

        return (self.spec or {}).get("grants") or {}

    @property
    def accepted(self) -> frozenset[str] | None:
        """The keys Pocket ID accepted at the last apply, or None while HQ
        declares no API there, where the catalog is all HQ knows of. One that
        could not be read accepted nothing."""

        return None if self.spec is None and not self.unread else frozenset(self.status.accepted)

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
        now = self.signed.signing or DEFAULT_SIGNING
        before = self.signed.signed_before or DEFAULT_SIGNING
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

        since = moment(self.signed.signing_since)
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
            raise Ungranted.of(replace(principal, capabilities=frozenset()))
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
        grant = self.grants.get(client_id, {})
        if person_key:
            return listed if grant.get("delegated") else frozenset()
        return listed.intersection(grant.get("machine") or ())


def declared_api() -> DeclaredAPI:
    """HQ's API in Pocket ID as it stands, read on every admission, never cached. Fails closed."""

    try:
        found = ManagedResource.objects.filter(key=API_RECORD, kind=API_KIND).values_list("spec", "status").first()
        # A declaration at another issuer says nothing of the tokens this one signs.
        if found is None or found[0].get("issuer") != settings.OIDC_ISSUER:
            return DeclaredAPI()
        spec, report = found
        return DeclaredAPI(spec, Signing.of(report), report)
    except DatabaseError, ValueError:
        logger.warning("HQ's API unreadable; refusing tokens.", extra={"event": "agents.grant.unreadable"})
        return DeclaredAPI(unread=True)


@projected
def drawn_api() -> DeclaredAPI:
    """``declared_api`` as a page draws it, read once however many agents it names. No door asks this."""

    return declared_api()


def agent_name(identity: AgentIdentity, names: Mapping[str, str]) -> str:
    """What a person reads an agent as: its client's name (``client_names``), else its client id."""

    return names.get(identity.client_id, identity.client_id)


def agent_label(identity: AgentIdentity, names: Mapping[str, str]) -> str:
    """An agent as a person reads it among others: its name, and the person it acts for."""

    name = agent_name(identity, names)
    return name if identity.person is None else f"{name} for {identity.person.get_username()}"


def _declares() -> bool:
    return bool(settings.OIDC_ISSUER and settings.SEVERINO_API_RESOURCE)


# What HQ must hold for a client's grant to be written.
DECLARES_API = Need("api-declared", lambda _client: _declares(), "HQ does not sign in through Pocket ID")


@transaction.atomic
def declare(
    *,
    principal: Principal,
    grants: Mapping[str, Mapping[str, Any] | None] | None = None,
    callbacks: Mapping[str, list[str]] | None = None,
) -> bool:
    """Write HQ's API as the catalog and the grants held say now, as
    ``principal``: each client's in ``grants`` in place of the one it held, or
    withdrawn for None. The ``callbacks`` of each sign-in proxy's client stand
    as declared where none are given (``sign_in_addresses.callbacks``). False while HQ
    names no issuer or no resource, so it declares none; unchanged, it writes nothing."""

    if not _declares():
        return False
    current = ManagedResource.objects.select_for_update().filter(key=API_RECORD).first()
    # A section that is off keeps its permissions and who was granted them,
    # which nothing here honors until it is on again.
    off = declared_capabilities() - host_capabilities()
    known = current.spec.get("permissions", {}) if current else {}
    permissions = dict(sorted({**{key: said for key, said in known.items() if key in off}, **catalog()}.items()))
    held = {**(DeclaredAPI(current.spec).grants if current else {}), **(grants or {})}
    if callbacks is None:
        callbacks = current.spec.get("callbacks", {}) if current else {}
    own = {settings.OIDC_RP_CLIENT_ID, MANAGER_ID}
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
                for client, grant in sorted(held.items())
                if grant
            },
            # HQ's own clients hold addresses of their own.
            "callbacks": {client: addresses for client, addresses in callbacks.items() if client not in own},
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
        Field(title="Permissions"),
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
    grant = {"delegated": command.delegated, "machine": machine} if command.delegated or machine else None
    declare(principal=principal, grants={current: grant})
    return {"ok": True, "client_id": current, "delegated": command.delegated, "machine": machine}


def _grants_more(command: AgentGrantCommand, client: str) -> bool:
    """Whether ``command`` gives ``client`` something HQ does not grant it now."""

    held = declared_api().grants.get(client, {})
    return (command.delegated and not held.get("delegated")) or not set(command.machine) <= set(
        held.get("machine") or ()
    )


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
            passkey=lambda command, _: not command.paused,
            variants=(("on", "Pause all agents"), ("off", "Resume agents")),
            state=agents_paused,
            states=("Paused", "Allowed"),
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
            states=("Blocked", "Allowed"),
            passkey=lambda command, _: not command.blocked,
        ),
        CapabilitySpec(
            REMOVE_AGENT,
            "Remove one agent HQ has seen, with its devices, its own rules and its client's last grant.",
            Effect.DESTRUCTIVE,
            Capability.GOVERN_AGENTS,
            AgentRemoveCommand,
            remove_agent,
            replace(AGENT, beside=_kept_in_pocket_id),
            passkey=_lifts_a_limit,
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
            states=(agent_devices.DeviceStanding.APPROVED.label, agent_devices.DeviceStanding.AWAITING.label),
            passkey=lambda command, _: command.approved,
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
            states=("Blocked", "Allowed"),
            passkey=lambda command, _: not command.blocked,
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
            target_initial_fields=("delegated", "machine"),
            label="Grant an agent",
            verb="Grant",
            variants=(("change", EDIT), ("remove", "Remove grant")),
            reached_from="agent_policy",
            passkey=_grants_more,
        ),
        CapabilitySpec(
            SET_POLICY,
            "Set whether one agent's call to one action is allowed, asks for approval, or is blocked.",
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
            passkey=widens,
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
