"""What HQ last read of Pocket ID's own settings, judged once for every page.

The controller reads them with the manager client's read permissions at each
apply and reports each beside whether an apply read it right before
(``PocketIDAPIStatus``, its ``held`` fields). Here each of HQ's two clients
and each claim-mapping policy an agent's token is built under is held to what
HQ needs of it. A thing HQ has never read right is a setup step; one it read
right before and reads wrong now is a finding (``RULES``). The
settings and agents beside them are shown, never raised.
"""

import json
from collections.abc import Iterator
from dataclasses import dataclass

lazy from django.utils.text import get_text_list

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import (
    BUILT_IN_POLICY,
    PocketIDAPIStatus,
    PocketIDClient,
    PocketIDPolicy,
)
from hq.platform.core import sign_in_key
from hq.platform.core.models import OwnDevice

from . import agent_access
from .findings.steps import Do
from .labels import Listed, capfirst, dotted
from .projection import read_once
from .tone import Tone
from .ui import agreed, counted

SIGN_IN = "HQ's sign-in client"
MANAGER = "HQ's manager client"
DEFAULT_POLICY = "Pocket ID's default claim-mapping policy"


@dataclass(frozen=True, slots=True)
class Left:
    """One thing left to set in Pocket ID: whose it is, what is wrong, the
    steps that set it, and whether HQ read it right before."""

    owner: str
    claim: str
    steps: tuple[Do, ...]
    drifted: bool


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


def _keys(client: PocketIDClient, owner: str, key_id: str) -> Iterator[Left]:
    # A key HQ does not know (a sign-in key no file or TPM holds here) is
    # judged by the credential pinning one key alone.
    other = [key for key in client.keys if key != key_id] if key_id else client.keys[1:]
    absent = bool(key_id) and key_id not in client.keys
    if not (other or client.addresses or absent):
        return
    held = client.held_keys == (key_id,) if key_id else bool(client.held_keys)
    steps = [
        *(
            Do(
                "On the client's Credentials tab, under Signing keys, remove this key and save.",
                value=key,
                label="Remove the key",
            )
            for key in other
        ),
        *(
            Do(
                "On the client's Credentials tab, remove the federated credential that names this key set, and save.",
                value=address,
                label="Remove the key set",
            )
            for address in client.addresses
        ),
    ]
    if absent:
        steps.append(
            Do(
                "On the client's Credentials tab, under Signing keys, add the key HQ signs with now, from the "
                "Connections page, and save.",
                label="Add HQ's key",
            )
        )
    claim = "Pocket ID takes a key HQ does not sign with" if other or client.addresses else "Pocket ID lacks HQ's key"
    yield Left(owner, f"{claim}, where it took HQ's key alone before" if held else claim, tuple(steps), held)


def _replay(client: PocketIDClient, owner: str) -> Iterator[Left]:
    if client.replay or not (client.keys or client.addresses):
        return
    claim = "Replay protection is off"
    yield Left(
        owner,
        f"{claim}, where it was on before" if client.held_replay else claim,
        (
            Do(
                "On the client's Credentials tab, under Federated client credentials, turn Replay protection on and "
                "save. Pocket ID then takes each assertion once.",
                label="Turn on Replay protection",
            ),
        ),
        client.held_replay,
    )


def _secrets(client: PocketIDClient, owner: str) -> Iterator[Left]:
    if not client.secrets:
        return
    claim = capfirst(f"{agreed(len(client.secrets), 'holds a secret', 'holds secrets')} HQ does not use")
    yield Left(
        owner,
        f"{claim}, where it held none before" if client.held_alone else claim,
        tuple(
            Do(
                "On the client's Credentials tab, under Client secrets, delete the secret that starts with this.",
                value=prefix,
                label="Delete the secret",
            )
            for prefix in client.secrets
        ),
        client.held_alone,
    )


