"""Services: the catalog, one service's page, publishing a new one, and the favorites order."""

from dataclasses import replace
from functools import cached_property
from typing import override

from django.shortcuts import redirect
from django.views.generic import TemplateView

from hq.platform.application import references
from hq.platform.application.absence import NOT_SET_UP
from hq.platform.application.action_links import Press
from hq.platform.application.adoption import ADOPT, ADOPT_SERVICE, unmanaged_services
from hq.platform.application.command_routes import Runs
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import page_url
from hq.platform.application.hq_self import hq_service
from hq.platform.application.instances import moving
from hq.platform.application.inventory import inventory_state, sweeps_read
from hq.platform.application.labels import Listed, capfirst
from hq.platform.application.outward_links import site_press
from hq.platform.application.page_body import Band, Body, Section, Way
from hq.platform.application.pages import PageAction, PageMixin, RowMark, RowOrder
from hq.platform.application.pins import FAVORITES, MOVE, PIN, SERVICE, ordered
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.record_ways import way_here
from hq.platform.application.references import Kind
from hq.platform.application.related import related
from hq.platform.application.repository_forms import app_presses, form_presses
from hq.platform.application.resource_capabilities import (
    LIFECYCLE_VERBS,
    resource_capabilities,
)
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.service_context import (
    missing_facets,
    off_the_path,
    routes_for,
    sections_for,
    service_badges,
    walked,
)
from hq.platform.application.service_declarations import Claim
from hq.platform.application.service_facets import RUNTIME_FACET
from hq.platform.application.service_list import listed_service, listed_services
from hq.platform.application.services import alias_target, fault_rows
from hq.platform.application.site_flow import site_presses
from hq.platform.application.site_publish import PUBLISH
from hq.platform.application.site_servers import server_of
from hq.platform.application.tables import Cell, DataTable, Fact
from hq.platform.application.ui import counted
from hq.platform.core.writes import CommandPress
lazy from hq.platform.application.page_relations import for_service, relations

from .models import ManagedResource
from .observations.portainer import CONTAINER_KIND
from .providers import PROVIDERS, service_facets
from .service_tables import missing_part, services_table, summary_fact, unmanaged_table
from .views import records_section, verb_action


def _arranged(items, reorderable: bool) -> list[tuple]:
    """Each service with the star that makes it a favorite and, among the
    favorites (``reorderable``), the pair that moves it, where the order is
    one the operator chose; the first has nowhere up to go, the last nowhere
    down."""

    last = len(items) - 1
    return [
        (
            item,
            RowMark.command(PIN, item.hostname, mode=SERVICE, on=item.pinned, among=FAVORITES),
            RowOrder.command(MOVE, item.hostname, mode=SERVICE, up=at > 0, down=at < last) if reorderable else None,
        )
        for at, item in enumerate(items)
    ]


class ServiceListView(PageMixin, TemplateView):
    """The hostname view of the same declarations the resource list shows."""

    page_title = "Services"
    page_reads = ("cloudflare.dns_record", "adguard.rewrite", "caddy.route", "machine")

    @override
    def get_page_actions(self):
        return (
            PageAction.of(Press(PUBLISH, intent="Publish a site"), primary=True),
            *map(PageAction.of, form_presses()),
        )

    @override
    def body(self):
        return self._services(), self._unmanaged(), sweeps_read(inventory_state())

    def _services(self) -> DataTable:
        # HQ's own name and observed names are rows like any other, marked.
        found = listed_services(ordered(self.request.user, SERVICE))
        # One table, a group each: the few an operator keeps at the top answer
        # "is my stuff healthy", the rest "what else is out there", and
        # reordering only means anything within the first. One table is what
        # keeps both on one set of columns without fixing their widths.
        pinned = [item for item in found if item.pinned]
        rest = [item for item in found if not item.pinned]
        groups = tuple(
            (label, _arranged(items, reorderable))
            for label, items, reorderable in ((capfirst(FAVORITES), pinned, True), ("Other services", rest, False))
            if items
        )
        # Where a service runs is one column, not two. The runtime facet named
        # the container declaration and the origin named the machine it runs
        # on, side by side, in two different vocabularies for one fact. The
        # columns come from the providers, so a provider that declares a new
        # facet gets a column without this page being touched, and a facet no
        # provider supplies yet gets none.
        return services_table(
            groups,
            [facet for facet in service_facets() if facet[0] != RUNTIME_FACET],
            projects=any(item.project for item in found),
            empty="No services yet.",
        )

    def _unmanaged(self) -> Section:
        """Every name the providers hold that no declaration accounts for: a
        hostname HQ does not manage is still one that is serving. A sweep
        adopts what a connection that manages reached, so what remains is read
        through one that only observes, in a domain HQ does not manage, kept
        out by an operator, or a spec HQ could not validate."""

        rows = [
            # A name read through a connection that manages can be taken under
            # HQ's management from its row; one only observed cannot, and one
            # HQ never holds a record of is a service already.
            (
                service,
                ()
                if service.observed_only
                else tuple(filter(None, (PageAction.of(Press(ADOPT_SERVICE, service.hostname)),))),
            )
            for service in unmanaged_services()
            if any(not PROVIDERS[item.kind].read_only for item in service.items)
        ]
        return Section(
            "Unmanaged names",
            unmanaged_table(rows),
            folded=True,
        )


