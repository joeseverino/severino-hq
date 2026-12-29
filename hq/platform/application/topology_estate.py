"""Machines, services and domains as nodes of their own, and the readings between them.

The estate is the hub of the topology; how nodes fold and readings become edges
is docs/Derived-Facts.md#topology. Resolution is the machine catalog's own
index, the service catalog and the zone inventory, never a match on labels
alone, so what an extension reaches that is none of these stays a target.
"""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import combinations, product
from typing import Any

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord
from hq.domains.control_plane.providers import PROVIDERS, read_spec, record_spec
lazy from hq.domains.control_plane.observations.join_keys import container_key
lazy from hq.domains.control_plane.observations.portainer import CONTAINER_KIND

from .action_links import open_link
from .connections.lifecycle import UNREPORTED_NODE, Lifecycle
from .entity_links import EntityLink, entity_link, firewall_rule_link
from .facts import Joined, Subject, readings, snapshots_of, stands
from .inventory import record_identity
from .labels import capfirst
from .machines import connections_inside, machine_catalog, machine_index, served_by
from .paths import path_to
from .projection import iso
from .references import Kind
from .tone import Tone
from .topology_model import (
    RELATIONS,
    TopologyEdge,
    TopologyNode,
    derived_id,
    edge_between,
    gate_covers,
    newest_stamp,
)
lazy from . import certificate_expiry, machine_ports, reading_facts, restart_flow, tailnet_device_findings
lazy from .findings import (
    contradiction as contradiction_findings,
    filesystem as filesystem_findings,
    health as health_findings,
    render_status as render_status_findings,
    unit as unit_findings,
)
lazy from .hq_self import hq_service, sign_in_hostname
lazy from .machines import declares_host
lazy from .service_facets import zone_holding
lazy from .service_list import listed_services
lazy from .zones import zone_reads

# Derived node kinds that only stand for a machine something mentioned: a
# controller is the machine it runs on, a target is the machine it reaches.
_FOLDS_INTO_MACHINE = {"controller": "Runs the controller", "target": RELATIONS["stands_for"].inverse}
# How one kept apart by its gate joins the node it names instead.
_JOINS_WHEN_KEPT = {"controller": "runs_on", "target": "stands_for", "resource": "stands_for"}


def machine_node(value: Any) -> str:
    """The node of the machine a name, an address or a tailnet device's key stands for, or ""."""

    found = machine_index().of(value)
    return Kind.MACHINE.of(found.name) if found else ""


@dataclass
class _Estate:
    subjects: dict[str, Subject]
    # When a reading or an inventory record describing each node was taken.
    seen: dict[str, list[str]] = field(default_factory=dict)

    def saw(self, node_id: str, *moments: Any) -> None:
        """Record when something describing ``node_id`` was read."""

        stamps = self.seen.setdefault(node_id, [])
        for moment in moments:
            if isinstance(moment, datetime):
                stamps.append(moment.isoformat())
            elif moment:
                stamps.append(str(moment))


def add_estate(
    nodes: dict[str, TopologyNode],
    edges: dict[str, TopologyEdge],
    resources: tuple[Any, ...],
) -> dict[str, Subject]:
    """Add estate nodes, fold what names them, and draw reading edges.

    Returns each estate node's join keys, by node id.
    """

    estate = _machines(nodes, edges)
    zones = _zones(nodes, resources, estate)
    _zone_edges(nodes, edges, resources, zones)
    _services(nodes, edges, estate, zones)
    _certificates(nodes, estate, resources)
    _fold(nodes, edges, estate, resources)
    _installs(nodes, edges, resources)
    _hosted(nodes, edges, resources, estate)
    _reading_edges(nodes, edges, estate)
    _connects_edges(edges, estate)
    _serving_edges(nodes, edges, estate)
    _firewall_edges(nodes, edges, estate)
    _derived_from_readings(nodes, estate)
    _observed(nodes, edges, estate)
    return dict(estate.subjects)


