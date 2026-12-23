"""The request path to a hostname, hop by hop, from what the connections read.

``path_to(hostname)`` walks a request for the name from each DNS answer through
the ingress to the machine and container behind it; ``hq_path`` is HQ's own,
ending at HQ where it says it is served (``served_at``/``served_port``), or at
the machine alone where no name leads to it. How each hop is found, and stated
when HQ cannot see it: docs/Derived-Facts.md#request-paths.
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from hq.domains.control_plane.names import in_zone, is_hostname, normalized_hostname
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND
from hq.domains.control_plane.provider_spec import expiry_phrase
from hq.domains.control_plane.providers import PROVIDERS, operator_label, read_spec, record_spec
from hq.domains.control_plane.reading_parts import WHOLE, RefusedPart
from hq.platform.core.network import host_of, split_endpoint
lazy from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
lazy from hq.platform.core.network import split_host_port

from .checks import Reading
from .entity_links import EntityLink, entity_link, kind_label, record_name
from .facts import Joined, Subject, part_refusals, readings, refusals_about, snapshots_of
from .infrastructure import enabled_resources
from .labels import Listed, dotted, lower_first, short_commit
from .moments import Span, expiry_words
from .page_reads import here
from .path_model import Certificate, Hop, HopSource, Route, ServicePath, dns_label, pointing_at
from .projection import projected, read_once
from .reach import NETWORKS, admitted_network, is_documentation, network_of
from .record_errors import worded
lazy from . import machines, services
lazy from .certificates import certificate_expires, served
lazy from .containers.running import container_on, container_watchers
lazy from .containers.state import ContainerState
lazy from .expiry import days_until
lazy from .hq_self import hq_service, listens_at
lazy from .inventory import record_identity
lazy from .known_hosts import operator
lazy from .moments import moment
lazy from .request import path as request_path
lazy from .whereabouts import locate, machine_link, whereabouts
lazy from .zones import zone_names

# How deep an alias chain is followed before the path stops saying more.
MAX_ALIASES = 3


# ----- What was read ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Row:
    kind: str
    # None for a declaration no sweep reads back.
    record: ObservationRecord | None
    spec: Mapping[str, Any]
    source: HopSource
    # The declaration this record is, when HQ declares it: a read record and
    # its declaration are one thing, and the page names and links it as that.
    declaration: str = ""

    @property
    def link(self) -> EntityLink | None:
        key = self.declaration or self.source.declared
        return entity_link(self.kind, key) if key else None


def _kinds(facet: str) -> tuple[str, ...]:
    """Resource kinds that route a name for ``facet``, public ones first."""

    found = [
        kind
        for kind, provider in PROVIDERS.items()
        if provider.facet == facet
        and provider.origin is not None
        and provider.hostnames is not None
        and not provider.covers
    ]
    return tuple(sorted(found, key=lambda kind: not PROVIDERS[kind].public_effect))


def why_unread(kind: str) -> str:
    """ "not read: <kind>, because <reason>", or "" when a connection read it."""

    rows = snapshots_of(kind)
    label = HopSource(kind).label
    if not rows:
        return f"not read: {label}, because no connection reads it"
    if any(row.reachable for row in rows):
        return ""
    reason = next((row.error for row in rows if row.error), "") or "the last read failed"
    return f"not read: {label}, because {reason.rstrip('.')}"


def _names(provider, spec) -> tuple[str, ...]:
    names = read_spec(
        provider.kind,
        spec,
        lambda declared: tuple(normalized_hostname(str(name)) for name in provider.hostnames(declared)),
    )
    return names or ()


def _swept(kind: str) -> dict[str, list[_Row]]:
    provider = PROVIDERS[kind]
    # Matched by identity, the way the inventory decides a record is managed.
    declared = {
        record_identity(kind, resource.spec): resource.key for resource in enabled_resources() if resource.kind == kind
    }
    found: dict[str, list[_Row]] = {}
    for snapshot in snapshots_of(kind):
        if not snapshot.reachable or not provider.sweeps:
            continue
        for record in snapshot.loaded:
            spec = record_spec(kind, record)
            if spec is None:
                continue
            source = HopSource(kind, record.through, snapshot.observed_at)
            declaration = declared.get(record_identity(kind, spec), "")
            for name in _names(provider, spec):
                found.setdefault(name, []).append(_Row(kind, record, spec, source, declaration))
    return found


def _declared(kind: str) -> dict[str, list[_Row]]:
    provider = PROVIDERS[kind]
    found: dict[str, list[_Row]] = {}
    for resource in enabled_resources():
        if resource.kind != kind:
            continue
        source = HopSource(kind, str(resource.spec.get("connection_ref", "") or ""), declared=resource.key)
        for name in _names(provider, resource.spec):
            found.setdefault(name, []).append(_Row(kind, None, resource.spec, source))
    return found


@projected
def _rows(kind: str) -> dict[str, list[_Row]]:
    """Records of one routing kind by the hostname each names, read once.

    Swept records when a connection read the kind; its declarations otherwise.
    """

    return _declared(kind) if why_unread(kind) else _swept(kind)


def routing(name: str, facet: str) -> Iterator[_Row]:
    """The records of ``facet`` that route ``name``, each kind's in turn."""

    return (row for kind in _kinds(facet) for row in _rows(kind).get(name, ()))


