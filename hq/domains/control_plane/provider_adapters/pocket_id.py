"""Pocket ID: HQ's own API there, its permissions and its agents' grants.

HQ declares the one ``pocket_id.api`` record itself (``agent_access``): the
permissions are its catalog, and the grants are what the Agents page
declares. The controller writes both as HQ's manager client, which the
operator registers in Pocket ID once by hand with the controller's public key,
and which proves itself with an assertion signed by that key, never a secret
(docs/Security.md#pocket-id).
"""

import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Self

from pydantic import Field, model_validator

from hq.platform.application.command_fields import REGISTERED_CLIENT_ID, Describe, RequiredText
from hq.platform.application.labels import capfirst
from hq.platform.application.reasons import Checked, Reason, checked
lazy from hq.platform.application.routes import reverse

from ..permissions import PocketID
from ..provider_spec import ProviderModel, ProviderSpec, ReadoutRow, SharedValue, applies

API_KIND = "pocket_id.api"
API_RECORD = "pocket-id-api"
# The client HQ's controller acts as in Pocket ID, by the id the operator
# gives it there.
MANAGER_ID = "severino-hq-manager"
# What the manager holds As itself on Pocket ID's own API, granted by hand
# once and asked for in each token: the reconcile's routes ask apis:read or
# apis:write (backend/internal/api/module.go), and the reads are what HQ shows
# of Pocket ID beside them. None decides who holds admin access.
MANAGER_SCOPES = (
    PocketID.APIS_READ,
    PocketID.APIS_WRITE,
    PocketID.CLAIM_MAPPING_POLICIES_READ,
    PocketID.CLIENTS_READ,
    PocketID.CONFIG_READ,
    PocketID.GROUPS_READ,
)
# What Pocket ID v3.0.0 takes for a permission (backend/internal/api/dto.go,
# apiPermissionInputDto) and for an API's resource (apiCreateDto).
KEY_LIMIT, NAME_LIMIT, DESCRIPTION_LIMIT, RESOURCE_LIMIT = 128, 50, 200, 350
# The keys Pocket ID keeps for its identity layer (backend/internal/api/service.go,
# isPermissionKeyReserved), compared without case.
RESERVED = frozenset({"openid", "profile", "email", "email_verified", "groups", "offline_access"})
# An RFC 6749 scope-token, the characters Pocket ID allows in a key.
SCOPE_TOKEN = r"^[\x21\x23-\x5B\x5D-\x7E]+$"  # noqa: S105 - a pattern of scope characters, never a secret
# The permission on HQ's Pocket ID API resource that marks a client as a
# person's own device (a phone app, a Shortcut), which an administrator gives
# per client. It is a standing, never a capability, so it grants nothing on
# its own (docs/Security.md#agents).
DEVICE_SCOPE = "own_device"
# What the API is called where Pocket ID lists it, when HQ makes it.
API_NAME = "Severino HQ"
# More than HQ's catalog holds, so a list Pocket ID would take whole is never cut.
PERMISSIONS_LIMIT = 1000
GRANTS_LIMIT = 200
_HELD = Reason("held_listed", "must grant a client only listed permissions")


def _unkept(key: str) -> str:
    if key.lower() in RESERVED or key == DEVICE_SCOPE:
        raise ValueError(key)
    return key


# The keys a permission HQ lists or grants never takes, as a pattern: Pocket
# ID's reserved ones in any case, and the device's standing, which the spec
# says apart (``device``).
_KEPT = "^(?:{})$".format(
    "|".join(
        [
            *(
                "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else re.escape(c) for c in key)
                for key in sorted(RESERVED)
            ),
            re.escape(DEVICE_SCOPE),
        ]
    )
)
# A permission by its key: a capability a token carries.
PermissionKey = Annotated[
    str,
    Field(min_length=1, max_length=KEY_LIMIT, pattern=SCOPE_TOKEN, json_schema_extra={"not": {"pattern": _KEPT}}),
    Checked(_unkept, Reason("reserved", "must not be a scope Pocket ID keeps or the device permission")),
]
# An agent's client, by the id Pocket ID registered.
ClientID = Annotated[str, Field(min_length=1, max_length=128, pattern=REGISTERED_CLIENT_ID)]


