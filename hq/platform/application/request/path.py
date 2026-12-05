"""How this request reached HQ: HQ's own path, each hop joined to the request.

Each hop the readings walk is proven, contradicted or not shown by what the
request itself shows (docs/Derived-Facts.md#request-paths), so the path is
this request's evidence rather than the estate's claim. ``request_path`` is
the one projection the connection page, the API and MCP read.
"""

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from django.utils.text import capfirst, get_text_list

from hq.domains.control_plane.names import is_hostname, normalized_hostname
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND
from hq.domains.control_plane.providers import PROVIDERS, operator_label
from hq.platform.application.labels import dotted
from hq.platform.core.network import IGNORED, JUDGED, PROXY, split_host_port

from ..entity_links import entity_link
from ..path_model import Evidence, Hop, HopCheck, HopSource, Route, ServicePath, last_machine
from ..paths import hq_path, why_unread
from ..reach import NETWORKS, network_of
from ..standards import Check, CheckResult, Reading, Standing
from ..tone import Phrase, Tone
from ..ui import ended
from .addresses import Address, addresses_of, addresses_of_hq
from .channel import UNTRUSTED_FORWARDER, Forwarding
from .connection import Connection, connection
from .headers import HEADERS_READ, RESPONSE_CHECKS, Header, ResponseCheck, headers_of, redacted
from .standard import ADDRESS_HOST, PROXY_HEADERS, owned_by
lazy from .. import machines
lazy from ..connections.security import estate_readings
lazy from ..dashboard import finding_rows
lazy from ..derived_reads import serialize_hop
lazy from ..facts import Subject, readings
lazy from ..findings.model import Finding
lazy from ..findings.steps import Do
lazy from ..hq_self import own_addresses, served_at, served_port, site_label
lazy from ..locate import index_of
lazy from ..moments import when
lazy from ..projection import iso, page_of

# How each role in the forwarded chain was decided.
_CHAIN_DETAIL = {
    PROXY: "A trusted proxy. HQ takes your address from it.",
    JUDGED: "Your address, as HQ sees it.",
    IGNORED: "Ignored: anyone can write this part of the header.",
}


# ----- The forwarded chain ----------------------------------------------------


def address_chain(forwarding: Forwarding) -> tuple[Evidence, ...]:
    """How HQ arrived at the address it judges this request by, hop by hop.

    Behind a proxy every request arrives from the proxy, and the caller's
    address is in a header anyone can write, so which hop HQ believes decides
    whether the network gate means anything. Read left to right, the order the
    hops occurred in, each in the part ``forwarding`` decided for it.
    """

    if not forwarding.trusted:
        detail = UNTRUSTED_FORWARDER if forwarding.forwarded else "Your address, as HQ sees it."
        return (_address(forwarding.peer, JUDGED, detail),)
    found = [_address(value, role, _CHAIN_DETAIL[role]) for value, role in forwarding.hops]
    if forwarding.opaque:
        # The first hop is the one the forwarded-header middleware takes then.
        found[0] = _address(
            forwarding.client,
            JUDGED,
            "Every hop is a trusted proxy, so HQ uses the first one's address.",
        )
    return tuple(found)


def _address(value: str, role: str, detail: str) -> Evidence:
    return Evidence("Address", value, detail, role)


# ----- The caller -------------------------------------------------------------


def caller_hop(found: Connection) -> Hop:
    """The device that made the request, as the tailnet reading names it."""

    device = found.caller_device
    name = found.machine_name or _catalogd(device.addresses if device is not None else ())
    link = entity_link("machine", name) if name else None
    if device is None:
        return Hop(
            "device",
            "Device",
            found.machine_name,
            link,
            detail=found.peer_address,
            unread=_device_gap(found),
        )
    presence = found.presence
    source = HopSource(
        TAILNET_KIND,
        presence.connection_ref if presence is not None else "",
        device.observed_at,
    )
    # Named as the machine catalog names it, so one computer reads as one name.
    return Hop("device", "Device", name or device.label, link, detail=_whose(found), source=source)