def _observed(nodes, edges, estate: _Estate) -> None:
    """Each estate node's newest reading, record or declaration observation."""

    for edge in edges.values():
        if edge.kind in {"served_through", "runs_in"} and edge.target in nodes:
            estate.saw(edge.source, nodes[edge.target].observed_at)
    for node_id, stamps in estate.seen.items():
        node = nodes.get(node_id)
        if node is None:
            continue
        stamp = newest_stamp(node.observed_at, *stamps)
        if stamp != node.observed_at:
            nodes[node_id] = replace(node, observed_at=stamp)


def _machines(nodes, edges) -> _Estate:
    catalog = machine_catalog()
    connections: dict[str, list[str]] = {}
    for node in nodes.values():
        if node.kind == "connection":
            connections.setdefault(node.connection_ref, []).append(node.id)
    subjects: dict[str, Subject] = {}
    for machine in catalog:
        node_id = Kind.MACHINE.of(machine.name)
        nodes[node_id] = TopologyNode(
            id=node_id,
            kind="machine",
            label=machine.name,
            subtitle=machine.role or "Machine",
            status=machine.state.tone,
            status_label=capfirst(machine.state),
            url=machine.url,
            kind_key="machine",
            actions=open_link(machine.name, machine.url),
        )
        # The connections the catalog says reach it, the same answer as the
        # machine list's "Reached through".
        for ref in machine.reached_by:
            for connection_id in connections.get(ref, ()):
                relation = edge_between(connection_id, node_id, "reaches")
                edges[relation.id] = relation
        subjects[node_id] = machine.subject
    estate = _Estate(subjects=subjects)
    # Its device reading, its telemetry and its containers.
    for machine in catalog:
        estate.saw(
            Kind.MACHINE.of(machine.name),
            machine.presence.observed_at if machine.presence is not None else None,
            machine.telemetry_observed_at,
            *(item.observed_at for item in machine.containers),
        )
    return estate


def _zones(nodes, resources, estate: _Estate) -> tuple[str, ...]:
    names, read = zone_reads(resources)
    for name in names:
        estate.saw(Kind.ZONE.of(name), *read.get(name, ()))
        node_id = Kind.ZONE.of(name)
        url = entity_link("zone", name).url
        nodes[node_id] = TopologyNode(
            id=node_id,
            kind="zone",
            label=name,
            subtitle="Domain",
            url=url,
            kind_key="zone",
            actions=open_link(name, url),
        )
        # Every name under the domain: its Access applications and edge
        # certificates are the domain's as much as any one service's.
        estate.subjects[node_id] = Subject.of(zones=(name,))
    return names


def _zone_edges(nodes, edges, resources, zones: tuple[str, ...]) -> None:
    """A domain to every record that says it is in one, or names a host under it."""

    for resource in resources:
        provider, record, spec = PROVIDERS.get(resource.kind), Kind.RESOURCE.of(resource.key), resource.spec or {}
        if provider is None or record not in nodes:
            continue
        hosts = read_spec(resource.kind, spec, provider.hostnames) if provider.hostnames else None
        names = (spec.get("zone"), *(hosts or ()))
        for zone in {zone_holding(normalized_hostname(name), zones) for name in names} - {""}:
            relation = edge_between(Kind.ZONE.of(zone), record, "secured_by" if provider.covers else "records")
            edges[relation.id] = relation


# What a service node is called under its name, by the service's mark.
_SERVICE_SUBTITLES = {"observed": "Service not in HQ"}


