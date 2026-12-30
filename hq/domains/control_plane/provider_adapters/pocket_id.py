"""Pocket ID: HQ's own API there, its permissions and its agents' grants.

HQ declares the one ``pocket_id.api`` record itself (``agent_access``): the
permissions are its catalog, and the grants are what the Agents page
declares. The controller writes both as HQ's manager client, which the
operator registers in Pocket ID once by hand with the controller's public key,
and which proves itself with an assertion signed by that key, never a secret
(docs/Security.md#pocket-id).

Each apply also reads, with the manager's read permissions, every client's
credentials and restrictions, the claim-mapping policies and the settings
``READS`` names, and reports them in its status. They are not an
``OBSERVATIONS`` reading: the manager's token is the reconcile's alone, and no
connection a person makes reaches Pocket ID. What those reads expose to HQ is
public halves and names: a client's public keys, its secrets' first
characters (never a secret), its groups, its policy's mappings, and settings
Pocket ID answers with every secret redacted. A reading never grants
anything: HQ admits a person by its own role groups and a token by its own
checks, and what it reads here only says what to set in Pocket ID. An
apply reads again on its schedule, and within seconds of an event Pocket ID's
audit-log stream sends of a change to a client or a group (``INBOUND``).
"""

import re
from collections.abc import Collection, Mapping, Sequence
from datetime import timedelta
from typing import Annotated, Any, Literal, Self

from pydantic import ConfigDict, Field, model_validator

from hq.platform.application.command_fields import REGISTERED_CLIENT_ID, Describe, RequiredText
from hq.platform.application.labels import capfirst
from hq.platform.application.reasons import Checked, Reason, checked
lazy from hq.platform.application.routes import reverse

from ..inbound_spec import InboundSpec, Sender, SignatureScheme
from ..permissions import PocketID
from ..provider_spec import ProviderModel, ProviderSpec, ReadoutRow, SharedValue, adapter, applies
from ..works_with import WorksWith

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
# What the token that writes a sign-in proxy's callback URLs asks for, alone.
CALLBACK_SCOPE = PocketID.CLIENTS_WRITE
# What Pocket ID v3.0.0 takes for a permission (backend/internal/api/dto.go,
# apiPermissionInputDto) and for an API's resource (apiCreateDto).
KEY_LIMIT, NAME_LIMIT, DESCRIPTION_LIMIT, RESOURCE_LIMIT = 128, 50, 200, 350
# An issuer or resource as Pocket ID compares it: it stores a resource without
# a trailing slash (backend/internal/api/service.go, Create) and names itself
# without one, so a declaration that ends in one would never find its match.
ADDRESS = r"^https://.*[^/]$"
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
# The claims a person's agent carries its role in (``roles.resolved``), and
# the standard scopes its sign-in asks for beside HQ's permissions so Pocket
# ID releases them: it writes a claim into a token only under a mapping naming
# a scope the sign-in was granted (backend/internal/oidc/claims_service.go,
# isScopeMatching, at v3.0.0).
ROLE_CLAIMS = ("groups",)
ROLE_SCOPES = ("groups",)
# The settings of Pocket ID's own that HQ reads and shows, by the name its
# API gives each: who may make an account, and what signs a person in.
SETTINGS = (
    "allowUserSignups",
    "emailLoginCodes",
    "emailLoginCodesForAdmins",
    "webauthnUserVerification",
    "webauthnAttestation",
    "webauthnAllowSyncedPasskeys",
)
# What Pocket ID names its own policy, which it rewrites at every start and
# lets no one edit (backend/internal/claimmappingpolicy/bootstrap.go at v3.0.0).
BUILT_IN_POLICY = "Built-in Policy"
# Pocket ID's clients and settings move without HQ, so an apply reads them
# again twice a day.
RECHECKED_EVERY = timedelta(hours=12)
# What Pocket ID v3.0.0 signs an API's access tokens with
# (backend/internal/api/dto.go, apiUpdateDto) that PyJWT can verify: it has
# no ML-DSA.
type SigningAlgorithm = Literal["RS256", "PS256", "ES256", "ES384"]
# P-384, which Pocket ID's own form calls the stronger curve beside ES256, at
# a fraction of an RSA signature's size.
SIGNING: SigningAlgorithm = "ES384"
# What Pocket ID signs with for an API that names no algorithm: the key it
# makes at its first start (backend/internal/signingkey/key.go, Load).
DEFAULT_SIGNING = "RS256"
# What the API is called where Pocket ID lists it, when HQ makes it.
API_NAME = "Severino HQ"
# More than HQ's catalog holds, so a list Pocket ID would take whole is never cut.
PERMISSIONS_LIMIT = 1000
GRANTS_LIMIT = 200
CALLBACKS_LIMIT = 1000
# Every client Pocket ID lists, people's apps among them.
NAMES_LIMIT = 2000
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
# Where a sign-in proxy has Pocket ID send a person back to a site.
CallbackURL = Annotated[str, Field(max_length=RESOURCE_LIMIT, pattern=r"^https://[^/\s]+/oauth2/callback$")]
# An agent's client, by the id Pocket ID registered.
ClientID = Annotated[str, Field(min_length=1, max_length=128, pattern=REGISTERED_CLIENT_ID)]
# The callback URLs each sign-in proxy's client is to hold, one for each site,
# by its client id. An empty list would refuse every sign-in through its
# client, so none is one.
type Callbacks = Annotated[
    dict[ClientID, Annotated[list[CallbackURL], Field(min_length=1, max_length=CALLBACKS_LIMIT)]],
    Field(max_length=GRANTS_LIMIT),
]
# The reason of an apply's condition where a site's callback URL is missing in
# Pocket ID because the manager client may not write clients.
CALLBACKS_UNPERMITTED = "CallbacksUnpermitted"


