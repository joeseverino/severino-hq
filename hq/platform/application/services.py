"""A service: one hostname, and everything that has to be true for it to answer.

The registry is keyed by resource, the shape a controller reconciles; an
operator asks whether a name works, and which part is missing. This joins the
declarations by the hostname each already names and stores nothing, so there is
no Service model to disagree with them (docs/Architecture.md#providers).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from operator import itemgetter
from typing import Any

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.names import certificate_covers, in_zone, normalized_hostname
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.providers import PROVIDERS, operator_label, registry_label, resource_home, service_facets
from hq.platform.core.network import host_of

from .containers.running import Running
from .derivations import derivation
from .derived_inputs import ESTATE_READS, estate_variant
from .entity_links import EntityLink, entity_link
from .facts import Joined, Subject, readings as stored_readings
from .infrastructure import enabled_resources
from .labels import lower_first, plural
from .naming import name_context
from .path_model import Forward
from .projection import projected
from .published_sites import published_projects
from .service_declarations import Claim, declarations, declared_names, runtime_claim
from .service_facets import CERTIFICATE_FACET, DNS_FACET, RUNTIME_FACET, ServiceFacet
from .tone import Tone
from .whereabouts import Origin, locate, machine_for
lazy from . import dashboard
lazy from .certificate_expiry import served_by_proxies
lazy from .exposure import exposure_of_name
lazy from .findings import contradiction as contradiction_findings
lazy from .findings.told import Told
lazy from .machines import containers_by_host
lazy from .paths import path_to
lazy from .security import Principal
lazy from .service_health import service_health

HQ_MARK = "hq"
OBSERVED_MARK = "observed"
# Whether a read of one service found it listed, or a hostname nothing
# serves yet: the empty shape a service there would take.
LISTED = "listed"
PROSPECT = "prospect"


@dataclass(frozen=True)
class Service:
    hostname: str
    # Which providers supply which facet, and how to read hostnames out of their
    # specs, is declared by the providers in ``control_plane.providers``; this
    # module knows there are facets, not what they are made of.
    facets: tuple[ServiceFacet, ...]
    origin: Origin | None = None
    # An annotation when a project publishes here, never the key: much of what
    # an operator runs was built by somebody else, and keyed on a project it
    # would be unrepresentable.
    project: dict[str, str] | None = None
    faults: tuple[str, ...] = ()
    # Other names that reach this same service, folded in rather than listed
    # separately. See ``_aliases``.
    aliases: tuple[str, ...] = ()
    # ``(alias, claim)`` for the declarations that make those other names work.
    # Beside the service, never merged into its facets: merged, two CNAMEs read
    # as two records competing for one name.
    alias_claims: tuple[tuple[str, Claim], ...] = ()
    # Whether this operator keeps it at the top. A preference about a person,
    # never part of what HQ asks the controller to make true.
    pinned: bool = False
    # Readings joined to the name that say what serves it, where no record
    # names an origin: a Worker on this custom domain.
    served_by: tuple[str, ...] = ()
    # Readings joined to the name that supply no facet: an Access application.
    observed: tuple[Joined, ...] = ()
    # ``HQ_MARK`` for HQ's own name, ``OBSERVED_MARK`` for a name readings
    # name and nothing declares, "" for a declared service.
    mark: str = ""

    @property
    def is_hq(self) -> bool:
        return self.mark == HQ_MARK

    @property
    def is_observed(self) -> bool:
        return self.mark == OBSERVED_MARK

    @property
    def path(self):
        """The request path to this name, walked from the readings."""

        return path_to(self.hostname)

    @property
    def answers(self) -> Forward:
        """The machine and container the name runs on: where its path lands,
        else, where no route reaches a machine, where its declared origin is."""

        found = self.path.answers
        if found.machine or self.origin is None:
            return found
        return Forward(self.origin.address, self.origin.host, self.origin.container)

    @property
    def forwards_to(self) -> str:
        """The address the last proxy on its path hands it to, "" where none does."""

        route = self.path.primary
        return route.answers.address if route is not None else ""

    @property
    def exposure(self):
        """Who can reach this name: the internet, through a gate, or only a
        private network, from the same routes the path walks."""

        return exposure_of_name(self.hostname)

    @property
    def url(self) -> str:
        return entity_link("service", self.hostname).url

    @property
    def provider_answers(self) -> str:
        """The DNS provider answering for this name itself, when a proxied record
        puts it in front; "" otherwise."""

        dns = next((facet for facet in self.facets if facet.id == DNS_FACET), None)
        if dns is None or not _served_by_the_provider(dns):
            return ""
        return next((label for claim in dns.claims if (label := operator_label(claim.kind))), "")

    @property
    def project_link(self) -> EntityLink | None:
        if not self.project:
            return None
        return entity_link("project", self.project["slug"], label=self.project["name"])

    @property
    def served_here(self) -> bool:
        """Whether a certificate HQ holds can be what it is served with (``served_here``)."""

        return served_here(self.origin, (item for facet in self.facets for item in facet.readings))

    @property
    def without_tls(self) -> bool:
        """Whether a proxy serves it with no certificate HQ knows of (``_without_tls``)."""

        return _without_tls({facet.id: facet for facet in self.facets}, self.hostname)

    @property
    def claims(self) -> tuple[Claim, ...]:
        return tuple(claim for facet in self.facets for claim in facet.claims)

    @property
    def container(self) -> Running | None:
        """The one container this service was found running in, if any.

        Held on the service rather than dug out of a facet by the template,
        because the page acts on it in a different place from where it reports
        it: the controls belong beside the page's other actions, not inside a
        card that is describing something.
        """

        return next((facet.observed for facet in self.facets if facet.observed), None)

    @property
    def zone_key(self) -> str:
        """The domain HQ manages that this name lives in, if it manages one.

        A service and a domain are different pages about overlapping things
        (example.com is both), so each links to the other. Matched through the
        provider that says it contains records, so the tie is the one the
        registry already declares rather than a second opinion.
        """

        for resource in enabled_resources():
            provider = PROVIDERS.get(resource.kind)
            if provider is None or not provider.contains:
                continue
            zone = normalized_hostname(resource.spec.get("zone"))
            if in_zone(self.hostname, zone):
                return zone
        return ""

    @property
    def declared_claims(self) -> tuple[Claim, ...]:
        """Claims that name this service, rather than merely answering for it.

        A wildcard certificate covers a name without anyone having declared it,
        so this is what separates "somebody built this" from "something happens
        to reach it".
        """

        return tuple(claim for claim in self.claims if not (PROVIDERS.get(claim.kind) and PROVIDERS[claim.kind].covers))

    @cached_property
    def health(self):
        """The one health rule's answer for this name (``service_health``)."""

        return service_health(self)

    @cached_property
    def base_health(self):
        """The same rule without HQ's own findings: what the topology, and so
        the findings, are derived from."""

        return service_health(self, own_findings=False)

    @property
    def status(self) -> str:
        """Its health's tone, or ``unknown`` for no health reading: the word
        the API answers and the stylesheet keys its pill on."""

        return self.health.state or "unknown"

    @property
    def tone(self) -> Tone:
        return self.health.tone

    @property
    def status_label(self) -> str:
        return self.health.label