def _services(nodes, edges, estate: _Estate, zones: tuple[str, ...]) -> None:
    own = hq_service()
    for service in listed_services():
        node_id = Kind.SERVICE.of(service.hostname)
        nodes[node_id] = TopologyNode(
            id=node_id,
            kind="service",
            label=service.hostname,
            subtitle=(
                own.label if service.is_hq and own is not None else _SERVICE_SUBTITLES.get(service.mark, "Service")
            ),
            status=service.base_health.tone,
            status_label=service.base_health.label,
            serves_site=service.path.serves_site,
            detail=service.faults[0] if service.faults else "",
            url=service.url,
            kind_key="service",
            facts=tuple((contradiction_findings.SERVICE_FAULT, fault) for fault in service.faults),
            actions=open_link(service.hostname, service.url),
        )
        estate.subjects[node_id] = Subject.of(
            hostnames=(
                service.hostname,
                *service.aliases,
                *(own.hostnames if service.is_hq and own is not None else ()),
            )
        )
        estate.saw(
            node_id,
            *(facet.observed.observed_at for facet in service.facets if facet.observed),
        )
        for claim in service.claims:
            if Kind.RESOURCE.of(claim.resource_key) in nodes:
                covers = PROVIDERS[claim.kind].covers
                by = "runs_in" if claim.kind == CONTAINER_KIND else "served_with" if covers else "served_through"
                relation = edge_between(node_id, Kind.RESOURCE.of(claim.resource_key), by)
                edges[relation.id] = relation
        for host, certificate in service.path.certified_at:
            met_at = machine_node(host)
            if met_at and Kind.RESOURCE.of(certificate) in nodes:
                relation = edge_between(Kind.RESOURCE.of(certificate), met_at, "served_at")
                edges[relation.id] = relation
        machine = machine_node(service.answers.machine)
        if machine:
            relation = edge_between(node_id, machine, "runs_on")
            edges[relation.id] = relation
        zone = zone_holding(service.hostname, zones)
        if zone:
            relation = edge_between(Kind.ZONE.of(zone), node_id, "contains")
            edges[relation.id] = relation
    _redirect_edges(nodes, edges)
    _sign_in_edges(nodes, edges)


def _sign_in_edges(nodes, edges) -> None:
    """HQ's own service to the one it signs people in through, which serves
    the name of its issuer."""

    issuer = Kind.SERVICE.of(sign_in_hostname())
    for service in listed_services():
        own = Kind.SERVICE.of(service.hostname)
        if service.is_hq and issuer in nodes and issuer != own:
            relation = edge_between(own, issuer, "signs_in")
            edges[relation.id] = relation


def _redirect_edges(nodes, edges) -> None:
    """A service whose name a reading redirects to another service's name."""

    for node_id in [key for key, node in nodes.items() if node.kind == "service"]:
        target = path_to(nodes[node_id].label).redirects_to
        if target and Kind.SERVICE.of(target) in nodes:
            relation = edge_between(node_id, Kind.SERVICE.of(target), "redirects_to")
            edges[relation.id] = relation


def _certificates(nodes, estate: _Estate, resources) -> None:
    """A node for each certificate, made from its own record."""

    for resource in resources:
        node_id, record = Kind.CERTIFICATE.of(resource.key), nodes.get(Kind.RESOURCE.of(resource.key))
        if record is not None and stood_for(resource) == node_id:
            nodes[node_id] = replace(
                record, id=node_id, kind="certificate", kind_key="certificate", facts=(), actions=(), presses=()
            )


def _installs(nodes, edges, resources) -> None:
    """A certificate to each connection it is installed through (its
    ``install_on``), as the one edge between the two: the reads edge an
    install record brought along says less."""

    by_ref, _by_provider = _reader_index(nodes)
    for resource in resources:
        certificate = Kind.CERTIFICATE.of(resource.key)
        refs = (resource.spec or {}).get("install_on") or () if certificate in nodes else ()
        for connection_id in (each for ref in refs for each in by_ref.get(ref, ())):
            pair = {certificate, connection_id}
            for said in [key for key, edge in edges.items() if {edge.source, edge.target} == pair]:
                del edges[said]
            relation = edge_between(certificate, connection_id, "installs")
            edges[relation.id] = relation


