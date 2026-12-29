"""The services a page lists, and the services read resource.

Every declared service, HQ's own name marked, and each name a service-naming
reading holds in a known domain that nothing declares, marked observed. The
list page, the topology, the domain cards and the API read this one list.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace

from hq.domains.control_plane.names import certificate_covers, is_hostname, normalized_hostname
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND

from .adoption import ADOPT, ADOPTABLE, FOUND, AdoptCommand, adopt, adopting
from .answers.page import ResourceCollection
from .answers.service import (
    AliasRecordPart,
    ExposurePart,
    FacetPart,
    ServiceItem,
    ServiceRecord,
    ServiceRow,
    SummaryPart,
)
from .contracts import Effect
from .derivations import derivation
from .derived_inputs import ESTATE_READS, estate_variant
from .entity_links import EntityLink
from .integration_specs import CapabilitySpec, DetailRead, ListRead, ResourceSpec, typed_keys
from .json_schemas import as_written
from .projection import page_of, projected, projection_scope
from .record_errors import RecordNotFound
from .resources import EmptyQuery
from .security import Capability
from .service_facets import zone_holding
from .services import (
    HQ_MARK,
    LISTED,
    OBSERVED_MARK,
    PROSPECT,
    Service,
    ordered_services,
    prospects,
    service_catalog,
)
from .tone import Tone
lazy from . import machines, zones
lazy from .derived_reads import get_path, serialize_path
lazy from .facts import readings
lazy from .hq_self import hq_service
lazy from .records.saves import row
lazy from .service_context import service_summary


@projected
def listed_services(favorites: tuple[str, ...] = ()) -> tuple[Service, ...]:
    """Every service a page lists, the operator's favorites first."""

    return ordered_services(_listed(), favorites)


@derivation("infrastructure.listed_services", reads=ESTATE_READS, vary=estate_variant)
def _listed() -> tuple[Service, ...]:
    """The declared services, HQ's own, and observed names, by name.

    HQ's own name is marked on its row, declared or not. A name a reading
    serves (``names_services``) in a domain HQ knows, that nothing declares,
    is a service marked observed, so a link to it lands on its page.
    """

    catalog = service_catalog()
    own = hq_service()
    own_names = frozenset(own.hostnames) if own is not None else frozenset()
    declared = {service.hostname for service in catalog}
    folded = {alias for service in catalog for alias in service.aliases}
    wanted: dict[str, str] = {own.hostname: HQ_MARK} if own is not None else {}
    for name in observed_names():
        wanted.setdefault(name, OBSERVED_MARK)
    wanted = {name: mark for name, mark in wanted.items() if name not in declared and name not in folded}
    marked = tuple(replace(service, mark=HQ_MARK) if service.hostname in own_names else service for service in catalog)
    unlisted = tuple(replace(service, mark=wanted[service.hostname]) for service in prospects(tuple(wanted)))
    return tuple(sorted(marked + unlisted, key=lambda service: service.hostname))


@derivation("infrastructure.served_from", reads=ESTATE_READS, vary=estate_variant)
def served_from() -> dict[tuple[str, str], tuple[str, ...]]:
    """``{(machine, container): names}``: every listed name by where it runs
    (``Service.answers``), the machine as the catalog names it and the
    container "" where none is placed. A machine's and a container's Serves and
    the topology's edges are this one grouping."""

    found: dict[tuple[str, str], list[str]] = {}
    for where, service in _placed(listed_services()):
        found.setdefault(where, []).append(service.hostname)
    return {key: tuple(sorted(names)) for key, names in found.items()}


def served_where(hostnames: tuple[str, ...]) -> frozenset[tuple[str, str]]:
    """Where ``hostnames`` run, ``(machine, container)`` as ``served_from``
    places them, from those names' services alone: what a caller asking about a
    few names pays, never every listed service's path."""

    return frozenset(where for where, _service in _placed(prospects(hostnames)))


def _placed(services: tuple[Service, ...]) -> Iterator[tuple[tuple[str, str], Service]]:
    """Each service that runs on a machine, by where: the machine as the
    catalog names it, the container "" where none is placed; at each app of a
    site that several answer."""

    for service in services:
        answers = service.answers
        if answers.machine:
            found = machines.machine(answers.machine)
            for container in service.path.shared or (answers.container,):
                yield (found.name if found else answers.machine, container), service


@dataclass(frozen=True, slots=True)
class CertificateUse:
    """A certificate from the side of what it serves: the services served
    with it, and the names on it that no service is served under."""

    used_by: tuple[str, ...] = ()
    unused: tuple[str, ...] = ()


def certificate_use(key: str, names: Iterable[str]) -> CertificateUse:
    """What the certificate declared as ``key``, for ``names``, serves: the listed services that claim it."""

    used_by = tuple(
        service.hostname for service in listed_services() if any(claim.resource_key == key for claim in service.claims)
    )
    return CertificateUse(
        used_by,
        tuple(name for name in names if not any(certificate_covers(hostname, {name}) for hostname in used_by)),
    )


