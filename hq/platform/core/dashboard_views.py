"""The dashboard: its glance panels, their settings, the contacts panel and the links an operator pins."""

from collections.abc import Sequence
from datetime import timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any, override

from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.text import get_text_list
from django.views.generic import FormView, TemplateView, UpdateView, View

from hq.domains.calendars.services import calendar_choices
from hq.domains.control_plane.models import DashboardConfiguration
from hq.platform.application import fragments, getting_started, notifications, section_choice
from hq.platform.application.action_links import Press
from hq.platform.application.asks import ASK, AskMixin
from hq.platform.application.cadence import WorkerStanding, controller_standing
from hq.platform.application.calendar import calendar_month, month_of
from hq.platform.application.capabilities import command_spec
from hq.platform.application.command_forms import command_form_class
from hq.platform.application.command_targets import CommandTargetOption
from hq.platform.application.connections.setup import docs_url
from hq.platform.application.dashboard import dashboard_highlights, operating_snapshot
from hq.platform.application.derivations import every_revision
from hq.platform.application.domains import dashboard_panels
from hq.platform.application.facts import last_read
from hq.platform.application.glance import DASHBOARD_SETTINGS, controller_fact, glance_context
from hq.platform.application.glance_refresh import DASHBOARD_REFRESH, DASHBOARD_REFRESH_STALE
from hq.platform.application.labels import SAVE_CHANGES, dotted
from hq.platform.application.linked import Linked
from hq.platform.application.outward_links import link_choices, outward_links
from hq.platform.application.page_body import Band, Form, Section, charted
from hq.platform.application.pages import PageAction, PageDialog, PageMixin, PageVisit
from hq.platform.application.pieces import Partial
from hq.platform.application.pins import CHOOSE, DASHBOARD_LINK
from hq.platform.application.request.path import request_path
from hq.platform.application.routes import reverse
from hq.platform.application.security import Principal, web_principal
from hq.platform.application.short_lists import short_list
from hq.platform.application.tables import Cell, Piece, Row, quiet
from hq.platform.application.tone import Tone
from hq.platform.application.ui import measured
from hq.platform.application.url_query import with_query
from hq.platform.application.visit_refresh import worth_asking
from hq.platform.core.writes import Answer, CapabilityCommandMixin, CommandFormPage, CommandPress

if TYPE_CHECKING:
    from django.forms import BaseForm

    from hq.platform.application.dashboard import OperatingSnapshot
    from hq.platform.application.findings.told import Told

# What is urgent is read on the dashboard itself, beside the held requests
# and the work a person set going, while all of it is this many or fewer.
NOTIFICATIONS_IN_PLACE = 3
# What the links chooser says above its boxes, in its dialog and on its page.
LINKS_LEDE = "Leave all unchecked to show every link."


def _links_form(user, data=None):
    """Which outward links the dashboard shows, a box to tick for each, as
    the pin command takes them."""

    choices = link_choices(user)
    form_class = command_form_class(
        command_spec(CHOOSE),
        fields=("keys",),
        record_choices={"keys": tuple(CommandTargetOption(link["href"], link["label"]) for link, _chosen in choices)},
    )
    chosen = [link["href"] for link, chosen in choices if chosen]
    return form_class(data, auto_id="links-%s", initial={"keys": chosen})


class DashboardLinkChoiceView(PageMixin, CapabilityCommandMixin, FormView):
    """Choose which outward links the dashboard shows, for this operator only.

    A preference, so it is stored the same way starring a domain is and reaches
    no spec, no generation and no controller: the world does not change because
    somebody decided which shortcuts they want. The answer leads back to the
    links, so what is shown is what was stored.
    """

    page_title = "Dashboard links"
    page_lede = LINKS_LEDE
    page_trail = (("Dashboard", reverse_lazy("dashboard")),)
    submits = CHOOSE

    @override
    def get_form(self, form_class=None):
        return _links_form(self.request.user, self.request.POST if self.request.method == "POST" else None)

    @override
    def payload(self, form):
        return {**super().payload(form), "kind": DASHBOARD_LINK}

    @override
    def get_success_url(self) -> str:
        return reverse("dashboard") + "#links"

    @override
    def body(self):
        return (_asked(self.form),)