def alias_summary(aliases: Sequence[str]) -> str:
    """What to call the records behind a service's other names, in the reader's terms.

    "Records behind the other names" is a description of the data structure
    rather than of anything an operator has. There is almost always exactly
    one alias, and its name is the useful word.
    """

    if len(aliases) == 1:
        return f"Records for {aliases[0]}"
    return f"Records for {len(aliases)} other names"


def fault_rows(hostname: str, faults: Sequence[str], reader: Principal) -> list[Told]:
    """A service's faults as the queue's row, in the words of the finding they raise."""

    found = contradiction_findings.wiring_incomplete(hostname, tuple(faults))
    return dashboard.estate_rows(contradiction_findings.WIRING_INCOMPLETE.says((found,)), reader)


@derivation("estate.services", reads=ESTATE_READS, vary=estate_variant)
def _service_catalog() -> tuple[Service, ...]:
    """Every hostname HQ declares, assembled from the resources that name it."""

    return tuple(_assemble(hostname) for hostname in sorted(declarations().declared))


def ordered_services(found: tuple[Service, ...], favorites: tuple[str, ...]) -> tuple[Service, ...]:
    """The operator's favorites first, in their order, then the rest by name."""

    if not favorites:
        return found
    rank = {name: index for index, name in enumerate(favorites)}
    return tuple(
        sorted(
            (replace(service, pinned=service.hostname.lower() in rank) for service in found),
            key=lambda service: (
                rank.get(service.hostname.lower(), len(rank)),
                service.hostname,
            ),
        )
    )


@projected
def service_catalog(favorites: tuple[str, ...] = ()) -> tuple[Service, ...]:
    """Every derived service, the operator's favorites first.

    ``favorites`` is the operator's own order for the handful they keep at the
    top. Applied here rather than in a template so every surface that lists
    services agrees about what comes first, and so the ordering never becomes
    a property of a Service: it is a fact about a person, not a hostname.
    """

    return ordered_services(_service_catalog(), favorites)


def home_url(resource: ManagedResource) -> str:
    """The machine, service or domain page a declaration belongs to, else its own page."""

    provider = PROVIDERS.get(resource.kind)
    if provider is not None and provider.home is not None:
        return resource_home(resource)
    service = _services_by_resource().get(resource.key)
    return service.url if service is not None else resource_home(resource)


