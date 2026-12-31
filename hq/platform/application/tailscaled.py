"""tailscaled's LocalAPI on its Unix socket: which device is at an address, asked per request.

The one live read of the tailnet, from the daemon's own netmap, so no polled
reading can go stale between them. Only an agent's admission asks
(docs/Security.md#agents).

HQ's unprivileged account may ask: ``whois`` needs only ``PermitRead``
(``ipn/localapi/localapi.go`` at tailscale v1.104.2), which the daemon grants
every caller on its Unix socket, and a change needs root or its operator
(``ipn/ipnserver/server.go``). The socket is world-writable where the kernel
names a peer (``safesocket/unixsocket.go``).
"""

import http.client
import json
import socket
from contextlib import closing
from typing import Any

from django.conf import settings

from hq.platform.application.url_query import with_query
from hq.platform.core import outbound_allowed

from .tailnet import Device

# The host the daemon's handler accepts for a request on its socket.
LOCAL_HOST = "local-tailscaled.sock"
# A call on a loopback socket to a daemon that is up answers in microseconds;
# one that takes longer is not answering.
TIMEOUT = 2.0
LIMIT = 1 << 20


class Unavailable(Exception):
    """tailscaled did not answer: no socket to connect to, a refusal, or an unreadable answer."""


def socket_path() -> str:
    """Where tailscaled's socket is, as the host said; "" where the deployment has no tailnet.

    The host's word, never the socket's presence: a daemon restarting on a
    tailnet host leaves no socket for a moment, and a call then waits
    (``Unavailable``) rather than running unplaced.
    """

    return str(settings.SEVERINO_TAILSCALED_SOCKET or "").strip()


def whois(address: str) -> Device | None:
    """The device at ``address`` as the daemon knows it now, or None when no peer is there.

    Raises ``Unavailable`` when the daemon did not answer the question.
    """

    try:
        status, body = get(with_query("/localapi/v0/whois", {"addr": address}))
    except (OSError, http.client.HTTPException) as exc:
        raise Unavailable(str(exc) or type(exc).__name__) from exc
    # The daemon's own word for an address it holds no node for (client/local, WhoIs).
    if status == http.HTTPStatus.NOT_FOUND:
        return None
    if status != http.HTTPStatus.OK:
        raise Unavailable(f"tailscaled answered {status}")
    try:
        answer = json.loads(body)
    except ValueError as exc:
        raise Unavailable("tailscaled's answer was not JSON") from exc
    if not isinstance(answer, dict) or not isinstance(answer.get("Node"), dict):
        raise Unavailable("tailscaled's answer named no node")
    return _device(address, answer)


def get(path: str) -> tuple[int, bytes]:
    """One GET of ``path`` on the daemon's socket: its status and body."""

    with closing(_Connection(socket_path())) as daemon, outbound_allowed.allowed("tailscaled"):
        daemon.request("GET", path)
        response = daemon.getresponse()
        return response.status, response.read(LIMIT)


class _Connection(http.client.HTTPConnection):
    """HTTP over the daemon's Unix socket, under the host name its handler accepts."""

    def __init__(self, path: str) -> None:
        super().__init__(LOCAL_HOST, timeout=TIMEOUT)
        self.socket_path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def _device(address: str, answer: dict[str, Any]) -> Device:
    """``apitype.WhoIsResponse`` as the device HQ places a call on."""

    node = answer["Node"]
    profile = answer.get("UserProfile") or {}
    tags = tuple(str(tag) for tag in node.get("Tags") or ())
    name = str(node.get("ComputedName") or "").strip() or str(node.get("Name") or "").strip(".").split(".", 1)[0]
    return Device(
        name=name,
        node_id=str(node.get("StableID") or ""),
        # A tagged device is nobody's; the profile then names Tailscale's placeholder login.
        user="" if tags else str(profile.get("LoginName") or ""),
        tags=tags,
        addresses=(address,),
        dns_name=str(node.get("Name") or "").rstrip("."),
        os=str((node.get("Hostinfo") or {}).get("OS") or ""),
        online=True,
    )