class PocketIDPermission(ProviderModel):
    """One permission on HQ's API, in the words Pocket ID lists it by."""

    name: Annotated[str, Describe(api="The permission in words, as Pocket ID lists it.")] = Field(
        min_length=1, max_length=NAME_LIMIT, title="Name"
    )
    description: Annotated[str, Describe(api="The commands it permits, as Pocket ID lists them.")] = Field(
        default="", max_length=DESCRIPTION_LIMIT, title="Description"
    )


# The device's standing as Pocket ID lists it.
DEVICE = PocketIDPermission(
    name="Own device", description="Marks a client as its owner's own device, which stands as them"
)


class PocketIDGrant(ProviderModel):
    """What one agent's client may ask HQ's API for."""

    delegated: Annotated[
        bool, Describe(api="Whether it may ask for every permission but own_device on a signed-in person's behalf.")
    ] = Field(default=False, title="On behalf of people")
    machine: Annotated[
        tuple[PermissionKey, ...], Describe(api="The permissions it holds as itself, each by its key.")
    ] = Field(default=(), max_length=PERMISSIONS_LIMIT, title="As itself")


class PocketIDAPISpec(ProviderModel):
    """HQ's API in Pocket ID: where, its permissions, and its agents' grants."""

    manager: Annotated[
        ClientID, Describe(api="The client HQ's controller writes it as, registered in Pocket ID by hand.")
    ] = Field(default=MANAGER_ID, title="Manager client")
    issuer: Annotated[
        RequiredText,
        Field(max_length=RESOURCE_LIMIT, pattern=r"^https://"),
        Describe(api="The Pocket ID HQ signs in through, by its issuer."),
    ] = Field(title="Pocket ID")
    origin: Annotated[
        str,
        Field(max_length=RESOURCE_LIMIT, pattern=r"^(https://.+)?$"),
        Describe(api="HQ's own address, the issuer each of the manager client's assertions names."),
    ] = Field(default="", title="HQ")
    resource: Annotated[
        RequiredText,
        Field(max_length=RESOURCE_LIMIT, pattern=r"^https://"),
        Describe(api="HQ's API there, by its resource: the audience HQ checks each token for."),
    ] = Field(title="Resource")
    name: Annotated[str, Describe(api="What Pocket ID calls the API, when HQ makes it.")] = Field(
        default=API_NAME, min_length=1, max_length=NAME_LIMIT, title="Name"
    )
    # The write replaces the list, and Pocket ID deletes an absent key with
    # every grant of it, so the device's standing is written with every list.
    device: Annotated[
        PocketIDPermission,
        Describe(api="The own_device permission, listed beside the rest, which no grant HQ writes gives or takes."),
    ] = Field(default=DEVICE, title="Device permission")
    permissions: Annotated[
        dict[PermissionKey, PocketIDPermission], Describe(api="Every other permission the API lists, by its key.")
    ] = Field(max_length=PERMISSIONS_LIMIT, title="Permissions")
    grants: Annotated[
        dict[ClientID, PocketIDGrant], Describe(api="What each agent's client may ask for, by its client id.")
    ] = Field(default_factory=dict, max_length=GRANTS_LIMIT, title="Grants")

    @model_validator(mode="after")
    @checked
    def _whole(self) -> Self:
        # Said in no schema: one field's values held to another's keys.
        if any(set(grant.machine) - self.permissions.keys() for grant in self.grants.values()):
            raise _HELD.refused()
        return self


