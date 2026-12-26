"""What the operator declared about each name, in HQ or in the files of a proxy HQ reads.

``declared_names`` says what stands at a name: its origin, its aliases and the
certificates that cover it. ``declarations`` adds the claim each declaration
makes, with its health and what it offers. Each is read once per projection.
"""

from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.names import LEADS_TO, certificate_covers, names_a_host, normalized_hostname
from hq.domains.control_plane.provider_spec import ProviderSpec, origin_is_authoritative
from hq.domains.control_plane.providers import PROVIDERS, read_spec, readout_rows

from .entity_links import EntityLink, entity_link, kind_label
from .infrastructure import enabled_resources, resolved_spec, resource_health
from .projection import projected
from .resource_context import HealthPart
from .whereabouts import Origin
lazy from .facts import routes_read
lazy from .resource_capabilities import offered_changes

if TYPE_CHECKING:
    from .resource_capabilities import Offered


@dataclass(frozen=True, slots=True)
class Claim:
    """One resource's participation in one service, already resolved."""

    resource_key: str
    kind: str
    health: HealthPart
    # The first line of its provider's readout: what was read, else what HQ asks.
    reading: str = ""
    # Whether the provider answers for the name itself (its ``fronts``).
    fronted: bool = False
    # What tells this claim from another of its kind that would not replace it
    # (the provider's ``slot``): a DNS record's type.
    slot: str = ""
    # What its declaration offers.
    offered: Offered | None = None

    @property
    def url(self) -> str:
        return entity_link("resource", self.resource_key).url

    @property
    def link(self) -> EntityLink:
        return entity_link(self.kind, self.resource_key)

    @property
    def within_service(self) -> EntityLink:
        """The link on a row about its own service: where the record leads,
        since the row is already the name it answers for."""

        link = self.link
        _name, arrow, leads_to = link.label.partition(LEADS_TO)
        if arrow:
            return replace(link, label=leads_to)
        # Named by the name it answers for and leading nowhere it says: the
        # row already says that name, so the record is said by its kind.
        provider = PROVIDERS.get(self.kind)
        if provider is not None and provider.name is None and provider.hostnames and not provider.covers:
            return replace(link, label=kind_label(self.kind))
        return link


# ----- Derivation ------------------------------------------------------------


class DeclaredNames(NamedTuple):
    """What the enabled declarations, and the routes HQ only reads, say stands at each name."""

    # Each declaration with the names it answers for, or covers.
    rows: tuple[tuple[ManagedResource, ProviderSpec, tuple[str, ...]], ...]
    # Every name a declaration answers for or a route HQ reads serves.
    names: tuple[str, ...]
    # Where each name is served. An alias has none: its target does.
    origins: dict[str, str]
    aliases: dict[str, str]
    # How a page says it knows: an origin an ingress declared forwards, an
    # origin a record implied simply answers.
    routed: frozenset[str]
    # The certificate declarations each name's ingress serves it with.
    served_with: dict[str, set[str]]

    def origin(self, hostname: str) -> str:
        """Where ``hostname`` is served, an alias where its target is."""

        return self.origins.get(self.aliases.get(hostname, hostname), "")

    def covering(self, hostname: str) -> tuple[str, ...]:
        """The keys of the certificates that cover ``hostname``, wildcards included."""

        return tuple(
            resource.key
            for resource, provider, names in self.rows
            if provider.covers and certificate_covers(hostname, names)
        )

    def serving(self, hostname: str) -> tuple[str, ...]:
        """Those it is served with. Where the ingress names the certificate it
        serves, only that one applies: covering the name is not serving it."""

        named = self.served_with.get(hostname)
        return tuple(key for key in self.covering(hostname) if not named or key in named)


@projected
def declared_names() -> DeclaredNames:
    """What every enabled declaration says of the names it carries."""

    rows = []
    # Origins in two ranks: a provider that also answers for a name states where
    # the name points; one that only routes states where the request is served.
    # Routed wins, resolved fills the gaps, whatever order the rows arrive in.
    routed: dict[str, str] = {}
    resolved: dict[str, str] = {}
    served_with: dict[str, set[str]] = {}
    for resource in enabled_resources():
        provider = PROVIDERS.get(resource.kind)
        if provider is None or not provider.facet or provider.hostnames is None:
            continue
        # An unreadable spec is reported on its own resource's health and must
        # not take every other name down with it.
        read = read_spec(resource.kind, resolved_spec(resource), partial(_read_declaration, provider))
        if read is None:
            continue
        hostnames, origin, certificate = read
        rows.append((resource, provider, hostnames))
        rank = routed if origin_is_authoritative(provider) else resolved
        for hostname in () if provider.covers else hostnames:
            if origin:
                rank.setdefault(hostname, origin)
            if certificate:
                served_with.setdefault(hostname, set()).add(certificate)
    served: list[str] = []
    for provider, spec in routes_read():
        hostnames, origin, _certificate = _read_declaration(provider, spec)
        served += hostnames
        routed |= {name: origin for name in hostnames if origin and name not in routed}
    origins = {**resolved, **routed}
    named = dict.fromkeys([name for _, provider, names in rows if not provider.covers for name in names] + served)
    aliases = _aliases(named, origins)
    return DeclaredNames(
        tuple(rows),
        tuple(named),
        {name: origin for name, origin in origins.items() if name not in aliases},
        aliases,
        frozenset(routed),
        served_with,
    )


