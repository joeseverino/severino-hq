"""The services board's tables: every service under its group, and the names
HQ does not manage."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from django.utils.text import get_text_list

from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
from hq.platform.application.card_items import Answer
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import EntityLink, entity_link, kind_label
from hq.platform.application.freshness import never_read
from hq.platform.application.labels import Listed
from hq.platform.application.machines import Running
from hq.platform.application.pages import PageAction, RowMark, RowOrder
from hq.platform.application.quoted import Quoted
from hq.platform.application.service_facets import (
    CERTIFICATE_FACET,
    DNS_FACET,
    RUNTIME_FACET,
    ServiceFacet,
)
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Group, Row, quiet
from hq.platform.application.tone import Phrase


def services_table(
    groups: Sequence[tuple[str, Sequence[tuple[Any, RowMark | None, RowOrder | None]]]],
    facets: Sequence[tuple[str, str]],
    *,
    projects: bool,
    empty: str,
) -> DataTable:
    """Every service, a group each (its heading only where there are two),
    sharing one set of columns: its name, who it is open to, each facet the
    providers declare, where it runs, its project, its state, and its star and
    the pair that moves it. Columns leave a narrow table from the far end."""

    columns = (
        Field("Service", kind="identifier"),
        Field("Open to", drop=len(facets) + 3),
        *(Field(label, drop=len(facets) - at + 2) for at, (_id, label) in enumerate(facets)),
        Field("Runs on", drop=2),
        *((Field("Project", drop=1),) if projects else ()),
        Field("Status", kind="status", css="key-col"),
    )
    shown = [facet_id for facet_id, _label in facets]
    return DataTable(
        "Services",
        columns,
        groups=tuple(
            Group(
                label if len(groups) > 1 else "",
                tuple(
                    Row(_service_cells(service, shown, projects=projects), mark=mark, order=order)
                    for service, mark, order in rows
                ),
            )
            for label, rows in groups
        ),
        region={"empty": empty},
    )


def _service_cells(service: Any, facets: list[str], *, projects: bool) -> tuple[Cell, ...]:
    exposure = service.exposure
    by_id = {facet.id: facet for facet in service.facets}
    health = [Cell.toned(words, tone, title=str(service.health.detail)) for tone, words in service.health.parts]
    return (
        Cell.of(entity_link("service", service.hostname)),
        Cell.toned(exposure.short, exposure.tone, title=exposure.sentence, data={"exposure": exposure.level}),
        *(_facet(service, by_id[facet_id]) if facet_id in by_id else Cell() for facet_id in facets),
        _runs_on(service),
        *((_project(service),) if projects else ()),
        Cell.saying(Listed(*health)),
    )


def _facet(service: Any, facet: Any) -> Cell:
    """A facet's declarations, then the certificate the path presents (named
    by its issuer, by its own name only where no declaration names it), where
    a route HQ only reads forwards to, or a line per kind of reading."""

    lines = [replace(Cell.of(claim.within_service), readout=not claim.in_front) for claim in facet.claims]
    if facet.id == "proxy" and not lines and (does := service.path.proxied):
        lines.append(Cell(does, readout=bool(service.forwards_to)))
    if facet.id == CERTIFICATE_FACET:
        certificate = service.path.certificate
        if certificate:
            note = (
                certificate.issuer
                or (certificate.name if not facet.claims else "")
                or (never_read(CERTIFICATE_KIND) if certificate.unread else "")
            )
            lines.append(
                Cell(
                    certificate.role,
                    title=certificate.statement,
                    parts=Listed(Cell(note, muted=True) if note else None),
                )
            )
    else:
        lines += [
            Cell(line.label, title=line.hint, parts=Listed(Cell(line.detail, muted=True) if line.detail else None))
            for line in facet.reading_lines
        ]
        if not facet.claims and not facet.readings and service.is_observed and facet.id == DNS_FACET:
            lines += [Cell("No record", muted=True)] if service.path.gaps else []
    return Cell(lines=tuple(lines)) if lines else Cell()


def _runs_on(service: Any) -> Cell:
    """Where it runs, in one column: the origin's own phrasing, linked to the
    declaration behind it, where the runtime facet and the origin say one fact."""

    path = service.path
    if service.is_observed and path.observed:
        return Cell(lines=tuple(Cell.of(replace(hop.link, label=hop.source.short)) for hop in path.observed))
    if path.redirects_to:
        return Cell("Redirects to", parts=Listed(Cell.of(entity_link("service", path.redirects_to)), join="spaced"))
    if path.ends_at is not None and path.ends_at.step == "origin":
        unread = Cell("redirect not read", muted=True) if path.ends_at.unread else None
        return Cell(path.ends_at.label, parts=Listed(unread))
    if path.shared:
        apps = Cell(get_text_list(list(path.shared), "and"))
        return replace(Cell.of(entity_link("machine", path.machine)), parts=Listed(apps))
    if service.origin:
        runtime = next((facet for facet in service.facets if facet.id == RUNTIME_FACET), None)
        machine = service.origin.host
        url = (
            runtime.claims[0].url
            if runtime and runtime.claims
            else entity_link("machine", machine).url
            if machine
            else ""
        )
        qualifier = Listed(*quiet(service.origin.qualifier), join="spaced")
        return Cell(service.origin.headline, url, cut=True, parts=qualifier)
    if service.served_by:
        return Cell(lines=tuple(Cell(name, cut=True) for name in service.served_by))
    return Cell.of(entity_link("machine", path.machine)) if path.machine else Cell()


def _project(service: Any) -> Cell:
    project = service.project
    return Cell.of(entity_link("project", project["slug"], label=project["name"])) if project else Cell()


def unmanaged_table(unmanaged: Sequence[tuple[Any, tuple[PageAction, ...]]]) -> DataTable:
    """Every name the providers hold that no declaration accounts for, with
    each facet's value and the way to take it under HQ's management where a
    connection that manages read it. One only observed says so."""

    facets = unmanaged[0][0].facets if unmanaged else ()
    columns = (
        Field("Name", kind="identifier"),
        *(Field(label, kind="identifier", drop=len(facets) - at + 1) for at, (_id, label, _value) in enumerate(facets)),
    )
    return DataTable(
        "Unmanaged names",
        columns,
        tuple(
            Row(
                (
                    Cell(
                        service.hostname,
                        lines=() if actions else (Cell("Read-only", muted=True),),
                    ),
                    *(Cell(value, readout=True) for _id, _label, value in service.facets),
                ),
                actions=actions,
            )
            for service, actions in unmanaged
        ),
    )


def summary_fact(part: Mapping[str, Any]) -> Fact:
    """One line of the record's summary (``SummaryPart``), as its read answered it."""

    said = EntityLink(**part["link"]) if part["link"] else Phrase(part["value"], part["tone"] or "")
    backed = (line if isinstance(line, str) else Listed(*line, join="dots") for line in part["detail"])
    return Fact(part["label"], said, tuple(backed), icon=part["icon"])