def declared_callbacks(resource: Any) -> dict[str, list[str]]:
    """``ManagedResource.callbacks`` of HQ's API, beside its spec, whose shape
    the release before refuses with it."""

    found: dict[str, list[str]] = adapter(Callbacks).validate_python(resource.callbacks or {})
    return found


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


class PocketIDReads(ProviderModel):
    """What an apply checks Pocket ID's policies for and which settings it reads."""

    claims: Annotated[
        tuple[str, ...], Describe(api="The claims an agent carries its operator's role in, in its access token.")
    ] = Field(default=ROLE_CLAIMS, title="Role claims")
    scopes: Annotated[
        tuple[str, ...], Describe(api="The standard scopes an agent's sign-in asks for so Pocket ID releases them.")
    ] = Field(default=ROLE_SCOPES, title="Role scopes")
    settings: Annotated[tuple[str, ...], Describe(api="Pocket ID's settings HQ shows, by their API names.")] = Field(
        default=SETTINGS, title="Settings"
    )


READS = PocketIDReads()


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
    sign_in: Annotated[
        str,
        Field(max_length=128, pattern=f"^(?:{REGISTERED_CLIENT_ID[1:-1]})?$"),
        Describe(api="The client people sign in to HQ through, whose credential HQ reads and never writes."),
    ] = Field(default="", title="Sign-in client")
    issuer: Annotated[
        RequiredText,
        Field(max_length=RESOURCE_LIMIT, pattern=ADDRESS),
        Describe(api="The Pocket ID HQ signs in through, by its issuer."),
    ] = Field(title="Pocket ID")
    origin: Annotated[
        str,
        Field(max_length=RESOURCE_LIMIT, pattern=r"^(https://.+)?$"),
        Describe(api="HQ's own address, the issuer each of the manager client's assertions names."),
    ] = Field(default="", title="HQ")
    resource: Annotated[
        RequiredText,
        Field(max_length=RESOURCE_LIMIT, pattern=ADDRESS),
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
    reads: Annotated[
        PocketIDReads, Describe(api="What each apply reads of Pocket ID's own settings beside HQ's API.")
    ] = Field(default=READS, title="Reads")
    permissions: Annotated[
        dict[PermissionKey, PocketIDPermission], Describe(api="Every other permission the API lists, by its key.")
    ] = Field(max_length=PERMISSIONS_LIMIT, title="Permissions")
    grants: Annotated[
        dict[ClientID, PocketIDGrant], Describe(api="What each agent's client may ask for, by its client id.")
    ] = Field(default_factory=dict, max_length=GRANTS_LIMIT, title="Grants")
    signing: Annotated[
        SigningAlgorithm,
        Describe(api="The algorithm Pocket ID signs the API's access tokens with, and the one HQ verifies them by."),
    ] = Field(default=SIGNING, title="Access token signing")

    @model_validator(mode="after")
    @checked
    def _whole(self) -> Self:
        # Said in no schema: one field's values held to another's keys.
        if any(set(grant.machine) - self.permissions.keys() for grant in self.grants.values()):
            raise _HELD.refused()
        return self


class _Reported(ProviderModel):
    """What an apply reports whole, each field at its default too, so what the
    audit log says a later apply changed did."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class PocketIDPolicy(_Reported):
    """A claim-mapping policy as an apply read it: which of an agent's role
    claims it keeps out of access tokens, and whether HQ has read it keeping
    none out before."""

    name: Annotated[str, Describe(api="The policy's name in Pocket ID; empty for a client on the default.")] = ""
    missing: Annotated[
        tuple[str, ...],
        Describe(api="The role claims it does not put in an agent's access token under the scopes an agent asks for."),
    ] = ()
    held: Annotated[bool, Describe(api="Whether an apply has read it putting every role claim there.")] = False


class PocketIDSecret(_Reported):
    """One of a client's secrets as Pocket ID's Client secrets list tells it
    apart: its first characters, and when it was made."""

    prefix: Annotated[
        str, Describe(api="Its first characters; empty for one Pocket ID carried over from before it kept them.")
    ] = ""
    created: Annotated[str, Describe(api="When Pocket ID made it, as its API gives it.")] = ""


class PocketIDClient(_Reported):
    """One client in Pocket ID as an apply read it: how it proves itself, who
    may sign in through it and what it holds, and, for HQ's own two, what HQ
    has read right on it before."""

    client: Annotated[str, Describe(api="Its client id.")] = ""
    found: Annotated[bool, Describe(api="Whether Pocket ID lists it.")] = False
    keys: Annotated[
        tuple[str, ...], Describe(api="The RFC 7638 thumbprint of each public key its federated credentials pin.")
    ] = ()
    addresses: Annotated[
        tuple[str, ...], Describe(api="Each key set address a federated credential names in place of keys.")
    ] = ()
    replay: Annotated[
        bool, Describe(api="Whether every federated credential has Replay protection on; false with none.")
    ] = False
    secrets: Annotated[tuple[PocketIDSecret, ...], Describe(api="Each of its secrets, never the secret itself.")] = ()
    device_code: Annotated[bool, Describe(api="Whether it may sign people in with a device code.")] = False
    restricted: Annotated[bool, Describe(api="Whether only members of its allowed groups may sign in.")] = False
    groups: Annotated[tuple[str, ...], Describe(api="Its allowed groups, by name.")] = ()
    own_device: Annotated[bool, Describe(api="Whether it holds own_device on HQ's API.")] = False
    itself: Annotated[
        bool,
        Describe(
            api="Whether it is an agent that signs in as itself: confidential, and holding HQ's API as itself "
            "or a federated credential whose issuer is HQ's address."
        ),
    ] = False
    holds: Annotated[
        tuple[str, ...], Describe(api="The permissions it holds as itself on HQ's API, each by its key.")
    ] = ()
    policy: Annotated[PocketIDPolicy, Describe(api="Its own claim-mapping policy, where it has one; else no name.")] = (
        Field(default_factory=PocketIDPolicy)
    )
    held_keys: Annotated[
        tuple[str, ...], Describe(api="The one key its credentials pinned the last time they pinned one alone.")
    ] = ()
    held_replay: Annotated[bool, Describe(api="Whether an apply has read Replay protection on before.")] = False
    held_alone: Annotated[bool, Describe(api="Whether an apply has read it holding no secret before.")] = False


class PocketIDSetting(_Reported):
    """One of Pocket ID's settings HQ shows, as an apply read it."""

    key: Annotated[str, Describe(api="The setting, by the name Pocket ID's API gives it.")] = ""
    value: Annotated[str, Describe(api="Its value, as Pocket ID's API gives it.")] = ""
    environment: Annotated[
        bool, Describe(api="Whether Pocket ID's environment sets it, so its screens cannot change it.")
    ] = False


class PocketIDAPIStatus(_Reported):
    """What the last apply left in Pocket ID, the key HQ's manager client signs
    with, and what it read of Pocket ID's own settings.

    A ``held`` field is carried from one apply to the next, as ``registered``
    is: once an apply reads a thing right it stays true, so a thing read wrong
    after it was right reads apart from one never set up.
    """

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
        Describe(api="The name Pocket ID lists each client by, by its client id."),
    ] = Field(default_factory=dict, max_length=NAMES_LIMIT)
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
    signing: Annotated[
        str,
        Describe(
            api="The algorithm Pocket ID signs the API's access tokens with, as the last apply read it; empty for its default key."
        ),
    ] = ""
    signed_before: Annotated[
        str, Describe(api="The algorithm it signed them with before an apply changed it; empty for its default key.")
    ] = ""
    signing_since: Annotated[
        str, Describe(api="When an apply changed it, as an RFC 3339 instant; empty while none has.")
    ] = ""
    key_command: Annotated[
        str, Describe(api="The command on the host that makes the manager's key usable again, when it is not.")
    ] = ""
    read: Annotated[bool, Describe(api="Whether an apply has read Pocket ID's clients, policies and settings.")] = False
    sign_in_client: Annotated[PocketIDClient, Describe(api="HQ's sign-in client, as the last read found it.")] = Field(
        default_factory=PocketIDClient
    )
    manager_client: Annotated[PocketIDClient, Describe(api="HQ's manager client, as the last read found it.")] = Field(
        default_factory=PocketIDClient
    )
    agents: Annotated[
        tuple[PocketIDClient, ...],
        Describe(api="Each client HQ granted, or that signs in to HQ as itself, that Pocket ID lists."),
    ] = Field(default=(), max_length=GRANTS_LIMIT)
    policy: Annotated[PocketIDPolicy, Describe(api="Pocket ID's default claim-mapping policy.")] = Field(
        default_factory=PocketIDPolicy
    )
    settings: Annotated[
        tuple[PocketIDSetting, ...], Describe(api="The settings HQ shows, as Pocket ID gives them.")
    ] = ()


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


