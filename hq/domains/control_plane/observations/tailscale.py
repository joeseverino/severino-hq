"""Readings from the tailnet credential."""

from typing import Any

from hq.platform.application.labels import dotted
lazy from hq.platform.application.absence import NoneHeld
lazy from hq.platform.application.moments import moment, when
lazy from hq.platform.application.reach import is_public, network_of
lazy from hq.platform.core.network import host_of

from ..permissions import Tailscale
from .contract import Instant, ObservationRecord, ObservationSpec, ReadingPart, Stamp
from .join_keys import Address, DeviceId, PublicKey

# The routes that make a device an exit node: everything, in both families.
EXIT_ROUTES = frozenset({"0.0.0.0/0", "::/0"})


def _dns_title(record: TailnetDnsRecord) -> str:
    """The resolvers and what the tailnet does with them."""

    parts = [", ".join(record.nameservers) or "No global resolvers"]
    if record.magic_dns:
        parts.append("MagicDNS on")
    if record.override_local_dns:
        parts.append("overrides local DNS")
    return str(dotted(*parts))


class TailnetDnsRecord(ObservationRecord):
    record: str
    # Global resolvers, by address.
    nameservers: tuple[Address, ...] = ()
    # Whether the global resolvers replace each device's own.
    override_local_dns: bool = False
    magic_dns: bool = False
    search_paths: tuple[str, ...] = ()
    # Domain to the resolvers that answer for it.
    split_dns: dict[str, tuple[Address, ...]] = {}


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

    # What its operating system calls itself, which several may share.
    name: str
    # Tailscale's stable id, which outlives a re-authentication that rotates the key.
    node_id: DeviceId = ""
    public_key: str = ""
    dns_name: str = ""
    os: str = ""
    addresses: tuple[Address, ...] = ()
    # Said by the network rather than by a service, so a box that is switched
    # off reads apart from one whose credential expired.
    online: bool = False
    last_seen: Instant = ""
    # Empty when it never expires.
    key_expires: Instant = ""
    # The peering, as the daemon of the machine that reads it (self) holds it.
    # Every device listed is one it could talk to; a completed handshake, over
    # a path that was negotiated, is one it has.
    self: bool = False
    active: bool = False
    exit_node_in_use: bool = False
    direct_endpoint: str = ""
    # The LAN and public endpoints its client reports, "host:port".
    endpoints: tuple[str, ...] = ()
    relay: str = ""
    last_handshake: Instant = ""
    rx_bytes: int = 0
    tx_bytes: int = 0
    reach: tuple[TailnetReach, ...] | None = None
    user: str | None = None
    tags: tuple[str, ...] | None = None
    # Offered and approved are two facts, and only their agreement means a
    # route works: until the tailnet approves it, the machine goes on
    # reporting that it offers the route and nothing can use it.
    advertised_routes: tuple[str, ...] | None = None
    enabled_routes: tuple[str, ...] | None = None
    # What only the API says of a device. One the tailnet has not authorized
    # reaches nothing, and one carrying a lock error is ignored by every other
    # device under tailnet lock.
    authorized: bool | None = None
    lock_error: str | None = None
    # Its tailnet lock public key, which signs for lock where the lock trusts it.
    lock_key: PublicKey | None = None
    update_available: bool | None = None
    client_version: str | None = None
    # The posture attribute node:tsAutoUpdate.
    auto_update: bool | None = None
    # Tailscale SSH makes a device one the policy can hand shells out on.
    # Shields-up accepts no inbound connection at all, which from outside
    # looks exactly like being broken. An external device belongs to another
    # tailnet and was shared into this one.
    ssh_enabled: bool | None = None
    blocks_incoming: bool | None = None
    external: bool | None = None
    key_expiry_disabled: bool | None = None

    @property
    def key(self) -> str:
        """What tells it apart from every other device: Tailscale's id, else
        its name where a reading carries no id."""

        return self.node_id or self.name

    @property
    def label(self) -> str:
        """The name worth showing a person for this device.

        A phone reporting "localhost" is the hostname it was given. The
        MagicDNS label is the tailnet's own name for the node and unique
        within it, so it wins wherever the two disagree.
        """

        return self.dns_name.partition(".")[0] or self.name

    @property
    def observer(self) -> bool:
        """Whether its daemon took the reading. The peering is relative to it,
        so its own row is no peering."""

        return self.self

    def reaching(self, port: int) -> TailnetReach | None:
        """Who the policy lets reach ``port`` on it, or None where that was not asked."""

        return next((found for found in self.reach or () if found.port == port), None)

    @property
    def personal(self) -> bool:
        """A user's own device, whose being offline is not a fault.

        Tailscale's own line between a server and a person's device: a tagged
        node belongs to the tailnet and is infrastructure; an untagged one
        belongs to a user, and a laptop asleep or a phone away is normal. One
        whose tags went unread is not known to be a person's.
        """

        return self.tags == ()

    @property
    def peered(self) -> bool:
        """Whether HQ and this machine have actually completed a handshake.

        Not whether the tailnet lists it: this reading comes from the daemon on
        HQ's machine, so any device here is in its network map, a machine HQ
        *could* talk to. A handshake is one it has.
        """

        # The observer's ``relay`` is the DERP region it homes to, not a path
        # to anywhere.
        if self.self:
            return False
        # Tailscale dates a peer it has never spoken to ``0001-01-01``, so the
        # timestamp is parsed rather than tested for emptiness.
        return bool(self.public_key and moment(self.last_handshake))

    @property
    def handshake(self) -> str:
        """When the two keys last completed a handshake, phrased as HQ phrases
        every other elapsed time."""

        found = moment(self.last_handshake)
        return when(found) if found else NoneHeld("handshakes").words

    @property
    def peer_path(self) -> str:
        """How the two are reaching each other, in the terms WireGuard uses.

        A direct path means the two daemons found a route through both NATs and
        traffic goes machine to machine. A relayed one means they could not, and
        Tailscale's DERP servers are carrying the encrypted packets: still
        end-to-end encrypted, still slower, and worth knowing which.
        """

        if not self.peered:
            return ""
        if self.direct_endpoint:
            return "direct"
        return "relayed" if self.relay else "negotiating"

    @property
    def offers_exit_node(self) -> bool | None:
        """Whether it advertises both default routes, Tailscale's own test
        for an exit node."""

        return None if self.advertised_routes is None else set(self.advertised_routes) >= EXIT_ROUTES

    @property
    def exit_node_approved(self) -> bool:
        """Whether the tailnet hands both default routes out: an exit node
        other devices can use, which is the machine's exit node role."""

        return set(self.enabled_routes or ()) >= EXIT_ROUTES

    @property
    def unapproved_routes(self) -> tuple[str, ...]:
        """Routes this machine offers that the tailnet has not approved.

        The silent failure this reading exists for. `tailscale up
        --advertise-routes` succeeds, the machine reports the route forever,
        and every other device simply never receives it, so a subnet route or
        an exit node can be declared, believed, and dead, with nothing in the
        estate disagreeing.
        """

        return tuple(route for route in self.advertised_routes or () if route not in (self.enabled_routes or ()))

    @property
    def tailnet_address(self) -> str:
        """The device's tailnet IPv4, the address everything on the tailnet uses."""

        return next((a for a in self.addresses if ":" not in a and network_of(a) == "tailnet"), "")

    @property
    def public_addresses(self) -> tuple[str, ...]:
        """The endpoints' public addresses: not private, tailnet or documentation."""

        return tuple(
            dict.fromkeys(host for host in (host_of(endpoint) for endpoint in self.endpoints) if is_public(host))
        )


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


OBSERVATIONS = (
    ObservationSpec(
        "tailscale.dns",
        "tailscale",
        "Tailnet DNS",
        TailnetDnsRecord,
        requires=(Tailscale.DNS_READ,),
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
        title=lambda record: str(record.display_name or record.login_name or ""),
        relation="Owner",
    ),
    ObservationSpec(
        OAUTH_CLIENT_KIND,
        "tailscale",
        "Tailscale OAuth client",
        OAuthClientRecord,
        # Every scope may read the key in use.
        asks_no_scope=True,
        title=lambda record: record.id,
        relation="Client of",
    ),
)