class PocketIDAPIStatus(ProviderModel):
    """What the last apply left in Pocket ID, and the key HQ's manager client signs with."""

    accepted: Annotated[tuple[str, ...], Describe(api="The permission keys Pocket ID lists for the API.")] = ()
    granted: Annotated[tuple[str, ...], Describe(api="The clients HQ granted, by client id.")] = ()
    public: Annotated[
        tuple[str, ...],
        Describe(api="The clients HQ granted that Pocket ID holds as public, which act only on behalf of people."),
    ] = ()
    documents: Annotated[
        bool,
        Describe(
            api="Whether Pocket ID admits agents named by a Client ID Metadata Document, "
            "at every permission but own_device."
        ),
    ] = False
    allowlisted: Annotated[
        tuple[str, ...],
        Describe(api="The metadata documents Pocket ID's allowlist names, each a URL or a pattern of them."),
    ] = ()
    names: Annotated[
        dict[str, str],
        Describe(api="The name each agent named by a metadata document gives itself there, by its client id."),
    ] = Field(default_factory=dict, max_length=GRANTS_LIMIT)
    key_id: Annotated[str, Describe(api="The RFC 7638 thumbprint of the key the manager client signs with.")] = ""
    public_key: Annotated[
        str, Describe(api="That key's public half, as the JWK the manager client's federated credential pins.")
    ] = ""
    registered: Annotated[
        bool, Describe(api="Whether Pocket ID has taken an assertion the manager client signed with this key.")
    ] = False
    refused: Annotated[
        bool, Describe(api="Whether Pocket ID refuses that key now, having taken it before; false until it took it.")
    ] = False
    held_by: Annotated[
        str, Describe(api="What holds that key: the host's TPM, by its maker, or the controller's key file.")
    ] = ""
    unusable: Annotated[
        str, Describe(api="Why the host's signer cannot use the manager's key, when it cannot; empty when it can.")
    ] = ""
    key_command: Annotated[
        str, Describe(api="The command on the host that makes the manager's key usable again, when it is not.")
    ] = ""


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


def listed(scopes: Sequence[str], commands: Mapping[str, Sequence[str]]) -> dict[str, dict[str, str]]:
    """The scopes by key, each named in words and described by the commands it permits."""

    return {
        scope: {"name": in_words(scope), "description": described(sorted(set(commands.get(scope, ()))))}
        for scope in scopes
    }


def _count(held: dict[str, Any], name: str) -> str:
    return str(len(held.get(name) or ()))


def _readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    return (
        # The device's standing is listed beside the rest, as Pocket ID accepts it.
        ReadoutRow(
            "Permissions", str(len(spec.get("permissions") or ()) + 1), _count(status, "accepted"), ("permissions",)
        ),
        ReadoutRow("Agents granted", _count(spec, "grants"), _count(status, "granted"), ("grants",)),
        ReadoutRow("Metadata documents", "", _count(status, "allowlisted")),
        ReadoutRow("Key", "", str(status.get("key_id") or "")),
    )


API = ProviderSpec(
    API_KIND,
    "HQ's API in Pocket ID: a permission for each command an agent's token may carry, and what each agent may ask for.",
    PocketIDAPISpec,
    actions={"reconcile": applies(automatic=True)},
    label="Pocket ID API",
    home=lambda _resource: reverse("agent_policy"),
    enrolled=True,
    hostnames=None,
    readout=_readout,
    name=lambda spec: str(spec.get("name", API_NAME)),
    key_hint=lambda _spec: API_RECORD,
    created_from="agents",
    # HQ writes it from its catalog and the Agents page's grants.
    sourced=lambda _resource: True,
    unobserved_reason="Each apply reports the permissions Pocket ID accepted and the agents it granted.",
    removal_gap="HQ keeps its API in Pocket ID while it signs in through Pocket ID.",
)

DEFINITIONS = (API,)

SHARED = (
    SharedValue(
        "PocketIDScope",
        (" ".join(scope.api for scope in MANAGER_SCOPES),),
        "The scope the manager client's token asks Pocket ID's own API for, and nothing else.",
        varnames=("PocketIDManagerScopes",),
    ),
    SharedValue(
        "PocketIDDevice",
        (DEVICE_SCOPE,),
        "The key of the permission that marks a client as its owner's own device.",
        varnames=("PocketIDDeviceKey",),
    ),
    SharedValue(
        "PocketIDAPISpec", PocketIDAPISpec, "A pocket_id.api declaration: HQ's API, its permissions and grants."
    ),
    SharedValue(
        "PocketIDAPIStatus",
        PocketIDAPIStatus,
        "What a pocket_id.api apply reports: the keys Pocket ID accepted, the clients it granted and HQ's public key.",
    ),
)
