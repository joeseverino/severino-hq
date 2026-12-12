"""HQ's two clients in Pocket ID, as the Connections page shows them: the
manager, what the operator registers there once by hand and whether Pocket ID
took it, and the sign-in; and for each, what holds its key and, where the
host's signer cannot use it, the command on the host that fixes it; then
the Pocket ID card, what the last apply read there, judged where the drift
finding is (``findings.controller``).

Every value is public: the client's id, what its assertions name, and the
public half of each key (docs/Security.md#pocket-id).
"""

import json
from dataclasses import dataclass

lazy from django.utils.text import get_text_list

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.pocket_id import (
    MANAGER_ID,
    MANAGER_SCOPES,
    PocketIDAPIStatus,
    PocketIDClient,
)
from hq.platform.core import sign_in_key
from hq.platform.core.models import OwnDevice

from .findings.controller import PocketIDReading, pocket_id_reading, pocket_id_roles, public_key_step
from .findings.steps import ByHand, Do, Why
from .labels import Listed, dotted
from .tone import Tone
from .ui import counted


@dataclass(frozen=True, slots=True)
class Registration:
    """The manager client as HQ last found it, and the steps that register it."""

    resource: ManagedResource
    registered: bool
    # Pocket ID took the key before and refuses it now.
    refused: bool
    manager: str
    key_id: str
    held_by: str
    unusable: str
    fix: tuple[ByHand, ...]
    steps: tuple[Do, ...]
    last: OperationRequest | None


@dataclass(frozen=True, slots=True)
class SignIn:
    """HQ's sign-in client's key, as ``sign_in_key.standing`` answers it."""

    standing: sign_in_key.Standing
    fix: tuple[ByHand, ...]


def _fix(command: str) -> tuple[ByHand, ...]:
    """The command on the host that the signer named, as a step."""

    if not command:
        return ()
    why = Why.SUDO if command.startswith("sudo ") else Why.NOT_GRANTED
    return (ByHand("On the host HQ runs on, run this, then register any key it prints", command, why),)


def sign_in() -> SignIn:
    """The sign-in client's key: what holds it, and the command that makes it usable when it is not."""

    standing = sign_in_key.standing()
    return SignIn(standing, _fix(standing.command))


def _steps(manager: str, origin: str, issuer: str, public_key: str) -> tuple[Do, ...]:
    # Each in the words Pocket ID v3.0.0's admin screens use. Its Features
    # switches show or hide those screens' sections, never what its API takes.
    return (
        Do(
            "In Pocket ID, under Administration, Configuration, Features, turn on Federated client credentials and "
            "APIs.",
            label="Features",
        ),
        Do(
            "Under Administration, Clients, add a client named Severino HQ manager, of type Public, and set a custom "
            "client ID to this.",
            value=manager,
            label="Client ID",
        ),
        Do(
            "On the client's General tab, set its type to Confidential and save. Pocket ID makes a secret only for a "
            "client created confidential, so this one holds none.",
            label="Confidential",
        ),
        Do(
            "On its Credentials tab, under Federated client credentials, add a credential with this Issuer.",
            value=origin,
            label="Issuer",
        ),
        Do("Its Subject.", value=manager, label="Subject"),
        Do("Its Audience.", value=issuer, label="Audience"),
        public_key_step(public_key),
        Do(
            "On its Access tab, under API access, add the API Pocket ID with these permissions As itself, and press "
            "Save access. Pocket ID asks for your passkey again.",
            value=" ".join(scope.api for scope in MANAGER_SCOPES),
            label="Permissions",
        ),
    )


def registration() -> Registration | None:
    """The manager client, or None before HQ declares its API in Pocket ID."""

    if (reading := pocket_id_reading()) is None:
        return None
    resource, status, spec = reading.resource, reading.status, reading.resource.spec or {}
    manager = str(spec.get("manager") or MANAGER_ID)
    refused = status.registered and status.refused
    issuer = str(spec.get("issuer") or "").rstrip("/")
    origin = str(spec.get("origin") or "")
    return Registration(
        resource=resource,
        registered=status.registered,
        refused=refused,
        manager=manager,
        key_id=status.key_id,
        held_by=status.held_by,
        unusable=status.unusable,
        fix=_fix(status.key_command),
        steps=_steps(manager, origin, issuer, status.public_key)
        if status.public_key and (refused or not status.registered)
        else (),
        last=OperationRequest.objects.filter(resource=resource, action=OperationRequest.Action.RECONCILE)
        .order_by("-created_at")
        .first(),
    )


@dataclass(frozen=True, slots=True)
class Setting:
    """One of Pocket ID's settings in words, and whether it is off its secure value."""

    label: str
    value: str
    tone: Tone
    environment: bool


