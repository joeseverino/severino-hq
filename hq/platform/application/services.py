"""A service: one hostname, and everything that has to be true for it to answer.

The registry is keyed by resource, the shape a controller reconciles; an
operator asks whether a name works, and which part is missing. This joins the
declarations by the hostname each already names and stores nothing, so there is
no Service model to disagree with them (docs/Architecture.md#providers).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.names import certificate_covers, in_zone, normalized_hostname
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.providers import PROVIDERS, operator_label, registry_label, resource_home, service_facets

from .containers.running import Running, container_watchers
from .derivations import derivation
from .derived_inputs import ESTATE_READS, estate_variant
from .entity_links import EntityLink, entity_link
from .facts import Joined, Readings, Subject, readings as stored_readings, stored_snapshots
from .infrastructure import enabled_resources
from .labels import lower_first, plural
from .locate import host_of, split_endpoint
from .naming import name_context
from .path_model import Forward
from .projection import read_once
from .published_sites import published_projects
from .reach import is_documentation
from .service_declarations import Claim, declarations, runtime_claim
from .service_facets import CERTIFICATE_FACET, DNS_FACET, RUNTIME_FACET, ServiceFacet
from .tone import Tone
from .whereabouts import Origin, Whereabouts, locate, machine_for, whereabouts
lazy from . import dashboard
lazy from .exposure import exposure_of_name
lazy from .findings import contradiction as contradiction_findings
lazy from .paths import path_to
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


def fault_rows(hostname: str, faults: Sequence[str]) -> tuple[dict[str, Any], ...]:
    """A service's faults as the queue's row, in the words of the finding they raise."""

    return dashboard.estate_rows((contradiction_findings.wiring_incomplete(hostname, tuple(faults)),))


def _certificates_in_use() -> dict[str, dict[str, Any]]:
    """The certificate each proxied name is actually served with.

    Observed, never declared: HQ never holds an internally signed certificate,
    whose CA is air-gapped, so counting only what HQ declares would report "no
    certificate covers this" for names served over TLS.
    """

    # The sweeps of the kinds that declare ``served_certificate``, because the
    # proxy is the thing that chooses which certificate answers.

    readers = {kind: spec.served_certificate for kind, spec in PROVIDERS.items() if spec.served_certificate is not None}
    found: dict[str, dict[str, Any]] = {}
    for snapshot in (row for kind in sorted(readers) for row in stored_snapshots().get(kind, ())):
        for record in snapshot.records:
            served = readers[snapshot.kind](record) if isinstance(record, dict) else None
            if served is None or served.unread:
                continue
            for hostname in served.hostnames:
                found[hostname] = dict(served.certificate)
    return found


@derivation("estate.services", reads=ESTATE_READS, vary=estate_variant)
def _service_catalog() -> tuple[Service, ...]:
    """Every hostname HQ declares, assembled from the resources that name it."""

    (
        declared,
        covering,
        origins,
        aliases,
        alias_claims,
        machines,
        routed,
        served_with,
    ) = declarations()
    estate = _Estate.read(covering, machines)
    by_target: dict[str, list[str]] = {}
    for alias, target in sorted(aliases.items()):
        by_target.setdefault(target, []).append(alias)
    return tuple(
        _assemble(
            hostname,
            facets,
            estate,
            origins.get(hostname, ""),
            tuple(by_target.get(hostname, ())),
            tuple(alias_claims.get(hostname, ())),
            routed=hostname in routed,
            served_with=served_with.get(hostname, frozenset()),
        )
        for hostname, facets in sorted(declared.items())
    )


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


def service_catalog(favorites: tuple[str, ...] = ()) -> tuple[Service, ...]:
    """Every derived service, the operator's favorites first.

    ``favorites`` is the operator's own order for the handful they keep at the
    top. Applied here rather than in a template so every surface that lists
    services agrees about what comes first, and so the ordering never becomes
    a property of a Service: it is a fact about a person, not a hostname.
    """

    return read_once(
        f"services.catalog:{'|'.join(favorites)}",
        lambda: ordered_services(_service_catalog(), favorites),
    )


def home_url(resource: ManagedResource) -> str:
    """The machine, service or domain page a declaration belongs to, else its own page."""

    provider = PROVIDERS.get(resource.kind)
    if provider is not None and provider.home is not None:
        return resource_home(resource)
    service = _services_by_resource().get(resource.key)
    return service.url if service is not None else resource_home(resource)


def _services_by_resource() -> dict[str, Service]:
    def load() -> dict[str, Service]:
        found: dict[str, Service] = {}
        for service in service_catalog():
            for facet in service.facets:
                for claim in facet.claims:
                    found.setdefault(claim.resource_key, service)
        return found

    return read_once("services.by_resource", load)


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
    aliases = declarations().aliases
    return aliases.get(wanted, "")


def _serves(hostname: str, names, claim: Claim, served_with: frozenset[str]) -> bool:
    """Whether a certificate that covers the name is the one it is served with.

    Where the ingress names the certificate it serves, only that one applies;
    covering the name is not serving it.
    """

    return certificate_covers(hostname, names) and (not served_with or claim.resource_key in served_with)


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
    found = declarations()
    covering, served_with = found.covering, found.served_with
    named = served_with.get(wanted, frozenset())
    return tuple(
        dict.fromkeys(
            claim.resource_key
            for facet_id, names, claim in covering
            if facet_id == CERTIFICATE_FACET and _serves(wanted, names, claim, named)
        )
    )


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


def prospects(hostnames: tuple[str, ...]) -> tuple[Service, ...]:
    """The service for each name, or the empty shape of one not declared yet,
    from one reading of the declarations.

    A service with nothing behind it is a coherent thing to look at: every facet
    reads "not declared" and offers what could supply it, seeded with the name.
    Nothing is stored to make one."""

    (
        declared,
        covering,
        origins,
        aliases,
        alias_claims,
        machines,
        routed,
        served_with,
    ) = declarations()
    estate = _Estate.read(covering, machines) if hostnames else None
    return tuple(
        _assemble(
            name,
            declared.get(name, {}),
            estate,
            origins.get(name, ""),
            tuple(alias for alias, target in sorted(aliases.items()) if target == name),
            tuple(alias_claims.get(name, ())),
            routed=name in routed,
            served_with=served_with.get(name, frozenset()),
        )
        for name in hostnames
    )


def _container_declarations() -> dict[tuple[str, str], Any]:
    """Container declarations, keyed by the machine and name they identify."""

    return {
        (resource.spec.get("host", ""), resource.spec.get("name", "")): resource
        for resource in enabled_resources()
        if resource.kind == CONTAINER_KIND
    }


class _ContainersRunning:
    """The container sweep, read at most once and only if a service runs in one.

    A catalog asks once per service; each asking the database made the page
    cost a query, and a parse of every container, per hostname.
    """

    def __init__(self) -> None:
        self._found: dict[tuple[str, str], tuple[dict[str, Any], Any]] | None = None

    def on(self, host: str, name: str) -> tuple[dict[str, Any], Any] | None:
        if self._found is None:
            self._found = {}
            for snapshot in stored_snapshots().get(CONTAINER_KIND, ()):
                for record in snapshot.records:
                    key = (record.get("host"), record.get("name"))
                    if all(isinstance(part, str) for part in key):
                        # The first record wins, as a scan of the sweep would find it.
                        self._found.setdefault(key, (record, snapshot.observed_at))
        return self._found.get((host, name))


@dataclass(frozen=True, slots=True)
class _Estate:
    """One reading of the world, shared by every service assembled from it.

    Everything here is the same for every service in one build. What varies per
    name stays a parameter.
    """

    covering: list[tuple[str, frozenset[str], Claim]]
    projects: dict[str, dict[str, str]]
    machines: tuple[dict[str, Any], ...]
    containers: dict[tuple[str, str], Any]
    # What places an address: whose machine it is, and what answers there. Read
    # at most once for the whole catalog, and not at all by a page that lists
    # no service.
    at: Whereabouts | None = None
    in_use: _CertificatesInUse | None = None
    readings: Readings | None = None
    running: _ContainersRunning = field(default_factory=_ContainersRunning)

    @classmethod
    def read(cls, covering, machines) -> _Estate:
        """The readings a catalog needs, taken once."""

        return cls(
            readings=stored_readings(),
            covering=covering,
            projects=published_projects(),
            machines=machines,
            containers=_container_declarations(),
            at=whereabouts(machines),
            # Only if something asks. Most services carry a declared
            # certificate and never reach the question; a dashboard listing
            # published sites never asks it at all, and a query nobody needs is
            # one every page pays for.
            in_use=_CertificatesInUse(_certificates_in_use),
        )


def _assemble(
    hostname: str,
    declared: dict[str, list[Claim]],
    estate: _Estate,
    origin_address: str,
    aliases: tuple[str, ...] = (),
    alias_claims: tuple[tuple[str, Claim], ...] = (),
    *,
    routed: bool = True,
    served_with: frozenset[str] = frozenset(),
) -> Service:
    covering = estate.covering
    projects = estate.projects
    machines = estate.machines
    containers = estate.containers
    in_use = estate.in_use
    by_name = estate.readings.about(Subject.of(hostnames=(hostname,))) if estate.readings is not None else ()
    origin = (
        replace(
            locate(origin_address, machines, estate.at),
            routed=routed,
            serving=_serving(estate.readings, origin_address),
        )
        if origin_address
        else None
    )
    context = name_context(hostname)
    certified_here = served_here(origin, by_name)
    # A container declaration names a machine and a container, not a hostname,
    # so nothing else ties it to the name it serves. The origin resolves both
    # halves, which is the tie.
    runtime = runtime_claim(origin, containers)
    facets = tuple(
        ServiceFacet(
            id=facet_id,
            label=label,
            claims=tuple(declared.get(facet_id, ()))
            + ((runtime,) if runtime and facet_id == RUNTIME_FACET else ())
            + tuple(
                claim
                for covered_facet, names, claim in covering
                if covered_facet == facet_id and certified_here and _serves(hostname, names, claim, served_with)
            ),
            observed=_observed(facet_id, origin, estate.running),
            machine=(machine_for(origin, machines) if facet_id == RUNTIME_FACET else None),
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
        aliases=aliases,
        alias_claims=alias_claims,
        origin=origin,
        project=projects.get(hostname),
        faults=_faults(facets, origin, in_use, hostname),
    )


# Reading facets that name what serves a name or an address.
_SERVES = ("runtime", "network")


def _serving(index: Readings | None, origin_address: str) -> tuple[str, ...]:
    """Readings joined to an origin that say what serves it, by name. The
    column is "Runs on", so the name is the answer: "Example Registrar", not "on the
    network of Example Registrar". The relation is for the relationships table."""

    if index is None:
        return ()
    # An origin names its host as the record forwarding to it does: a DNS
    # name, a machine's own name or an address.
    host = host_of(origin_address)
    found = index.about(Subject.of(hostnames=(host,), machines=(host,), addresses=(host,)), facets=_SERVES)
    return tuple(dict.fromkeys(item.title for item in found if item.title))