def _catalogd(addresses) -> str:
    """The machine the catalog knows at these addresses.

    The catalog, not only declarations: the path's machine hop is named from
    it, so a caller on an undeclared machine (a laptop running HQ) is the same
    computer in both places.
    """

    wanted = set(addresses)
    return next((machine.name for machine in machines.machines_once() if wanted & set(machine.addresses)), "")


def _proxy_hop(found: Connection) -> Hop | None:
    """The proxy the request itself proves it passed, when the walked path names none.

    A name nobody has declared a proxy for can still be reached through one;
    the forwarded request from a trusted peer is the evidence, and without the
    hop the request would appear to go straight from the caller to HQ.
    """

    if not found.forwarder_name:
        return None
    return Hop("ingress", "Proxy", found.forwarder_name, entity_link("machine", found.forwarder_name))


def _whose(found: Connection) -> str:
    device = found.caller_device
    # An agent's approved device is linked to its person, never the reader's own.
    if found.identity.corroborated and not found.identity.agent and not found.untrusted_forwarding:
        owner = "yours"
    else:
        owner = owned_by(device)
    return dotted(device.os, owner)


def _device_gap(found: Connection) -> str:
    label = HopSource(TAILNET_KIND).label
    if found.untrusted_forwarding:
        return f"not read: {label}, because an untrusted proxy forwarded this request"
    if found.channel.id != "tailnet":
        return ""
    return why_unread(TAILNET_KIND) or (f"not read: {label}, because no device there holds {found.address}")


# ----- Joining the request to the walked path ----------------------------------


def joined(walked: ServicePath | None, request, found: Connection) -> ServicePath:
    """``walked`` from the caller's device, each hop joined to ``request``."""

    host = split_host_port(request.get_host())[0]
    primary = walked.primary if walked is not None else None
    hops = primary.hops if primary is not None else (_hq_only(host),)
    if not any(hop.step == "ingress" for hop in hops):
        proxy = _proxy_hop(found)
        hops = (proxy, *hops) if proxy is not None else hops
    context = _Context(request, found, host, hops)
    walk = (caller_hop(found), *hops)
    # Each check on the first hop of its step, or on HQ's, where every path ends.
    steps = [hop.step for hop in walk]
    placed: dict[int, list[CheckResult]] = {}
    for result in found.checks.results:
        placed.setdefault(steps.index(result.check.hop) if result.check.hop in steps else len(walk) - 1, []).append(
            result
        )
    route = Route(
        primary.via if primary is not None else "HQ",
        tuple(_joined_hop(hop, context, tuple(placed.get(index, ()))) for index, hop in enumerate(walk)),
        port=primary.port if primary is not None else None,
    )
    if walked is None:
        return ServicePath(normalized_hostname(host) if is_hostname(host) else host, (route,))
    return ServicePath(walked.hostname, (route, *walked.routes[1:]), walked.unread, walked.observed)


def _hq_only(host: str) -> Hop:
    return Hop("hq", "HQ", site_label() or host)


@dataclass(frozen=True, slots=True)
class _Context:
    request: Any
    found: Connection
    host: str
    hops: tuple[Hop, ...]

    @property
    def answered_on(self) -> str:
        """The machine holding the address HQ answered this request on, or one
        its host routes from; "" when none HQ knows does."""

        index = index_of(declared=self.found.declared)
        return next(
            (name for address in own_addresses(served_at(self.request)) if (name := index.at(address))),
            "",
        )

    @property
    def last_machine(self) -> str:
        return last_machine(self.hops)

    def header(self, name: str) -> str:
        return str(self.request.META.get(f"HTTP_{name.upper().replace('-', '_')}", "") or "").strip()


def _joined_hop(hop: Hop, context: _Context, checks: tuple[CheckResult, ...]) -> Hop:
    """``hop`` with what the request showed there, and ``checks``, the request
    standard's checks decided at it."""

    hop = replace(hop, checks=checks) if checks else hop
    judge = _JUDGES.get(hop.step)
    if judge is None:
        return hop
    evidence, check = judge(hop, context)
    if isinstance(check, CheckResult):
        # A check of the hop's own, drawn and counted with the standard's there.
        return replace(hop, evidence=evidence, checks=(check, *hop.checks))
    return replace(_with_leg(hop, context.found), evidence=evidence, check=check)