def routed_names() -> tuple[str, ...]:
    """Every name a DNS record HQ reads or declares answers for.

    Both, not either: a declared record the last read happened to miss still
    names its host, and a check built on this list ("no record names it")
    would otherwise report HQ's gap in knowledge as a fault in the estate.
    """

    found = {name for kind in _kinds("dns") for name in (*_rows(kind), *_declared(kind), *_edge_served(kind))}
    return tuple(sorted(name for name in found if name))


def _answers_at(name: str) -> bool:
    """Whether a DNS record HQ reads or declares answers for ``name``: one of
    its own, or a wildcard at any parent, which answers for names below it
    that hold no record (RFC 4592). Counted wherever one may answer, so a
    check that something answers here never takes it for unrouted."""

    routed = read_once("paths.routed", lambda: frozenset(routed_names()))
    labels = name.split(".")
    return name in routed or any(f"*.{'.'.join(labels[at:])}" in routed for at in range(1, len(labels)))


def unanswered(hostname: str) -> Reading:
    """Whether nothing answers at ``hostname``. Only a name in a domain HQ
    knows can be said to have no record, once everything that could hold one
    was read; what answers below a wildcard is no one name's to say."""

    name = normalized_hostname(hostname)
    if "*" in name:
        return Reading.unavailable(worded("HQ cannot tell what answers under a wildcard"))
    if _answers_at(name):
        return Reading.unmet()
    if not any(in_zone(name, zone) for zone in read_once("paths.zones", zone_names)):
        return Reading.unavailable(worded("That name is in no domain HQ reads"))
    return Reading.met() if reads_every_route("dns", name=name) else Reading.unavailable()


def _edge_served(kind: str) -> tuple[str, ...]:
    """The names readings serve as a proxied record of ``kind`` (``fronted_as``)."""

    return readings().hostnames(fronted_as=kind)


def reads_every_route(*facets: str, name: str = "") -> bool:
    """Whether the routes this install has of ``facets`` were read whole
    (``reads_routes``), and one kind at least of each, so ``name``, or a
    container, nothing routes to is known to be unrouted, not merely unseen."""

    return reads_routes(*facets, name=name) and not any(
        all(map(why_unread, _kinds(facet))) for facet in facets or _ALSO_ROUTED
    )


def reads_routes(*facets: str, name: str = "") -> bool:
    """Whether each kind of ``facets``, else DNS and proxies, this install has
    that can route a name was read whole: for a claim that stands on its own
    evidence where the install has no proxy, or no DNS, for HQ to read."""

    return all(
        reads_whole((*_kinds(facet), *_reading_kinds(_ALSO_ROUTED[facet])), name=name)
        for facet in facets or _ALSO_ROUTED
    )


# The readings that route a name for a facet beside the kinds HQ declares.
_ALSO_ROUTED = {"dns": lambda spec: spec.fronted_as, "proxy": lambda spec: spec.facet == "proxy" or spec.forwards}


@projected
def reads_whole(kinds: tuple[str, ...], *, name: str = "", addresses: tuple[str, ...] = (), through: str = "") -> bool:
    """Whether each of ``kinds`` this install has was read through every
    connection that reads it, or the one ``through`` names, so what none lists
    is known not to be there: a read one connection or one zone refused lists
    less than there is, unless it is another's than ``name``'s or the
    machine's at ``addresses``."""

    held = tuple(kind for kind in kinds if here((kind,)))
    return not any(map(why_unread, held)) and not any(
        _hides(refused, name, addresses)
        for refused in part_refusals(held)
        if not through or refused.connection_ref in ("", through)
    )


