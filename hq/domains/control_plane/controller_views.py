"""The controller's own page."""

from typing import override

from django.views.generic import TemplateView

from hq.domains.control_plane.models import InboundSource
from hq.platform.application.connections.setup import docs_url
from hq.platform.application.controller_page import ControllerPage, controller_page, controller_problems
from hq.platform.application.hq_context.sight_part import sight
from hq.platform.application.inbound_events import channel_standing, setup_guide
from hq.platform.application.labels import Listed, capfirst, say
from hq.platform.application.linked import Linked
from hq.platform.application.moments import length, when
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import Cell, DataTable, Fact, Row, Said
from hq.platform.application.tone import Phrase
from hq.platform.application.ui import ended

from .views import CHANGE_COLUMNS, change_cells


class ControllerView(PageMixin, TemplateView):
    """Whether the controller is arriving, what it last read, and what waits for it.

    Read-only. The controller is not something HQ operates: it arrives, pulls
    its work and reports, and this page is what HQ knows of that.
    """

    template_name = "control_plane/controller.html"
    page_title = "Controller"

    @override
    def get_page_actions(self):
        return (
            PageAction("Events", reverse("control_plane:events")),
            PageAction("Connections", reverse("control_plane:connections")),
        )

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        controller = context["controller"] = controller_page()
        context["problems"] = controller_problems(web_principal(self.request.user))
        # How current the readings are, counted as HQ's own page counts them.
        seen = context["sight"] = sight()
        context["facts"] = _facts(controller, seen.said)
        context["pending"] = DataTable(
            "Pending", CHANGE_COLUMNS, tuple(Row(change_cells(run)) for run in controller.waiting)
        )
        context["start_guide"] = docs_url("Install.md", "11-the-controllers-first-reading")
        return context


def _facts(controller: ControllerPage, current: Phrase) -> tuple[Fact, ...]:
    """Whether the controller and the listener arrive, how current what they
    read is, and when it reads next."""

    standing, listener = controller.standing, channel_standing(InboundSource.WORKER)
    seen: str = ""
    if standing.known:
        seen = say(t"Last connected {when(standing.seen_at)}.")
    else:
        seen = "No controller has connected to this HQ yet."
    if standing.known and standing.silent:
        seen = say(t"Last connected {when(standing.seen_at)}. Nothing has been read or changed since.")
    if listener.known:
        heard: Said = say(t"Last seen {when(listener.seen_at)}.")
    else:
        guide = setup_guide(InboundSource.WORKER, listener)
        heard = Linked("Setup guide", guide) if guide else None
    read = Cell.reading(at=controller.swept_at)
    reading = Fact("Reading", current, read, icon="eye") if controller.swept_at else Fact("Reading", read, icon="eye")
    return (
        Fact("Controller", Cell.state(standing.state, dot=True, ink="context"), seen, icon="activity"),
        Fact(capfirst(listener.named), Cell.state(listener.state, dot=True, ink="context"), heard, icon="bell"),
        reading,
        Fact("Next read", *_next_read(controller), icon="clock"),
    )


def _next_read(controller: ControllerPage) -> tuple[Said, tuple[Said, ...]]:
    cadence = ended(controller.cadence)
    if not controller.standing.known:
        return "After the first run", (f"{controller.cadence} once it runs.",)
    if controller.overdue and (oldest := controller.oldest):
        late = Listed(oldest.sight.label, Cell.reading(at=oldest.sight.tried_at))
        return controller.overdue_said, (late, cadence)
    if controller.sweep_due:
        return "Shortly", (cadence,)
    if controller.next_sweep_at:
        return say(t"In {length(controller.next_sweep_at)}"), (cadence,)
    return "After the first run", ()
