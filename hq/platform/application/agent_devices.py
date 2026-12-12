"""The tailnet devices an agent calls HQ from (docs/Security.md#agents).

The tailnet proves the device, so a call does nothing from a device until it
is approved for that client: by its person, or at once where its tailnet
owner is that person by the rule a browser's session is held to
(``linked_accounts.tailnet_agreement``). With a tailnet, a call it cannot
place is refused.
"""

import contextlib
import logging
from dataclasses import dataclass
from typing import Annotated, Literal, TypedDict

from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from hq.platform.core.models import AgentDevice, AgentIdentity
lazy from hq.platform.core.audit import say_on_save

from . import tailnet, tailscaled
from .command_fields import Describe
from .linked_accounts import TAILNET, linked_login, tailnet_agreement_of
from .record_errors import RecordNotFound
from .refusal_codes import Code
from .security import AGENT_SURFACES, AuthorizationError, Capability, Principal, person, person_of
from .tone import Tone, TonedChoices
lazy from .agent_registry import TOUCH_INTERVAL
lazy from .routes import reverse
lazy from .site import site_url

logger = logging.getLogger("severino.agents")


APPROVE_AGENT_DEVICE = "agent.device_approval.set"
BLOCK_AGENT_DEVICE = "agent.device_block.set"


@dataclass(frozen=True, slots=True)
class Placement:
    """Where HQ places one call: on a device; nowhere, in a deployment with no
    tailnet; or refused, where the tailnet could not place it (``refused``
    says why, ``detail`` the daemon's own words)."""

    device: tailnet.Device | None = None
    refused: Code | None = None
    detail: str = ""

    @property
    def node_id(self) -> str:
        return self.device.node_id if self.device is not None else ""


NOWHERE = Placement()


def place(address: str) -> Placement:
    """The device the call from ``address`` came from, as tailscaled knows it now.

    ``address`` is ``ForwardedCaller``'s, so a forwarded header never moves a
    call off its device. With a socket configured, a call the daemon cannot
    place is refused, never let through as the client alone.
    """

    if not tailscaled.socket_path():
        return NOWHERE
    try:
        found = tailscaled.whois(address)
    except tailscaled.Unavailable as exc:
        logger.warning("tailscaled did not place a call: %s", exc, extra={"event": "agents.device.unanswered"})
        return Placement(refused=Code.TAILNET_UNAVAILABLE, detail=str(exc))
    if found is None or not found.node_id:
        return Placement(refused=Code.DEVICE_UNKNOWN)
    return Placement(found)


def observe(identity: AgentIdentity, person, device: tailnet.Device) -> None:
    """Record ``identity``'s call from ``device`` for ``person``; its first is audited.

    A device first seen is approved at once when its tailnet owner is the
    person the call is for, and otherwise waits for approval: its row is what
    the person approves. A device whose owner changes is judged again, so an
    approval never outlives the login it was given under.
    """

    now = timezone.now()
    row = AgentDevice.objects.filter(identity=identity, person=person, node_id=device.node_id).first()
    if row is None:
        row = AgentDevice(
            identity=identity,
            person=person,
            node_id=device.node_id,
            name=device.label,
            os=device.os,
            owner=device.user,
            last_seen=now,
        )
        said = _judged(row, now)
        say_on_save(row, f"First seen: {identity.client_id} from {device.label}, {said}")
        with contextlib.suppress(IntegrityError), transaction.atomic():
            row.save()
        return
    seen = {"name": device.label, "os": device.os, "owner": device.user}
    changed = [field for field, value in seen.items() if getattr(row, field) != value]
    if changed or now - row.last_seen >= TOUCH_INTERVAL:
        for field in changed:
            setattr(row, field, seen[field])
        row.last_seen = now
        if "owner" in changed and row.blocked_at is None:
            said = _judged(row, now)
            say_on_save(row, f"{identity.client_id} from {device.label}, now owned by {device.user or 'a tag'}, {said}")
            changed += ["approved_at", "approved_by"]
        row.save(update_fields=[*changed, "last_seen"])


