"""Readings from the tailnet credential."""

from collections.abc import Mapping
from typing import Any

from hq.platform.application.labels import dotted

from ..permissions import Tailscale
from .contract import Instant, ObservationRecord, ObservationSpec, ReadingPart, Stamp

# The routes that make a device an exit node: everything, in both families.
EXIT_ROUTES = frozenset({"0.0.0.0/0", "::/0"})


def _dns_title(record: Mapping[str, Any]) -> str:
    """The resolvers and what the tailnet does with them."""

    parts = [", ".join(record.get("nameservers") or ()) or "No global resolvers"]
    if record.get("magic_dns"):
        parts.append("MagicDNS on")
    if record.get("override_local_dns"):
        parts.append("overrides local DNS")
    return str(dotted(*parts))


class TailnetDnsRecord(ObservationRecord):
    record: str
    # Global resolvers, by address.
    nameservers: tuple[str, ...] = ()
    # Whether the global resolvers replace each device's own.
    override_local_dns: bool = False
    magic_dns: bool = False
    search_paths: tuple[str, ...] = ()
    # Domain to the resolvers that answer for it.
    split_dns: dict[str, tuple[str, ...]] = {}


class TailnetSettingsRecord(ObservationRecord):
    record: str
    devices_approval_on: bool | None = None
    devices_key_duration_days: int | None = None
    devices_auto_updates_on: bool | None = None
    users_approval_on: bool | None = None
    regional_routing_on: bool | None = None
    posture_identity_collection_on: bool | None = None
    https_enabled: bool | None = None
    acls_externally_managed_on: bool | None = None


class TailnetReachRule(ObservationRecord):
    who: tuple[str, ...] = ()
    to: tuple[str, ...] = ()
    # The policy's line, where Tailscale names it.
    line: int | None = None


class TailnetReach(ObservationRecord):
    """Who the live policy lets reach one port, and the rules that do."""

    port: int
    who: tuple[str, ...] = ()
    rules: tuple[TailnetReachRule, ...] = ()


class TailnetDeviceRecord(ObservationRecord):
    """One machine on the tailnet, as this machine's daemon or the API lists it.
    None is what neither said of it."""

    name: str
    # Tailscale's stable id, which outlives a re-authentication that rotates the key.
    node_id: str = ""
    public_key: str = ""
    dns_name: str = ""
    os: str = ""
    addresses: tuple[str, ...] = ()
    online: bool = False
    last_seen: Instant = ""
    # Empty when it never expires.
    key_expires: Instant = ""
    # The peering, as the daemon of the machine that reads it (self) holds it.
    self: bool = False
    active: bool = False
    exit_node_in_use: bool = False
    direct_endpoint: str = ""
    endpoints: tuple[str, ...] = ()
    relay: str = ""
    last_handshake: Instant = ""
    rx_bytes: int = 0
    tx_bytes: int = 0
    reach: tuple[TailnetReach, ...] | None = None
    user: str | None = None
    tags: tuple[str, ...] | None = None
    advertised_routes: tuple[str, ...] | None = None
    enabled_routes: tuple[str, ...] | None = None
    # What only the API says of a device.
    authorized: bool | None = None
    lock_error: str | None = None
    lock_key: str | None = None
    update_available: bool | None = None
    client_version: str | None = None
    # The posture attribute node:tsAutoUpdate.
    auto_update: bool | None = None
    ssh_enabled: bool | None = None
    blocks_incoming: bool | None = None
    external: bool | None = None
    key_expiry_disabled: bool | None = None


class PolicyGroup(ObservationRecord):
    name: str
    members: tuple[str, ...] = ()


class PolicyTag(ObservationRecord):
    name: str
    owners: tuple[str, ...] = ()


class PolicyGrant(ObservationRecord):
    src: tuple[str, ...] = ()
    dst: tuple[str, ...] = ()
    ip: tuple[str, ...] = ()


class PolicyTest(ObservationRecord):
    """One test the policy carries, by Tailscale's own keys: a fix writes it
    back, so a key the document leaves out is left out here."""

    src: str | None = None
    srcPostureAttrs: dict[str, Any] | None = None
    proto: str | None = None
    accept: tuple[str, ...] | None = None
    deny: tuple[str, ...] | None = None
    # Its older names for src and accept.
    user: str | None = None
    allow: tuple[str, ...] | None = None


class PolicyService(ObservationRecord):
    name: str
    addresses: tuple[str, ...] = ()
    comment: str = ""
    ports: tuple[str, ...] = ()


class PolicyAppConnector(ObservationRecord):
    name: str
    connectors: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()