def _hides(refused: RefusedPart, name: str, addresses: tuple[str, ...]) -> bool:
    """Whether ``refused`` could have held a record about ``name`` or the
    machine at ``addresses``. A part of a proxy's reading is routes of its
    own; any other's part is only more of a record that was read."""

    if refused.part.name != WHOLE and refused.kind not in _reading_kinds(lambda spec: spec.facet == "proxy"):
        return False
    if refused.address:
        return not addresses or refused.holds(addresses)
    return not name or refused.covers(name)


def _about(hostname: str, **filters: Any) -> tuple[Joined, ...]:
    return readings().about(Subject.of(hostnames=(hostname,)), **filters)


def _reading_source(joined: Joined) -> HopSource:
    return HopSource(joined.kind, joined.connection_ref, joined.observed_at)


def _reading_kinds(test) -> tuple[str, ...]:
    return tuple(kind for kind, spec in OBSERVATIONS.items() if test(spec))


def _reading_gap(kinds: Iterable[str], name: str = "") -> str:
    """Why a kind that could answer this hop was not read: the whole kind, or,
    for ``name``, a part of it refused where the name is."""

    kinds = tuple(kinds)
    whole = next((reason for kind in kinds if (reason := why_unread(kind))), "")
    if whole or not name:
        return whole

    return next((refused.phrase for refused in refusals_about(Subject.of(hostnames=(name,)), kinds)), "")


# ----- The walk --------------------------------------------------------------


def path_to(hostname: str) -> ServicePath:
    """Every route a request for ``hostname`` can take, from what HQ reads."""

    name = normalized_hostname(hostname)
    return _path(name)


@projected
def _path(name: str) -> ServicePath:
    if not is_hostname(name):
        return ServicePath(name, (), ("Not a host name.",))
    observed = observers(name)
    routes = _to_hq(name, tuple(route for route in _routes(name, depth=0) if route.hops))
    if routes:
        return ServicePath(name, routes, observed=observed)
    return ServicePath(name, (), _no_route(), observed=observed)


def _no_route() -> tuple[str, ...]:
    """Why no route was walked: the DNS kinds read that name nothing, then each
    kind not read and why."""

    kinds = _kinds("dns")
    gaps = tuple(reason for kind in kinds if (reason := why_unread(kind)))
    read = [HopSource(kind).label for kind in kinds if not why_unread(kind)]
    if not read:
        return gaps
    if not gaps:
        return ("HQ found no DNS record for this host.",)
    return (f"No {' or '.join(lower_first(label) for label in read)} names this host.", *gaps)


def observers(name: str) -> tuple[Hop, ...]:
    """The readings that name ``name`` as something that answers, as hops."""

    found = []
    for joined in _about(name):
        if not joined.spec.names_services:
            continue
        target = joined.spec.redirects_to(joined.record) if joined.spec.redirects else ""
        found.append(
            Hop(
                "observed",
                joined.relation,
                joined.title,
                entity_link(joined.kind, "", record=joined.record),
                detail=target,
                source=_reading_source(joined),
            )
        )
    return tuple(found)


def _routes(name: str, *, depth: int) -> list[Route]:
    found = []
    for kind in _kinds("dns"):
        for row in _rows(kind).get(name, ()):
            route = Route(dns_label(kind), tuple(_from_dns(name, row, depth)))
            found.append(route)
            found.extend(_forwards(route))
        found.extend(Route(dns_label(kind), _at_edge(name, kind, joined)) for joined in _fronted_as(name, kind))
    return found


def _fronted_as(name: str, kind: str) -> tuple[Joined, ...]:
    return tuple(joined for joined in _about(name) if joined.spec.fronted_as == kind and name in joined.on.hostnames)


def _at_edge(name: str, kind: str, joined: Joined) -> tuple[Hop, ...]:
    """A name a reading's provider serves as a proxied record of ``kind``: its
    record, kept by the provider, then the edge, which ends the path."""

    source = _reading_source(joined)
    record = Hop("dns", dns_label(kind), joined.label, detail="Proxied", source=source)
    return (record, *_edge(name, kind, source)[0])


