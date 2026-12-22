"""What a Caddy edge's running configuration is read as."""

from .contract import ObservationRecord, Stamp


class LoadedCertificate(ObservationRecord):
    """A certificate the edge loads from a file: its public facts alone."""

    name: str = ""
    provider: str = ""
    expires_on: Stamp = None
    domains: tuple[str, ...] = ()


class CaddyRouteRecord(ObservationRecord):
    """One hostname an edge answers for."""

    connection_ref: str
    domain: str
    # The one address the route forwards to, a placeholder kept as Caddy holds
    # it; empty when Caddy answers itself or balances several.
    upstream: str = ""
    # Whether that is the host each request names.
    to_requested_host: bool = False
    # What it is served with, or why that could not be read.
    certificate: LoadedCertificate | None = None
    certificate_unread: str = ""
