"""What HQ already knows about a hostname, gathered once for whatever asks next.

Every fact here is work done elsewhere (the sweep's editable zones, where a name
is already served, what certificate covers it), brought to where it is needed so
a form does not ask for an address HQ already shows, or offer a certificate for
a name no credential can prove. Kept out of ``control_plane.providers``, which
declares what it would do with each fact; this is the half that queries.
"""

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.provider_spec import NameContext
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.network import join_endpoint, split_endpoint

from .infrastructure import declared_machines, enabled_resources
from .locate import index_of
from .projection import projected, projection_scope, read_once
from .service_declarations import declared_names
lazy from .connections.lifecycle import WORKING, connection_standing
lazy from .connections.rows import connection_rows


def name_context(hostname: str) -> NameContext:
    """Everything HQ can say about one name, without being told.

    Built per request rather than cached: a cache that outlived the request
    would answer "which zones can you reach" with what was true before the
    credential was replaced, the one question whose staleness leads somewhere
    expensive.
    """

    hostname = normalized_hostname(hostname)
    if not hostname:
        return NameContext()
    # Within a request the reads are shared through `read_once`, so a page that
    # asks about many names resolves each resource once, not once per name and
    # reader. This joins the caller's scope when there is one; otherwise one of
    # its own, so even a single ask resolves each resource once.
    with projection_scope():
        zones, swept = _reported_zones()
        names = declared_names()
        return NameContext(
            hostname=hostname,
            public_zones=zones,
            swept=swept,
            origin=(origin := names.origin(hostname)),
            origin_address=_reachable(origin),
            certificates=tuple(sorted(names.covering(hostname))),
        )


@projected
def public_zones_declared() -> tuple[str, ...]:
    """Zones an enabled declaration of a public, record-holding provider manages."""

    found = set()
    for resource in enabled_resources():
        provider = PROVIDERS.get(resource.kind)
        if provider is not None and provider.contains and provider.public_effect:
            zone = normalized_hostname(resource.spec.get("zone"))
            if zone:
                found.add(zone)
    return tuple(sorted(found))


@projected
def _reported_zones() -> tuple[tuple[str, ...], bool]:
    """Zones a connected credential last said it could edit, and whether asked.

    The second half matters as much as the first. Nothing having swept and
    nothing being reachable produce the same empty tuple, and a provider that
    read them the same way would refuse every public name on a fresh install.
    """

    # Which connections hold public zones is derived from the providers that
    # say their effect is public, so this file names no provider.
    public = {provider for spec in PROVIDERS.values() if spec.public_effect for provider in spec.connection_providers}
    # Only a connection that answered. One that exists and failed its probe
    # reports no zones, and counted as having reported it would turn an expired
    # token into "no connected account holds a zone for example.com", and HQ
    # would refuse to publish in a domain it owns because it could not ask.
    reported = [
        connection
        for connection in connection_rows()
        if connection.provider in public and connection_standing(connection) in WORKING
    ]
    zones = {normalized_hostname(zone) for connection in reported for zone in connection.reaches if zone}
    return tuple(sorted(zones)), bool(reported)


def _reachable(origin: str) -> str:
    """The same origin, with the machine named as the network reaches it.

    A route may name its machine by name, which everything inside HQ matches on;
    a proxy is not HQ, and nginx has never heard the name. Unchanged when HQ knows
    no address for the machine, which leaves the operator a wrong-looking value
    to correct rather than a plausible one to trust.
    """

    host, port = split_endpoint(origin)
    if not host or not port:
        return origin
    # The inverse of what every other surface asks, of the same index, so the
    # two directions cannot disagree about which pair belongs together. From
    # declarations alone: this fills in a form field, whose address should be
    # the one somebody wrote down, not one inferred from where a credential
    # points; and it is one query on a path that runs once per service.
    index = read_once("naming.declared_index", lambda: index_of(declared=declared_machines()))
    address = index.address_for(host)
    return join_endpoint(address, port) if address else origin
