"""A held change's own page, and the decision on it."""

from functools import cached_property
from typing import Any, override
from urllib.parse import parse_qs, urlsplit

from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.application import approval_review, approvals
from hq.platform.application.history import ENTRIES, HistoryGroup, chain_made, chain_url
from hq.platform.application.pages import PageMixin
from hq.platform.application.routes import reverse
from hq.platform.application.security import Capability, safe_next, web_principal
from hq.platform.core.action_item_views import ActionItemsView
from hq.platform.core.writes import CommandPress

# Where a held request is reached from, and where a reader with nowhere else to go returns.
NEEDS_YOU = (ActionItemsView.page_title, reverse_lazy("action_items"))


class HeldRequestView(PageMixin, TemplateView):
    """A held request, as what it asks: its decision while it waits, then how
    it ended and the work it queued, which leads on to its workflow's page.

    Read under the audit log's capability, since it draws the request's
    entries, so whether a request exists is told only to who may read them.
    """

    required_capability = Capability.READ_AUDIT_LOG
    template_name = "approvals/request.html"
    page_trail = (NEEDS_YOU,)

    held: ApprovalRequest

    @cached_property
    def review(self) -> dict[str, Any]:
        return approval_review.review(self.held, web_principal(self.request.user))

    @override
    def get(self, request, *args, **kwargs):
        held = ApprovalRequest.objects.filter(pk=kwargs["approval_id"]).first()
        if held is None:
            return redirect(NEEDS_YOU[1])
        self.held = held
        return super().get(request, *args, **kwargs)

    @override
    def get_page_title(self) -> str:
        return approval_review.title(self.held)

    @override
    def get_context_data(self, **kwargs):
        steps = chain_made(ApprovalRequest, self.held.pk)
        return {
            **super().get_context_data(**kwargs),
            "approval": self.review,
            "entries": (HistoryGroup(steps),) if steps else (),
            "entries_heading": ENTRIES,
            "entries_url": chain_url(steps[0].events[0].trace) if steps else "",
        }


class ApprovalDecisionView(CommandPress):
    """Agree to a held change, or refuse it: the decision its route ``submits``.

    Only the browser holds ``approval.approve`` and ``approval.reject``, and
    ``application.approvals`` checks them again, so a second surface cannot
    forget to. Pressed on a list, it stays there, where the row moves.
    """

    success_url_name = "action_items"

    @override
    def went_to(self, answer: dict[str, Any]) -> str:
        back = self.get_success_url()
        page = urlsplit(back)
        if page.path != reverse("approvals:request", kwargs=self.kwargs):
            return back
        # On the request's own page: approved, to the workflow it moves;
        # rejected, back where the request was opened from.
        if answer.get("approved"):
            return approvals.leads(answer["approved"]) or back
        if answer.get("rejected"):
            opened_from = parse_qs(page.query).get("next", [""])[0]
            return safe_next(self.request, fallback=str(NEEDS_YOU[1]), given=opened_from)
        return back
