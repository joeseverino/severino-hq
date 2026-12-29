"""The estate at a glance: machines, services, domains and connections.

Read from the catalogs the pages use, once per projection: the machine
catalog, the services list, the zone names, the connection rows and the
joined readings. The dashboard card, the estate's notifications and the command
center read ``estate_reading``; none keeps a list of its own.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

lazy from django.utils.text import get_text_list

from hq.config.networks import is_loopback
from hq.domains.control_plane.provider_spec import expiry_phrase
from hq.platform.application.labels import Listed, dotted
from hq.platform.application.routes import reverse
from hq.platform.core.network import host_of
lazy from hq.domains.control_plane.names import in_zone
lazy from hq.domains.control_plane.observations.cloudflare import ZoneRecord

from .action_links import read_link
from .card_items import Counted
from .certificate_expiry import WARN_DAYS, near, serving
from .connections.lifecycle import UNREADABLE, Lifecycle
from .drawings import Dot, Dots
from .entity_links import entity_link
from .expiry import days_until
from .integration_specs import ListRead, ResourceSpec
from .moments import moment, span, when_day
from .projection import projected
from .quoted import Quoted
from .resources import EmptyQuery
from .security import Capability, Principal
from .tables import Fact
from .tone import Phrase, Tone
from .ui import DomainOverview
from .workflow_contracts import ActionLink
lazy from . import derived_reads, machines, zones
lazy from .answers.infrastructure import InfrastructureFigure
lazy from .certificate_renewal import RENEWALS
lazy from .connections.catalog import ConnectionTotal, connection_total
lazy from .connections.lifecycle import connection_standing
lazy from .connections.rows import connection_rows
lazy from .domains import page_name
lazy from .facts import Subject, readings
lazy from .machines import MachineState, in_states
lazy from .service_list import listed_services
lazy from .zone_insights import earliest

if TYPE_CHECKING:
    from .certificate_renewal import Certificate


def subject_link(kind: str, name: str) -> ActionLink | None:
    """An insight's subject, linked by the shared entity link builder."""

    if not name:
        return None
    link = entity_link(kind, name)
    return read_link("subject", link.label, link.url) if link.url else None


@dataclass(frozen=True, slots=True)
class Expiry:
    """One date something runs out, and whose page says more."""

    subject: str
    source: str
    expires: datetime
    link: ActionLink | None = None
    # A registration's auto-renew, when the registrar was read.
    auto_renew: bool | None = None
    # The names a certificate covers, where it is known by a name of its own.
    covers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # A hostname and what holds it, said as written wherever they stand in a line.
        object.__setattr__(self, "subject", Quoted(self.subject))
        object.__setattr__(self, "source", Quoted(self.source))

    @property
    def days(self) -> int:
        return days_until(self.expires)

    @property
    def lapsed(self) -> bool:
        return self.days < 0

    @property
    def phrase(self) -> str:
        return expiry_phrase(self.expires)

    @property
    def url(self) -> str:
        return self.link.url if self.link else ""


@dataclass(frozen=True, slots=True)
class ConnectionState:
    """A connection HQ cannot currently read through."""

    ref: str
    state: Lifecycle


@dataclass(frozen=True, slots=True)
class Estate:
    machines: tuple[Any, ...] = ()
    services: tuple[Any, ...] = ()
    domains: tuple[str, ...] = ()
    connections: tuple[ConnectionState, ...] = ()
    registrations: tuple[Expiry, ...] = ()
    # Each certificate HQ renews, and each edge one its issuer did not renew in time.
    renewals: tuple[Certificate, ...] = ()
    missed: tuple[Expiry, ...] = ()

    @property
    def down(self) -> tuple[Any, ...]:
        # The machines whose state needs a reader: a personal device that is
        # off is away, and one HQ does not watch is not monitored, which
        # neither is.
        return tuple(item for item in self.machines if item.state.tone is Tone.SERIOUS)

    @property
    def empty(self) -> bool:
        return not (self.machines or self.services or self.domains or self.connections)

    @property
    def operator_certificates(self) -> tuple[Expiry, ...]:
        """Each certificate HQ renews and each its issuer missed, soonest to expire first."""

        renewed = (
            Expiry(
                each.name, "Certificate", each.expires, subject_link("resource", each.record.key), covers=each.covers
            )
            for each in self.renewals
            if each.expires is not None
        )
        return tuple(sorted((*renewed, *self.missed), key=lambda item: item.expires))


@projected
def estate_reading() -> Estate:
    listed = listed_services()
    domains = zones.zone_names()
    hostnames = {service.hostname for service in listed}
    return Estate(
        machines=machines.machine_catalog(),
        services=listed,
        domains=domains,
        connections=connection_states(),
        registrations=_registrations(domains),
        renewals=tuple(RENEWALS.now().values()),
        missed=tuple(item for item in edge_certificates(domains, hostnames) if near(item.expires, WARN_DAYS)),
    )


