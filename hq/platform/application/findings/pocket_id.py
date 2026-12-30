"""HQ's two clients and the claim-mapping policies in Pocket ID, as its API's last apply read them, held to what HQ needs of each."""

from collections.abc import Iterator
from dataclasses import dataclass

lazy from django.utils.timezone import localdate

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import (
    API_RECORD as POCKET_ID_API,
    BUILT_IN_POLICY,
    CALLBACK_SCOPE,
    CALLBACKS_UNPERMITTED,
    PocketIDAPIStatus,
    PocketIDClient,
    PocketIDPolicy,
    PocketIDSecret,
)
from hq.platform.core import sign_in_key

from .. import agent_access
from ..conditions import holding
from ..labels import capfirst
from ..moments import when_exact
from ..projection import projected
from ..tone import Tone
from ..ui import agreed
from .model import Finding, FindingEstate, FindingRule, Level
from .steps import Do, Yours
lazy from ..moments import moment

POCKET_ID_SIGN_IN = "HQ's sign-in client"
POCKET_ID_MANAGER = "HQ's manager client"
POCKET_ID_DEFAULT_POLICY = "Pocket ID's default claim-mapping policy"


@dataclass(frozen=True, slots=True)
class PocketIDLeft:
    """One thing left to set in Pocket ID: its key in Notifications, whose it is,
    what is wrong, the steps that set it, and whether HQ read it right before."""

    key: str
    owner: str
    claim: str
    steps: tuple[Do, ...]
    drifted: bool


def public_key_step(public_key: str) -> Do:
    """The step that pins one of HQ's public keys on its client's federated credential."""

    return Do(
        "On the client's Credentials tab, under Advanced, choose Public keys, paste this Public key, press Add "
        "public key, and save with Replay protection on.",
        value=public_key,
        label="Public key",
    )


def _pocket_id_keys(
    client: PocketIDClient, subject: str, owner: str, key_id: str, public_key: str
) -> Iterator[PocketIDLeft]:
    # A key HQ does not know (a sign-in key no file or TPM holds here) is
    # judged by the credential pinning one key alone.
    other = [key for key in client.keys if key != key_id] if key_id else client.keys[1:]
    absent = bool(key_id) and key_id not in client.keys
    if not (other or client.addresses or absent):
        return
    held = client.held_keys == (key_id,) if key_id else bool(client.held_keys)
    # HQ's key goes on before another comes off: Pocket ID checks an
    # assertion against the first credential whose issuer matches.
    steps = [
        *((public_key_step(public_key),) if absent else ()),
        *(
            Do(
                "On the client's Credentials tab, under Advanced, remove this key and save.",
                value=key,
                label="Remove key",
            )
            for key in other
        ),
        *(
            Do(
                "On the client's Credentials tab, under Advanced, remove the credential that names this key set, and save.",
                value=address,
                label="Remove key set",
            )
            for address in client.addresses
        ),
    ]
    claim = "Pocket ID has an extra key" if other or client.addresses else "Pocket ID lacks HQ's key"
    yield PocketIDLeft(f"{subject}:keys", owner, claim, tuple(steps), held)


def _pocket_id_replay(client: PocketIDClient, subject: str, owner: str) -> Iterator[PocketIDLeft]:
    if client.replay or not (client.keys or client.addresses):
        return
    yield PocketIDLeft(
        f"{subject}:replay",
        owner,
        "Replay protection is off",
        (
            Do(
                "On the client's Credentials tab, under Advanced, enable Replay protection and "
                "save. Pocket ID then takes each assertion once.",
                label="Enable Replay protection",
            ),
        ),
        client.held_replay,
    )


def _delete_secret(secret: PocketIDSecret) -> Iterator[Do]:
    # Pocket ID's Client secrets list shows each secret's first characters and
    # the day it was made; one carried over from before it kept the first
    # characters shows the day alone.
    if secret.prefix:
        yield Do(
            "On the client's Credentials tab, under Client secrets, delete the secret that starts with this.",
            value=secret.prefix,
            label="Delete secret",
        )
    elif (created := moment(secret.created)) is not None:
        yield Do(
            "On the client's Credentials tab, under Client secrets, delete the secret created on this day.",
            value=when_exact(localdate(created)),
            label="Delete secret",
        )


def _pocket_id_secrets(client: PocketIDClient, subject: str, owner: str) -> Iterator[PocketIDLeft]:
    if not client.secrets:
        return
    claim = capfirst(f"{agreed(len(client.secrets), 'holds a secret', 'holds secrets')} HQ does not use")
    yield PocketIDLeft(
        f"{subject}:secrets",
        owner,
        claim,
        tuple(step for secret in client.secrets for step in _delete_secret(secret)),
        client.held_alone,
    )


