"""The connections page and asking the controller to read now."""

from functools import cached_property
from typing import override

from django.conf import settings
from django.views import View
from django.views.generic import TemplateView
lazy from django.template.loader import render_to_string

from hq.domains.control_plane.observations.host import SECRETS_UNIT
from hq.platform.application.action_links import READ_NOW_CAPABILITY, read_now_payload
from hq.platform.application.asks import Ask, AskMixin, read_ask
from hq.platform.application.connections.context import connections_context
from hq.platform.application.findings.controller import pocket_id_reading
from hq.platform.application.findings.steps import on_unit
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.pocket_id_manager import card, registration, sign_in
from hq.platform.application.resource_operations import ACTION_CAPABILITY
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
lazy from hq.platform.application.findings.derived import offered

from .connection_tables import connections_table, setup_fields
from .models import Applied, OperationRequest

READ_VAULT = "Read vault"


class ConnectionListView(PageMixin, TemplateView):
    """What HQ can reach, as the controllers last found it.

    Read-only by construction. Every row here started as a 1Password item, and
    the only way to change one is to change that item, so this page reports
    and never edits, which is what keeps it from becoming a second inventory.
    """

    template_name = "control_plane/connection_list.html"
    page_title = "Connections"

    @cached_property
    def _connections(self):
        return connections_context(principal=web_principal(self.request.user), request=self.request)

    @override
    def get_page_actions(self):
        # Beside the title with every other page's controls, not on a line of
        # their own halfway down the summary.
        inspect = reverse("connection")
        found = self._connections
        actions: list[PageAction | Ask] = []
        if found.setups or found.unconfigured or found.again:
            # What the page is for when growing HQ: always reachable, whether
            # anything is left unconnected or not.
            actions.append(
                PageAction(
                    "Add a connection", reverse("control_plane:connections") + "#connection-setup-heading", primary=True
                )
            )
        actions.append(PageAction("Your connection", inspect, modal="connection"))
        read_all = found.read_all
        if read_all:
            actions.append(read_ask(read_all.label, read_all.url, title=read_all.reason))
        return tuple(actions)

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["connections"] = self._connections
        context["table"] = connections_table(self._connections, self.request)
        context["setup_fields"] = setup_fields((*self._connections.setups, *self._connections.again))
        if pocket_id := registration():
            context["pocket_id"] = pocket_id
            # Checking is applying it: Pocket ID takes the manager's assertion or
            # refuses it. It leads only while its last change is not yet applied.
            context["pocket_id_check"] = PageAction.command(
                ACTION_CAPABILITY[OperationRequest.Action.RECONCILE],
                pocket_id.resource.key,
                primary=pocket_id.resource.applied is not Applied.CHECKED,
            )
        if (reading := pocket_id_reading()) is not None:
            context["pocket_id_reading"] = card(reading)
        if settings.SEVERINO_OIDC_ENABLED:
            context["sign_in_key"] = sign_in()
        # Reading the vault now is starting the refresh unit.
        fixes = on_unit("infrastructure.resource.start", SECRETS_UNIT, None, intent=READ_VAULT)
        context["read_vault"] = offered(fixes, web_principal(self.request.user))
        context["page_facts"] = render_to_string("control_plane/_connection_summary.html", context)
        return context


class ReadNowView(AskMixin, View):
    """Ask the controller to read one connection, one kind, or everything now,
    named by the form or the action's URL."""

    capability = READ_NOW_CAPABILITY
    back_to = "control_plane:connections"

    @override
    def payload(self):
        return read_now_payload(self.request.GET, self.request.POST)