def _count(held: Collection[Any] | None) -> str:
    return str(len(held or ()))


def _readout(spec: dict[str, Any], status: PocketIDAPIStatus | None) -> tuple[ReadoutRow, ...]:
    return (
        # The device's standing is listed beside the rest, as Pocket ID accepts it.
        ReadoutRow(
            "Permissions",
            str(len(spec.get("permissions") or ()) + 1),
            _count(status.accepted if status else ()),
            ("permissions",),
        ),
        ReadoutRow("Agents granted", _count(spec.get("grants")), _count(status.granted if status else ()), ("grants",)),
        ReadoutRow("Metadata documents", "", _count(status.allowlisted if status else ())),
        ReadoutRow("Key", "", status.key_id if status else ""),
    )


API = ProviderSpec(
    API_KIND,
    "HQ's API in Pocket ID: a permission for each command an agent's token may carry, and what each agent may ask for.",
    PocketIDAPISpec,
    actions={"reconcile": applies(automatic=True)},
    reports={"reconcile": PocketIDAPIStatus},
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
    removal_gap="HQ keeps its API in Pocket ID while it signs in through Pocket ID.",
    rechecked_every=RECHECKED_EVERY,
)

DEFINITIONS = (API,)

SHARED = (
    SharedValue(
        "PocketIDScope",
        (" ".join(scope.api for scope in MANAGER_SCOPES), CALLBACK_SCOPE.api),
        "The scope a token of the manager client's asks Pocket ID's own API for, and nothing else.",
        varnames=("PocketIDManagerScopes", "PocketIDClientScope"),
    ),
    SharedValue(
        "PocketIDReason",
        (CALLBACKS_UNPERMITTED,),
        "Why an apply of HQ's API left a site's callback URL out of Pocket ID.",
        varnames=("PocketIDCallbacksUnpermitted",),
    ),
    SharedValue(
        "PocketIDDevice",
        (DEVICE_SCOPE,),
        "The key of the permission that marks a client as its owner's own device.",
        varnames=("PocketIDDeviceKey",),
    ),
)