def _fold(nodes, edges, estate: _Estate, resources) -> None:
    """Move what names an estate node onto it: a controller and a target, and
    each record of the real thing a node stands for, which attaches to it.

    Only onto a node whose readers may be told of it: one a gated family
    names stays a node of its own, under its gate, joined to the node it
    names, so what it carries reaches nobody that node's gate admits.
    """

    named = _named_estate_nodes(nodes, estate) | {
        Kind.RESOURCE.of(each.key): into
        for each in resources
        if Kind.RESOURCE.of(each.key) in nodes and (into := stood_for(each)) in nodes
    }
    folded: dict[str, str] = {}
    for node_id, into in named.items():
        if gate_covers(nodes[into].read_capabilities, nodes[node_id].read_capabilities):
            folded[node_id] = into
        else:
            relation = edge_between(node_id, into, _JOINS_WHEN_KEPT[nodes[node_id].kind])
            edges[relation.id] = relation
    for node_id, into in folded.items():
        node, host = nodes[node_id], nodes[into]
        estate.saw(into, node.observed_at)
        if node.kind == "resource":
            nodes[into] = replace(host, records=(*host.records, node))
            continue
        facts = host.facts
        if host.kind == "machine":
            fact = (_FOLDS_INTO_MACHINE[node.kind], node.label)
            facts = facts + ((fact,) if fact not in facts else ())
        nodes[into] = replace(
            host,
            facts=facts,
            actions=host.actions + _carried(node.actions, host.actions),
            presses=tuple(dict.fromkeys((*host.presses, *node.presses))),
        )
    if not folded:
        return
    moved: dict[str, TopologyEdge] = {}
    for edge in edges.values():
        source = folded.get(edge.source, edge.source)
        target = folded.get(edge.target, edge.target)
        if source == target:
            continue
        relation = replace(
            edge,
            id=derived_id(Kind.EDGE, source, target, edge.kind),
            source=source,
            target=target,
        )
        moved[relation.id] = relation
    edges.clear()
    edges.update(moved)
    for node_id in folded:
        del nodes[node_id]


def _carried(actions, held) -> tuple:
    """What a folded node's ``actions`` add to the ``held`` actions of the node
    it folds into. A controller's or target's "open" stands in for a page it
    lacks, so a host with a page of its own keeps only its own."""

    opens = any(action.name == "open" for action in held)
    return tuple(
        action
        for action in actions
        if not (opens and action.name == "open") and all(existing.url != action.url for existing in held)
    )


def stood_for(resource: Any) -> str:
    """The node of the real thing ``resource`` is a record of
    (``ProviderSpec.stands_for``), or "" for a record that is a thing of its own."""

    provider = PROVIDERS.get(resource.kind)
    if provider is None or provider.stands_for is None:
        return ""
    kind, name = provider.stands_for(resource.key, resource.spec or {})
    if not name:
        return ""
    if kind == "machine":
        return machine_node(name)
    return Kind.ZONE.of(normalized_hostname(name)) if kind == "zone" else Kind.CERTIFICATE.of(name)


def _named_estate_nodes(nodes, estate: _Estate) -> dict[str, str]:
    """Each controller and target that names an estate node, and that node."""

    named: dict[str, str] = {}
    for node_id, node in nodes.items():
        if node.kind not in _FOLDS_INTO_MACHINE:
            continue
        machine = machine_node(node.label)
        if machine:
            named[node_id] = machine
            continue
        if node.kind != "target":
            continue
        name = normalized_hostname(node.label)
        for candidate in (Kind.SERVICE.of(name), Kind.ZONE.of(name)):
            if candidate in nodes:
                named[node_id] = candidate
                break
    return named


def _hosted(nodes, edges, resources, estate: _Estate) -> None:
    """What declares the machine it runs on, and the connection holding each
    declaration's live record."""

    _runs_edges(nodes, edges, resources, estate)
    _container_subjects(nodes, resources, estate)
    _holder_edges(nodes, edges, resources)


def _container_subjects(nodes, resources, estate: _Estate) -> None:
    """A declared container's join key, so every reading that names it (its
    networks, mounts, image, runtime, compose project) joins to it as it
    joins to its machine."""

    for resource in resources:
        node_id = Kind.RESOURCE.of(resource.key)
        if resource.kind != CONTAINER_KIND or node_id not in nodes:
            continue
        spec = resource.spec or {}
        host = machine_node(spec.get("host"))
        names = {spec.get("host"), nodes[host].label if host in nodes else ""}
        estate.subjects[node_id] = Subject.of(
            containers=(container_key(name, spec.get("name")) for name in names if name)
        )


