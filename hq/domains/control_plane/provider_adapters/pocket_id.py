"""Pocket ID: HQ's own API there, its permissions and its agents' grants.

HQ declares the one ``pocket_id.api`` record itself (``agent_access``): the
permissions are its catalog, and the grants are what the Agents page
declares. The controller writes both through the ``pocket_id`` connection, a
client of its own that holds ``apis:*`` on Pocket ID's API, never the sign-in
client (docs/Security.md#agents).
"""

import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Self

from pydantic import Field, model_validator

from hq.platform.application.command_fields import REGISTERED_CLIENT_ID, Describe, RequiredText
from hq.platform.application.labels import capfirst
from hq.platform.application.reasons import Checked, Reason, checked
lazy from hq.platform.application.routes import reverse

from ..connection_shapes import OAUTH_CLIENT, ConnectionRef
from ..permissions import PocketID
from ..provider_spec import ConnectionKind, ProviderModel, ProviderSpec, ReadoutRow, SharedValue, applies

API_KIND = "pocket_id.api"
API_RECORD = "pocket-id-api"
# What Pocket ID v3.0.0 takes for a permission (backend/internal/api/dto.go,
# apiPermissionInputDto) and for an API's resource (apiCreateDto).
KEY_LIMIT, NAME_LIMIT, DESCRIPTION_LIMIT, RESOURCE_LIMIT = 128, 50, 200, 350
# The keys Pocket ID keeps for its identity layer (backend/internal/api/service.go,
# isPermissionKeyReserved), compared without case.
RESERVED = frozenset({"openid", "profile", "email", "email_verified", "groups", "offline_access"})
# An RFC 6749 scope-token, the characters Pocket ID allows in a key.
SCOPE_TOKEN = r"^[\x21\x23-\x5B\x5D-\x7E]+$"  # noqa: S105 - a pattern of scope characters, never a secret
# What the API is called where Pocket ID lists it, when HQ makes it.
API_NAME = "Severino HQ"
DEVICE_DESCRIPTION = "Marks a client as its owner's own device, which stands as them"
# More than HQ's catalog holds, so a list Pocket ID would take whole is never cut.
PERMISSIONS_LIMIT = 1000
GRANTS_LIMIT = 200
_LISTED = Reason("device_listed", "must name the device permission and each key once")
_GRANTED_ONCE = Reason("granted_once", "must grant each client once")
_HELD = Reason("held_listed", "must grant a client only listed permissions, never the device permission")


def _unreserved(key: str) -> str:
    if key.lower() in RESERVED:
        raise ValueError(key)
    return key


class PocketIDPermission(ProviderModel):
    """One permission on HQ's API: its key is a capability a token carries."""

    key: Annotated[
        str,
        Checked(_unreserved, Reason("reserved", "must not be a scope Pocket ID keeps")),
        Describe(api="The scope a token carries, a capability's name."),
    ] = Field(min_length=1, max_length=KEY_LIMIT, pattern=SCOPE_TOKEN, title="Key")
    name: Annotated[str, Describe(api="The permission in words, as Pocket ID lists it.")] = Field(
        min_length=1, max_length=NAME_LIMIT, title="Name"
    )
    description: Annotated[str, Describe(api="The commands it permits, as Pocket ID lists them.")] = Field(
        default="", max_length=DESCRIPTION_LIMIT, title="Description"
    )


class PocketIDGrant(ProviderModel):
    """What one agent's client may ask HQ's API for."""

    client_id: Annotated[str, Describe(api="The agent's client, by the id Pocket ID registered.")] = Field(
        max_length=128, pattern=REGISTERED_CLIENT_ID, title="Client"
    )
    delegated: Annotated[
        bool, Describe(api="Whether it may ask for every permission but own_device on a signed-in person's behalf.")
    ] = Field(default=False, title="On behalf of people")
    machine: Annotated[tuple[str, ...], Describe(api="The permissions it holds as itself, each by its key.")] = Field(
        default=(), max_length=PERMISSIONS_LIMIT, title="As itself"
    )