class DashboardView(PageMixin, TemplateView):
    """The day, what needs its reader, and each domain's leading figures.

    Domains contribute through their cards, overviews and notifications;
    nothing here names one. A card with nothing to say is not there, so its
    row closes up.
    """

    page_tab = "Dashboard"
    # What its estate figures count (``application.page_reads``): connecting
    # these first fills the page HQ opens on.
    page_reads = ("tailscale.device", "portainer.container", "cloudflare.dns_record", "caddy.route", "machine")

    @cached_property
    def principal(self) -> Principal:
        return web_principal(self.request.user)

    @cached_property
    def snapshot(self) -> OperatingSnapshot:
        return operating_snapshot(principal=self.principal)

    @cached_property
    def waiting(self) -> tuple[list[Told], list[Told]]:
        """What waits on its reader, and what Notifications only tells them."""

        return notifications.split_waiting(self.snapshot["notifications"])

    @override
    def get_page_title(self) -> str:
        hour = timezone.localtime().hour
        greeting = "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"
        name = self.request.user.first_name if self.request.user.is_authenticated else ""
        return f"{greeting}, {name}" if name else greeting

    @override
    def visit(self) -> PageVisit | None:
        """What Notifications is drawn from, asked for again once the page is
        showing, when any of it is due."""

        return PageVisit("page", "dashboard") if worth_asking("page", "dashboard") else None

    @override
    def body(self):
        found = dashboard_highlights(self.principal)
        top, below = found["highlights"], found["below"]
        return (
            self._notifications(),
            self._getting_started(),
            *map(_highlight, top),
            Section("Across HQ", Band(tuple(found["compact"]), size="line")),
            # Each domain's leading chart; its own calendar is read on its pages.
            *(charted(chart) for each in (*top, *below) if each["overview"] for chart in each["overview"].charts[:1]),
            self._calendar(),
            *dashboard_panels(self.principal),
            *map(_highlight, below),
            self._links(),
        )

    def _notifications(self) -> Section | None:
        """A cut of the list Notifications draws (``notifications.at_a_glance``), so a row there is the
        row here, and how many more of those the page's head counts it leaves out."""

        rows = notifications.at_a_glance(self.waiting[0], NOTIFICATIONS_IN_PLACE)
        if not rows:
            return None
        rest = notifications.count_waiting(item for item in self.waiting[0] if item not in rows)
        drawn = {"items": rows, "grouped": True, "triage": True, "glance": True, "rest": rest}
        return Section("Notifications", Piece(Partial.NOTIFICATIONS, drawn, words=""))

    def _getting_started(self) -> Section | None:
        """The setup steps a new HQ has left, gone once they are done. Every
        step while any is left, the done ones marked, so the row shows how far
        a new HQ has come."""

        left = getting_started.remaining(self.principal)
        if not left:
            return None
        guide = Cell("Install guide", docs_url("Install.md"), external=True)
        return Section(
            "Get started",
            short_list(
                "Setup steps",
                tuple(
                    (Cell(step.label, muted=True), Cell.toned("Done", Tone.GOOD))
                    if step.done
                    else Row(
                        (Cell(step.label, lines=quiet(step.why)),),
                        actions=(PageAction("Open", step.url, title=step.label),),
                    )
                    for step in getting_started.steps(self.principal)
                )
                + _more_sections(),
            ),
            aside=Cell(measured(len(left), "left"), parts=dotted(guide)),
            counted=False,
        )

    # Paging the month reads what its card shows and nothing else (``regions``).
    def _calendar(self) -> Section | None:
        today = timezone.localdate()
        month = month_of(self.request.GET.get("month"), today)
        calendar = calendar_month(
            month, reader=self.principal, choices=calendar_choices(self.request.user), today=today
        )
        if calendar.empty:
            return None
        nav = {
            "unit": "month",
            "previous": with_query("", {"month": f"{(month - timedelta(days=1)):%Y-%m}"}),
            "next": with_query("", {"month": f"{(month + timedelta(days=32)):%Y-%m}"}),
            # Today leads back only from another month.
            "today": "" if calendar.is_current else "?",
        }
        return Section(
            "",
            Piece(Partial.MONTH_GRID, {"calendar": calendar, "compact": True}, words=""),
            id="calendar",
            moment=calendar.month,
            when="month",
            aside=Cell(piece=Piece(Partial.CALENDAR_NAV, nav, words="")),
            turns=True,
        )

    regions = frozendict({"calendar": _calendar})

    def _links(self) -> Section | None:
        links, _ = outward_links(self.request.user)
        if not links:
            return None
        chooser = PageDialog(
            "links", "Dashboard links", lede=LINKS_LEDE, body=(_asked(_links_form(self.request.user)),)
        )
        return Section(
            "Links",
            Piece(Partial.LINK_CHIPS, {"links": links}, words=""),
            presses=(PageAction.of(Press(CHOOSE, variant=DASHBOARD_LINK), modal=chooser),),
        )

    @override
    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        if self.alone is not None:
            return context
        doing, told = self.waiting
        controller = controller_standing()
        # What waits on this person, counted as the header's count endpoint counts it.
        waits = notifications.count_waiting(self.snapshot["notifications"])
        context.update(
            last_read=last_read(),
            # While work on a row is under way its count follows it, as the row does.
            notifications_moving=any(item.get("under_way") for item in doing),
            notice_count=len(told),
            dismissed_count=sum(1 for item in self.snapshot["notifications"] if item["dismissed"]),
            notification_count=waits,
            show_notification_count=True,
            **_glance(self.request, controller),
            page_dateline=timezone.localdate(),
            page_aside=DashboardGlanceView.template_name,
        )
        context["page_facts"] = render_to_string(f"{DashboardGlanceView.template_name}#status", context)
        return context