def _with_leg(hop: Hop, found: Connection) -> Hop:
    """The tailnet hop as the caller's presence reads it: direct or relayed,
    and when the two keys last shook hands."""

    presence = found.presence
    if hop.step != "network" or presence is None or network_of(hop.detail) != "tailnet":
        return hop
    # The request this hop is judged by arrived, whatever the last reading of
    # the link said: an idle link is not "no path" to the one using it.
    return replace(
        hop,
        name=found.leg_label,
        detail=dotted(hop.detail, f"handshake {found.handshake}"),
        source=HopSource(TAILNET_KIND, presence.connection_ref, presence.observed_at),
    )


# ----- Each hop against the request --------------------------------------------


def _device(_hop: Hop, context: _Context):
    found = context.found
    chain = address_chain(found.facts.forwarding)
    evidence = tuple(item for item in chain if item.role != PROXY)
    return evidence, _device_check(found)


def _device_check(found: Connection) -> HopCheck:
    channel = found.channel.id
    if found.untrusted_forwarding:
        return HopCheck(
            Standing.UNMET,
            f"{found.address} forwarded this request and is not a trusted proxy.",
            Do("If it is your proxy, add it to HQ's trusted proxies.", label="Add it to the trusted proxies"),
        )
    if channel == "opaque":
        return HopCheck(
            Standing.UNMET,
            "Every hop is a trusted proxy, so HQ has no address for you.",
            Do(
                "Have the proxy pass the client's address in X-Forwarded-For.", label="Have the proxy pass your address"
            ),
        )
    if channel == "tailnet":
        return _tailnet_device_check(found)
    if channel in {"network", "loopback"}:
        if found.machine_name:
            return HopCheck(
                Standing.MET,
                f"HQ knows {found.machine_name} at {found.address}, the address this request came from.",
            )
        return HopCheck(
            Standing.UNAVAILABLE,
            f"No reading names the device at {ended(found.address)}",
        )
    return HopCheck(
        Standing.UNMET,
        f"{found.address} is in none of the ranges HQ accepts.",
        Do(
            "Turn on the trusted-network check in HQ's settings so HQ refuses other networks.",
            label="Turn on the trusted-network check",
        ),
    )


def _tailnet_device_check(found: Connection) -> HopCheck:
    device = found.caller_device
    if device is not None:
        return HopCheck(
            Standing.MET,
            f"The tailnet lists {device.label} at {found.address}, the address this request came from.",
        )
    gap = why_unread(TAILNET_KIND)
    if gap:
        return HopCheck(Standing.UNAVAILABLE, ended(capfirst(gap)))
    # A device that joined or moved since an old reading is missing from it:
    # that is the reading's age, not a disagreement, until a current one says so.
    if not found.tailnet_current:
        return HopCheck(
            Standing.UNAVAILABLE,
            f"The last tailnet read has no device at {ended(found.address)}",
        )
    return HopCheck(
        Standing.UNMET,
        f"No tailnet device holds {ended(found.address)}",
        Do("Refresh the tailnet. A device shared in from another tailnet never appears.", label="Refresh the tailnet"),
    )


def _dns(hop: Hop, context: _Context):
    evidence = (Evidence("Host", context.host, "The name this request asked for."),)
    if not is_hostname(context.host):
        return evidence, HopCheck(Standing.UNAVAILABLE, ADDRESS_HOST)
    return evidence, HopCheck(
        Standing.MET,
        f"This request asked for {normalized_hostname(context.host)}, which resolves to "
        f"{ended(hop.name or 'an address')}",
    )


def _network(hop: Hop, context: _Context):
    found = context.found
    # A caller off every private range arrived from the internet.
    arrived = {"elsewhere": "public"}.get(found.channel.id, found.channel.id)
    expected = network_of(hop.detail)
    here = NETWORKS.get(expected, expected).lower()
    evidence = (Evidence("Arrived from", found.address, found.channel.label),)
    if arrived not in NETWORKS:
        return evidence, HopCheck(Standing.UNAVAILABLE, "HQ has no address for you.")
    if arrived == expected:
        return evidence, HopCheck(
            Standing.MET,
            f"The name points to the {here}, and this request came from {ended(found.address)}",
        )
    came = NETWORKS[arrived].lower()
    return evidence, HopCheck(
        Standing.UNMET,
        ended(
            f"The name points to {hop.detail} on the {here}, but this request came from {found.address} on the {came}"
        ),
        Do(
            ended(f"Check which DNS server the device uses for {context.host}, and that the device is on the {here}"),
            label="Check the device's DNS server",
        ),
    )