def _observed(facet_id: str, origin: Origin | None, running: _ContainersRunning) -> Running | None:
    """What HQ found supplying this facet without having been told.

    Never a Claim: HQ does not manage this, cannot reconcile it, and a card
    that blurred the two would offer an Edit link that edits nothing.
    """

    # Only the runtime facet can answer, because the origin has already done the
    # work: a proxy forwards to an address and a port, and the container
    # inventory says which container on that machine is listening.

    if facet_id != "runtime" or origin is None or not origin.container:
        return None
    found = running.on(origin.host, origin.container)
    if found is None:
        return None
    record, observed_at = found
    return Running.of(record, observed_at, container_watchers())


class _CertificatesInUse:
    """The proxy's certificates, read at most once and only if asked.

    Named for what it holds rather than for how it defers, so no call site
    reads as a plain dict lookup.
    """

    def __init__(self, read):
        self._read = read
        self._found: dict[str, dict[str, Any]] | None = None

    def covering(self, hostname: str) -> dict[str, Any] | None:
        if self._found is None:
            self._found = self._read()
        return self._found.get(hostname)


def _faults(
    facets: tuple[ServiceFacet, ...],
    origin: Origin | None,
    in_use: _CertificatesInUse | None = None,
    hostname: str = "",
) -> tuple[str, ...]:
    """Wiring gaps: the failures that exist only in the join.

    Deliberately not a health report. Whether a declared resource reconciled is
    already reported per resource, and repeating it here would put one problem
    in the operator's queue twice under two names. Everything below is invisible
    to any single resource, because it is a statement about how two of them
    relate.
    """

    by_id = {facet.id: facet for facet in facets}
    faults: list[str] = []

    parked = _points_nowhere(origin, by_id.get(DNS_FACET))
    if parked:
        faults.append(parked)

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
    certificate = by_id.get("certificate")
    if proxy is None or certificate is None:
        return tuple(faults)

    serves = proxy.present
    served_with = in_use.covering(hostname) if serves and not certificate.present and in_use else None
    if serves and not certificate.present and not served_with:
        faults.append("Served without TLS. No certificate in HQ covers this name, and the proxy host uses none.")
    if serves and origin is not None and not origin.known:
        faults.append(
            f"The proxy forwards to {origin.address}, which matches no known machine."
            " If it belongs to one, add it to that machine's addresses."
        )
    return tuple(faults)


