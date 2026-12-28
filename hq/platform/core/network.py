"""Where a request came from, and whether that place may reach HQ at all.

HQ is meant to be reachable from a VPN or a private network its operator names,
never from the internet, and whether a deployment is so lives in its DNS,
firewall and router, which the application cannot see. So it states the rule
itself: those and its own machine are served, and anywhere else refused.
"""

import logging
from collections.abc import Iterable
from functools import cache
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponseForbidden
lazy from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from hq.platform.application.lists import split_list
lazy from hq.platform.application.reach import network_of

from .write_bounds import NOTHING, writes

logger = logging.getLogger("severino.network")


@cache
def _networks(cidrs: tuple[str, ...]) -> tuple:
    parsed = []
    for cidr in cidrs:
        try:
            parsed.append(ip_network(cidr.strip(), strict=False))
        except ValueError:
            # A typo in configuration must not widen the gate. Dropping the
            # entry makes the rule stricter than intended, which is the safe
            # direction to be wrong in, and saying so names the typo.
            logger.warning(
                "A configured network %r is no network, so it is left out.",
                cidr,
                extra={"event": "network.entry.unreadable"},
            )
            continue
    return tuple(parsed)


def split_host_port(value: str) -> tuple[str, str]:
    """An endpoint as its address and its port, either of which may be empty.

    Every reader of a value a proxy or daemon wrote (`10.0.0.4:53812`,
    `[::1]:8000`) splits it here: a split slightly different elsewhere is how a
    hop stops matching a trusted proxy while still looking correct.
    """

    candidate = str(value or "").strip()
    if not candidate:
        return "", ""
    if candidate.startswith("["):
        host, _, rest = candidate.partition("]")
        return host.lstrip("["), rest.lstrip(":")
    if candidate.count(":") == 1:
        # host:port for IPv4. A bare IPv6 address has more than one colon, so
        # this cannot truncate one.
        host, _, port = candidate.rpartition(":")
        return host, port
    return candidate, ""


def split_endpoint(value: Any) -> tuple[str, str]:
    """An endpoint as ``(host, port)``, whichever shape it arrived in.

    A URL, a ``host:port``, a bracketed IPv6 endpoint and a bare address all
    reach HQ as "where this is". Either half may be empty, and a missing port
    is load-bearing: it is how HQ tells a DNS record pointing elsewhere on the
    internet from an ingress forwarding inside the network.
    """

    text = str(value or "").strip()
    if not text:
        return "", ""
    if "://" in text:
        parsed = urlsplit(text)
        try:
            port = parsed.port
        except ValueError:
            # A malformed authority is not an endpoint. Reporting the host
            # without the port would be inventing half a fact.
            return "", ""
        return parsed.hostname or "", str(port) if port else ""
    return split_host_port(text)


def host_of(value: Any) -> str:
    """The address half of an endpoint, with any port and brackets removed."""

    return split_endpoint(value)[0]


def join_endpoint(host: str, port: str) -> str:
    """An address and a port, written the way something else can read back.

    IPv6 gets its brackets here or not at all: ``fd00::1:8000`` is a valid
    address in its own right, so an unbracketed join produces a string that
    parses cleanly and means something else entirely.
    """

    if not host:
        return ""
    if not port:
        return host
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def strict_host(value: str) -> str:
    """The host a Host header names, lowercased with no trailing dot; "" if malformed.

    For boundaries that fail closed: an unclosed bracket, text after one, or a
    port that is not a number rejects the whole value rather than guessing.
    """

    candidate = str(value or "").strip().lower()
    if candidate.startswith("["):
        closing = candidate.find("]")
        suffix = candidate[closing + 1 :] if closing != -1 else ""
        if closing == -1 or (suffix and not (suffix[:1] == ":" and suffix[1:].isdigit())):
            return ""
    host, port = split_host_port(candidate)
    if port and not port.isdigit():
        return ""
    if candidate.count(":") == 1 and not port:
        return ""
    return host.rstrip(".")


def is_address(text: str) -> bool:
    """Whether ``text`` is exactly an IP address: no port, no name."""

    try:
        ip_address(text)
    except ValueError:
        return False
    return True


def parse_ip(value: str):
    """An address object, or None if this is not one.

    Unparsable input returns None and is treated as untrusted everywhere it is
    used: a hop that fails to parse must never be mistaken for a trusted one.
    """

    host, _ = split_host_port(value)
    if not host:
        return None
    try:
        return ip_address(host)
    except ValueError:
        return None


def _holding(value, cidrs: tuple[str, ...]) -> str:
    """The first of ``cidrs`` that holds ``value``, or empty."""

    address = value if isinstance(value, IPv4Address | IPv6Address) else parse_ip(value)
    if address is None:
        return ""
    return next((str(network) for network in _networks(tuple(cidrs)) if address in network), "")


def within(value, cidrs: tuple[str, ...]) -> bool:
    return bool(_holding(value, cidrs))


def trusted_as_proxy_by(value) -> str:
    """The network of HQ's trusted proxies that holds ``value``, which is why
    HQ trusts it; empty for an address HQ does not trust."""

    return _holding(value, tuple(settings.SEVERINO_TRUSTED_PROXIES))


