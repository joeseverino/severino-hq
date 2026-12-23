"""Readings from an AdGuard Home connection.

AdGuard's API has one admin account and no scopes, so no reading states
``requires``, and a part is refused only by the server's own settings or
answers. The query log leaves the controller only as the aggregate
``AdGuardQuerySummaryRecord`` names: per rewritten name, never a query.
"""

from datetime import timedelta
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from hq.platform.application.labels import dotted
from hq.platform.application.moments import Span
from hq.platform.application.ui import counted
lazy from hq.platform.application.reach import network_of

from ..names import normalized_hostname
from .contract import ObservationRecord, ObservationSpec, ReadingPart, Stamp
from .join_keys import Address, Hostname, Upstream

CLIENT_KIND = "adguard.client"
QUERY_KIND = "adguard.query_summary"
DNS_KIND = "adguard.dns"

# Fact keys an AdGuard reading puts on the connection that read it.
PROTECTION_OFF = "dns-protection-off"
FILTERING_OFF = "dns-filtering-off"
PLAIN_UPSTREAM = "dns-plain-upstream"
NAME_UNUSED = "dns-name-unused"

# How an upstream is reached, by the scheme AdGuard writes before it.
_TRANSPORTS = {
    "": "dns",
    "udp": "dns",
    "tcp": "dns",
    "tls": "tls",
    "https": "https",
    "h3": "https",
    "quic": "quic",
    "sdns": "dnscrypt",
}


class RewriteRecord(ObservationRecord):
    """One name AdGuard answers with an address."""

    connection_ref: str = ""
    domain: Hostname
    answer: Upstream
    # Whether AdGuard answers it: a rewrite can be switched off there.
    enabled: bool = True


class AdGuardClientRecord(ObservationRecord):
    connection_ref: str = ""
    name: str = ""
    # "persistent" for a client configured in AdGuard; otherwise how AdGuard
    # learned the runtime client: arp, dhcp, etc_hosts, rdns or whois.
    source: str
    # The client's identifiers: addresses, CIDRs, MACs or ClientIDs.
    ids: tuple[str, ...] = ()
    # The identifiers that are single addresses.
    addresses: tuple[Address, ...] = ()
    # Persistent clients only.
    use_global_settings: bool | None = None
    filtering_enabled: bool | None = None


class QueryClientRecord(ObservationRecord):
    address: str
    name: str = ""
    queries: int = 0


class AdGuardQuerySummaryRecord(ObservationRecord):
    """One rewritten name over the window: counts, never the queries."""

    connection_ref: str = ""
    domain: Hostname
    queries: int = 0
    blocked: int = 0
    client_count: int = 0
    # The busiest clients, at most ``CLIENTS_KEPT``.
    clients: tuple[QueryClientRecord, ...] | None = None
    last_seen: Stamp = None
    # The span the aggregate covers, in hours.
    window_hours: float = 0.0


class UpstreamRecord(ObservationRecord):
    # The server's host; blank for a DNS stamp, which names none readably.
    host: str = ""
    transport: str = "dns"
    # Domains this upstream answers for alone; empty for a general upstream.
    domains: tuple[str, ...] = ()


class AdGuardDnsRecord(ObservationRecord):
    connection_ref: str = ""
    version: str = ""
    running: bool | None = None
    protection_enabled: bool | None = None
    dns_addresses: tuple[str, ...] = ()
    upstreams: tuple[UpstreamRecord, ...] | None = None
    upstream_mode: str | None = None
    dnssec_enabled: bool | None = None
    filtering_enabled: bool | None = None
    filter_lists: int | None = None
    filter_rules: int | None = None
    rewrites_enabled: bool | None = None
    querylog_enabled: bool | None = None
    querylog_retention_hours: float | None = None
    anonymize_client_ip: bool | None = None

    @property
    def listens_at(self) -> tuple[Address, ...]:
        """The addresses the DNS server answers on; the unspecified address names none."""

        found = []
        for item in self.dns_addresses:
            try:
                address = ip_address(item)
            except ValueError:  # noqa: S112 - an entry that is no address is no address served on
                continue
            if not address.is_unspecified:
                found.append(str(address))
        return tuple(found)


CLIENTS_KEPT = 10

# The busiest clients per name, which AdGuard withholds when it anonymizes.
CLIENTS_PART = ReadingPart("clients", "Clients looking it up")
# The server's posture beyond its status, each read from its own endpoint.
DNS_PARTS = (
    ReadingPart("upstreams", "Upstream resolvers"),
    ReadingPart("filtering", "Filtering"),
    ReadingPart("querylog", "Query log settings"),
    ReadingPart("rewrites", "Rewrite settings"),
)
# Clients a title names before counting the rest.
_CLIENTS_NAMED = 3