@projected
def _services_by_resource() -> dict[str, Service]:
    found: dict[str, Service] = {}
    for service in service_catalog():
        for facet in service.facets:
            for claim in facet.claims:
                found.setdefault(claim.resource_key, service)
    return found


def find_service(hostname: str) -> Service | None:
    wanted = normalized_hostname(hostname)
    return next((service for service in service_catalog() if service.hostname == wanted), None)


def alias_target(hostname: str) -> str:
    """The service this name is merely another name for, or "".

    A CNAME to a name HQ already serves is not a service of its own, so its
    claim is held by the name it points at, and asking about the alias answers
    with that service.
    """

    wanted = normalized_hostname(hostname)
    return declared_names().aliases.get(wanted, "")


def served_here(origin: Origin | None, readings: Iterable[Joined] = ()) -> bool:
    """Whether a certificate HQ holds can be what the name is served with.

    A name served somewhere HQ does not reach (a CNAME to a hosted page) or at
    a provider's edge (a reading ``fronted_as`` a record) is served with that
    host's certificate, whatever names HQ's own cover.
    """

    return (origin is None or not origin.external) and not any(item.spec.fronted_as for item in readings)


def certificates_serving(hostname: str) -> tuple[str, ...]:
    """The declared certificates a name is served with, by key. Read once per projection."""

    wanted = normalized_hostname(hostname)
    service = find_service(wanted)
    if service is not None and not service.served_here:
        return ()
    return declared_names().covering(wanted)


@dataclass(frozen=True, slots=True)
class CertificateUse:
    """A certificate from the side of what it serves: the services served
    with it, and the names on it that no service is served under."""

    used_by: tuple[str, ...] = ()
    unused: tuple[str, ...] = ()


def certificate_use(key: str, names: Iterable[str]) -> CertificateUse:
    """The reverse of ``certificates_serving``, for the certificate's own page."""

    used_by = tuple(
        sorted(service.hostname for service in service_catalog() if key in certificates_serving(service.hostname))
    )
    return CertificateUse(
        used_by,
        tuple(name for name in names if not any(certificate_covers(hostname, {name}) for hostname in used_by)),
    )


@projected
def prospects(hostnames: tuple[str, ...]) -> tuple[Service, ...]:
    """The service for each name, or the empty shape of one not declared yet.

    A service with nothing behind it is a coherent thing to look at: every facet
    reads "not declared" and offers what could supply it, seeded with the name.
    Nothing is stored to make one."""

    return tuple(_assemble(name) for name in hostnames)


@projected
def _container_declarations() -> dict[tuple[str, str], Any]:
    """Container declarations, keyed by the machine and name they identify."""

    return {
        (resource.spec.get("host", ""), resource.spec.get("name", "")): resource
        for resource in enabled_resources()
        if resource.kind == CONTAINER_KIND
    }


@projected
def _containers_running() -> dict[tuple[str, str], Running]:
    """Every container HQ holds, by the machine and name each runs under."""

    return {(item.host, item.name): item for found in containers_by_host().values() for item in found}


def _assemble(hostname: str) -> Service:
    """The service of one name, from the readings every service of a projection shares."""

    found, names = declarations(), declared_names()
    by_name = stored_readings().about(Subject.of(hostnames=(hostname,)))
    address = names.origins.get(hostname, "")
    # What runs on the name itself answers for it, whatever address its record holds a place with.
    here = tuple(f"{item.label} {item.title}" for item in by_name if item.facet == RUNTIME_FACET and item.title)
    origin = (
        replace(
            locate(address, on=names.routed.get(hostname, "")),
            routed=hostname in names.routed,
            serving=here or _serving(address),
        )
        if address
        else None
    )
    context = name_context(hostname)
    certificates = names.covering(hostname) if served_here(origin, by_name) else ()
    declared = found.declared.get(hostname, {})
    # A container declaration names a machine and a container, not a hostname,
    # so nothing else ties it to the name it serves. The origin resolves both
    # halves, which is the tie.
    runtime = runtime_claim(origin, _container_declarations())
    facets = tuple(
        ServiceFacet(
            id=facet_id,
            label=label,
            claims=tuple(declared.get(facet_id, ()))
            + ((runtime,) if runtime and facet_id == RUNTIME_FACET else ())
            + (tuple(found.covering[key] for key in certificates) if facet_id == CERTIFICATE_FACET else ()),
            observed=_observed(facet_id, origin),
            machine=(machine_for(origin) if facet_id == RUNTIME_FACET else None),
            context=context,
            readings=tuple(item for item in by_name if item.facet == facet_id),
        )
        for facet_id, label in service_facets()
    )
    return Service(
        observed=tuple(item for item in by_name if not item.facet),
        served_by=tuple(dict.fromkeys(item.title for item in by_name if item.facet in _SERVES and item.title)),
        hostname=hostname,
        facets=facets,
        aliases=tuple(sorted(alias for alias, target in names.aliases.items() if target == hostname)),
        alias_claims=tuple(sorted(found.alias_claims.get(hostname, ()), key=itemgetter(0))),
        origin=origin,
        project=published_projects().get(hostname),
        faults=_faults(facets, origin, hostname),
    )