def _forwards(route: Route) -> list[Route]:
    """The TCP and UDP forwards on the ingress a route reaches, one route each.

    A forward listens on the ingress's machine, so the name reaches it on its
    port. Only the ingress's own connection's forwards, read, count.
    """

    found_at = ((at, hop.source) for at, hop in enumerate(route.hops) if hop.step == "ingress" and hop.source)
    if (ingress := next(found_at, None)) is None:
        return []
    at, source = ingress
    provider = PROVIDERS.get(source.kind)
    connections = frozenset(provider.connection_providers) if provider else frozenset()
    before = route.hops[:at]
    found = []
    for kind, spec in OBSERVATIONS.items():
        if not spec.forwards or spec.facet or spec.provider not in connections:
            continue
        for joined in _forward_records(kind, source.connection):
            target = spec.upstream(joined.record, "")
            if not target:
                continue
            port = spec.listens_on(joined.record)
            hop = Hop(
                "ingress",
                spec.label,
                f"port {port}" if port else "",
                detail=joined.title,
                source=_reading_source(joined),
            )
            found.append(Route(joined.title, (*before, hop, *_upstream(target)), port=port))
    return found


def _forward_records(kind: str, connection: str) -> tuple[Joined, ...]:
    """Every stored record of a forwarding kind read through ``connection``."""

    return tuple(
        joined
        for joined in readings().of(OBSERVATIONS[kind].record)
        if not connection or joined.connection_ref in ("", connection)
    )


def _answer(row: _Row) -> str:
    origin = PROVIDERS[row.kind].origin
    return "" if origin is None else str(read_spec(row.kind, row.spec, origin) or "")


def _from_dns(name: str, row: _Row, depth: int) -> list[Hop]:
    answer = _answer(row)
    fronted = PROVIDERS[row.kind].in_front(row.spec)
    record_type = str(row.spec.get("record_type", "") or "")
    hops = [
        Hop(
            "dns",
            dns_label(row.kind),
            answer,
            pointing_at(row.link, answer),
            detail=dotted(record_type, "Proxied" if fronted else ""),
            source=row.source,
        )
    ]
    if fronted:
        edge, done = _edge(name, row.kind, row.source)
        hops.extend(edge)
        if done:
            return hops
    operator = _edge_operator(row.kind) if fronted else ""
    hops.extend(_from_answer(name, answer, fronted=fronted, depth=depth, edge=operator))
    return hops


def _edge(name: str, kind: str, source: HopSource) -> tuple[list[Hop], bool]:
    """The provider a record of ``kind`` puts in front of the name, and whether
    it ends the path."""

    overlays = tuple(
        (joined.relation, entity_link(joined.kind, "", record=joined.record))
        for joined in _about(name)
        if not joined.facet and not joined.spec.redirects and joined.spec.names_services
    )
    terminal = _redirect(name) or _served(name) or _tunnel(name)
    hop = Hop(
        "edge",
        "Edge",
        _edge_operator(kind),
        overlays=overlays,
        source=source,
        certificate=_edge_certificate(name, kind),
        # Whether the edge redirects the name is unknown while a connected
        # redirect reading, or a part of one, is refused.
        unread="" if terminal else _refused_gap(_redirect_kinds(), name),
    )
    if terminal:
        return [hop, *terminal], True
    return [hop], False


def _refused_gap(kinds: tuple[str, ...], name: str) -> str:
    """``_reading_gap`` for kinds a connection reads; "" where none does."""

    read = tuple(kind for kind in kinds if snapshots_of(kind))
    return _reading_gap(read, name) if read else ""


def _redirect_kinds(*, at_ingress: bool = False) -> tuple[str, ...]:
    """Redirect readings answered at the edge, or at a machine's ingress."""

    return _reading_kinds(lambda spec: spec.redirects and (spec.facet == "proxy") == at_ingress)


def _edge_operator(kind: str) -> str:
    """Who answers in front of the name: the fronting kind's connection provider."""

    return operator_label(kind) or kind_label(kind)


def _edge_certificate(name: str, fronting_kind: str) -> Certificate:
    kinds = _reading_kinds(lambda spec: spec.facet == "certificate" and spec.fronted_by == fronting_kind)
    found = _about(name, kinds=kinds)
    if found:
        return _certificate_of("Edge", found)
    gap = _reading_gap(kinds)
    return Certificate("Edge", unread=gap or "no edge certificate HQ reads covers this name")