def _machine(hop: Hop, context: _Context):
    own = context.answered_on
    if hop.unread:
        return (), HopCheck(Standing.UNAVAILABLE, ended(capfirst(hop.unread)))

    served = ", ".join(served_at(context.request))
    port = served_port(context.request)
    evidence = (
        (Evidence("Answered at", f"{served}:{port}" if port else served, "The address this request reached HQ on."),)
        if served
        else ()
    )
    if own and hop.name == own:
        return evidence, HopCheck(Standing.MET, ended(f"HQ answered this request on {own}"))
    if own and hop.name == context.last_machine:
        return evidence, HopCheck(
            Standing.UNMET,
            ended(f"HQ's records put it behind {hop.name}, but HQ answered this request on {own}"),
            Do(
                "Correct the proxy host's forward address, or the machine HQ is recorded on.",
                label="Correct the forward address",
            ),
        )
    if own:
        return evidence, HopCheck(
            Standing.UNAVAILABLE, "A request does not show which machines it passed before reaching HQ's."
        )
    return evidence, HopCheck(
        Standing.UNAVAILABLE,
        "No known machine holds the address HQ answered on.",
    )


def _ingress(hop: Hop, context: _Context):
    forwarding = context.found.facts.forwarding
    peer = forwarding.peer
    chain = tuple(item for item in address_chain(forwarding) if item.role == PROXY)
    evidence = chain + _forwarding_headers(hop, context)
    if hop.unread:
        return evidence, HopCheck(Standing.UNAVAILABLE, ended(capfirst(hop.unread)))
    proxy = _proxy_name(hop)
    if not forwarding.forwarded:
        return evidence, HopCheck(
            Standing.UNMET,
            ended(f"{proxy} is in front of {context.host}, but this request reached HQ straight from {peer}"),
            Do("Bind HQ to an address only the proxy can reach.", label="Bind HQ to a private address"),
        )
    if not forwarding.trusted:
        return evidence, HopCheck(
            Standing.UNMET,
            f"{peer} forwarded this request but is not on HQ's list of trusted proxies.",
            Do(
                f"If {peer} is {proxy}, add it to the trusted proxies in HQ's settings.",
                label="Add it to the trusted proxies",
            ),
        )
    return evidence, _forwarder_check(hop, context, peer, proxy)


def _forwarder_check(hop: Hop, context: _Context, peer: str, proxy: str) -> HopCheck:
    headers = _declared_headers(hop)
    if not headers:
        return HopCheck(Standing.MET, f"A trusted proxy at {peer} forwarded this request.")
    agrees = next((result for result in context.found.checks.results if result.check is PROXY_HEADERS), None)
    if agrees is None or agrees.state == Standing.UNAVAILABLE:
        return HopCheck(
            Standing.UNAVAILABLE,
            f"A trusted proxy at {peer} forwarded this request without {proxy}'s {' and '.join(headers)} headers.",
        )
    if not agrees.met:
        return HopCheck(
            Standing.UNMET,
            f"{proxy}'s own headers differ from the address HQ used.",
            Do("Check the proxy host's forwarding settings.", label="Check the forwarding settings"),
        )
    return HopCheck(
        Standing.MET,
        f"{peer} forwarded this request with {proxy}'s own headers, and they match the address HQ used.",
    )


def _proxy_name(hop: Hop) -> str:
    return operator_label(hop.source.kind if hop.source is not None else "") or hop.label


def _declared_headers(hop: Hop) -> tuple[str, ...]:
    kind = hop.source.kind if hop.source is not None else ""
    spec = PROVIDERS.get(kind)
    return tuple(spec.forwarding_headers) if spec is not None else ()


def _forwarding_headers(hop: Hop, context: _Context) -> tuple[Evidence, ...]:
    return tuple(
        Evidence(name, value, ended(f"Set by {_proxy_name(hop)}"))
        for name in _declared_headers(hop)
        if (value := context.header(name))
    )