# Reading facets that name what serves a name or an address.
_SERVES = ("runtime", "network")


def _serving(origin_address: str) -> tuple[str, ...]:
    """Readings joined to an origin that say what serves it, by name. The
    column is "Runs on", so the name is the answer: "Example Registrar", not "on the
    network of Example Registrar". The relation is for the relationships table."""

    # An origin names its host as the record forwarding to it does: a DNS
    # name, a machine's own name or an address.
    host = host_of(origin_address)
    found = stored_readings().about(Subject.of(hostnames=(host,), machines=(host,), addresses=(host,)), facets=_SERVES)
    return tuple(dict.fromkeys(item.title for item in found if item.title))


def _observed(facet_id: str, origin: Origin | None) -> Running | None:
    """What HQ found supplying this facet without having been told.

    Never a Claim: HQ does not manage this, cannot reconcile it, and a card
    that blurred the two would offer an Edit link that edits nothing.
    """

    # Only the runtime facet can answer, because the origin has already done the
    # work: a proxy forwards to an address and a port, and the container
    # inventory says which container on that machine is listening.

    if facet_id != "runtime" or origin is None or not origin.container:
        return None
    return _containers_running().get((origin.host, origin.container))


def _faults(facets: tuple[ServiceFacet, ...], origin: Origin | None, hostname: str) -> tuple[str, ...]:
    """Wiring gaps: the failures that exist only in the join.

    Deliberately not a health report. Whether a declared resource reconciled is
    already reported per resource, and repeating it here would put one problem
    in the operator's queue twice under two names. Everything below is invisible
    to any single resource, because it is a statement about how two of them
    relate.
    """

    by_id = {facet.id: facet for facet in facets}
    faults: list[str] = []

    # A proxied record's address is a placeholder: the redirect or page the
    # provider serves there is the point, so it is no fault.
    if origin is not None and origin.parked and not _served_by_the_provider(by_id.get(DNS_FACET)):
        faults.append(f"Resolves to {host_of(origin.address)}, where nothing answers.")

    for facet in facets:
        slots = [(claim.kind, claim.slot) for claim in facet.claims]
        # Two providers of *different* kinds on one facet is normal: an
        # internal answer and a public one are both DNS and legitimately differ.
        # So are an A and an AAAA record (dual stack), which the provider's slot
        # tells apart. Two of the same kind in the same slot is a contradiction:
        # only one can win, and which one is decided by whichever reconciled last.
        faults.extend(
            f"Two {plural(lower_first(registry_label(kind)))} are set up for this name."
            for kind in sorted({kind for kind, slot in slots if slots.count((kind, slot)) > 1})
        )

    # These two rules are statements about particular facets, so they name them.
    # A facet no provider supplies is not assembled, so a rule about it simply
    # does not apply, which is the right answer for a question HQ cannot ask
    # rather than a fault to report.
    proxy = by_id.get("proxy")
    if proxy is None or by_id.get("certificate") is None:
        return tuple(faults)

    if _without_tls(by_id, hostname):
        faults.append("Served without TLS. No certificate in HQ covers this name, and its route is served with none.")
    if proxy.present and origin is not None and not origin.known:
        faults.append(
            f"The proxy forwards to {origin.address}, which matches no known machine."
            " If it belongs to one, add it to that machine's addresses."
        )
    return tuple(faults)


def _without_tls(by_id: dict[str, ServiceFacet], hostname: str) -> bool:
    proxy, certificate = by_id.get("proxy"), by_id.get(CERTIFICATE_FACET)
    return bool(
        proxy
        and proxy.present
        and certificate
        and not certificate.present
        and all(each.certificate.unread for each in served_by_proxies().get(hostname, ()))
    )


def _served_by_the_provider(dns: ServiceFacet | None) -> bool:
    """Whether a DNS provider answers for this name rather than forwarding it.

    A proxied record means the provider terminates the connection and does
    whatever it was told (redirect, cache, serve a page) so the address in
    the record is a placeholder no packet is meant to reach.

    Read off the claims, which carry their provider's ``fronts`` answer.
    """

    return dns is not None and any(claim.fronted for claim in dns.claims)