def served_on(machine: str) -> tuple[str, ...]:
    """Every name served from ``machine``, in a container or not."""

    return tuple(sorted({name for (host, _), names in served_from().items() if host == machine for name in names}))


def listed_service(hostname: str) -> Service:
    """The listed service for a name, with its mark; a prospect for any other name."""

    wanted = normalized_hostname(hostname)
    return (
        next((service for service in listed_services() if service.hostname == wanted), None) or prospects((wanted,))[0]
    )


def observed_names() -> tuple[str, ...]:
    """Hostnames a service-naming reading holds, under a domain HQ knows."""

    domains = zones.zone_names()
    found = {
        name for name in readings().hostnames(names_services=True) if is_hostname(name) and zone_holding(name, domains)
    }
    return tuple(sorted(found))


def serialize_service(service: Service) -> ServiceItem:
    return row(
        service,
        ServiceItem,
        facets=[
            row(facet, FacetPart, resources=[claim.resource_key for claim in facet.claims]) for facet in service.facets
        ],
        project=service.project["name"] if service.project else None,
    )


def list_services() -> ResourceCollection:
    """Every listed hostname, HQ's own and observed ones marked, and its wiring."""

    with projection_scope():
        return page_of(listed_services(), each=serialize_service)


def get_service(hostname: str) -> ServiceRecord:
    """One hostname with the resources behind each facet and its request path:
    a listed one, or any other hostname, which nothing serves yet."""

    wanted = normalized_hostname(hostname)
    with projection_scope():
        found = next((service for service in listed_services() if service.hostname == wanted), None)
        listing = LISTED
        if found is None:
            if not is_hostname(wanted):
                raise RecordNotFound("That is not a hostname.")
            (found,), listing = prospects((wanted,)), PROSPECT
        exposure = found.exposure
        return {
            **serialize_service(found),
            "url": found.url,
            "listing": listing,
            "path": serialize_path(found.path),
            "summary": [
                row(
                    fact,
                    SummaryPart,
                    value=str(fact.value),
                    link=as_written(fact.value) if isinstance(fact.value, EntityLink) else None,
                    tone=fact.said.tone,
                )
                for fact in service_summary(found)
            ],
            "exposure": row(
                exposure,
                ExposurePart,
                path_gates=exposure.worst.path_gates if exposure.worst else (),
            ),
            "aliases": list(found.aliases),
            "alias_records": [row(claim, AliasRecordPart, alias=alias) for alias, claim in found.alias_claims],
            "provider_answers": found.provider_answers,
        }


@dataclass(frozen=True, slots=True)
class ZoneMember:
    """A service a domain holds: one from the catalog, or HQ's own."""

    hostname: str
    url: str
    status: str = Tone.NEUTRAL
    status_label: str = ""
    service: Service | None = None


def services_by_zone(zones) -> dict[str, tuple[ZoneMember, ...]]:
    """Each domain's services, HQ's own included, under the most specific domain."""

    members = [
        ZoneMember(service.hostname, service.url, service.tone, service.status_label, service)
        for service in listed_services()
    ]
    found: dict[str, list[ZoneMember]] = {}
    for member in members:
        zone = zone_holding(member.hostname, zones)
        if zone:
            found.setdefault(zone, []).append(member)
    return {zone: tuple(items) for zone, items in found.items()}


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            ADOPT,
            "Manage a record HQ found live, starting from exactly what is live.",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_INFRASTRUCTURE,
            AdoptCommand,
            adopt,
            subject_resource="records",
            addressed=FOUND,
            needs=ADOPTABLE,
            change=adopting,
            copies_live=True,
            execution_notes=(
                "Read the record as HQ last found it live, never from the request.",
                "Write HQ's copy equal to it, so applying it changes nothing.",
            ),
            label="Manage a record in HQ",
            verb="Manage in HQ",
            variants=((CONTAINER_KIND, "Watch container"),),
            wants="manage a record HQ found live",
            reached_from="control_plane:services",
        ),
    )


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "services",
            "Services",
            "Every service name and the state of its DNS, proxy and certificate.",
            Capability.READ,
            listing=ListRead(list_services, EmptyQuery, ServiceItem, fields=typed_keys(ServiceRow)),
            detail=DetailRead(get_service, example="photos.example.com"),
            identifier="hostname",
            web_route="control_plane:services",
        ),
        ResourceSpec(
            "service.paths",
            "Service paths",
            "The path a request for a service's hostname takes, hop by hop, with each hop's reading and certificate.",
            Capability.READ,
            detail=DetailRead(get_path, example="photos.example.com"),
            identifier="hostname",
            web_route="control_plane:services",
        ),
    )
