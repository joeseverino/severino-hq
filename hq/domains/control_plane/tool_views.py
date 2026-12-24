"""Operator tools: lookups HQ runs on request."""

from typing import Any, override

from django.views.generic import TemplateView

from hq.platform.application.action_links import Press
from hq.platform.application.capabilities import run_capability
from hq.platform.application.display_words import Code
from hq.platform.application.labels import say
from hq.platform.application.lookup import LOOK_UP_ADDRESS, LOOK_UP_NAME, address_facts, answers_table
from hq.platform.application.moments import moment
from hq.platform.application.page_body import Empty, Form, Section
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.tables import Cell
from hq.platform.core.web_refusals import say_refused
lazy from hq.platform.application import security
lazy from hq.platform.application.capabilities import capability_words, command_spec
lazy from hq.platform.application.command_forms import command_form_class
lazy from hq.platform.application.record_errors import Refused


class ToolsView(PageMixin, TemplateView):
    """The lookups an operator's question usually takes several of at once,
    each a registered command with a page of its own at ``/commands/<name>/``,
    answered here on a plain GET."""

    page_title = "Tools"
    page_lede = "Looked up on public DNS, not AdGuard."

    @override
    def body(self):
        lookups = (
            self._lookup(LOOK_UP_NAME, "name", "Name lookup"),
            self._lookup(LOOK_UP_ADDRESS, "address", "Address lookup"),
        )
        return lookups if any(lookups) else (Empty("No tools available."),)

    def _lookup(self, name: str, field: str, heading: str) -> Section | None:
        """The one field a lookup asks, over what it answers once asked; None
        for a reader who may not run it."""

        principal, spec = security.web_principal(self.request.user), command_spec(name)
        if not spec.permitted_to(principal):
            return None
        asked = self.request.GET.get(field, "").strip()
        # Both lookups stand on one page, so each names its own ids. An empty
        # field is not a lookup of the empty string.
        form = command_form_class(spec, fields=(field,))(
            {field: asked} if asked else None, auto_id=f"{field}-lookup-%s"
        )
        asks = Form(form, capability_words(name), method="get")
        if not form.is_valid():
            return Section(heading, asks)
        ran = run_capability(name, {field: asked}, principal=principal)
        if isinstance(ran, Refused):
            say_refused(self.request, ran, form=form)
            return Section(heading, asks)
        read: Any = ran.answer
        if name == LOOK_UP_NAME:
            by = Cell(say(t"Answered by {Code(read['resolver'])}"), muted=True) if read["resolver"] else None
            return Section(heading, (asks, answers_table(read["answers"])), aside=by)
        # A stored answer is read again by a press of its own, beside the
        # moment it was read, which comes back to this page.
        stored = moment(read.get("observed_at"), naive="keep")
        return Section(
            heading,
            (asks, address_facts(read)),
            aside=Cell.reading(at=stored) if stored else None,
            presses=(PageAction.of(Press(LOOK_UP_ADDRESS, sends={"address": asked})),) if stored else (),
        )
