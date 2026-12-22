"""Where each machine appears on the tailnet.

Its devices, addresses and state, joined to the declared machine they belong
to.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

lazy from hq.domains.control_plane.observations.hq import ARRIVAL_KIND
lazy from hq.domains.control_plane.observations.tailscale import EXIT_ROUTES

from .tailnet import TAILNET_KIND, snapshots
lazy from .absence import NoneHeld
lazy from .arrivals import arrivals
lazy from .locate import container_hosts, host_of
lazy from .moments import moment, when
lazy from .reach import is_public, network_of


@dataclass(frozen=True, slots=True)
class Presence:
    """Whether a machine is up, said by the network rather than by a service.

    Every other thing HQ knows about a machine is really about something running
    on it, so a box that is switched off and a box whose credential expired look
    the same. This is the one reading that tells them apart, which is why it is
    kept separate from ``reachable`` rather than folded into it.
    """

    online: bool = False
    last_seen: str = ""
    key_expires: str = ""
    addresses: tuple[str, ...] = ()
    # The LAN and public endpoints the device's client reports, "host:port".
    endpoints: tuple[str, ...] = ()
    # What the tailnet calls it, which is rarely what HQ does. Worth showing on
    # the machine's own page: it is the name in the Tailscale console, in
    # MagicDNS, and in an ACL, so an operator moving between HQ and any of
    # those needs the join stated rather than inferred.
    tailnet_name: str = ""
    dns_name: str = ""
    os: str = ""
    # Offered and approved are two facts, and only their agreement means a
    # route works. A route is advertised by the machine and must then be
    # approved in the coordination server; until it is, the machine goes on
    # reporting that it offers the route and nothing can use it.
    # None, here and below, where Tailscale did not say.
    advertised_routes: tuple[str, ...] | None = None
    enabled_routes: tuple[str, ...] | None = None
    # Facts with no symptom until they matter. A device the tailnet has not
    # authorized reaches nothing; one carrying a lock error cannot be reached
    # by anything under tailnet lock; and a client left behind is how a fleet
    # acquires versions nobody chose.
    authorized: bool | None = None
    lock_error: str | None = None
    # Its tailnet lock public key, which signs for lock where the lock trusts it.
    lock_key: str | None = None
    update_available: bool | None = None
    client_version: str = ""
    # Whether its client is set to update itself.
    auto_update: bool | None = None
    # Tailscale SSH turns a device into something the policy can hand shells
    # out on. Shields-up means it accepts no inbound connection at all, which
    # from outside looks exactly like being broken. An external device belongs
    # to another tailnet and was shared into this one.
    ssh_enabled: bool | None = None
    blocks_incoming: bool | None = None
    external: bool | None = None
    # The peering itself, as the machine HQ runs on reports it. This reading is
    # taken from HQ's own daemon, so every device in it is a peer of HQ by
    # construction. A key that has completed a
    # handshake, over a path that was negotiated, carrying counted bytes, is
    # the difference between a machine HQ has been told about and one it is
    # actually talking to.
    public_key: str = ""
    direct_endpoint: str = ""
    relay: str = ""
    last_handshake: str = ""
    # Whether this device is the one taking the reading. The peering fields
    # above are observer-relative; the observer's own row is not a peering.
    observer: bool = False
    active: bool = False
    rx_bytes: int = 0
    tx_bytes: int = 0
    tags: tuple[str, ...] | None = None
    # When this device last reached HQ, and how: ``arrivals.Arrival``.
    reached_hq: Any = None
    observed_at: Any = None
    # Who took the reading: the controller, and the connection when the
    # record names one.
    controller_id: str = ""
    connection_ref: str = ""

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
        if self.observer:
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


def _instant(stamp: object) -> str:
    """A reading's timestamp, or "" when it names no moment (Go's zero time
    reads as year 1, which a connected device reports)."""

    text = str(stamp or "")
    return text if moment(text) is not None else ""


def _texts(values: Iterable[object] | None) -> tuple[str, ...] | None:
    return None if values is None else tuple(str(value) for value in values)


def tailnet_presence() -> dict[str, Presence]:
    """Presence by machine name, as the tailnet last reported it."""

    found: dict[str, Presence] = {}
    # The same read the policy uses. Three kinds in one table, asked once.
    read = snapshots()
    arrived = arrivals(read[ARRIVAL_KIND])
    for snapshot in read[TAILNET_KIND]:
        for record in snapshot.records:
            name = str(record.get("name", ""))
            if not name:
                continue
            found[name] = Presence(
                online=bool(record.get("online")),
                last_seen=_instant(record.get("last_seen")),
                key_expires=_instant(record.get("key_expires")),
                addresses=tuple(str(a) for a in record.get("addresses") or ()),
                endpoints=tuple(str(e) for e in record.get("endpoints") or ()),
                tailnet_name=name,
                dns_name=str(record.get("dns_name", "")),
                os=str(record.get("os", "")),
                advertised_routes=_texts(record.get("advertised_routes")),
                enabled_routes=_texts(record.get("enabled_routes")),
                authorized=record.get("authorized"),
                lock_error=record.get("lock_error"),
                lock_key=record.get("lock_key"),
                update_available=record.get("update_available"),
                client_version=str(record.get("client_version", "")),
                auto_update=record.get("auto_update"),
                ssh_enabled=record.get("ssh_enabled"),
                blocks_incoming=record.get("blocks_incoming"),
                external=record.get("external"),
                public_key=str(record.get("public_key", "")),
                direct_endpoint=str(record.get("direct_endpoint", "")),
                relay=str(record.get("relay", "")),
                last_handshake=str(record.get("last_handshake", "")),
                observer=bool(record.get("self")),
                active=bool(record.get("active")),
                rx_bytes=int(record.get("rx_bytes") or 0),
                tx_bytes=int(record.get("tx_bytes") or 0),
                tags=_texts(record.get("tags")),
                reached_hq=arrived.get(name),
                observed_at=snapshot.observed_at,
                controller_id=str(snapshot.controller_id or ""),
                connection_ref=str(record.get("connection_ref", "") or ""),
            )
    return found


def observed_addresses() -> dict[str, str]:
    """Every address HQ sees for itself, and what saw it.

    Read from the two sweeps that report where a machine answers: the tailnet
    names every address it hands out, and a container sweep names the host it
    found containers on. Neither is a machine declaration, which is the point,
    these are the addresses nobody needs to type.
    """

    found: dict[str, str] = {}
    for presence in tailnet_presence().values():
        for address in presence.addresses:
            if address:
                found.setdefault(address, "seen on the tailnet")

    for address in container_hosts().values():
        if address:
            found.setdefault(address, "seen when containers were read")
    return found
