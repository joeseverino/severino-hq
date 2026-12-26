"""What HQ already knows about a hostname, gathered once for whatever asks next.

Every fact here is work done elsewhere (the sweep's editable zones), brought to
where it is needed so a form does not offer a certificate for a name no
credential can prove. Kept out of ``control_plane.providers``, which
declares what it would do with each fact; this is the half that queries.
"""

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.provider_spec import NameContext
from hq.domains.control_plane.providers import PROVIDERS

from .infrastructure import enabled_resources
from .projection import projected, projection_scope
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
        return NameContext(
            hostname=hostname,
            public_zones=zones,
            swept=swept,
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
