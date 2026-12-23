"""Readings from the Nginx Proxy Manager login, beside its proxy hosts.

A certificate joins the names NPM serves with it, not every name it covers: a
wildcard NPM holds says nothing about a name another ingress answers. Key
material (a certificate's ``meta``) and access list passwords are never
named, so the schema drops them.
"""

from hq.platform.core.network import is_address

from ..certificate_authorities import npm_issuer
from ..names import normalized_hostname
from ..permissions import NginxProxyManager
from .cloudflare import redirect_target
from .contract import ObservationRecord, ObservationSpec, ReadingPart, Stamp
from .join_keys import Address, Hostname, Upstream

PROVIDER = "npm"

CERTIFICATE_KIND = "npm.certificate"
REDIRECT_KIND = "npm.redirect"
STREAM_KIND = "npm.stream"
ACCESS_LIST_KIND = "npm.access_list"
DEAD_HOST_KIND = "npm.dead_host"

# The lists that say what a certificate serves, each a part of the certificate
# reading, and the one that says which names an access list guards.
SERVING_PARTS = (
    ReadingPart("proxy_hosts", "Names served by proxy hosts", (NginxProxyManager.PROXY_HOSTS_VIEW,)),
    ReadingPart("redirection_hosts", "Names served by redirection hosts", (NginxProxyManager.REDIRECTION_HOSTS_VIEW,)),
    ReadingPart("dead_hosts", "Names served by 404 hosts", (NginxProxyManager.DEAD_HOSTS_VIEW,)),
    ReadingPart("streams", "Streams served", (NginxProxyManager.STREAMS_VIEW,)),
)
PROTECTED_HOSTS_PART = ReadingPart("proxy_hosts", "Proxy hosts behind it", (NginxProxyManager.PROXY_HOSTS_VIEW,))


class CertificateRecord(ObservationRecord):
    connection_ref: str = ""
    id: int
    name: str = ""
    # "letsencrypt" or "other", as NPM reports it.
    provider: str = ""
    domains: tuple[str, ...] = ()
    expires_on: Stamp = None
    # The names NPM answers with this certificate: proxy, redirection and 404 hosts.
    serves: tuple[Hostname, ...] = ()
    # The ports NPM's streams answer with it.
    stream_ports: tuple[int, ...] = ()


class RedirectionHostRecord(ObservationRecord):
    connection_ref: str = ""
    id: int
    hostnames: tuple[str, ...] = ()
    target: str = ""
    target_host: str = ""
    status_code: int | None = None
    preserve_path: bool = False
    ssl_forced: bool = False
    certificate: str = ""
    enabled: bool = True

    @property
    def answers(self) -> tuple[Hostname, ...]:
        """The names it answers while it is on."""

        return self.hostnames if self.enabled else ()


class StreamRecord(ObservationRecord):
    connection_ref: str = ""
    id: int
    incoming_port: int
    forwarding_host: str = ""
    forwarding_port: int | None = None
    tcp: bool = False
    udp: bool = False
    enabled: bool = True

    @property
    def forwards_to_name(self) -> Hostname:
        """The DNS name it forwards to; a bare word is a name only its own network knows."""

        host = self.forwarding_host
        return host if "." in normalized_hostname(host) and not is_address(host) else ""

    @property
    def forwards_to_address(self) -> Address:
        return self.forwarding_host if is_address(self.forwarding_host) else ""


class AccessRule(ObservationRecord):
    # "allow" or "deny".
    directive: str
    address: str


class AccessListRecord(ObservationRecord):
    connection_ref: str = ""
    id: int
    name: str = ""
    # Whether either the address rules or a login admits a client.
    satisfy_any: bool = False
    pass_auth: bool = False
    clients: tuple[AccessRule, ...] = ()
    # Login names only; NPM never returns the passwords and none is kept.
    logins: tuple[str, ...] = ()
    # The proxy host names it guards.
    protects: tuple[Hostname, ...] = ()


class NPMAccessPolicy(ObservationRecord):
    """The access list a proxy host sits behind."""

    name: str = ""
    satisfy_any: bool = False
    pass_auth: bool = False
    authorization_count: int = 0
    clients: tuple[AccessRule, ...] = ()
    implicit_deny: bool = False


