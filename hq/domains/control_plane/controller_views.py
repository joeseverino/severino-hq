"""The controller's own page."""

from typing import override

from django.views.generic import TemplateView

from hq.domains.control_plane.models import InboundSource
from hq.platform.application.connections.setup import docs_url
from hq.platform.application.controller_page import controller_page, controller_problems
from hq.platform.application.hq_context.sight_part import sight
from hq.platform.application.inbound_events import channel_standing, setup_guide
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import DataTable, Row

from .views import CHANGE_COLUMNS, change_cells


class ControllerView(PageMixin, TemplateView):
    """Whether the controller is arriving, what it last read, and what waits for it.

    Read-only. The controller is not something HQ operates: it arrives, pulls
    its work and reports, and this page is what HQ knows of that.
    """

    template_name = "control_plane/controller.html"
    page_title = "Controller"
    page_lede = (
        "The controller runs on your server. It reads what HQ shows from each connected "
        "service and applies the changes you queue."
    )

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
        context["sight"] = sight()
        listener = context["listener"] = channel_standing(InboundSource.WORKER)
        context["listener_guide"] = setup_guide(listener)
        context["pending"] = DataTable(
            "Pending", CHANGE_COLUMNS, tuple(Row(change_cells(run)) for run in controller.waiting)
        )
        context["start_guide"] = docs_url("Install.md", "11-the-controllers-first-reading")
        return context