def _judged(row: AgentDevice, now) -> str:
    """``row`` approved for its person where its tailnet owner is them, else
    awaiting approval, and what the audit log says of it."""

    person = row.person
    if person is not None and tailnet_agreement_of(row.owner, person, linked_login(person, TAILNET)):
        row.approved_at, row.approved_by = now, person
        return f"approved: its tailnet owner {row.owner} is {person.get_username()}"
    row.approved_at, row.approved_by = None, None
    return "awaiting approval"


class DeviceStanding(TonedChoices):
    """What a device's record says of an agent's call from it, in the words
    and tone its row on the Agents page draws it in."""

    # Not placed on a device, in a deployment with no tailnet: the client's own rules alone apply.
    UNPLACED = "unplaced", Tone.NEUTRAL, "Not placed"
    APPROVED = "approved", Tone.GOOD, "Approved"
    AWAITING = "awaiting", Tone.ATTENTION, "Needs approval"
    # Refused at admission: the tailnet could not place the call (``Placement.refused``).
    UNPLACEABLE = "unplaceable", Tone.ATTENTION, "Refused"
    BLOCKED = "blocked", Tone.SERIOUS, "Blocked"


def standing(principal: Principal) -> DeviceStanding:
    """Whether ``principal``'s call may run from the device it came from. Fails closed.

    Asked of an agent's call alone, since a person's own client is their own
    act. A read: nothing here asks tailscaled or writes.
    """

    if principal.interface not in AGENT_SURFACES or not principal.device:
        return DeviceStanding.UNPLACED
    try:
        row = _rows_of(principal).only("approved_at", "blocked_at").first()
    except DatabaseError:
        logger.warning(
            "Agent devices unreadable; refusing %s.", principal.actor, extra={"event": "agents.device.unreadable"}
        )
        return DeviceStanding.BLOCKED
    if row is not None and row.blocked_at is not None:
        return DeviceStanding.BLOCKED
    if row is None or row.approved_at is None:
        return DeviceStanding.AWAITING
    return DeviceStanding.APPROVED


def record_of(principal: Principal) -> AgentDevice | None:
    """The record of ``principal``'s device, with who approved and blocked it, or None."""

    if not principal.device:
        return None
    return _rows_of(principal).select_related("approved_by", "blocked_by").first()


def _rows_of(principal: Principal) -> QuerySet[AgentDevice]:
    """The record of ``principal``'s device, for its client and the person its token names."""

    return AgentDevice.objects.filter(
        identity__client_id=principal.actor, identity__person_key=principal.person_key, node_id=principal.device
    )


def device_anchor(key: int | str) -> str:
    """The id of a device's row on the Agents page."""

    return f"device-{key}"


def wants_to_act(agent: str, device: AgentDevice) -> str:
    """What a device awaiting approval asks, as every page says it: the agent
    by the name a person reads it as, and the device and whose it is."""

    acts = "wants to act from" if device.person_id is None else "wants to act for you from"
    owner = f"owned by {device.owner}" if device.owner else "a tagged device"
    return f"{agent} {acts} {device.name or device.node_id}, {owner}"


def where(principal: Principal) -> str:
    """The address of ``principal``'s device's row on HQ's Agents page, or "" with no record of it."""

    try:
        key = _rows_of(principal).values_list("pk", flat=True).first()
    except DatabaseError:
        return ""
    if key is None:
        return ""
    return site_url(f"{reverse('agent_policy')}#{device_anchor(key)}")


def placement_posture() -> str:
    """Where the deployment places agent calls, as the Agents page states it: the socket's path, or "" for no tailnet."""

    return tailscaled.socket_path()


def blocked_askers() -> Q:
    """Rows asked for from a blocked device, over ``requested_actor``, ``requested_interface`` and ``requested_device``.

    Matched by client and device whoever's sign-in it was, so a block withholds
    no less than it names.
    """

    return Q(
        Exists(
            AgentDevice.objects.filter(
                blocked_at__isnull=False,
                identity__client_id=OuterRef("requested_actor"),
                node_id=OuterRef("requested_device"),
            )
        ),
        requested_interface__in=AGENT_SURFACES,
    )