# Each setting HQ shows (``SETTINGS``), in the words of Pocket ID v3.0.0's
# Configuration screens (frontend/messages/en.json), and the values that
# weaken sign-in: an account anyone can make, a code by mail in place of a
# passkey, a passkey used without its fingerprint, face or PIN.
_SETTINGS: dict[str, tuple[str, dict[str, str], frozenset[str]]] = {
    "allowUserSignups": (
        "Who can sign up",
        {"disabled": "Only admins", "withToken": "People with a signup token", "open": "Anyone"},
        frozenset({"open"}),
    ),
    "emailLoginCodes": (
        "Login codes by email",
        {"disabled": "Off", "enabled": "On", "optIn": "Opt-in"},
        frozenset({"enabled", "optIn"}),
    ),
    "emailLoginCodesForAdmins": ("Login codes for admins", {"false": "Off", "true": "On"}, frozenset({"true"})),
    "webauthnUserVerification": (
        "User verification",
        {"required": "Required", "preferred": "Preferred"},
        frozenset({"preferred"}),
    ),
    "webauthnAttestation": (
        "Authenticator verification",
        {
            "none": "Not required",
            "verified": "Verified authenticators",
            "l1": "FIDO Certified Level 1+",
            "l2": "FIDO Certified Level 2+",
            "l3": "FIDO Certified Level 3+",
        },
        frozenset(),
    ),
    "webauthnAllowSyncedPasskeys": ("Synced passkeys", {"true": "Allowed", "false": "Not allowed"}, frozenset()),
}


def settings(status: PocketIDAPIStatus) -> tuple[Setting, ...]:
    """Each setting HQ read, in words, toned where it weakens sign-in."""

    shown = []
    for setting in status.settings:
        label, words, weak = _SETTINGS.get(setting.key, (setting.key, {}, frozenset()))
        shown.append(
            Setting(
                label,
                words.get(setting.value, setting.value),
                Tone.ATTENTION if setting.value in weak else Tone.NEUTRAL,
                setting.environment,
            )
        )
    return tuple(shown)


def unregistered_devices(status: PocketIDAPIStatus) -> frozenset[str]:
    """The clients holding own_device in Pocket ID that no person registered in HQ."""

    holding = {agent.client for agent in status.agents if agent.own_device}
    registered = set(OwnDevice.objects.filter(client_id__in=holding).values_list("client_id", flat=True))
    return frozenset(holding - registered)


@dataclass(frozen=True, slots=True)
class Row:
    """One client as the card lists it: its role, or its id where HQ gives it
    none, and what HQ read of it, in one line; ``client`` is the id under a
    role."""

    label: str
    said: Listed[str]
    client: str = ""


@dataclass(frozen=True, slots=True)
class Card:
    """What the Pocket ID card draws: what is left, by its owner, then the
    policy, each client, each setting, and the reading whole."""

    left: tuple[tuple[str, tuple[Do, ...]], ...]
    policy: str
    claims: str
    clients: tuple[Row, ...]
    settings: tuple[Setting, ...]
    raw: str


def _row(client: PocketIDClient, unregistered: frozenset[str], role: str = "") -> Row:
    credential = bool(client.keys or client.addresses)
    return Row(
        role or client.client,
        dotted(
            counted(len(client.keys), "key") if client.keys else None,
            counted(len(client.addresses), "key set") if client.addresses else None,
            ("Replay protection on" if client.replay else "Replay protection off") if credential else None,
            counted(len(client.secrets), "secret") if client.secrets else "No secret",
            "Device code on" if client.device_code else "Device code off",
            f"Groups {get_text_list(list(client.groups), 'and')}" if client.restricted else "Any user",
            f"Policy {client.policy.name}" if client.policy.name else None,
            ("Own device, not registered in HQ" if client.client in unregistered else "Own device")
            if client.own_device
            else None,
        ),
        client.client if role else "",
    )


def card(reading: PocketIDReading) -> Card | None:
    """The card, once an apply has read Pocket ID."""

    status = reading.status
    if not status.read:
        return None
    by_owner: dict[str, list[Do]] = {}
    for item in reading.left:
        by_owner.setdefault(item.owner, []).extend(item.steps)
    unregistered = unregistered_devices(status)
    return Card(
        left=tuple((owner, tuple(steps)) for owner, steps in by_owner.items() if steps),
        policy=status.policy.name,
        claims=f"Left out: {get_text_list(list(status.policy.missing), 'and')}"
        if status.policy.missing
        else "In access tokens",
        clients=(
            *(_row(client, unregistered, role) for role, client in pocket_id_roles(status) if client.found),
            *(_row(agent, unregistered) for agent in status.agents),
        ),
        settings=settings(status),
        raw=json.dumps(
            status.model_dump(
                mode="json", include={"sign_in_client", "manager_client", "agents", "policy", "settings"}
            ),
            indent=2,
        ),
    )