@projected
def connection_states() -> tuple[ConnectionState, ...]:
    """Connections that did not answer, whose provider refused the credential, or that their controller stopped reporting."""

    found = []
    for row in connection_rows():
        state = connection_standing(row)
        if state in UNREADABLE:
            found.append(ConnectionState(row.connection_ref, state))
    return tuple(sorted(found, key=lambda item: item.ref))


PUBLIC_REGISTRY = "the public registry"


def zone_read(name: str, part: str) -> dict[str, Any]:
    """One ``part`` of the domain ``name`` (such as "registration") as its zone was last read, else empty."""

    zones = readings().records(ZoneRecord, Subject.of(hostnames=(name,)))
    return zones[-1].model_dump(mode="json", exclude_unset=True).get(part) or {} if zones else {}


def registrar_named(registration: Mapping[str, Any]) -> str:
    """The registrar by the name it reports beside its dates, so a reader knows which one, else "the registrar"."""

    return str(registration.get("registrar") or "").strip() or "the registrar"


def _registrations(domains: tuple[str, ...]) -> tuple[Expiry, ...]:
    """Each domain's registration expiry: the registrar's, else the public registry's."""

    index = readings()
    found = []
    for name in domains:
        link, registration = subject_link("zone", name), zone_read(name, "registration")
        public = index.about(Subject.of(hostnames=(name,)), facets=("registration",))
        if (expires := moment(registration.get("expires_at"))) is not None:
            renews = bool(registration.get("auto_renew"))
            found.append(Expiry(name, registrar_named(registration), expires, link, renews))
        elif (expires := moment(earliest(item.expires for item in public))) is not None:
            found.append(Expiry(name, PUBLIC_REGISTRY, expires, link))
    return tuple(sorted(found, key=lambda item: item.expires))


def edge_certificates(domains: tuple[str, ...], hostnames: set[str] | frozenset[str] = frozenset()) -> list[Expiry]:
    """Each name a reading holds a certificate for that says when it expires,
    judged by the certificate that serves it, linked to its service when HQ
    serves the name, else to its zone."""

    if not domains:
        return []
    found = []
    for item in readings().about(Subject.of(zones=domains), facets=("certificate",)):
        if (when := moment(item.expires)) is None:
            continue
        name = next(iter(item.on.hostnames), "") or item.title
        source = item.spec.short or item.label
        found.append(((source, name), when, (name, source, when)))
    expiries = []
    for name, source, when in serving(found):
        zone = next((domain for domain in domains if in_zone(name, domain)), "")
        link = subject_link("service", name) if name in hostnames else subject_link("zone", zone)
        expiries.append(Expiry(name, source, when, link))
    return expiries


# ----- Dashboard ------------------------------------------------------------


def cards(*, principal: Principal) -> tuple[dict[str, Any], ...]:
    """The estate card as ``principal`` reads it: every figure links to the page that lists it.

    The connection count is the viewer's own, since it runs only the families
    their capabilities permit; every other figure is the shared reading.
    """

    return _cards(estate_reading(), connection_total(principal=principal))


def _cards(estate: Estate, total: ConnectionTotal) -> tuple[dict[str, Any], ...]:
    if estate.empty:
        return ()
    incomplete = sum(1 for service in estate.services if service.faults)
    found = [
        {
            "id": "hq.infrastructure.machines",
            "label": Counted(len(estate.machines), "Machine"),
            "url": reverse("control_plane:machines"),
            # Only the states that need a reader, so a card whose machines
            # are all where they should be says nothing under its count.
            **(
                {"detail": Phrase(in_states(machine.state for machine in estate.down), Tone.ATTENTION)}
                if estate.down
                else {}
            ),
        },
        {
            "id": "hq.infrastructure.services",
            "label": Counted(len(estate.services), "Service"),
            "url": reverse("control_plane:services"),
            **({"detail": f"{incomplete} not fully set up"} if incomplete else {}),
        },
        {
            "id": "hq.infrastructure.domains",
            "label": Counted(len(estate.domains), "Domain"),
            "url": reverse("zones:index"),
        },
    ]
    # Each figure leads to the thing it is about, and to the list of them
    # when that thing has no page of its own.
    for card_id, label, expiries, listed in (
        ("hq.infrastructure.registration", "Next renewal", estate.registrations, "zones:index"),
        (
            "hq.infrastructure.certificate",
            "Next certificate expiry",
            estate.operator_certificates,
            "control_plane:services",
        ),
    ):
        if expiries:
            first = expiries[0]
            missed = first in estate.missed
            found.append(
                {
                    "id": card_id,
                    "label": label,
                    "value": Phrase("Expired", Tone.SERIOUS) if first.lapsed else span(first.days),
                    "url": first.url or reverse(listed),
                    "detail": _expiry_line(first, missed=missed),
                }
            )
    found.append(_connections_card(estate, total))
    # What there is none of yet has no figure.
    return tuple(each for each in found if not isinstance(each["label"], Counted) or each["label"].count)


def _expiry_line(first: Expiry, *, missed: bool) -> Listed[str]:
    """What runs out and where, the day it ran out, and that its renewal was
    missed, the one part that asks in its tone."""

    return dotted(
        first.subject,
        first.source,
        when_day(first.expires) if first.lapsed else "",
        Phrase("not auto-renewed", Tone.ATTENTION) if missed else "",
    )


