"""HQ's two clients in Pocket ID, as the Connections page shows them: the
manager, what the operator registers there once by hand and whether Pocket ID
took it, and the sign-in; and for each, what holds its key and, where the
host's signer cannot use it, the command on the host that fixes it.

Every value is public: the client's id, what its assertions name, and the
public half of each key (docs/Security.md#pocket-id).
"""

from dataclasses import dataclass

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD, MANAGER_ID, MANAGER_SCOPES
from hq.platform.core import sign_in_key

from .findings.steps import ByHand, Do, Why
from .infrastructure import declared_resources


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
    """HQ's sign-in client's key, as HQ reads it now."""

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
        Do(
            "Under Signing keys, choose Public keys, paste this Public key, press Add public key, turn Replay "
            "protection on, and save. Replay protection makes Pocket ID spend each assertion once.",
            value=public_key,
            label="Public key",
        ),
        Do(
            "On its Access tab, under API access, add the API Pocket ID with these permissions As itself, and press "
            "Save access. Pocket ID asks for your passkey again.",
            value=" ".join(scope.api for scope in MANAGER_SCOPES),
            label="Permissions",
        ),
    )


def registration() -> Registration | None:
    """The manager client, or None before HQ declares its API in Pocket ID."""

    # Found among the declarations the page reads, rather than read again.
    resource = next((each for each in declared_resources() if (each.kind, each.key) == (API_KIND, API_RECORD)), None)
    if resource is None:
        return None
    status, spec = resource.status or {}, resource.spec or {}
    manager = str(spec.get("manager") or MANAGER_ID)
    public_key = str(status.get("public_key") or "")
    registered = bool(status.get("registered"))
    refused = registered and bool(status.get("refused"))
    issuer = str(spec.get("issuer") or "").rstrip("/")
    origin = str(spec.get("origin") or "")
    return Registration(
        resource=resource,
        registered=registered,
        refused=refused,
        manager=manager,
        key_id=str(status.get("key_id") or ""),
        held_by=str(status.get("held_by") or ""),
        unusable=str(status.get("unusable") or ""),
        fix=_fix(str(status.get("key_command") or "")),
        steps=_steps(manager, origin, issuer, public_key) if public_key and (refused or not registered) else (),
        last=OperationRequest.objects.filter(resource=resource, action=OperationRequest.Action.RECONCILE)
        .order_by("-created_at")
        .first(),
    )
