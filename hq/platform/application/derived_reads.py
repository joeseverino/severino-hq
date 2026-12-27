"""What the estate pages derive, as registered read resources.

Each handler asks the function its page asks and projects the answer to JSON,
so nothing here derives a fact. Readings leave only through their schema
(``ObservationSpec.admitted``); no provider payload and no secret is stored,
so none can be returned.
"""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from hq.domains.control_plane.names import is_hostname, normalized_hostname
from hq.domains.control_plane.observations import OBSERVATIONS

from .answers.page import ResourceCollection
from .json_schemas import as_written
from .labels import Listed
from .own_addresses import tailnet_sightings
from .projection import page_of, page_size, projection_scope
from .record_errors import RecordNotFound, one_of
from .references import Kind
from .security import Principal
from .standards import CheckResult, Measurement
lazy from . import dashboard, estate, machines
lazy from .action_items import filter_items
lazy from .answers.domain import DnsRecordPart, DomainRecord, DomainRow, InsightPart
lazy from .answers.machine import LoadPart, MachineRecord, PeeringPart, PresencePart
lazy from .answers.parts import CheckPart, MeasurementPart
lazy from .answers.path import HopRow, ObservedPart, PathRecord, RequestPathPage, RoutePart
lazy from .answers.reading import ReadingItem, ReadingRecord, RecordItem, RecordsPage, record_filter
lazy from .answers.relationship import JoinedReadingPart, RelationshipsRecord
lazy from .arrivals import last_from
lazy from .command_center import estate_search
lazy from .connections.answers import CredentialRecord, TallyPart
lazy from .connections.credential_sight import credential_sight, standing
lazy from .entity_links import entity_link, provider_label
lazy from .estate import estate_reading
lazy from .facts import stored_snapshot
lazy from .findings.told import ACTION_ITEM
lazy from .glance import machine_metrics
lazy from .infrastructure import enabled_resources
lazy from .machine_context import header_addresses
lazy from .paths import path_to
lazy from .plugins import card_tone, carried, checked_cards
lazy from .projection import iso
lazy from .records.saves import row
lazy from .relationships import readout_records, relationships_for
lazy from .request import context as request_context
lazy from .request.path import request_path, serialize_request_path
lazy from .search import global_search
lazy from .service_list import served_on, services_by_zone
lazy from .tailnet_device_findings import declared_device
lazy from .tailnet_ports import ports_of
lazy from .tailnet_signers import signer_of
lazy from .topology import relation_graph
lazy from .zones import ZONE_KIND, find_zone, told_apart

if TYPE_CHECKING:
    from hq.domains.control_plane.provider_inventory import ProviderInventory


def _moment(value: Any) -> str | None:
    if isinstance(value, datetime):
        return iso(value)
    return str(value) if value else None


# ----- Estate -----------------------------------------------------------------


def list_estate(*, principal: Principal) -> ResourceCollection:
    """The dashboard's estate figures as ``principal`` may read them, each linking to the page that lists it."""

    with projection_scope():
        return page_of(
            [
                {
                    "id": card["id"],
                    "label": card["label"],
                    "value": str(card["value"]),
                    "detail": carried(card).get("detail", ""),
                    "status": card_tone(card),
                    "url": card["url"],
                }
                for card in checked_cards("hq.estate", estate.cards(principal=principal))
            ]
        )


def list_action_items(
    *, principal: Principal, query: str = "", severity: str | None = None, source: str | None = None, limit: int = 50
) -> ResourceCollection:
    """The composed action queue as ``principal`` may read it, filtered the way the action items page filters it."""

    with projection_scope():
        queue = dashboard.readable_queue(principal)
        items = filter_items(queue, query=query, severity=severity or "", source=source or "")
    return page_of(items, limit, each=ACTION_ITEM.of)


# ----- Machines ---------------------------------------------------------------