@dataclass(frozen=True, slots=True)
class AgentDeviceApprovalCommand:
    """Whether this device may run this agent's calls."""

    approved: Annotated[bool, Describe("Whether the agent's calls from this device run.")]


class AgentDeviceApproved(TypedDict):
    """One device's approval, as the call left it."""

    ok: Literal[True]
    device: Annotated[str, Describe("The agent's device the call approved or withdrew, by its record's key.")]
    approved: Annotated[bool, Describe("Whether the agent's calls from this device run now.")]


@dataclass(frozen=True, slots=True)
class AgentDeviceBlockCommand:
    """Whether this device is blocked for this agent."""

    blocked: Annotated[bool, Describe("Whether the agent's calls from this device are refused.")]


class AgentDeviceBlocked(TypedDict):
    """One device's block, as the call left it."""

    ok: Literal[True]
    device: Annotated[str, Describe("The agent's device the call blocked or allowed, by its record's key.")]
    blocked: Annotated[bool, Describe("Whether the agent's calls from this device are refused now.")]


def set_device_approved(
    command: AgentDeviceApprovalCommand, *, principal: Principal, current_key: str
) -> AgentDeviceApproved:
    """Approve an agent's device, or withdraw the approval. Set, not toggled.

    A device an agent called from for a person is theirs to approve, since the
    approval is what says that device is the one they act from; a machine
    agent's is any person's who governs agents.
    """

    user = person(principal)
    approving = command.approved
    with transaction.atomic():
        row = _locked(current_key)
        if row.person_id is not None and row.person_id != user.pk:
            raise AuthorizationError(
                "This agent acts for another account, so only that account can approve its devices."
            )
        if (row.approved_at is not None) == approving:
            return {"ok": True, "device": str(row.pk), "approved": approving}
        row.approved_at = timezone.now() if approving else None
        row.approved_by = user if approving else None
        say_on_save(row, f"{'Approved' if approving else 'Withdrew approval of'} {row}")
        row.save(update_fields=["approved_at", "approved_by"])
    return {"ok": True, "device": str(row.pk), "approved": approving}


def set_device_blocked(
    command: AgentDeviceBlockCommand, *, principal: Principal, current_key: str
) -> AgentDeviceBlocked:
    """Block an agent's device, or let it back in. Set, not toggled. People only."""

    user = person(principal)
    blocking = command.blocked
    with transaction.atomic():
        row = _locked(current_key)
        if (row.blocked_at is not None) == blocking:
            return {"ok": True, "device": str(row.pk), "blocked": blocking}
        row.blocked_at = timezone.now() if blocking else None
        row.blocked_by = user if blocking else None
        say_on_save(row, f"{'Blocked' if blocking else 'Allowed'} {row}")
        row.save(update_fields=["blocked_at", "blocked_by"])
    return {"ok": True, "device": str(row.pk), "blocked": blocking}


def device_approved(key: str) -> bool:
    return AgentDevice.objects.filter(pk=_pk(key), approved_at__isnull=False).exists()


def device_blocked(key: str) -> bool:
    return AgentDevice.objects.filter(pk=_pk(key), blocked_at__isnull=False).exists()


def _pk(key: str) -> int:
    text = str(key).strip()
    return int(text) if text.isdigit() else 0


def _locked(key: str) -> AgentDevice:
    row = AgentDevice.objects.select_for_update().select_related("identity").filter(pk=_pk(key)).first()
    if row is None:
        raise RecordNotFound("No agent has called HQ from that device.")
    return row


def awaiting(principal: Principal) -> QuerySet[AgentDevice]:
    """Each device whose agent's calls wait for ``principal``'s approval: their
    own, and a machine's, which anyone who governs agents approves."""

    viewer = person_of(principal) if principal.permits(Capability.GOVERN_AGENTS) else None
    if viewer is None:
        return AgentDevice.objects.none()
    return AgentDevice.objects.filter(
        Q(person__isnull=True) | Q(person=viewer), approved_at__isnull=True, blocked_at__isnull=True
    ).select_related("identity")
