"""Services: the catalog, one service's page, publishing a new one, and the favorites order."""

from functools import cached_property
from typing import override

from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.platform.application import references
from hq.platform.application.absence import NOT_SET_UP
from hq.platform.application.action_links import Press
from hq.platform.application.adoption import ADOPT, ADOPT_SERVICE, unmanaged_services
from hq.platform.application.command_routes import Runs
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import entity_link, page_url
from hq.platform.application.exposure import OPEN
from hq.platform.application.exposure_fixes import gate_links
from hq.platform.application.front_doors import door_of, front_doors
from hq.platform.application.hq_self import hq_service
from hq.platform.application.inventory import inventory_state, sweeps_read
from hq.platform.application.labels import Listed, capfirst
from hq.platform.application.page_body import Band, Body, Form, Notice, Section, Way
from hq.platform.application.pages import PageAction, PageMixin, RowMark, RowOrder
from hq.platform.application.path_model import Route
from hq.platform.application.pins import FAVORITES, MOVE, PIN, SERVICE, ordered
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.references import Kind
from hq.platform.application.related import related
from hq.platform.application.resource_capabilities import (
    LIFECYCLE_VERBS,
    resource_capabilities,
)
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.service_context import (
    missing_facets,
    part_rows,
    routes_for,
    sections_for,
    service_badges,
)
from hq.platform.application.service_facets import RUNTIME_FACET
from hq.platform.application.service_list import listed_service, listed_services
from hq.platform.application.services import alias_summary, alias_target, fault_rows
from hq.platform.application.site_flow import putting
from hq.platform.application.site_publish import CHANGE, PUBLISH
from hq.platform.application.tables import Cell, DataTable, Fact
from hq.platform.application.ui import counted
from hq.platform.core.writes import CommandPress
lazy from hq.platform.application.page_relations import for_service, relations