def _certificate_of(role: str, found: tuple[Joined, ...]) -> Certificate:
    """One certificate from the readings covering a name: every issuer, the earliest expiry."""

    dated = [(when, joined) for joined in found if (when := moment(joined.expires))]
    earliest = min(dated, key=lambda pair: pair[0])[1] if dated else found[0]
    return Certificate(
        role,
        name=found[0].title,
        issuer=", ".join(dict.fromkeys(joined.issuer for joined in found if joined.issuer)),
        expiry=earliest.expiry,
        source=_reading_source(found[0]),
    )


def _redirect(name: str, *, at_ingress: bool = False) -> list[Hop]:
    """A redirect answering for the name: at the edge, or at the machine's ingress."""

    for joined in _about(name, kinds=_redirect_kinds(at_ingress=at_ingress)):
        target = joined.spec.redirects_to(joined.record)
        if target:
            return [
                Hop(
                    "redirect",
                    joined.relation,
                    target,
                    entity_link("service", target),
                    detail=str(joined.spec.redirect_status(joined.record) or ""),
                    source=_reading_source(joined),
                    certificate=_ingress_certificate(name) if at_ingress else None,
                )
            ]
    return []


def _not_found(name: str) -> list[Hop]:
    """An ingress that answers the name with 404 on purpose."""

    for joined in _about(name, facets=("proxy",)):
        spec = joined.spec
        if spec.redirects or spec.forwards:
            continue
        return [
            Hop(
                "origin",
                "Answers 404",
                "",
                entity_link(joined.kind, "", record=joined.record),
                detail=joined.label,
                source=_reading_source(joined),
                certificate=_ingress_certificate(name),
            )
        ]
    return []


def _ingress_certificate(name: str) -> Certificate | None:
    """The certificate an ingress reading says it serves the name with."""

    kinds = _reading_kinds(lambda spec: spec.facet == "certificate" and not spec.fronted_by)
    found = _about(name, kinds=kinds)
    return _certificate_of("Served", found) if found else None


def _served(name: str) -> list[Hop]:
    """A reading that serves the name itself: a Worker."""

    for joined in _about(name, facets=("runtime",)):
        return [
            Hop(
                "served",
                joined.label,
                joined.title,
                entity_link(joined.kind, "", record=joined.record),
                detail=joined.relation,
                source=_reading_source(joined),
            )
        ]
    return []


def _tunnel(name: str) -> list[Hop]:
    for joined in _about(name, facets=("proxy",)):
        if not joined.spec.forwards:
            continue
        upstream = joined.spec.upstream(joined.record, name)
        hops = [
            Hop(
                "ingress",
                joined.label,
                joined.title,
                entity_link(joined.kind, "", record=joined.record),
                detail=joined.relation,
                source=_reading_source(joined),
            )
        ]
        if upstream:
            hops.extend(_upstream(_endpoint(upstream), joined.on.addresses or joined.keys.addresses))
        return hops
    return []


def _endpoint(value: str) -> str:
    """``host:port`` from a URL or an endpoint."""

    text = str(value or "")
    if "://" in text:
        text = text.split("://", 1)[1].split("/", 1)[0]
    return text


def _from_answer(name: str, answer: str, *, fronted: bool, depth: int, edge: str = "") -> list[Hop]:
    """From the address or name a record answers with, to what serves ``name``."""

    host = host_of(answer)
    network = network_of(host)
    if not network:
        return _alias(name, host, depth=depth)
    if is_documentation(host):
        return [_placeholder(name, host, fronted=fronted, edge=edge)]
    # Named by the address it is reached at there, the one value the step has.
    hops = [Hop("network", NETWORKS.get(network, network), host, detail=host)]
    machine = _machine(host)
    if machine is None:
        hops.append(
            Hop(
                "machine",
                "Machine",
                host,
                unread=f"not read: machine, because no machine HQ knows has the address {host}",
            )
        )
        return hops
    hops.append(machine)
    hops.extend(_ingress(name, behind_edge=fronted, on=machine.name))
    return hops


def _placeholder(name: str, host: str, *, fronted: bool, edge: str = "") -> Hop:
    if fronted:
        gap = _reading_gap(_redirect_kinds(), name)
        # Named for who answers, since that is what "runs on" asks: the edge
        # itself, with nothing behind it.
        return Hop(
            "origin",
            edge or "The edge",
            host,
            detail="A documentation address: the edge answers, nothing behind it does.",
            unread=gap,
        )
    # That nothing answers there is the service's fault (``services._points_nowhere``), said once.
    return Hop("origin", "Parked", host)


