"""Each entity page's relationships, less what the page already says.

A page renders some relations as its own sections: a service its path, a
machine its containers table and Docker bands, a container its band and how it
runs. Listed again under Relationships, each would be said twice. Which ones a
page renders is its layout, so each page's rule is here once, derived from the
relation and reading registries rather than typed as phrases.
"""

from collections.abc import Collection, Iterable, Sequence
from typing import Any

from django.utils.text import get_text_list

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.portainer import IMAGE_KIND, RUNTIME_KIND, STACK_KIND, VOLUME_KIND

from .command_targets import page_named
from .entity_links import EntityLink, record_name
from .labels import Listed, say
from .page_body import Part, Readout, Section
from .pages import Crumb, PageAction
from .references import Kind
from .relationships import Relationships, relationships_for
from .security import Principal
from .tables import Cell
from .tone import Phrase
from .topology_model import RELATIONS
lazy from .routes import reverse


def record_trail(found: Relationships) -> tuple[Crumb, ...]:
    """What a record's page hangs from: the machine, service or domain it
    belongs to, else the list of every record."""

    home = found.home
    return (home,) if home and home.url else (page_named("control_plane:list"),)


def press_trail(resource: ManagedResource, *, principal: Principal) -> tuple[Crumb, ...]:
    """What a page that changes ``resource`` hangs from: the record, below what
    that hangs from, or that alone where the record is what declares it and so has its name."""

    found = relationships_for(Kind.RESOURCE.of(resource.key), principal=principal)
    above, name = record_trail(found), record_name(resource.kind, resource.spec, resource.key)
    if found.home in above and name == found.home.label:
        return above
    return (*above, (name, resource.get_absolute_url()))


def for_service(service: Any, sections: Iterable[Any], *, principal: Principal) -> Relationships:
    """Less what the path names (what it runs on, what declares it, and each
    kind of part a hop on it shows) and each reading a section renders.
    Only the kinds a hop shows: a name with no certificate hop still needs
    Relationships to name its certificate."""

    hops = [hop for route in service.path.routes for hop in route.hops]
    steps = {hop.step for hop in hops}
    on_the_path = {
        facet
        for facet, present in (
            ("dns", "dns" in steps),
            ("proxy", "ingress" in steps),
            ("runtime", bool(steps & {"container", "served", "origin", "hq"})),
            ("certificate", any(hop.certificate for hop in hops)),
        )
        if present
    }
    shown = [
        RELATIONS["runs_on"].phrase,
        RELATIONS["served_through"].phrase,
        RELATIONS["runs_in"].phrase,
        RELATIONS["contains"].inverse,
        *((RELATIONS["served_with"].phrase,) if "certificate" in on_the_path else ()),
        *(spec.relation for spec in OBSERVATIONS.values() if spec.facet in on_the_path and spec.relation),
        *(OBSERVATIONS[kind].relation for section in sections for kind in section.renders if kind in OBSERVATIONS),
    ]
    return relationships_for(Kind.SERVICE.of(service.hostname), principal=principal).without(*shown)


def for_machine(machine: Any, sections: Iterable[Any], *, principal: Principal) -> tuple[Relationships, Relationships]:
    """``(every relation, the ones its section shows)``. The containers table is
    what it runs and the image each runs, "Names it answers" what it serves,
    the band what reaches it, and each Docker section the reading it renders.
    The band's links read every relation."""

    whole = relationships_for(Kind.MACHINE.of(machine.name), principal=principal)
    rendered = {kind for section in sections for kind in section.renders}
    if machine.containers:
        # The containers table names each container and the image it runs.
        rendered.update((IMAGE_KIND, RUNTIME_KIND))
    shown = whole.without(
        RELATIONS["runs"].phrase,
        RELATIONS["runs_on"].inverse,
        RELATIONS["reaches"].inverse,
        RELATIONS["let_through"].inverse,
        # "Names it answers" says each one's certificate.
        *((RELATIONS["served_at"].inverse,) if whole.group(RELATIONS["runs_on"].inverse) else ()),
        *(OBSERVATIONS[kind].relation for kind in rendered if kind in OBSERVATIONS),
    )
    return whole, shown


def for_container(found: Relationships, *, running: bool) -> Relationships:
    """Less what its band says (the machine, the image), "Answers for" the
    names, Runtime its compose file, mounts and how it is run, and a ``running``
    one's Ports its firewall rules; and less the container platform, which
    every container is read through."""

    shown = (OBSERVATIONS[kind] for kind in (IMAGE_KIND, RUNTIME_KIND, STACK_KIND, VOLUME_KIND))
    return found.without(
        RELATIONS["runs_on"].phrase,
        RELATIONS["runs_in"].inverse,
        RELATIONS["used_by"].inverse,
        *((RELATIONS["let_through"].phrase, RELATIONS["opens"].phrase, RELATIONS["opens"].inverse) if running else ()),
        *(spec.relation_to("containers") for spec in shown),
    )


def relations(found: Relationships, *, read_with: Sequence[EntityLink] = (), mapped: bool = False) -> tuple[Part, ...]:
    """How a page's thing is related: each relation once, its ends beside it,
    what it was ``read_with``, what could not be read, and the raw readings;
    headed only over relations, since a page may say every one elsewhere.
    ``mapped`` where the page links its map itself."""

    ends = Listed(*map(Cell.of, read_with))
    rest = (
        Cell("Read with", muted=True, parts=Listed(ends, join="spaced")) if read_with else Cell(),
        unread(found.unreadable, "This list may be incomplete."),
        raw("Raw readings", found.readouts),
    )
    if not found.groups:
        return rest if found or read_with else ()
    presses = tuple(PageAction.of(link) for link in found.investigations if not (mapped and link.name == "topology"))
    return (Section("Relationships", (found.facts, *rest), presses=presses),)


def unread(labels: Collection[str], note: str) -> Cell:
    """What could not be read, what that means for what is drawn (``note``),
    and the way to the connections it is read through."""

    if not labels:
        return Cell()
    said = say(t"Could not be read: {Phrase(get_text_list(list(labels), 'and'))}. {Phrase(note)}")
    way = Cell("Connections", url=reverse("control_plane:connections"))
    return Cell(said, muted=True, parts=Listed(way, join="spaced"))


def raw(heading: str, readouts: Iterable[tuple[str, str]]) -> Section:
    """Each reading as its source wrote it, folded, under one fold."""

    return Section(heading, tuple(Section(label, Readout(text), folded=True) for label, text in readouts), folded=True)