def _runs_edges(nodes, edges, resources, estate: _Estate) -> None:
    for resource in resources:
        resource_id = Kind.RESOURCE.of(resource.key)
        if resource_id not in nodes or not declares_host(resource.kind):
            continue
        host = machine_node((resource.spec or {}).get("host"))
        if host:
            relation = edge_between(host, resource_id, "runs")
            edges[relation.id] = relation


def _holder_edges(nodes, edges, resources) -> None:
    """The connection holding a declaration's live record uses that declaration.

    Derived for every kind that mirrors a provider's records (``_from_record``),
    matched by the same identity adoption uses, so a kind is joined to its
    connection by declaring those two and nothing here. The record's
    ``connection_ref`` names the connection; a record without one was read by
    the connections of the kind's providers.
    """

    declared: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for resource in resources:
        node_id = Kind.RESOURCE.of(resource.key)
        provider = PROVIDERS.get(resource.kind)
        if node_id in nodes and provider is not None and provider.sweeps:
            identity = record_identity(resource.kind, resource.spec or {})
            if identity:
                declared.setdefault((resource.kind, identity), []).append(node_id)
    by_ref, by_provider = _reader_index(nodes)
    for kind in {kind for kind, _identity in declared}:
        provider = PROVIDERS[kind]
        for record in (item for row in snapshots_of(kind) if stands(row) for item in row.loaded):
            holders = _holders(provider, record, by_ref, by_provider)
            for resource_id in declared.get((kind, _mirrored_identity(kind, record)), ()):
                for holder in holders:
                    relation = edge_between(holder, resource_id, "used_by")
                    # The connection may already use this declaration by name,
                    # with its own status: that edge says more, so it stays.
                    edges.setdefault(relation.id, relation)


def _mirrored_identity(kind: str, record: ObservationRecord) -> tuple[str, ...]:
    spec = record_spec(kind, record)
    return () if spec is None else record_identity(kind, spec)


def _holders(provider, record: ObservationRecord, by_ref, by_provider) -> list[str]:
    if ref := record.through:
        return by_ref.get(ref, [])
    return [node_id for name in provider.connection_providers for node_id in by_provider.get(name, [])]


def _declared_containers(estate: _Estate) -> dict[str, str]:
    """Each declared container's node, by every join key it has."""

    return {key: node_id for node_id, subject in estate.subjects.items() for key in subject.containers}


def _connects_edges(edges, estate: _Estate) -> None:
    """Declared containers a connecting record names together talk to each other.

    Any reading whose spec says it ``connects`` draws them, a Docker network or
    anything else that groups containers.
    """

    declared = _declared_containers(estate)
    for spec in OBSERVATIONS.values():
        for joined in readings().of(spec.record) if spec.connects else ():
            members = sorted({declared[key] for key in joined.keys.containers if key in declared})
            detail = f"{spec.label} {joined.title}".strip()
            for one, other in combinations(members, 2):
                relation = replace(edge_between(one, other, "talks_to"), detail=detail)
                edges[relation.id] = relation


def _serving_edges(nodes, edges, estate: _Estate) -> None:
    """Each connection to the declared container its endpoint is, and each name
    to those a request for it passes through, as ``machines`` places them. A
    connection the reader may not see has no node here, and so no edge."""

    declared = _declared_containers(estate)
    by_ref, _by_provider = _reader_index(nodes)
    found = [
        (node_id, "answered_by", key)
        for key, rows in connections_inside().items()
        for row in rows
        for node_id in by_ref.get(row.connection_ref, ())
        if nodes[node_id].controller_id == row.controller_id
    ]
    found += [
        (Kind.SERVICE.of(name), does, key)
        for key, serving in served_by().items()
        for does, names in serving.through
        for name in names
    ]
    # A site several apps answer claims none of them as its own.
    found += [
        (Kind.SERVICE.of(name), "runs_in", key)
        for key, serving in served_by().items()
        for name in serving.names
        if path_to(name).shared
    ]
    for source, kind, key in found:
        container = declared.get(container_key(*key))
        if container and source in nodes:
            relation = edge_between(source, container, kind)
            edges[relation.id] = relation


