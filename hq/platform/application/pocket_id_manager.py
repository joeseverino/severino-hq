"""HQ's manager client in Pocket ID, as the Connections page shows it: what
the operator registers there once by hand, and whether Pocket ID took it.

Every value is public: the client's id, what its assertions name, and the
public half of the key the controller keeps (docs/Security.md#pocket-id).
"""

from dataclasses import dataclass

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD, MANAGER_ID, MANAGER_SCOPES

from .findings.steps import Do
from .infrastructure import declared_resources


@dataclass(frozen=True, slots=True)
class Registration:
    """The manager client as HQ last found it, and the steps that register it."""

    resource: ManagedResource
    registered: bool
    manager: str
    key_id: str
    steps: tuple[Do, ...]
    last: OperationRequest | None


def _steps(manager: str, origin: str, issuer: str, public_key: str) -> tuple[Do, ...]:
    return (
        Do(
            "In Pocket ID, under Administration, Application configuration, Features, turn on Federated client "
            "credentials.",
            label="Feature",
        ),
        Do(
            "Under Administration, Clients, add a client named Severino HQ manager, of type Public, and set a custom "
            "client ID to this.",
            value=manager,
            label="Client ID",
        ),
        Do(
            "On the client's page, set its type to Confidential and save. Pocket ID makes a secret only for a client "
            "created confidential, so this one holds none.",
            label="Confidential",
        ),
        Do(
            "Under Credentials, Federated client credentials, add a credential with this Issuer.",
            value=origin,
            label="Issuer",
        ),
        Do("Its Subject.", value=manager, label="Subject"),
        Do("Its Audience.", value=issuer, label="Audience"),
        Do(
            "Under Signing keys, choose Public keys, paste this Public key, press Add public key, turn Replay "
            "protection on, and save.",
            value=public_key,
            label="Public key",
        ),
        Do(
            "Under API access, add the API Pocket ID with these permissions As itself, and save the access. Pocket ID "
            "asks for your passkey again.",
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
    issuer = str(spec.get("issuer") or "").rstrip("/")
    origin = str(spec.get("origin") or "")
    return Registration(
        resource=resource,
        registered=registered,
        manager=manager,
        key_id=str(status.get("key_id") or ""),
        steps=() if registered or not public_key else _steps(manager, origin, issuer, public_key),
        last=OperationRequest.objects.filter(resource=resource, action=OperationRequest.Action.RECONCILE)
        .order_by("-created_at")
        .first(),
    )