def _presence(machine: Any) -> PresencePart | None:
    presence = machine.presence
    if presence is None:
        return None
    return row(
        presence,
        PresencePart,
        node_id=presence.key,
        tailnet_name=presence.label,
        client_version=presence.client_version or "",
        lan_address=tailnet_sightings().lan_address(presence),
        signs_tailnet_lock=signer_of(machine.name) is not None,
        reached_hq=last_from(presence.key),
        peering=row(presence, PeeringPart, path=presence.peer_path) if presence.peered else None,
        openings=[
            {
                "port": port.number,
                "open_to": list(port.open_to),
                "serves": port.label,
                "bound_at": list(port.bound_at),
                "open": port.open,
            }
            for port in ports_of(machine.name)
        ],
    )


def _load(machine: Any) -> LoadPart | None:
    if not machine.telemetry:
        return None
    return {"metrics": machine_metrics(machine.telemetry), "observed_at": _moment(machine.telemetry_observed_at)}


def serialize_machine(machine: Any) -> MachineRecord:
    counted_here = machine.container_count
    return row(
        machine,
        MachineRecord,
        node=Kind.MACHINE.of(machine.name),
        running=counted_here.running if counted_here.read else None,
        not_read=counted_here.unread,
        state=machine.state.label,
        tone=machine.state.tone,
        tailnet_device=declared_device(machine.name),
        hostnames=list(served_on(machine.name)),
        header_addresses=[
            {"label": kind, "address": address, "holder": holder} for kind, address, holder in header_addresses(machine)
        ],
        presence=_presence(machine),
        load=_load(machine),
    )


def list_machines(*, limit: int = 50) -> ResourceCollection:
    """Every machine anything reported, as the machine list shows them."""

    with projection_scope():
        return page_of(machines.machine_catalog(), limit, each=serialize_machine)


def get_machine(name: str) -> MachineRecord:
    with projection_scope():
        found = machines.machine(name)
        if found is None:
            raise RecordNotFound("No machine has that name.")
        return serialize_machine(found)


# ----- Domains ----------------------------------------------------------------


def _domains() -> list[DomainRow]:
    estate = estate_reading()
    declared = {
        normalized_hostname(resource.spec.get("zone")): resource.key
        for resource in enabled_resources()
        if resource.kind == ZONE_KIND
    }
    registrations = {item.subject: item for item in estate.registrations}
    members = services_by_zone(estate.domains)
    found: list[DomainRow] = []
    for name in estate.domains:
        registration = registrations.get(name)
        found.append(
            {
                "name": name,
                "node": Kind.ZONE.of(name),
                "url": entity_link("zone", name).url,
                "declaration": declared.get(name, ""),
                "services": [
                    {"hostname": member.hostname, "status": member.status} for member in members.get(name, ())
                ],
                "registration": (
                    {
                        "expires": iso(registration.expires),
                        "source": registration.source,
                        "auto_renew": registration.auto_renew,
                    }
                    if registration
                    else None
                ),
            }
        )
    return found


def list_domains(*, limit: int = 50) -> ResourceCollection:
    """Every domain HQ declares or a sweep has seen, with the services it holds."""

    with projection_scope():
        return page_of(_domains(), limit)


def get_domain(name: str) -> DomainRecord:
    """One domain as the list has it, with its records, connection and insights."""

    wanted = normalized_hostname(name)
    with projection_scope():
        found = next((item for item in _domains() if item["name"] == wanted), None)
        zone = find_zone(wanted) if found is not None else None
        if found is None or zone is None:
            raise RecordNotFound("No domain has that name.")
        records = [
            row(
                record,
                DnsRecordPart,
                declaration=record.resource_key,
                edits=bool(record.offered and record.offered.edits),
                removes=record.offered.removes if record.offered else "",
            )
            for record in told_apart(zone.listed)
        ]
        insights = [
            row(
                insight,
                InsightPart,
                # An absence answers in its words, its reason with it.
                value=insight.value if isinstance(insight.value, Listed) else str(insight.value),
                links=[
                    {"label": label, "links": [as_written(link) for link in links]} for label, links in insight.links
                ],
            )
            for insight in zone.insights
        ]
        return row(zone, DomainRecord, records=records, insights=insights, adoption=zone.adopt_token, **found)


# ----- Relationships ----------------------------------------------------------