def _firewall_edges(nodes, edges, estate: _Estate) -> None:
    """What a machine's firewall names, a container there or another machine:
    each to what it may open, and to that machine with the rules naming it."""

    declared = _declared_containers(estate)
    for machine in machine_catalog():
        holder, rules = Kind.MACHINE.of(machine.name), dict[str, list[EntityLink]]()
        for path in machine_ports.paths_of(machine):
            rule = firewall_rule_link(machine.name, path["name"], path["ports"], out=path["leads"] == "out")
            leads_from, leads_to = (
                {
                    *(
                        declared.get(container_key(machine.name, app), "")
                        for app in machine_ports.apps_of(machine, end)
                    ),
                    "" if end["container"] else machine_node(end["said"] or end["name"]),
                }
                - {"", holder}
                for end in (path["source"], path["target"])
            )
            for node_id in leads_from | leads_to:
                rules.setdefault(node_id, []).append(rule)
            for source, target in product(leads_from, leads_to):
                if source != target:
                    relation = edge_between(source, target, "opens")
                    edges[relation.id] = relation
        for node_id, held in rules.items():
            relation = edge_between(node_id, holder, "let_through", entities=tuple(held))
            edges[relation.id] = relation


def _reader_index(nodes) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Connection nodes by ref and by provider."""

    by_ref: dict[str, list[str]] = {}
    by_provider: dict[str, list[str]] = {}
    for node in nodes.values():
        if node.kind != "connection":
            continue
        by_ref.setdefault(node.connection_ref, []).append(node.id)
        by_provider.setdefault(node.provider, []).append(node.id)
    return by_ref, by_provider


def _derived_from_readings(nodes, estate: _Estate) -> None:
    """The node each machine reading, refused report, tailnet device and
    certificate is about, where none stands yet."""

    reading_facts.add_readers(
        nodes,
        (
            render_status_findings.Rendering,
            unit_findings.UnitState,
            filesystem_findings.FilesystemSpace,
            restart_flow.RebootState,
            restart_flow.EdgeRebootState,
            health_findings.HostHealth,
        ),
    )
    tailnet_device_findings.add(nodes)
    certificate_expiry.held(nodes)


def readers_of(
    nodes: dict[str, TopologyNode],
) -> tuple[Callable[[Joined], tuple[str, ...]], Callable[[Any, Any], tuple[str, ...]]]:
    """Who took a reading, and whom a provider's record was read through,
    among ``nodes``, making sure a node stands for each."""

    by_ref, by_provider = _reader_index(nodes)
    return (
        lambda joined: _readers(joined, by_ref, by_provider, nodes),
        lambda provider, record: _holding(provider, record, by_ref, by_provider, nodes),
    )


def _reading_edges(nodes, edges, estate: _Estate) -> None:
    """One edge per reading kind from the connection that read it to its subject."""

    by_ref, by_provider = _reader_index(nodes)
    index = readings()
    # A record that is a declared container joins that container's node alone.
    declared = _declared_containers(estate).keys()
    grouped: dict[tuple[str, str, str], list[Joined]] = {}
    for node_id, subject in estate.subjects.items():
        for joined in index.about(subject):
            if joined.spec.is_container and not joined.on.containers and declared & set(joined.keys.containers):
                continue
            # A lookup that was refused found nothing to relate.
            if joined.unread and not joined.title:
                continue
            for source in _readers(joined, by_ref, by_provider, nodes):
                grouped.setdefault((source, node_id, joined.kind), []).append(joined)
    for (source, target, kind), items in grouped.items():
        moments = [item.observed_at for item in items if item.observed_at]
        oldest = min(moments, default=None)
        estate.saw(target, *moments)
        # A registry, or a connection no controller reports, is seen only
        # through what it read.
        if not nodes[source].observed_at:
            estate.saw(source, *moments)
        about = nodes[target].label
        titles = tuple(dict.fromkeys(_named(item, about) or item.title for item in items if item.title))
        entities = tuple(
            dict.fromkeys(entity_link(item.kind, "", record=item.record, label=_named(item, about)) for item in items)
        )
        relation = TopologyEdge(
            id=derived_id(Kind.EDGE, source, target, kind),
            source=source,
            target=target,
            kind="reading",
            label=items[0].relation,
            status=Tone.ATTENTION if any(item.stale for item in items) else Tone.NEUTRAL,
            source_kind=kind,
            detail=", ".join(titles),
            observed_at=iso(oldest) or "",
            entities=entities,
            facet=items[0].facet,
        )
        edges[relation.id] = relation


def _named(joined: Joined, about: str) -> str:
    """A reading's title led by the name it is about, where that is not the
    thing whose page it is read on: a domain's page lists the lookups of many
    names, and a title that is only a count says nothing there; or by the paths
    of a site it covers. "" for a reading whose title is already a name."""

    if not joined.spec.counts:
        return joined.part_of(about)
    title = joined.title
    name = next((name for name in joined.on.hostnames if name != about), "")
    return f"{name}: {title}" if name and title else ""


def _readers(joined: Joined, by_ref, by_provider, nodes) -> tuple[str, ...]:
    """The nodes that took this reading, from the most specific source the record names."""

    provider = joined.spec.provider or ""
    if joined.spec.read_by == "hq":
        node_id = Kind.REGISTRY.of(provider)
        nodes.setdefault(
            node_id,
            TopologyNode(
                id=node_id,
                kind="registry",
                label=provider.upper(),
                subtitle="Public registry",
                kind_key="registry",
            ),
        )
        return (node_id,)
    if joined.spec.read_by == "run":
        # A run reads a machine through the worker's own login to it, drawn as
        # the SSH connections that are that machine; none stands for it else.
        about = {machine_node(name) for name in joined.on.machines} - {""}
        return tuple(
            node_id for node_id in by_provider.get("ssh", ()) if machine_node(nodes[node_id].connection_ref) in about
        )
    if joined.connection_ref and joined.connection_ref in by_ref:
        return tuple(by_ref[joined.connection_ref])
    found = by_provider.get(provider, [])
    if joined.controller_id:
        narrowed = [node_id for node_id in found if nodes[node_id].controller_id == joined.controller_id]
        found = narrowed or found
    if found:
        return tuple(found)
    if not joined.connection_ref and joined.controller_id:
        controller = derived_id(Kind.CONTROLLER, joined.controller_id)
        own = controller if controller in nodes else machine_node(joined.controller_id)
        if own:
            return (own,)
    return _unreported(nodes, by_ref, joined.connection_ref or provider, provider)


def _holding(provider, record: ObservationRecord, by_ref, by_provider, nodes) -> tuple[str, ...]:
    """The connection nodes a provider's stored record was read through."""

    found = _holders(provider, record, by_ref, by_provider)
    if found:
        return tuple(found)
    name = next(iter(provider.connection_providers), provider.kind)
    return _unreported(nodes, by_ref, record.through or name, name)


def _unreported(nodes, by_ref, name: str, provider: str) -> tuple[str, ...]:
    """A node for a connection no controller reports now.

    What was read through it stays, from a node naming that connection, rather
    than vanishing.
    """

    node_id = f"{UNREPORTED_NODE}{name}"
    nodes.setdefault(
        node_id,
        TopologyNode(
            id=node_id,
            kind="connection",
            label=name,
            subtitle=provider,
            status_label=Lifecycle.UNREPORTED.label,
            detail="No controller reports this connection now.",
            kind_key=provider,
        ),
    )
    by_ref.setdefault(name, []).append(node_id)
    return (node_id,)