def _is_trusted_proxy(value) -> bool:
    return bool(trusted_as_proxy_by(value))


# The part a hop of the forwarded chain plays: a trusted proxy HQ takes the
# next address from, the address HQ judges the caller by, or one it ignores,
# since anyone can write the header past the first untrusted hop.
PROXY = "proxy"
JUDGED = "judged"
IGNORED = "ignored"


def forwarded_hops(request) -> tuple[tuple[str, str], ...]:
    """``(address, role)`` for each address that handled ``request``, in the
    order the hops occurred, the socket peer last.

    HQ's one reading of which proxies it trusts, decided as ForwardedCaller
    decides it, from the socket peer inward; the predicate stays private so
    nothing asks the question a second way.
    """

    peer = socket_peer(request)
    forwarded = split_list(str(request.META.get("HTTP_X_FORWARDED_FOR", "")))
    if not forwarded:
        return ((peer, JUDGED),)
    chain = [*forwarded, peer]
    roles: list[str] = []
    for address in reversed(chain):
        if roles and roles[-1] != PROXY:
            roles.append(IGNORED)
        else:
            roles.append(PROXY if _is_trusted_proxy(address) else JUDGED)
    return tuple(zip(chain, reversed(roles), strict=True))


def trusted_proxies() -> list[str]:
    """SEVERINO_TRUSTED_PROXIES as networks, in the form uvicorn's middleware reads.

    Parsed here, so an entry that is no network is dropped as everywhere else
    rather than kept by uvicorn as a literal: its `*` trusts every peer, and a
    name would be matched against the text of a forwarded hop.
    """

    return [str(network) for network in _networks(tuple(settings.SEVERINO_TRUSTED_PROXIES))]


# Where the address that opened the socket is kept, namespaced as the ASGI
# specification asks of a key it does not define. In a WSGI environ, as the
# test client builds one, the same key is in META; no request header can name
# it, since a header's key always starts with HTTP_.
SOCKET_PEER = "hq.socket_peer"


class ForwardedCaller:
    """The caller's address and scheme, from a proxy's forwarded headers, for every route (docs/Security.md).

    The peer is recorded first, for the pages that show how a request was
    forwarded, so the server runs with --no-proxy-headers.
    """

    def __init__(self, app):
        self.app = ProxyHeadersMiddleware(app, trusted_hosts=trusted_proxies())

    async def __call__(self, scope, receive, send):
        if scope["type"] != "lifespan":
            scope[SOCKET_PEER] = (scope.get("client") or ("",))[0]
        await self.app(scope, receive, send)


def client_ip(request) -> str:
    """The caller's address, as ForwardedCaller resolved it: the one HQ judges and records."""

    return str(request.META.get("REMOTE_ADDR", "") or "").strip()


def socket_peer(request) -> str:
    """The address that opened the socket to HQ, which a trusted proxy's forwarding replaced."""

    recorded = getattr(request, "scope", request.META).get(SOCKET_PEER)
    return str(recorded or request.META.get("REMOTE_ADDR", "") or "").strip()


def is_trusted_address(address: str) -> bool:
    return within(address, tuple(settings.SEVERINO_TRUSTED_NETWORKS))


def admits_any(ranges: Iterable[IPv4Network | IPv6Network]) -> bool:
    """Whether HQ's trusted networks let in any address of ``ranges``."""

    admitted = _networks(tuple(settings.SEVERINO_TRUSTED_NETWORKS))
    return any(network.overlaps(each) for each in ranges for network in admitted)


# What a refused device is told: what its person can hand to whoever runs HQ.
# One text for all, so it says no network let in, address or name of this
# HQ, and only to a private address, since a public one is an outsider's.
_REFUSED = """This server does not accept connections from this device's network.

To allow it, run this on the server:

    sudo hq-host install --network NETWORK

Replace NETWORK with this device's network, such as 10.0.0.0/24.
"""


def refusal(address: str) -> str:
    return _REFUSED if network_of(address) in {"network", "tailnet"} else "Forbidden."


def is_trusted_client(request) -> bool:
    return is_trusted_address(client_ip(request))


class TrustedNetworkASGI:
    """The same rule, for what is mounted beside Django rather than inside it.

    Starlette serves static assets above the Django stack, where the middleware
    never sees them, so a boundary has no exception to reason about; the
    predicate is shared, so the two cannot disagree about who is trusted.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and settings.SEVERINO_ENFORCE_TRUSTED_NETWORK
            and not is_trusted_address(caller := (scope.get("client") or ("",))[0])
        ):
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                }
            )
            await send({"type": "http.response.body", "body": refusal(caller).encode()})
            return
        await self.app(scope, receive, send)


@writes(NOTHING)
class TrustedNetworkMiddleware:
    """Refuse anything arriving from outside the trusted networks.

    First in the chain, so an address that may not talk to HQ reaches no login
    form, spends no query and leaves no audit row (``refusal``).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.SEVERINO_ENFORCE_TRUSTED_NETWORK and not is_trusted_client(request):
            return HttpResponseForbidden(refusal(client_ip(request)), content_type="text/plain; charset=utf-8")
        return self.get_response(request)