def _read_declaration(provider: ProviderSpec, spec: dict[str, Any]) -> tuple[tuple[str, ...], str, str]:
    """``(hostnames, origin, certificate)``."""

    # Filtered once here: whether a name can be answered at is a property
    # of the name, not of the provider that published it.
    names = (normalized_hostname(name) for name in provider.hostnames(spec)) if provider.hostnames else ()
    return (
        tuple(name for name in names if names_a_host(name)),
        provider.origin(spec) if provider.origin else "",
        provider.certificate(spec) if provider.certificate else "",
    )


class Declarations(NamedTuple):
    """The claim each enabled declaration makes, by the name it is about."""

    declared: dict[str, dict[str, list[Claim]]]
    # Each certificate's claim, by its key.
    covering: dict[str, Claim]
    # An alias's record belongs to the alias, not to the name it points at, so
    # it is kept beside the service rather than merged into it or dropped.
    alias_claims: dict[str, list[tuple[str, Claim]]]


@projected
def declarations() -> Declarations:
    """The claims on every declared name.

    Shared by the catalog and by a name nobody has declared anything for yet,
    so a prospective service is assembled from the same reading of the world.
    """

    names = declared_names()
    found = Declarations({}, {}, {})
    for resource, provider, hostnames in names.rows:
        claim = _claim(resource, provider)
        if provider.covers:
            found.covering[resource.key] = claim
            continue
        for hostname in hostnames:
            if target := names.aliases.get(hostname):
                found.alias_claims.setdefault(target, []).append((hostname, claim))
            else:
                found.declared.setdefault(hostname, {}).setdefault(provider.facet, []).append(claim)
    for hostname in names.names:
        if hostname not in names.aliases:
            found.declared.setdefault(hostname, {})
    return found


def _claim(resource: ManagedResource, provider: ProviderSpec) -> Claim:
    # Read from the authored spec rather than the resolved one: resolution is
    # HQ's own work, which the operator never wrote.
    readout = (row.observed or row.desired for row in readout_rows(resource))
    return Claim(
        resource.key,
        resource.kind,
        resource_health(resource),
        next(filter(None, readout), ""),
        fronted=provider.in_front(resource.spec or {}),
        slot=(read_spec(resource.kind, resource.spec, provider.slot) or "") if provider.slot else "",
        # A switched-off container is not among the enabled ones read together.
        offered=_offered().get(resource.key) or offered_changes([resource])[resource.key],
    )


def _aliases(declared, origins) -> dict[str, str]:
    """``{alias: target}`` for names that are another service under a second name.

    A CNAME to a name HQ already serves is the same service reachable another
    way, and listing it separately puts a second row on the board with its own
    health, certificate and "not routed". Only within what HQ declares: a CNAME
    to somewhere outside is a service of its own by every definition here.
    """

    found: dict[str, str] = {}
    for hostname in declared:
        target = normalized_hostname(origins.get(hostname, ""))
        if not target or ":" in target:
            # A proxy origin, which is where a name is *served*, not another
            # name for it.
            continue
        if target != hostname and target in declared:
            found[hostname] = target
    # And the same site under the one prefix that conventionally means it.
    # A CNAME says "I am that name"; an address record says only where to go,
    # so `www.example.com` and `example.com` as two A records to one place look
    # like two services and are one site. Every other subdomain sharing an
    # address is a different service on one host (mail and a quiz sitting on
    # the same cPanel are not each other) so this is `www` and nothing else.
    for hostname in declared:
        apex = hostname.partition(".")[2]
        if not hostname.startswith("www.") or apex not in declared:
            continue
        if hostname in found or apex in found:
            continue
        here = normalized_hostname(origins.get(hostname, ""))
        there = normalized_hostname(origins.get(apex, ""))
        if here and here == there:
            found[hostname] = apex
    return found


def runtime_claim(origin: Origin | None, containers: dict[tuple[str, str], Any]) -> Claim | None:
    """The declaration for the container this name is served from, if there is one.

    Matched on what the origin already resolved: a machine and a container on
    it. That is the same pair the declaration carries, so the two are the same
    thing recognized from opposite directions: one authored, one observed.
    """

    if origin is None or not origin.host or not origin.container:
        return None
    resource = containers.get((origin.host, origin.container))
    if resource is None:
        return None
    return _claim(resource, PROVIDERS[resource.kind])


@projected
def _offered() -> dict[str, Offered]:
    """What every enabled declaration offers, read once per projection."""

    return offered_changes(enabled_resources())