def _claims(policy: PocketIDPolicy, owner: str) -> Iterator[Left]:
    if not policy.missing:
        return
    claim = "Agents' access tokens lack the claims their role is read from"
    built_in = policy.name == BUILT_IN_POLICY
    steps = (
        Do(
            "In Pocket ID, under Administration, Configuration, Features, turn on Claim mappings.",
            label="Claim mappings",
        ),
        Do(
            "Under Administration, Claim mappings, duplicate the Built-in Policy."
            if built_in
            else "Under Administration, Claim mappings, open this policy.",
            value="" if built_in else policy.name,
            label="Open the policy",
        ),
        Do(
            "Turn on Access token in each of these mappings, keeping its scope and source, and save.",
            value=" ".join(policy.missing),
            label="Access token",
        ),
        *((Do("Make the copy default.", label="Make default"),) if built_in else ()),
    )
    yield Left(owner, f"{claim}, which they carried before" if policy.held else claim, steps, policy.held)


def left(status: PocketIDAPIStatus, sign_in_key: str) -> tuple[Left, ...]:
    """Everything left to set in Pocket ID, by its owner: HQ's sign-in client
    (held to ``sign_in_key``, the key HQ signs in with now), its manager
    client, the default policy, then each agent's own policy."""

    if not status.read:
        return ()
    found: list[Left] = []
    for client, owner, key_id in (
        (status.sign_in_client, SIGN_IN, sign_in_key),
        (status.manager_client, MANAGER, status.key_id),
    ):
        if client.found:
            found += [*_keys(client, owner, key_id), *_replay(client, owner), *_secrets(client, owner)]
    found += _claims(status.policy, DEFAULT_POLICY)
    for agent in status.agents:
        found += _claims(agent.policy, f"{agent.client}'s claim-mapping policy")
    return tuple(found)


def unregistered_devices(status: PocketIDAPIStatus) -> frozenset[str]:
    """The clients holding own_device in Pocket ID that no person registered in HQ."""

    holding = {agent.client for agent in status.agents if agent.own_device}
    registered = set(OwnDevice.objects.filter(client_id__in=holding).values_list("client_id", flat=True))
    return frozenset(holding - registered)


@dataclass(frozen=True, slots=True)
class Reading:
    """HQ's API record in Pocket ID, what its last apply read, and what is left."""

    resource: ManagedResource
    status: PocketIDAPIStatus
    left: tuple[Left, ...]


def current() -> Reading | None:
    """What HQ last read of Pocket ID, judged against the key HQ signs in with
    now; None before HQ declares its API there. Read once a request, since
    the key is the host signer's answer."""

    return read_once("pocket_id_reading", _current)


def _current() -> Reading | None:
    resource = agent_access.declared()
    if resource is None:
        return None
    status = agent_access.applied(resource)
    return Reading(resource, status, left(status, sign_in_key.standing().key_id if status.sign_in_client.found else ""))


@dataclass(frozen=True, slots=True)
class Row:
    """One client as the card lists it: its id and what HQ read of it, in one line."""

    client: str
    said: Listed[str]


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


def _row(client: PocketIDClient, unregistered: frozenset[str]) -> Row:
    credential = bool(client.keys or client.addresses)
    return Row(
        client.client,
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
    )


def card(reading: Reading) -> Card | None:
    """The card, once an apply has read Pocket ID."""

    status = reading.status
    if not status.read:
        return None
    by_owner: dict[str, list[Do]] = {}
    for item in reading.left:
        by_owner.setdefault(item.owner, []).extend(item.steps)
    unregistered = unregistered_devices(status)
    clients = [client for client in (status.sign_in_client, status.manager_client) if client.found]
    return Card(
        left=tuple((owner, tuple(steps)) for owner, steps in by_owner.items()),
        policy=status.policy.name,
        claims=f"Left out: {get_text_list(list(status.policy.missing), 'and')}"
        if status.policy.missing
        else "In access tokens",
        clients=tuple(_row(client, unregistered) for client in (*clients, *status.agents)),
        settings=settings(status),
        raw=json.dumps(
            status.model_dump(
                mode="json", include={"sign_in_client", "manager_client", "agents", "policy", "settings"}
            ),
            indent=2,
        ),
    )