def get_relationships(node: str, *, principal: Principal) -> RelationshipsRecord:
    """One node's edges, grouped by what each says from that node.

    ``node`` is a topology node id: ``machine:<name>``, ``service:<hostname>``,
    ``zone:<domain>``, ``resource:<key>``.
    """

    with projection_scope():
        found = relationships_for(node, principal=principal)
        if not found.known:
            raise RecordNotFound("HQ knows no record by that name.")
        subject = relation_graph(principal=principal).subjects.get(node)
        readings: list[JoinedReadingPart] = [
            {
                "kind": kind,
                "label": label,
                "connection": ref,
                "records": list(records),
            }
            for kind, label, ref, records in readout_records(subject)
        ]
    return {
        "node": found.node_id,
        "focus_url": found.focus_url,
        "groups": [as_written(group) for group in found.groups],
        "readings": readings,
        "unreadable": list(found.unreadable),
    }


# ----- Paths ------------------------------------------------------------------


def serialize_hop(hop: Any) -> HopRow:
    """One hop as every adapter returns it; a hop walked for a request adds
    what the request showed there and the checks decided there."""

    overlays = [{"relation": relation, "link": as_written(link) if link else None} for relation, link in hop.overlays]
    if hop.check is None and not hop.checks:
        return row(hop, HopRow, overlays=overlays, detail=str(hop.detail))
    layers = [serialize_check(result) for result in hop.checks]
    checked = {"check": hop.check} if hop.check is not None else {}
    return row(hop, HopRow, overlays=overlays, detail=str(hop.detail), evidence=hop.evidence, layers=layers, **checked)


def serialize_check(result: CheckResult) -> CheckPart:
    """One check's result, of whichever standard, as the API answers it."""

    check, reading = result.check, result.reading
    return {
        "id": check.id,
        "label": check.label,
        "state": result.state,
        "serious": check.serious,
        "detail": result.reason or reading.detail,
        "evidence": reading.evidence,
        "unread": reading.unread,
        "why": check.why_said,
        "fix": check.fix.text if check.fix else "",
        "read_with": reading.fix,
        "read_with_url": reading.fix_url,
        "boundary": check.boundary,
        "mechanism": check.mechanism,
        "rules": list(reading.rules),
    }


def serialize_measurement(found: Measurement) -> MeasurementPart:
    """One subject against a standard, as the API answers it."""

    return row(found, MeasurementPart, checks=[serialize_check(result) for result in found.results])


def serialize_path(path: Any) -> PathRecord:
    """A request path as every adapter returns it."""

    return row(
        path,
        PathRecord,
        unread=path.gaps,
        observed=[row(hop, ObservedPart, relation=hop.label) for hop in path.observed],
        routes=[row(route, RoutePart, hops=[serialize_hop(hop) for hop in route.hops]) for route in path.routes],
    )


def get_path(hostname: str) -> PathRecord:
    """The request path to one hostname, hop by hop, as the service page walks it."""

    if not is_hostname(hostname):
        raise RecordNotFound("No path is known for that hostname.")
    wanted = normalized_hostname(hostname)
    with projection_scope():
        return serialize_path(path_to(wanted))


def list_request_path(*, principal: Principal | None = None) -> RequestPathPage:
    """How the calling request reached HQ, as the connection page shows it,
    an agent's judged by the approval of the device it called from."""

    request = request_context.current()
    if request is None:
        return {
            **page_of([]),
            "unread": ["not read: request, because this caller made no HTTP request to describe"],
            "hostname": "",
            "connection": None,
            "addresses": [],
            "headers": [],
        }

    with projection_scope():
        return serialize_request_path(request_path(request, principal))


# ----- Readings ---------------------------------------------------------------


def _reading(kind: str, row: ProviderInventory | None) -> ReadingItem:
    spec = OBSERVATIONS[kind]
    found = standing(kind, row, label=spec.label, permissions=tuple(spec.requires))
    seen = found.sight
    return {
        "kind": kind,
        "label": spec.label,
        "provider": spec.provider,
        "provider_label": provider_label(spec.provider) if spec.provider else "",
        "read_by": spec.read_by,
        "facet": spec.facet,
        "relation": spec.relation,
        "requires": list(spec.requires),
        "state": seen.state,
        "records": seen.records,
        "observed_at": _moment(seen.observed_at),
        "freshness": found.age.state,
        "freshness_label": found.age.label,
        "error": seen.error,
        "refusal": seen.refusal,
        "remedy": seen.remedy,
    }