def _alias(name: str, target: str, *, depth: int) -> list[Hop]:
    """A record answering with another name: that name's path, or who runs it."""

    target = normalized_hostname(target)
    if not target:
        return []
    served = _served(target)
    if served:
        return served
    if depth < MAX_ALIASES and target != name:
        routes = _routes(target, depth=depth + 1)
        if routes:
            return [
                Hop("alias", "Alias of", target, entity_link("service", target)),
                *routes[0].hops,
            ]

    return [
        Hop(
            "external",
            "Served outside",
            operator(target),
            detail=target,
        )
    ]


def _machine(address: str) -> Hop | None:
    link = machine_link(address, at=_whereabouts(whereabouts))
    if link is None:
        return None
    return Hop("machine", "Machine", link.name, link.link, detail=address, source=_machine_source(link.name))


def _machine_source(name: str) -> HopSource | None:
    """Where HQ knows a machine from: its tailnet reading, else its declaration."""

    machine = next((item for item in machines.machine_catalog() if item.name == name), None)
    if machine is None:
        return None
    presence = machine.presence
    if presence is not None:
        return HopSource(TAILNET_KIND, "", presence.observed_at)
    return HopSource("machine", declared=machine.declaration) if machine.declaration else None


def _container_reading(name: str, host: str) -> tuple[HopSource | None, Listed[str]]:
    """The container reading that lists ``name`` on ``host``, and what it says
    is running: how long it has been up, the commit it runs, and whether that
    is current and safe, as the step's line under its name."""

    machine = next((item for item in machines.machine_catalog() if item.name == host), None)
    running = next((item for item in machine.containers if item.name == name), None) if machine else None
    if running is None or running.state is ContainerState.UNLISTED:
        return None, Listed()
    found = container_on(machine, running)
    # The standing says what the deploy verified and more: a newer release
    # out, or an advisory against this version.
    said = dotted(found.uptime, short_commit(found.commit), found.standing.summary if running.image else "")
    return HopSource(CONTAINER_KIND, running.connection_ref, running.observed_at), said


def _whereabouts(build):
    return read_once("paths.whereabouts", build)


def _ingress(name: str, *, behind_edge: bool, on: str = "") -> list[Hop]:
    """The proxy that answers for ``name`` on the machine ``on``, then what it forwards to."""

    for row in routing(name, "proxy"):
        hop = Hop(
            "ingress",
            row.source.label,
            row.declaration or row.source.declared or row.source.connection or row.source.label,
            pointing_at(row.link, _answer(row)),
            detail=_answer(row),
            source=row.source,
            certificate=_served_certificate(name, row, "Origin" if behind_edge else "Served"),
            admits=_admits(row),
        )
        return [hop, *_upstream(_answer(row), on=on)]
    answered = _redirect(name, at_ingress=True) or _not_found(name)
    if answered:
        return answered
    gap = _reading_gap(_kinds("proxy"))
    if gap:
        return [Hop("ingress", "Ingress", unread=gap)]
    return []


def _admits(row: _Row) -> str:
    """The network the proxy record's access list admits requests from."""

    read = PROVIDERS[row.kind].ingress_policy
    return admitted_network(read(row.record)) if read is not None and row.record is not None else ""


def _served_certificate(name: str, row: _Row, role: str) -> Certificate:
    declared = _declared_served(name, role)
    if declared is not None:
        return declared
    provider = PROVIDERS[row.kind]
    if provider.served_certificate is not None and row.record is not None:
        served = provider.served_certificate(row.record)
        if served is not None and served.unread:
            return Certificate(role, unread=f"not read: {role} certificate, because {served.unread}")
        if served is not None:
            return Certificate(
                role,
                name=served.name,
                issuer=served.issuer,
                expiry=expiry_phrase(served.expires_on) if served.expires_on else "",
                source=row.source,
                left=_days_left(served.expires_on),
            )
    reason = (
        f"{row.source.label} does not report the certificate it serves"
        if provider.served_certificate is None
        else f"{row.source.label} reports no certificate for this name"
    )
    return Certificate(role, unread=f"not read: {role} certificate, because {reason}")


def _days_left(when: datetime | None) -> str:
    if when is None:
        return ""
    days = days_until(when)
    return expiry_words(when) if days < 0 else f"{Span(timedelta(days=days))} left"