class PolicySSHRule(ObservationRecord):
    action: str = ""
    src: tuple[str, ...] = ()
    dst: tuple[str, ...] = ()
    users: tuple[str, ...] = ()


class PolicySettings(ObservationRecord):
    """The tailnet's settings, by Tailscale's own keys. None is one the
    credential may not see."""

    devicesKeyDurationDays: int | None = None
    devicesApprovalOn: bool | None = None
    usersApprovalOn: bool | None = None
    devicesAutoUpdatesOn: bool | None = None
    aclsExternallyManagedOn: bool | None = None


class PolicyDns(ObservationRecord):
    """How the tailnet resolves names, by Tailscale's own keys."""

    dns: tuple[str, ...] | None = None
    magicDNS: bool | None = None


class TailnetPolicyRecord(ObservationRecord):
    """The tailnet's policy: the document whole, and what HQ reads of it.
    Settings and DNS are None where they were refused."""

    record: str = "policy"
    document: str = ""
    # Alias to address, as the policy defines them.
    hosts: dict[str, str] = {}
    settings: PolicySettings | None = None
    dns: PolicyDns | None = None
    groups: tuple[PolicyGroup, ...] = ()
    tags: tuple[PolicyTag, ...] = ()
    grants: tuple[PolicyGrant, ...] = ()
    tests: tuple[PolicyTest, ...] = ()
    services: tuple[PolicyService, ...] = ()
    app_connectors: tuple[PolicyAppConnector, ...] = ()
    ssh_rules: tuple[PolicySSHRule, ...] = ()
    # Each node attribute target holding funnel, empty when none does.
    funnel: tuple[str, ...] | None = None


# Settings a scope other than feature_settings:read governs, by Tailscale's own
# key, each a part: Tailscale nulls one the credential may not see.
SETTING_PARTS = {
    "httpsEnabled": ReadingPart("https", "HTTPS certificates setting", (Tailscale.NETWORKING_SETTINGS_READ,)),
    "aclsExternallyManagedOn": ReadingPart(
        "acl_management", "Policy file management setting", (Tailscale.POLICY_FILE_READ,)
    ),
}


USER_KIND = "tailscale.user"


# Personal data, stored for the estate view: who holds access to the tailnet
# and in what role.
class TailnetUserRecord(ObservationRecord):
    id: str
    display_name: str = ""
    login_name: str = ""
    role: str = ""
    status: str = ""
    created: Stamp = None
    last_seen: Stamp = None


# The connection's own OAuth client, read through it (``OAuthClientRecord``).
OAUTH_CLIENT_KIND = "tailscale.oauth_client"


class OAuthClientRecord(ObservationRecord):
    """The connection's own OAuth client, as Tailscale answers for its key
    (GET /tailnet/-/keys/{keyId}, which every scope may call for the key in
    use): its key type, each scope it is granted and its tags. Its secret is never kept."""

    connection_ref: str
    id: str
    # None, with the two after it, when the key read was refused.
    key_type: str | None = None
    scopes: list[str] | None
    # The tags it gives the devices and keys it makes.
    tags: tuple[str, ...] | None = None


def _resolvers(record: Mapping[str, Any]) -> tuple[str, ...]:
    found = list(record.get("nameservers") or ())
    for resolvers in (record.get("split_dns") or {}).values():
        found.extend(resolvers or ())
    return tuple(dict.fromkeys(str(address) for address in found))


OBSERVATIONS: tuple[ObservationSpec, ...] = (
    ObservationSpec(
        "tailscale.dns",
        "tailscale",
        "Tailnet DNS",
        TailnetDnsRecord,
        requires=(Tailscale.DNS_READ,),
        addresses=_resolvers,
        title=_dns_title,
        relation="Tailnet DNS settings",
    ),
    ObservationSpec(
        "tailscale.settings",
        "tailscale",
        "Tailnet settings",
        TailnetSettingsRecord,
        requires=(
            Tailscale.FEATURE_SETTINGS_READ,
            *(name for part in SETTING_PARTS.values() for name in part.requires),
        ),
        parts=tuple(SETTING_PARTS.values()),
        title=lambda _record: "Tailnet settings",
        relation="Tailnet settings",
    ),
    ObservationSpec(
        USER_KIND,
        "tailscale",
        "Tailnet user",
        TailnetUserRecord,
        requires=(Tailscale.USERS_READ,),
        title=lambda record: str(record.get("display_name") or record.get("login_name") or ""),
        relation="Owner",
    ),
    ObservationSpec(
        OAUTH_CLIENT_KIND,
        "tailscale",
        "Tailscale OAuth client",
        OAuthClientRecord,
        title=lambda record: str(record.get("id", "")),
        relation="Client of",
    ),
)