def _edge(_hop: Hop, context: _Context):
    headers = _access_headers(context.host)
    if not headers:
        return (), HopCheck(Standing.UNAVAILABLE, "The edge adds no header HQ reads.")
    present = [name for name in headers if context.header(name)]
    evidence = tuple(Evidence(name, redacted(context.header(name)), "Never shown.") for name in present)
    if not present:
        return evidence, HopCheck(
            Standing.UNMET,
            f"Access protects {context.host}, and this request has no Access header.",
            Do(
                "Check that the name is proxied through the edge and that HQ cannot be reached around it.",
                label="Check the name is proxied",
            ),
        )
    return evidence, HopCheck(
        Standing.UNAVAILABLE,
        "The Access header arrived. HQ does not check its signature.",
    )


def _access_headers(host: str) -> tuple[str, ...]:
    if not is_hostname(host):
        return ()
    about = readings().about(Subject.of(hostnames=(normalized_hostname(host),)))
    return tuple(dict.fromkeys(joined.spec.request_header for joined in about if joined.spec.request_header))


_CONTAINER_ID = re.compile(r"/containers/([0-9a-f]{64})/")


def own_container_id() -> str:
    """This process's container, as Docker's short ID, or "" outside one.

    Read from the mounts rather than the hostname: Docker bind-mounts
    ``/etc/hostname`` from ``/var/lib/docker/containers/<id>/``, and that holds
    on the host network too, where the hostname is the machine's.
    """

    try:
        with Path("/proc/self/mountinfo").open(encoding="utf-8") as mounts:
            found = _CONTAINER_ID.search(mounts.read())
    except OSError:
        return ""
    return found.group(1)[:12] if found else ""


def _answered(hop: Hop) -> Reading:
    """Whether HQ answered from the container its path reaches, by the one
    thing a process knows about its own: the container Docker started it in."""

    known = tuple(
        dict.fromkeys(
            running.id
            # The container's name, not the hop's label ("Container"), which
            # matches nothing.
            for machine in machines.machines_once()
            for running in machine.containers
            if running.name == hop.name and running.id
        )
    )
    if not known:
        return Reading.unavailable("No container ID to compare with")
    here = own_container_id()
    if not here:
        return Reading.unavailable("HQ is not running in a container it can name")
    # Where it read them, as the step's other lines say where they were read.
    read = hop.source.phrase if hop.source is not None else "The last container read"
    at = f", {when(hop.source.observed_at)}" if hop.source is not None and hop.source.observed_at else ""
    listed = ended(f"{read} lists {get_text_list(known, 'and')} as {hop.name}{at}")
    return (Reading.met if here in known else Reading.unavailable)(here, detail=listed)


ANSWERED = Check(
    "answered",
    "HQ answered from this container",
    _answered,
    "",
    None,
    unmet="HQ answered from another container",
    hop="container",
    boundary="Workload identity",
    mechanism="Docker's container ID",
    # Another ID than the reading's is the reading's age until a current one says so.
    breaks=(),
)


def _container(hop: Hop, _context: _Context):
    return (), CheckResult(ANSWERED, ANSWERED.test(hop))


def _hq(_hop: Hop, context: _Context):
    evidence = (
        Evidence("Host", context.host, HEADERS_READ["Host"]),
        Evidence(
            "Scheme",
            "https" if context.request.is_secure() else "http",
            "Whether this request arrived encrypted.",
        ),
    )
    return evidence, HopCheck(Standing.MET, ended(f"This request reached HQ at {context.host}"))


_JUDGES = {
    "device": _device,
    "dns": _dns,
    "network": _network,
    "machine": _machine,
    "ingress": _ingress,
    "edge": _edge,
    "container": _container,
    "hq": _hq,
}