# What Pocket ID's audit-log stream says changed a client or a group, each
# making due the reconcile's read of what it changed, by the event name its
# audit log gives it (backend/internal/auditlogs/model.go at v3.0.0). Settings
# and claim-mapping policies change with no event, so the recheck stays.
_CHANGED = {
    "CLIENT_CREATED": "Client added",
    "CLIENT_UPDATED": "Client changed",
    "CLIENT_DELETED": "Client removed",
    "CLIENT_SECRET_CREATED": "Client secret added",
    "CLIENT_SECRET_DELETED": "Client secret removed",
    "CLIENT_GROUP_ADDED": "Client group allowed",
    "CLIENT_GROUP_REMOVED": "Client group disallowed",
    # A client's allowed groups are read by name.
    "GROUP_UPDATED": "Group changed",
    "GROUP_DELETED": "Group removed",
}
INBOUND = {
    "pocket_id": InboundSpec(
        dict.fromkeys(_CHANGED, (API_KIND,)),
        named=_CHANGED,
        path="/pocket-id",
        # It runs beside HQ, so the Worker on HQ's own host serves it, and
        # its requests never leave the host.
        sender=Sender.HOST,
        # The client's back-channel logout URL, which Pocket ID posts each
        # logout token to (backend/internal/backchannellogout at v3.0.0).
        logout_path="/pocket-id/logout",
        # AUDIT_LOG_STREAM_KEY, sent verbatim in Authorization, signing
        # nothing (go-kit v1.9.0's auditlogs/siem, shipper.go, which v3.0.0
        # ships with).
        scheme=SignatureScheme("Authorization", form="shared-secret"),
        # AUDIT_LOG_STREAM_FORMAT=json: one envelope, its events under
        # "events", each named by its own id, which a batch sent again keeps.
        batch_pointer="/events",
        delivery_pointer="/id",
        event_pointer="/eventType",
        subject_pointer="/metadata/clientName",
        secret_binding="POCKET_ID_WEBHOOK_SECRET",  # noqa: S106 - the Worker secret's name, never its value
        # A batch is at most a thousand events, a hundred by default, each
        # under a kilobyte; a larger one refused, it halves its batch.
        max_body_bytes=1024 * 1024,
    ),
}

WORKS_WITH = {
    "pocket_id": WorksWith(
        name="Pocket ID",
        reads={
            "clients": ("pocket_id.api",),
            "settings": ("pocket_id.api",),
        },
        changes={
            "HQ's own API": ("pocket_id.api",),
            "sign-in addresses": ("pocket_id.api",),
        },
    ),
}