from .forms import ServiceStartForm
from .models import ManagedResource
from .observations.portainer import CONTAINER_KIND
from .providers import PROVIDERS, service_facets
from .service_tables import aliases_table, missing_part, parts_table, services_table, summary_fact, unmanaged_table
from .views import verb_action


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
    page_reads = ("cloudflare.dns_record", "npm.proxy_host", "adguard.rewrite", "caddy.route", "machine")

    @override
    def get_page_actions(self):
        # "Add" on the services board starts a service, not the resource picker.
        words = "Publish a service"
        if front_doors():
            return (PageAction.of(Press(PUBLISH, intent=words), primary=True),)
        return (PageAction(words, reverse("control_plane:service_start"), primary=True),)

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
            start_url=reverse("control_plane:service_start"),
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
            if any(not PROVIDERS[item.kind].adoption_gap for item in service.items)
        ]
        return Section(
            "Unmanaged names",
            unmanaged_table(rows),
            folded=True,
            lede="From a read-only connection, an unmanaged domain, or settings HQ could not read.",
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
    def relationships(self):
        return for_service(self.service, self.sections, principal=web_principal(self.request.user))

    @cached_property
    def sections(self):
        # All else HQ holds about this name. Only here: the board builds every service and needs none of it.
        return sections_for(self.service)

    @override
    def get_page_actions(self):
        """The container's verbs, then the way to the domain.

        In the page head rather than the card that describes the container.
        Which verbs appear is the watching declaration's capabilities, given
        the container's current state.
        """

        if self.own is not None:
            # HQ does not act on itself from its own page.
            return ()
        container = self.service.container
        actions: list[PageAction | None] = []
        if (door := door_of(self.service.hostname)) is not None:
            name = self.service.hostname
            actions += (
                PageAction.of(Press(PUBLISH, given={"hostname": name}, variant=CHANGE)),
                PageAction.of(putting(name, door.server, None)),
            )
        watcher = (
            ManagedResource.objects.filter(key=container.watcher).first() if container and container.watcher else None
        )
        if watcher is not None:
            capabilities = resource_capabilities(watcher, running=container.verbs)
            actions.extend(
                verb_action(verb, watcher.key, origin=self.request.get_full_path())
                for verb in capabilities.page_verbs
                if verb in LIFECYCLE_VERBS
            )
        elif container:
            actions.append(
                PageAction.of(Press(ADOPT, {"kind": CONTAINER_KIND, "token": container.token}, variant=CONTAINER_KIND))
            )
        if self.service.zone_key:
            actions.append(PageAction("Domain", page_url(Kind.ZONE, self.service.zone_key)))
        return tuple(actions)

    @override
    def get_context_data(self, **kwargs):
        badges = service_badges(self.record["exposure"]["reach"], own=self.own is not None)
        return super().get_context_data(**kwargs) | {"page_badges": badges}

    @override
    def problems(self):
        """Its faults where nothing is open about it, each as the finding it raises."""

        found = self.record["faults"]
        faults = fault_rows(self.record["hostname"], found, web_principal(self.request.user)) if found else ()
        return super().problems() or faults

    @override
    def body(self):
        """What it is, where it runs and whether it is healthy, its path, the
        parts nothing declares, all else HQ holds about the name, then how it
        relates and the records behind its other names."""

        record, aliases = self.record, self.record["aliases"]
        read_only = self.own is not None
        machine = entity_link("machine", self.own.machine) if self.own and self.own.machine else None
        missing = (missing_part(facet, read_only=read_only, own=machine) for facet in missing_facets(self.service))
        named = references.referenced_by("service", record["hostname"], principal=web_principal(self.request.user))
        also = counted(len(aliases), "other name", "other names") if aliases else None
        return (
            Section(
                "Overview",
                Band(
                    (
                        *map(summary_fact, record["summary"]),
                        Fact("Also at", also, tuple(map(Quoted, aliases)), icon="globe"),
                    )
                ),
            ),
            self._path(read_only=read_only),
            Section(NOT_SET_UP.head, Band(tuple(missing)), id="parts"),
            *self.sections,
            *related(*named),
            *relations(self.relationships, mapped=True),
            # Apart from the path: an alias's record there would read as a second one competing for this name.
            Section(
                "Other names",
                aliases_table(record["alias_records"]),
                id="resources",
                folded=True,
                aside=alias_summary(aliases) if record["alias_records"] else None,
            ),
        )

    def _path(self, *, read_only: bool) -> Section:
        """Each route to it over the table of its parts; with none to walk, what is declared and what was read."""

        exposure, service, here = self.record["exposure"], self.service, self.request.get_full_path()
        gates = tuple(map(PageAction.of, gate_links(service))) if exposure["level"] == OPEN and not read_only else ()
        routes = routes_for(service, self.request)
        held: list[Body] = []
        for route in routes:
            way = Way(route, tabled=True)
            # Two answers of one kind (an A and an AAAA record) are two routes via the same DNS, so each says its answer too.
            to = f" to {route.hops[0].name}" if route.hops and route.hops[0].name else ""
            held += (
                Section(f"Via {route.via_phrase}{to}", way) if len(routes) > 1 else way,
                parts_table(part_rows(service, route), read_only=read_only, here=here),
            )
        if not routes:
            held = [
                parts_table(part_rows(service, Route("", ())), read_only=read_only, here=here),
                Cell(muted=True, parts=Listed(*(Cell(capfirst(gap)) for gap in self.record["path"]["unread"]))),
                *(self._read(hop) for hop in service.path.observed),
            ]
        gated = Listed("login only at", Listed(*map(Code, exposure["path_gates"])), join="spaced")
        return Section(
            "Path",
            (
                Notice("No sign-in", "Anyone on the internet can open this without signing in.", gates)
                if gates
                else Cell(),
                *held,
            ),
            aside=Listed(
                Cell.toned(exposure["label"], exposure["tone"]),
                gated if exposure["path_gates"] else None,
                f"via {routes[0].via_phrase}" if len(routes) == 1 else None,
            ),
            presses=(
                PageAction("View on map", self.relationships.focus_url) if self.relationships.focus_url else None,
            ),
        )

    @staticmethod
    def _read(hop) -> Cell:
        """A reading of the name with no path to stand on, and where it was read."""

        source = hop.source
        said = (Cell(source.phrase), Cell.reading(at=source.observed_at) if source.observed_at else None)
        return Cell(f"{hop.phrase}:", parts=Listed(Listed(Cell.of(hop.link), *said), join="spaced"))


class ServiceStartView(PageMixin, TemplateView):
    """Ask for a hostname, then stand on its page.

    The whole of "publish a service" is knowing the name. Everything after it
    is already offered, seeded, by the page that name leads to.
    """

    page_title = "Publish a service"
    page_trail = (("Services", reverse_lazy("control_plane:services")),)

    @cached_property
    def form(self) -> ServiceStartForm:
        return ServiceStartForm(self.request.GET if "hostname" in self.request.GET else None)

    @override
    def get(self, request, *args, **kwargs):
        """The question, or with its answer the page that name leads to: a
        lookup, so its form is a GET and sending it writes nothing."""

        if self.form.is_valid():
            return redirect(page_url(Kind.SERVICE, self.form.cleaned_data["hostname"]))
        return self.render_to_response(self.get_context_data(**kwargs), status=400 if self.form.is_bound else 200)

    @override
    def body(self):
        return (Form(self.form, "Continue", cancel=reverse("control_plane:services"), method="get"),)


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