class ServiceDetailView(RecordPageMixin, TemplateView):
    """One hostname, whether or not anything has been declared for it yet.

    A name with nothing behind it still has a page, its record a prospect:
    it is where publishing a service starts.
    """

    resource = "services"
    visits = "service"
    navigates = True

    @override
    def get(self, request, *args, **kwargs):
        """An alias goes to the service it is an alias of.

        Rendered here, the page could only report that nothing supplied a name
        whose record is declared, healthy and listed on the domain page: HQ
        contradicting itself about its own data.
        """

        canonical = alias_target(kwargs["hostname"])
        if canonical:
            return redirect(page_url(Kind.SERVICE, canonical))
        return super().get(request, *args, **kwargs)

    @cached_property
    def service(self):
        return listed_service(self.record["hostname"])

    @cached_property
    def own(self):
        """HQ's own service, when this page is about it. Derived and read-only."""

        own = hq_service()
        if own is not None and self.service.hostname in own.hostnames:
            return own
        return None

    @cached_property
    def held(self) -> dict[str, tuple[ManagedResource, Claim, str]]:
        """Each record this page is the page of, by its own address, with the other name it is for."""

        page = self.service
        claims = (*((claim, "") for claim in page.claims), *((claim, alias) for alias, claim in page.alias_claims))
        rows = ManagedResource.objects.in_bulk({claim.resource_key for claim, _alias in claims}, field_name="key")
        return {
            claim.url: (row, claim, alias)
            for claim, alias in claims
            if (row := rows.get(claim.resource_key)) is not None and row.get_absolute_url() == page.url
        }

    @cached_property
    def relationships(self):
        return for_service(self.service, self.sections, principal=web_principal(self.request.user))

    @cached_property
    def sections(self):
        # All else HQ holds about this name. Only here: the board builds every service and needs none of it.
        return sections_for(self.service)

    @override
    def get_page_actions(self):
        """The way to the site itself, the container's verbs, then the way to the domain.

        In the page head rather than the card that describes the container.
        Which verbs appear is the watching declaration's capabilities, given
        the container's current state.
        """

        container = self.service.container
        presses = (*site_presses(self.service.hostname), *app_presses(container))
        actions = [site_press(self.service.hostname), *map(PageAction.of, presses)]
        watcher = (
            ManagedResource.objects.filter(key=container.watcher).first() if container and container.watcher else None
        )
        if watcher is not None:
            capabilities = resource_capabilities(watcher, running=container.verbs)
            actions.extend(
                verb_action(verb, watcher.key, origin=self.request.get_full_path(), primary=verb == "start")
                for verb in capabilities.page_verbs
                if verb in LIFECYCLE_VERBS
            )
        elif container and self.own is None:
            actions.append(
                PageAction.of(Press(ADOPT, {"kind": CONTAINER_KIND, "token": container.token}, variant=CONTAINER_KIND))
            )
        if self.own is not None:
            actions.append(PageAction("HQ status", reverse("hq_self")))
        elif self.service.zone_key:
            actions.append(PageAction("Domain", page_url(Kind.ZONE, self.service.zone_key)))
        return tuple(actions)

    @override
    def get_context_data(self, **kwargs):
        badges = service_badges(self.record["exposure"]["reach"])
        return super().get_context_data(**kwargs) | {"page_badges": badges}

    @override
    def problems(self):
        """What is open about it, what moves a record behind it or asks to, and
        its faults where no finding is open, each as the finding it raises."""

        principal, said, faults = web_principal(self.request.user), super().problems(), self.record["faults"]
        if faults and all(row["held"] for row in said):
            said = (*said, *fault_rows(self.record["hostname"], faults, principal))
        behind = (Kind.RESOURCE.of(claim.resource_key) for claim in self.service.claims)
        return way_here(self.request.path, principal, problems=said, moving=moving(*behind)).problems

    @override
    def body(self):
        """What it is, where it runs and whether it is healthy, its path, the
        parts nothing declares, all else HQ holds about the name, then how it
        relates and the records behind its other names."""

        record, aliases = self.record, self.record["aliases"]
        read_only = self.own is not None
        missing = map(missing_part, missing_facets(self.service))
        named = references.referenced_by("service", record["hostname"], principal=web_principal(self.request.user))
        also = counted(len(aliases), "other name", "other names") if aliases else None
        server = server_of(record["hostname"])
        site = server.site(record["hostname"]) if server is not None else None
        return (
            Section(
                "Overview",
                Band(
                    (
                        *map(summary_fact, record["summary"]),
                        Fact("Also at", also, tuple(map(Quoted, aliases)), icon="globe"),
                        Fact("Note", Quoted(site["note"]) if site and site["note"] else None),
                    )
                ),
            ),
            self._path(read_only=read_only),
            Section(NOT_SET_UP.head, Band(tuple(missing)), id="parts"),
            *self.sections,
            *related(*named),
            *relations(self.relationships, mapped=True),
            records_section(tuple(self.held.values()), record["hostname"], self.relationships, self.request),
        )

    def _path(self, *, read_only: bool) -> Section:
        """Each route to it as its stops, then what is declared that none meets;
        with none to walk, why, and what was read of it."""

        exposure, service = self.record["exposure"], self.service
        here = "" if read_only else self.request.get_full_path()
        routes = routes_for(service, self.request)
        held: list[Body] = []
        for route in routes:
            # Two answers of one kind (an A and an AAAA record) are two routes via the same DNS, so each says its answer too.
            to = f" to {route.hops[0].name}" if route.hops and route.hops[0].name else ""
            stops = walked(service, route, here=here)
            # A record whose page this is leads nowhere else, and its row holds its presses.
            hops = (
                replace(hop, link=None, presses=()) if hop.link and hop.link.url in self.held else hop
                for hop in stops.hops
            )
            way = Way(replace(stops, hops=tuple(hops)))
            held.append(Section(f"Via {route.via_phrase}{to}", way) if len(routes) > 1 else way)
        if not routes:
            held = [
                Cell(muted=True, parts=Listed(*(Cell(capfirst(gap)) for gap in self.record["path"]["unread"]))),
                *(self._read(hop) for hop in service.path.observed),
            ]
        if apart := off_the_path(service, here=here):
            held.append(Section("Not on the path", apart) if routes else apart)
        gated = Listed("login only at", Listed(*map(Code, exposure["path_gates"])), join="spaced")
        return Section(
            "Path",
            tuple(held),
            aside=Listed(
                Cell.toned(exposure["label"], exposure["tone"]),
                gated if exposure["path_gates"] else None,
                f"via {routes[0].via_phrase}" if len(routes) == 1 else None,
            ),
            presses=(PageAction("Map", self.relationships.focus_url) if self.relationships.focus_url else None,),
        )

    @staticmethod
    def _read(hop) -> Cell:
        """A reading of the name with no path to stand on, and where it was read."""

        source = hop.source
        said = (Cell(source.phrase), Cell.reading(at=source.observed_at) if source.observed_at else None)
        return Cell(f"{hop.phrase}:", parts=Listed(Listed(Cell.of(hop.link), *said), join="spaced"))


class ServicePinView(CommandPress):
    """Keep a service at the top of the list, for this operator only.

    A preference, so it never touches a spec: starring a hostname does not
    bump a generation, queue a reconcile, or change anything about the world.
    """

    submits = PIN
    fixed = frozendict({"kind": SERVICE})
    success_url_name = "control_plane:services"

    # A pin of a service, the mode of the command its route runs: a domain's
    # star is the command's own control.
    @property
    def runs(self) -> Runs:
        return ((self.submits, SERVICE),)


class ServiceMoveView(ServicePinView):
    """Move one favorite past its neighbor.

    Up and down rather than dragging: it is one POST, it works without script,
    and it says out loud which two things swapped, which a drag does not.
    """

    submits = MOVE