def _rows(kinds) -> dict[str, ProviderInventory]:
    return {kind: row for kind in kinds if (row := stored_snapshot(kind)) is not None}


def list_readings(*, provider: str | None = None, limit: int = 50) -> ResourceCollection:
    """Every registered reading kind and whether its last read succeeded."""

    kinds = [kind for kind, spec in OBSERVATIONS.items() if provider is None or spec.provider == provider]
    rows = _rows(kinds)
    return page_of(kinds, limit, each=lambda kind: _reading(kind, rows.get(kind)))


def _stored(kind: str, row: ProviderInventory | None) -> list[dict[str, Any]]:
    """The records ``row`` holds of ``kind``, as its schema admits them; none of a kind HQ withholds."""

    return [] if row is None or OBSERVATIONS[kind].withheld else [record.stored() for record in row.loaded]


def get_reading(kind: str) -> ReadingRecord:
    """One reading kind with its stored records, as its schema admits them."""

    if kind not in OBSERVATIONS:
        raise RecordNotFound("No reading is of that type.")
    row = _rows((kind,)).get(kind)
    return {**_reading(kind, row), "items": _stored(kind, row)}


def list_reading_records(
    *, kind: str | None = None, where: dict[str, Any] | None = None, limit: int = 50
) -> RecordsPage:
    """Every record of one reading kind, or of every kind, that ``where``'s
    field values keep, as its schema admits it, and the kinds whose last read
    did not answer, whose records are the ones last read or none."""

    kinds = [kind] if kind else [name for name, spec in OBSERVATIONS.items() if not spec.withheld]
    rows = _rows(kinds)
    found: list[RecordItem] = [
        {"kind": each, "record": record}
        for each in kinds
        for record in _stored(each, rows.get(each))
        if not where or record_filter(each).keeps(record, where)
    ]
    unread = [each for each in kinds if not standing(each, rows.get(each)).read]
    return {**page_of(found, limit), "unread": unread}


# ----- Credentials ------------------------------------------------------------


def tally(found: Any) -> list[TallyPart]:
    """How many of what one service's credential reads are in each state."""

    return [{"count": count, "state": label} for count, label in found.tally]


def serialize_provider_sight(found: Any) -> CredentialRecord:
    return row(found, CredentialRecord, tally=tally(found))


def list_credentials() -> ResourceCollection:
    """Each connection provider and what its credential can see."""

    return page_of(credential_sight(), each=serialize_provider_sight)


def get_credential(provider: str) -> CredentialRecord:
    return serialize_provider_sight(
        one_of(credential_sight(), lambda item: item.provider == provider, "No credential is seen for that service.")
    )


# ----- Search -----------------------------------------------------------------


def search(query: str = "", *, limit: int = 20, principal: Principal) -> ResourceCollection:
    """Machines, services and domains first, then records, as the search page ranks them."""

    if not query.strip():
        return page_of([])
    with projection_scope():
        estate = estate_search(query, principal=principal)
        items = [
            {
                "kind": item.kind,
                "name": item.name,
                "label": item.label,
                "summary": item.summary,
                "url": item.url,
                "group": item.destination_label,
            }
            for item in estate
        ]
        # Each scope is cut one past the page before merging, so a full page
        # says whether more follow, though the merged length counts nothing.
        found = frozenset(item.url for item in estate)
        for group in global_search(query, principal=principal, limit_per_scope=page_size(limit) + 1, found=found)[
            "groups"
        ]:
            items.extend(
                {
                    "kind": group["scope"],
                    "name": str(hit["id"]),
                    "label": hit["title"],
                    "summary": "".join(text for text, _marked in hit["snippet"]),
                    "url": hit["url"],
                    "group": group["label"],
                }
                for hit in group["items"]
            )
    return page_of(items, limit)