# ----- The projection -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RequestPath:
    """Everything the connection page, the API and MCP say about one request."""

    connection: Connection
    path: ServicePath
    addresses: tuple[Address, ...]
    hq_addresses: tuple[Address, ...]
    headers: tuple[Header, ...]

    @property
    def route(self) -> Route:
        return self.path.routes[0]

    @property
    def hops(self) -> tuple[Hop, ...]:
        """The hops the page draws: each machine once, forwarding addresses as detail."""

        return self.route.line_hops

    @property
    def unread_headers(self) -> tuple[Header, ...]:
        """The headers HQ declined or ignored, declined first."""

        return tuple(header for header in self.headers if not header.used)

    @property
    def response_checks(self) -> tuple[ResponseCheck, ...]:
        """What the browser reads back from HQ's response to it."""

        return RESPONSE_CHECKS

    @property
    def chain(self) -> tuple[Evidence, ...]:
        """Every address in the forwarded chain, in the order it happened."""

        return tuple(item for hop in self.hops for item in hop.evidence if item.role)

    @property
    def findings(self) -> tuple[Hop, ...]:
        return tuple(hop for hop in self.hops if hop.check is not None and hop.check.contradicted)

    @property
    def finding_rows(self) -> tuple[dict[str, Any], ...]:
        """Each step this request contradicts, as the queue's row: the step, what
        disagrees, and the step that resolves it as what to do.

        A finding of this request alone, never an estate rule's: a rule reads
        the estate (``FindingEstate``), and a request is not part of it."""

        return finding_rows(
            "request-path",
            "Request path",
            (
                Finding(
                    rule="request-path",
                    subject="",
                    part=hop.step,
                    severity=Tone.ATTENTION,
                    claim=hop.label,
                    gist=hop.check.detail,
                    fixes=(hop.check.step,) if hop.check.step else (),
                )
                for hop in self.findings
            ),
        )

    @property
    def confirmed(self) -> str:
        """How many of its checked steps this request confirms."""

        checked = [hop for hop in self.hops if hop.check is not None or hop.checks]
        proven = sum(hop.standing is Standing.MET for hop in checked)
        if checked and proven == len(checked):
            return f"All {len(checked)} steps confirmed by this request"
        return f"{proven} of {len(checked)} steps confirmed by this request"

    @property
    def disagreeing(self) -> Phrase:
        """The steps this request contradicts, counted in attention: "" where none."""

        return Phrase(f"{len(self.findings)} disagree", Tone.ATTENTION) if self.findings else Phrase("")

    @property
    def proof(self) -> str:
        return dotted(self.confirmed, self.disagreeing)


def request_path(request, principal=None) -> RequestPath:
    """How ``request`` reached HQ, read once per projection, for ``principal`` when a token made it."""

    edge, firewall = estate_readings(request.get_host())
    found = connection(request, edge=edge, firewall=firewall, principal=principal)
    path = hq_path(request, found=found) or joined(None, request, found)
    return RequestPath(
        connection=found,
        path=path,
        addresses=addresses_of(found),
        hq_addresses=addresses_of_hq(found),
        headers=headers_of(request),
    )


def serialize_request_path(found: RequestPath) -> dict[str, Any]:
    """The request path as every adapter returns it: its hops as the items."""

    connection = found.connection
    return {
        **page_of(found.hops, each=serialize_hop),
        "hostname": found.path.hostname,
        "proof": found.proof,
        "findings": [
            {
                "step": hop.step,
                "label": hop.label,
                "detail": hop.check.detail,
                "fix": hop.check.step.text if hop.check.step else "",
            }
            for hop in found.findings
        ],
        "unread": list(found.path.gaps),
        "connection": {
            "address": connection.address,
            "channel": connection.channel.id,
            "channel_label": connection.channel.label,
            "summary": connection.summary,
            "transport": connection.transport_path,
            "forwarded": connection.forwarded,
            "untrusted_forwarding": connection.untrusted_forwarding,
            "device": connection.peer_label,
            "path": connection.path_label,
            "carried_over": connection.peering.label if connection.peering else "",
            "handshake": connection.handshake,
            "measured_by": connection.measurement_label,
            "tailnet_observed_at": iso(connection.tailnet_observed_at),
            "identity_agrees": connection.identity.corroborated,
            "device_standing": connection.identity.device_standing,
        },
        "addresses": [_address_row(row) for row in found.addresses],
        "hq_addresses": [_address_row(row) for row in found.hq_addresses],
        "headers": [{"name": header.name, "value": header.value, "state": header.state} for header in found.headers],
    }


def _address_row(row: Address) -> dict[str, Any]:
    return {"value": row.value, "kind": row.kind, "label": row.label, "source": row.source}