def _more_sections() -> tuple[Row, ...]:
    """The sections a new HQ starts without, in one line; no step, since an HQ may never want them."""

    off = [switch.group for switch, on in section_choice.switches() if not on]
    if not off:
        return ()
    more = PageAction("Choose", f"{reverse('hq_self')}#hq-sections", title="Optional sections")
    named = f"Enable {get_text_list(off, 'or')} to add its pages to the menu."
    return (Row((Cell("Optional sections", lines=quiet(named)),), actions=(more,)),)


def _asked(form: BaseForm) -> Form:
    """The links chooser, in its dialog and on its page."""

    return Form(form, SAVE_CHANGES, cancel=reverse("dashboard"), action=reverse("dashboard_links"))


def _highlight(domain: dict[str, Any]) -> Section:
    """A domain's headline figures. Its contributors own the names, figures and windows."""

    overview = domain["overview"]
    return Section(
        domain["label"],
        Band(tuple(domain["figures"]), size="lead"),
        aside=overview.period if overview else None,
        more=Linked(
            (overview.opens if overview else "") or f"View {domain['label']}",
            (overview.url if overview else "") or domain["cards"][0]["url"],
        ),
    )


def _glance(request, controller: WorkerStanding) -> dict[str, Any]:
    """What the glance draws: how this browser reaches HQ, by the reading its
    panel opens on, how the controller stands, and the panels."""

    return glance_context(leading=(request_path(request).connection.glance_fact, controller_fact(controller)))


class DashboardGlanceView(AskMixin, View):
    """The strip, and where a panel's Refresh asks for every panel (an ask)."""

    http_method_names: Sequence[str] = ("get", "post")
    template_name = "core/_dashboard_glance.html"
    capability = DASHBOARD_REFRESH
    runs = ((DASHBOARD_REFRESH, ASK),)
    back_to = "dashboard"

    def get(self, request):
        """The strip as it stands; "unchanged" to a poll while nothing was written."""

        return fragments.render(
            request, self.template_name, lambda: _glance(request, controller_standing()), revision=every_revision()
        )

    @override
    def answered(self, request):
        """A panel's Refresh is answered with the strip, drawn after the ask."""

        return render(request, self.template_name, _glance(request, controller_standing()))


class DashboardGlanceStaleView(CommandPress):
    """The due panels asked for, which the strip posts when it is drawn holding
    one, answered with the strip drawn after, unsaid: nobody pressed for it."""

    submits = DASHBOARD_REFRESH_STALE
    answers = Answer.QUIET
    success_url_name = "dashboard_glance"


class DashboardGlanceSettingsView(CommandFormPage, UpdateView):
    model = DashboardConfiguration
    creates = updates = DASHBOARD_SETTINGS
    listed_route = "dashboard"
    page_title = "Dashboard settings"
    page_trail = (("Dashboard", reverse_lazy("dashboard")),)
    field_order = ("infrastructure_label", "weather_point", "weather_label")