def _connections_card(estate: Estate, total: ConnectionTotal) -> dict[str, Any]:
    """Every connection, like machines and services, and how many HQ ships;
    one with a problem says which."""

    troubled = estate.connections
    card = {
        "id": "hq.infrastructure.connections",
        "label": Counted(total.total, "Connection"),
        "url": reverse("control_plane:connections"),
    }
    if total.built_in:
        card["detail"] = dotted(f"{total.added or 'None'} added", f"{total.built_in} built in")
    if len(troubled) == 1:
        # One leads to its own row; several to the page that lists them.
        card |= {
            "url": entity_link("connection", troubled[0].ref).url,
            "detail": Phrase(f"{troubled[0].ref} {troubled[0].state.label.lower()}", Tone.ATTENTION),
        }
    elif troubled:
        card["detail"] = Phrase(f"{len(troubled)} with a problem", Tone.ATTENTION)
    return card


def _answers_at(machine: Any) -> str:
    """Where a machine answers, as few addresses as say it.

    Loopback is left out, since it is true of every machine and reaches none of
    them, and an IPv4 address is preferred because it is the one a person
    types. Two at most: which is right depends on where the reader is sitting.
    """

    known = tuple(dict.fromkeys(address for address in (machine.address, *machine.addresses) if address))
    reachable = tuple(address for address in known if not is_loopback(host_of(address)))
    typed = tuple(address for address in reachable if ":" not in address)
    return ", ".join((typed or reachable)[:2])


RECORDS_PAGE = "control_plane:list"


def overview(*, principal: Principal) -> DomainOverview:
    return DomainOverview(
        description="Machines, services, domains and connections.",
        url=reverse(RECORDS_PAGE),
        opens=page_name(RECORDS_PAGE),
        kpis=figures(estate_reading(), connection_total(principal=principal)),
    )


def figures(estate: Estate, total: ConnectionTotal) -> tuple[Fact, ...]:
    """The estate card's figures, as the dashboard draws them from the reading
    and the catalog from example inputs."""

    shown = _cards(estate, total)
    # A part of a whole is drawn as well as said: one dot a machine or a
    # service, naming it when pointed at and leading to its page. On the
    # overview only: the cards are also a transport payload, which carries no
    # drawing.
    drawings = {
        "hq.infrastructure.machines": Dots(
            tuple(
                Dot(
                    # One that is away, or that HQ does not watch, is no fault: an empty ring.
                    filled=machine.state not in (MachineState.AWAY, MachineState.UNMONITORED),
                    tone=machine.state.tone,
                    tip=str(dotted(machine.name, _answers_at(machine), machine.state)),
                    url=entity_link("machine", machine.name).url,
                )
                for machine in estate.machines
            )
        ),
        "hq.infrastructure.services": Dots(
            tuple(
                Dot(
                    filled=True,
                    tone=service.health.tone,
                    tip=str(dotted(service.hostname, service.faults[0] if service.faults else service.health.label)),
                    url=entity_link("service", service.hostname).url,
                )
                for service in estate.services
            ),
        ),
    }
    # One word each, so a label and its mark fit a narrow column; the note
    # carries the rest. For a date that runs out, the note is what and when.
    labels = {"hq.infrastructure.registration": "Renewal", "hq.infrastructure.certificate": "Certificate"}
    notes: dict[str, Listed[str]] = {}
    tips: dict[str, str] = {}
    for card_id, expiries in (
        ("hq.infrastructure.registration", estate.registrations),
        ("hq.infrastructure.certificate", estate.operator_certificates),
    ):
        if not expiries:
            continue
        first = expiries[0]
        # One that runs out on its own says what and when; one whose renewal
        # was missed keeps its card's line: where it is served and that it was missed.
        if first not in estate.missed:
            notes[card_id] = dotted(first.subject, when_day(first.expires))
        if first.covers:
            tips[card_id] = f"Covers {get_text_list(list(first.covers), 'and')}"
    icons = {
        "hq.infrastructure.machines": "server",
        "hq.infrastructure.services": "layers",
        "hq.infrastructure.domains": "globe",
        "hq.infrastructure.registration": "calendar",
        "hq.infrastructure.certificate": "lock",
        "hq.infrastructure.connections": "link",
    }
    return tuple(
        Fact(
            label=labels.get(card["id"], card["label"]),
            value=card.get("value", ""),
            detail=notes.get(card["id"]) or card.get("detail", ""),
            url=card["url"],
            icon=icons.get(card["id"], ""),
            drawing=drawings.get(card["id"]),
            tip=tips.get(card["id"], ""),
        )
        for card in shown
    )


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "infrastructure",
            "Infrastructure",
            "Machines and their states, services, domains, next renewals and connections needing attention.",
            Capability.READ,
            listing=ListRead(derived_reads.list_estate, EmptyQuery, InfrastructureFigure),
            web_route="dashboard",
            pass_principal=True,
        ),
    )