ALIAS_COLUMNS = (
    Field("Record", kind="identifier", value=lambda each: Cell.of(EntityLink(**each["link"]))),
    Field("Type", drop=2, value=lambda each: Cell(kind_label(each["kind"]))),
    Field("For", kind="identifier", drop=1, value=lambda each: Cell(each["alias"])),
    Field(
        "Status",
        kind="status",
        css="key-col",
        value=lambda each: Cell.toned(each["health"]["label"], each["health"]["state"]),
    ),
)


def aliases_table(aliases: Sequence[Any]) -> DataTable:
    """The declarations behind a service's other names, from its record."""

    return DataTable.of("Other names", ALIAS_COLUMNS, aliases)


def missing_part(facet: ServiceFacet) -> Fact:
    """A part of a service nothing declares: found running, one nothing HQ
    reads could show, or missing, with each way to add it and why the others
    cannot be, since one that vanished unexplained reads as a feature HQ lacks."""

    if facet.observed:
        return _found_running(facet, facet.observed)
    if facet.not_visible:
        return Fact(facet.label, "Not visible", facet.not_visible, press=facet.additions)
    unavailable = tuple(f"{kind} {reason}" for kind, reason in facet.unavailable)
    return Fact(facet.label, facet.absent, unavailable, press=facet.additions)


def _found_running(facet: ServiceFacet, running: Running) -> Fact:
    """Its state and its name at a glance, the rest in the panel its state opens."""

    named = Code(running.name)
    stack = Code(running.stack) if running.stack and running.stack != running.name else None
    where = "Portainer" if running.portainer_managed else f"a compose file on {running.host}, where HQ cannot read it"
    each = (
        Listed("Image", Code(running.image_label), join="spaced") if running.image else None,
        running.status or None,
        Listed("Compose project", stack, join="spaced") if stack else None,
        Cell.reading(at=running.observed_at),
        f"Defined by {where}",
    )
    on = Listed(named, "on", facet.machine.link if facet.machine else Quoted(running.host), join="spaced")
    state = Phrase(running.state.label, running.state.tone)
    return Fact(facet.label, Answer(state, (on,), each=tuple(line for line in each if line)))