class PocketIDAPISpec(ProviderModel):
    """HQ's API in Pocket ID: where, its permissions, and its agents' grants."""

    connection_ref: Annotated[ConnectionRef, Describe(api="The Pocket ID connection that writes it.")] = Field(
        title="Connection"
    )
    issuer: Annotated[
        RequiredText,
        Field(max_length=RESOURCE_LIMIT, pattern=r"^https://"),
        Describe(api="The Pocket ID HQ signs in through, by its issuer."),
    ] = Field(title="Pocket ID")
    resource: Annotated[
        RequiredText,
        Field(max_length=RESOURCE_LIMIT, pattern=r"^https://"),
        Describe(api="HQ's API there, by its resource: the audience HQ checks each token for."),
    ] = Field(title="Resource")
    name: Annotated[str, Describe(api="What Pocket ID calls the API, when HQ makes it.")] = Field(
        default=API_NAME, min_length=1, max_length=NAME_LIMIT, title="Name"
    )
    device: Annotated[
        str,
        Describe(
            api="The permission that marks a client as its owner's own device, which no grant HQ writes gives or takes."
        ),
    ] = Field(min_length=1, max_length=KEY_LIMIT, title="Device permission")
    permissions: Annotated[
        tuple[PocketIDPermission, ...], Describe(api="Every permission the API lists, own_device among them.")
    ] = Field(max_length=PERMISSIONS_LIMIT, title="Permissions")
    grants: Annotated[tuple[PocketIDGrant, ...], Describe(api="What each agent's client may ask for.")] = Field(
        default=(), max_length=GRANTS_LIMIT, title="Grants"
    )

    @model_validator(mode="after")
    @checked
    def _whole(self) -> Self:
        keys = [permission.key for permission in self.permissions]
        # The write replaces the list, and Pocket ID deletes an absent key with
        # every grant of it, so the device's standing is always listed.
        if self.device not in keys or len(keys) != len(set(keys)):
            raise _LISTED.refused()
        clients = [grant.client_id for grant in self.grants]
        if len(clients) != len(set(clients)):
            raise _GRANTED_ONCE.refused()
        if any(set(grant.machine) - set(keys) or self.device in grant.machine for grant in self.grants):
            raise _HELD.refused()
        return self


class PocketIDAPIStatus(ProviderModel):
    """What the last apply left in Pocket ID: the keys it accepted and the clients it granted."""

    accepted: Annotated[tuple[str, ...], Describe(api="The permission keys Pocket ID lists for the API.")] = ()
    granted: Annotated[tuple[str, ...], Describe(api="The clients HQ granted, by client id.")] = ()


def in_words(key: str) -> str:
    """``manage_infrastructure`` as "Manage infrastructure"."""

    return capfirst(re.sub(r"[._]+", " ", key).strip())


def described(titles: Sequence[str]) -> str:
    """Whole command titles while they fit Pocket ID's limit, then how many more: never half a word."""

    for shown in range(len(titles), -1, -1):
        rest = len(titles) - shown
        parts = [*titles[:shown], *([f"and {rest} more"] if rest else [])]
        if shown == 0 and rest:
            parts = [f"{rest} commands"]
        text = "; ".join(parts)
        if len(text) <= DESCRIPTION_LIMIT:
            return text
    return ""


def listed(scopes: Sequence[str], commands: Mapping[str, Sequence[str]], device: str) -> tuple[dict[str, str], ...]:
    """The scopes, each named in words and described by the commands it permits, and the device's standing."""

    return (
        *(
            {"key": scope, "name": in_words(scope), "description": described(sorted(set(commands.get(scope, ()))))}
            for scope in scopes
        ),
        {"key": device, "name": in_words(device), "description": DEVICE_DESCRIPTION},
    )


def _count(held: dict[str, Any], name: str) -> str:
    return str(len(held.get(name) or ()))


def _readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    return (
        ReadoutRow("Permissions", _count(spec, "permissions"), _count(status, "accepted"), ("permissions",)),
        ReadoutRow("Agents granted", _count(spec, "grants"), _count(status, "granted"), ("grants",)),
    )


API = ProviderSpec(
    API_KIND,
    "HQ's API in Pocket ID: a permission for each command an agent's token may carry, and what each agent may ask for.",
    PocketIDAPISpec,
    actions={"reconcile": applies(automatic=True)},
    label="Pocket ID API",
    home=lambda _resource: reverse("agent_policy"),
    connection_providers=("pocket_id",),
    hostnames=None,
    readout=_readout,
    name=lambda spec: str(spec.get("name", API_NAME)),
    key_hint=lambda _spec: API_RECORD,
    created_from="agents",
    # HQ writes it from its catalog and the Agents page's grants.
    sourced=lambda _resource: True,
    unobserved_reason="Each apply reports the permissions Pocket ID accepted and the agents it granted.",
    removal_gap="HQ keeps its API in Pocket ID while a Pocket ID connection manages it.",
)

DEFINITIONS = (API,)

SHARED = (
    SharedValue(
        "PocketIDScope",
        (PocketID.APIS_READ.api, PocketID.APIS_WRITE.api),
        "What the controller's token asks Pocket ID's own API for: APIs read and written, and nothing else.",
        varnames=("PocketIDScopeAPIsRead", "PocketIDScopeAPIsWrite"),
    ),
    SharedValue(
        "PocketIDAPISpec", PocketIDAPISpec, "A pocket_id.api declaration: HQ's API, its permissions and grants."
    ),
    SharedValue(
        "PocketIDAPIStatus",
        PocketIDAPIStatus,
        "What a pocket_id.api apply reports: the keys Pocket ID accepted and the clients it granted.",
    ),
)

CONNECTIONS = {
    "pocket_id": ConnectionKind(
        "Pocket ID",
        "scoped",
        OAUTH_CLIENT,
        create=(
            "A confidential client of its own in Pocket ID, given these permissions As itself under "
            "Administration, APIs, Pocket ID, Clients."
        ),
        create_url="https://pocket-id.org/docs/api#use-oauth-for-a-service",
        writes=(PocketID.APIS_WRITE,),
        gives="HQ's permissions in Pocket ID, kept in step with each release, and the agents granted them.",
    )
}