class NPMCertificateSummary(ObservationRecord):
    """The certificate a proxy host serves its names with."""

    name: str = ""
    domains: tuple[str, ...] = ()
    expires_on: Stamp = None
    provider: str = ""


class ProxyHostRecord(ObservationRecord):
    """One proxy host, by the names NPM gives its settings."""

    connection_ref: str = ""
    domain_names: tuple[Hostname, ...]
    forward_scheme: str
    forward_host: Upstream
    forward_port: int
    ssl_forced: bool = False
    http2_support: bool = False
    allow_websocket_upgrade: bool = False
    caching_enabled: bool = False
    block_exploits: bool = False
    access_list_id: int = 0
    # Its own nginx lines, less the body limit, which is the next member.
    advanced_config: str = ""
    # In MiB, 0 for any size; None where NPM's own limit holds.
    client_max_body_size: int | None = None
    hsts_enabled: bool = False
    hsts_subdomains: bool = False
    trust_forwarded_proto: bool = False
    enabled: bool = True
    # None where NPM lists none for the host, or refused the list.
    certificate: NPMCertificateSummary | None = None
    access_policy: NPMAccessPolicy | None = None


class DeadHostRecord(ObservationRecord):
    connection_ref: str = ""
    id: int
    hostnames: tuple[str, ...] = ()
    certificate: str = ""
    ssl_forced: bool = False
    enabled: bool = True

    @property
    def answers(self) -> tuple[Hostname, ...]:
        """The names it answers while it is on."""

        return self.hostnames if self.enabled else ()


def _stream_target(record: StreamRecord) -> str:
    host = record.forwarding_host
    port = record.forwarding_port
    return f"{host}:{port}" if host and port else host


def _stream_title(record: StreamRecord) -> str:
    protocols = "/".join(name for name, on in (("TCP", record.tcp), ("UDP", record.udp)) if on)
    return f"{protocols or 'Stream'} {record.incoming_port} to {_stream_target(record)}"


def stream_upstream(record: StreamRecord, hostname: str = "") -> str:
    del hostname
    return _stream_target(record) if record.enabled else ""


OBSERVATIONS = (
    ObservationSpec(
        CERTIFICATE_KIND,
        PROVIDER,
        "NPM certificate",
        CertificateRecord,
        requires=(
            NginxProxyManager.CERTIFICATES_VIEW,
            *(name for part in SERVING_PARTS for name in part.requires),
        ),
        parts=SERVING_PARTS,
        title=lambda record: record.name,
        relation="Served with certificate",
        facet="certificate",
        short_label="NPM",
        expires=lambda record: record.expires_on,
        issuer=lambda record: npm_issuer(record.provider),
    ),
    ObservationSpec(
        REDIRECT_KIND,
        PROVIDER,
        "NPM redirect",
        RedirectionHostRecord,
        requires=(NginxProxyManager.REDIRECTION_HOSTS_VIEW,),
        title=lambda record: str(record.target_host or record.target or ""),
        relation="Redirects to",
        # Answered at the ingress on the machine, not at an edge.
        facet="proxy",
        names_services=True,
        redirects_to=lambda record: redirect_target(record.target_host, on=record.enabled),
        redirect_status=lambda record: record.status_code,
    ),
    ObservationSpec(
        STREAM_KIND,
        PROVIDER,
        "NPM stream",
        StreamRecord,
        requires=(NginxProxyManager.STREAMS_VIEW,),
        title=_stream_title,
        relation="Receives a forward through",
        upstream=stream_upstream,
        listens_on=lambda record: record.incoming_port,
    ),
    ObservationSpec(
        ACCESS_LIST_KIND,
        PROVIDER,
        "NPM access list",
        AccessListRecord,
        requires=(NginxProxyManager.ACCESS_LISTS_VIEW, *PROTECTED_HOSTS_PART.requires),
        parts=(PROTECTED_HOSTS_PART,),
        title=lambda record: record.name,
        relation="Behind access list",
        restricts=True,
    ),
    ObservationSpec(
        DEAD_HOST_KIND,
        PROVIDER,
        "NPM dead host",
        DeadHostRecord,
        requires=(NginxProxyManager.DEAD_HOSTS_VIEW,),
        title=lambda record: ", ".join(record.hostnames),
        relation="Answers 404 through",
        facet="proxy",
        names_services=True,
    ),
)