def _points_nowhere(origin: Origin | None, dns: ServiceFacet | None = None) -> str:
    """Why an address answers nothing, when that is knowable from the address.

    A parked name is a legitimate thing to have and an easy thing to forget, so
    HQ says which it is looking at rather than reporting the record as healthy
    because the record exists.
    """

    if origin is None:
        return ""
    # A proxied record's address is a placeholder: the redirect or page the
    # provider serves there is the point, and reading it as "nothing answers"
    # would report a working redirect as a fault.
    if _served_by_the_provider(dns):
        return ""

    address = split_endpoint(origin.address)[0] or origin.address
    if is_documentation(address):
        return f"Resolves to {address}, which is reserved for documentation."
    if address in {"0.0.0.0", "::"}:  # noqa: S104 - an address read from a record, never bound
        return f"Resolves to {address}, which is not a reachable address."
    return ""


def _served_by_the_provider(dns: ServiceFacet | None) -> bool:
    """Whether a DNS provider answers for this name rather than forwarding it.

    A proxied record means the provider terminates the connection and does
    whatever it was told (redirect, cache, serve a page) so the address in
    the record is a placeholder no packet is meant to reach.

    Read off the claims, which carry their provider's ``fronts`` answer.
    """

    return dns is not None and any(claim.fronted for claim in dns.claims)