def _declared_served(name: str, role: str) -> Certificate | None:
    """The certificate HQ declares for the name, as HQ knows it.

    Its issuer and expiry are HQ's own record of what it issued or uploaded,
    and the controller checks each name it installs for, so whether the name
    serves it is a reading too. A name that serves something else says so
    rather than showing the declaration as if it were in place.
    """

    keys = services.certificates_serving(name)
    resource = next((item for item in enabled_resources() if keys and item.key == keys[0]), None)
    if resource is None:
        return None
    held, expires = served(resource), certificate_expires(resource)
    source = HopSource(resource.kind, observed_at=resource.last_observed_at)
    checked = next(
        (check for check in (held.consumers if held else ()) if normalized_hostname(check.domain) == name),
        None,
    )
    named = record_name(resource.kind, resource.spec or {}, resource.key)
    if checked is not None and checked.matches_expected is False:
        return Certificate(
            role,
            source=source,
            unread=f"not verified: {name} serves a certificate other than {named}",
            record=resource.key,
        )
    return Certificate(
        role,
        name=named,
        issuer=held.issuer if held else "",
        expiry=expiry_phrase(expires) if expires else "",
        source=source,
        record=resource.key,
        serves=name,
        left=_days_left(expires),
        verified_fingerprint=checked.fingerprint_sha256 if checked is not None and checked.matches_expected else "",
    )


def _upstream(address: str, connector: tuple[str, ...] = (), on: str = "") -> list[Hop]:
    if not address:
        return []
    host, _port = split_endpoint(address)
    at = _whereabouts(whereabouts)
    origin = locate(address, at=at, near=on)
    if not origin.host and network_of(host) == "loopback" and connector:
        origin = locate(connector[0], at=at)
    hops = [Hop("upstream", "Forwards to", address)]
    if origin.host:
        hops.append(
            Hop(
                "machine",
                "Machine",
                origin.host,
                entity_link("machine", origin.host),
                source=_machine_source(origin.host),
            )
        )
    if origin.container:
        source, running = _container_reading(origin.container, origin.host)
        # Its page, when a declaration watches it, as every other hop names
        # its page.
        watcher = container_watchers().get((origin.host, origin.container), ("", False))[0]
        hops.append(
            Hop(
                "container",
                "Container",
                origin.container,
                # Named as the container, not its declaration's key: the machine
                # is the hop before it, and the key would say it again.
                entity_link("resource", watcher, label=origin.container) if watcher else None,
                source=source,
                detail=running,
            )
        )
    return hops


# ----- HQ itself -------------------------------------------------------------


def hq_path(request: Any = None, *, found: Any = None) -> ServicePath | None:
    """HQ's own path; for a request, from the caller's device, each hop joined
    to what the request shows (``request.path.joined``), with ``found`` its
    ``request.connection.Connection``. Only ``request_path`` asks with one, so
    every page that draws a request's path draws the one it reads.
    """

    own = hq_service(catalog=machines.machine_catalog())
    if own is None:
        return None
    walked = path_to(_asked_for(request, own))
    if request is None:
        return walked

    return request_path.joined(walked, request, found)


def _asked_for(request: Any, own: Any) -> str:
    """The name the request asked for when it is one of HQ's, else HQ's first."""

    if request is None:
        return own.hostname

    host = normalized_hostname(split_host_port(request.get_host())[0])
    return host if host in own.hostnames else own.hostname


def _to_hq(name: str, routes: tuple[Route, ...]) -> tuple[Route, ...]:
    """Routes to one of HQ's own names, each ending at HQ; one via HQ's machine
    when no DNS answer leads there."""

    own = hq_service(catalog=machines.machine_catalog())
    if own is None or name not in own.hostnames:
        return routes
    if not routes:
        machine = (Hop("machine", "Machine", own.machine, entity_link("machine", own.machine)),) if own.machine else ()
        routes = (Route("HQ", machine),)
    return tuple(Route(route.via, (*route.hops, _hq_hop(own))) for route in routes)


def _hq_hop(own: Any) -> Hop:
    at, port = listens_at()
    served = ", ".join(at)
    return Hop(
        "hq",
        "HQ",
        own.label or own.hostname,
        entity_link("service", own.hostname),
        detail=f"Answering at {served}:{port}" if served and port else "",
    )
