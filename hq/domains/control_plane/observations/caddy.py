"""What a Caddy edge's running configuration is read as."""

import re
from typing import Any

from .contract import ObservationRecord, Stamp
from .join_keys import Hostname, Upstream

# A Caddy placeholder: text Caddy replaces while it handles each request.
_PLACEHOLDER = re.compile(r"\{[^{}\s]+\}")


def decided_per_request(upstream: Any) -> bool:
    """Whether an upstream is a placeholder Caddy fills in for each request.

    Such an upstream names no machine, container or port of its own, so it is
    never an address to resolve or locate.
    """

    return bool(_PLACEHOLDER.search(str(upstream or "")))


class LoadedCertificate(ObservationRecord):
    """A certificate the edge loads from a file: its public facts alone."""

    name: str = ""
    provider: str = ""
    expires_on: Stamp = None
    domains: tuple[str, ...] = ()


class CaddyRouteRecord(ObservationRecord):
    """One hostname an edge answers for."""

    connection_ref: str
    domain: Hostname
    # The one address the route forwards to, a placeholder kept as Caddy holds
    # it; empty when Caddy answers itself or balances several.
    upstream: str = ""
    # Whether that is the host each request names.
    to_requested_host: bool = False
    # What it is served with, or why that could not be read.
    certificate: LoadedCertificate | None = None
    certificate_unread: str = ""

    @property
    def forwards_to(self) -> Upstream:
        """The fixed address it forwards to: a placeholder names none."""

        return "" if decided_per_request(self.upstream) else self.upstream