def _pocket_id_claims(policy: PocketIDPolicy, subject: str, owner: str) -> Iterator[PocketIDLeft]:
    if not policy.missing:
        return
    claim = "Agents' tokens don't carry their role"
    built_in = policy.name == BUILT_IN_POLICY
    steps = (
        Do(
            "In Pocket ID, under Administration, Configuration, Features, enable Claim mappings.",
            label="Claim mappings",
        ),
        Do(
            "Under Administration, Claim mappings, duplicate the Built-in Policy."
            if built_in
            else "Under Administration, Claim mappings, open this policy.",
            value="" if built_in else policy.name,
            label="Open policy",
        ),
        Do(
            "Enable Access token in each of these mappings, keeping its scope and source, and save.",
            value=" ".join(policy.missing),
            label="Access token",
        ),
        *((Do("Make the copy default.", label="Make default"),) if built_in else ()),
    )
    yield PocketIDLeft(f"{subject}:claims", owner, claim, steps, policy.held)


def pocket_id_roles(status: PocketIDAPIStatus) -> tuple[tuple[str, PocketIDClient], ...]:
    """HQ's two clients in Pocket ID, each by its role."""

    return ((POCKET_ID_SIGN_IN, status.sign_in_client), (POCKET_ID_MANAGER, status.manager_client))


def pocket_id_left(
    status: PocketIDAPIStatus, sign_in: sign_in_key.Standing, *, unpermitted: bool
) -> tuple[PocketIDLeft, ...]:
    """Everything left to set in Pocket ID, by its owner: HQ's sign-in client
    (held to ``sign_in``, the key HQ signs in with now), its manager client
    (``unpermitted`` where a site's callback URL waits on a permission of its),
    the default policy, then each agent's own policy."""

    if not status.read:
        return ()
    found: list[PocketIDLeft] = []
    keys = {
        POCKET_ID_SIGN_IN: ("sign-in", sign_in.key_id, sign_in.public_key),
        POCKET_ID_MANAGER: ("manager", status.key_id, status.public_key),
    }
    for owner, client in pocket_id_roles(status):
        subject, key_id, public_key = keys[owner]
        if client.found:
            found += [
                *_pocket_id_keys(client, subject, owner, key_id, public_key),
                *_pocket_id_replay(client, subject, owner),
                *_pocket_id_secrets(client, subject, owner),
            ]
    if unpermitted:
        step = Do(
            "On the client's Access tab, open Advanced, choose Pocket ID, select this permission As itself, and press "
            "Save access. HQ needs it to let people sign in to your SSO sites.",
            value=CALLBACK_SCOPE.api,
            label="Permission",
        )
        claim = "Some SSO sites can't sign people in"
        found.append(PocketIDLeft("manager:callbacks", POCKET_ID_MANAGER, claim, (step,), drifted=False))
    found += _pocket_id_claims(status.policy, "default-policy", POCKET_ID_DEFAULT_POLICY)
    for agent in status.agents:
        found += _pocket_id_claims(agent.policy, f"agent:{agent.client}", f"{agent.client}'s claim-mapping policy")
    return tuple(found)


@dataclass(frozen=True, slots=True)
class PocketIDReading:
    """HQ's API record in Pocket ID, what its last apply read, and what is left."""

    resource: ManagedResource
    status: PocketIDAPIStatus
    left: tuple[PocketIDLeft, ...]


@projected
def pocket_id_reading() -> PocketIDReading | None:
    """What HQ last read of Pocket ID, judged against the key HQ signs in with
    (``sign_in_key.standing``); None before HQ declares its API there. Read
    once a request."""

    resource = agent_access.declared()
    if resource is None:
        return None
    status = agent_access.applied(resource)
    unpermitted = any(each.get("reason") == CALLBACKS_UNPERMITTED for each in holding(resource.conditions))
    return PocketIDReading(resource, status, pocket_id_left(status, sign_in_key.standing(), unpermitted=unpermitted))


def _pocket_id_drifted(estate: FindingEstate) -> tuple[Finding, ...]:
    """Each thing HQ read right in Pocket ID before and reads wrong now."""

    reading = pocket_id_reading()
    held = estate.by_key().get(POCKET_ID_API)
    if reading is None or held is None:
        return ()
    return tuple(
        Finding(
            subject=held.placed["subject"],
            # Each thing left is an item of its own in Notifications, which keys
            # an item by its rule, subject and part.
            part=item.key,
            claim=item.claim,
            part_label=item.owner,
            steps=item.steps,
        )
        for item in reading.left
        if item.drifted
    )


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "pocket-id-drifted",
        "Pocket ID settings changed",
        (Level(Tone.SERIOUS, "HQ read it right in Pocket ID before and reads it wrong now"),),
        _pocket_id_drifted,
        remedy=Yours(Do("Set it in Pocket ID as the steps say.", label="Set in Pocket ID")),
    ),
)