def upstream(line: Any) -> dict[str, Any] | None:
    """One upstream line as AdGuard writes it, as host, transport and domains.

    ``[/lan/]192.0.2.1`` scopes an upstream to domains; ``#`` is a comment or,
    after a scope, "the default upstreams". A URL's path and credentials are
    dropped: a DoH path can carry an account's id.
    """

    text = str(line or "").strip()
    domains: tuple[str, ...] = ()
    if text.startswith("[/") and "/]" in text:
        scope, _, text = text[2:].partition("/]")
        domains = tuple(name for name in (normalized_hostname(part) for part in scope.split("/")) if name)
        text = text.strip()
    if not text or text.startswith("#"):
        return None
    scheme, separator, rest = text.partition("://")
    if not separator:
        scheme, rest = "", text
    scheme = scheme.lower()
    if scheme not in _TRANSPORTS:
        return None
    host = "" if scheme == "sdns" else (urlsplit(f"dns://{rest}").hostname or "")
    return {"host": host, "transport": _TRANSPORTS[scheme], "domains": domains}


def is_local(host: str) -> bool:
    """Whether an upstream host is an address on this site: loopback, tailnet or private."""

    return network_of(host) in {"loopback", "tailnet", "network"}


def plain_upstreams(record: AdGuardDnsRecord) -> tuple[str, ...]:
    """Upstreams queried over unencrypted DNS off the site."""

    return tuple(
        dict.fromkeys(
            item.host
            for item in record.upstreams or ()
            if item.transport == "dns" and item.host and not is_local(item.host)
        )
    )


def _dns_facts(record: AdGuardDnsRecord) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    if record.protection_enabled is False:
        found.append((PROTECTION_OFF, "Off"))
    if record.filtering_enabled is False:
        found.append((FILTERING_OFF, "Off"))
    found.extend((PLAIN_UPSTREAM, host) for host in plain_upstreams(record))
    return tuple(found)


# A window shorter than this says too little to call a name unused.
UNUSED_AFTER_HOURS = 12


def _query_facts(record: AdGuardQuerySummaryRecord) -> tuple[tuple[str, str], ...]:
    if record.queries:
        return ()
    if record.window_hours < UNUSED_AFTER_HOURS:
        return ()
    return ((NAME_UNUSED, record.domain),)


def window_phrase(hours: Any) -> str:
    """How long a window was, as a person says it."""

    try:
        value = float(hours or 0)
    except TypeError, ValueError:
        value = 0.0
    return Span(timedelta(hours=max(1.0, value)))


def _query_title(record: AdGuardQuerySummaryRecord) -> str:
    window = window_phrase(record.window_hours)
    queries = record.queries
    if not queries:
        return f"Not looked up in the last {window}"
    clients = record.client_count
    text = f"{counted(queries, 'lookup')} from {counted(clients, 'device')} in {window}"
    blocked = record.blocked
    if blocked:
        text = f"{text}, {blocked:,} blocked"
    named = (client.name or client.address for client in (record.clients or ())[:_CLIENTS_NAMED])
    names = [name for name in named if name]
    if not names:
        return text
    more = clients - len(names)
    return f"{text}: {', '.join(names)}" + (f" and {more:,} more" if more > 0 else "")


def _dns_title(record: AdGuardDnsRecord) -> str:
    parts = [f"AdGuard {record.version}".strip()]
    if record.protection_enabled is False:
        parts.append("protection off")
    if record.filtering_enabled is False:
        parts.append("filtering off")
    return str(dotted(*parts))


OBSERVATIONS = (
    ObservationSpec(
        CLIENT_KIND,
        "adguard",
        "DNS client",
        AdGuardClientRecord,
        title=lambda record: str(record.name or next(iter(record.addresses), "")),
        relation="Name in AdGuard",
    ),
    ObservationSpec(
        QUERY_KIND,
        "adguard",
        "DNS lookups",
        AdGuardQuerySummaryRecord,
        # By name only: joined to a device, the aggregate would become a list of
        # what that device looks up.
        title=_query_title,
        counts=True,
        relation="DNS lookups",
        facts=_query_facts,
        parts=(CLIENTS_PART,),
    ),
    ObservationSpec(
        DNS_KIND,
        "adguard",
        "DNS server",
        AdGuardDnsRecord,
        title=_dns_title,
        relation="DNS server",
        facts=_dns_facts,
        parts=DNS_PARTS,
    ),
)
