"""A held change's own page, and the decision on it."""

from functools import cached_property
from typing import Any, override
from urllib.parse import urlsplit

from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.application import approval_review, approvals
from hq.platform.application.automation_runs import PREVIEWED
from hq.platform.application.automation_verdict import preview_of
from hq.platform.application.history import ENTRIES, chain_url, chains_made
from hq.platform.application.page_body import History, Section, Split
from hq.platform.application.pages import PageMixin, offered
from hq.platform.application.pieces import Partial
from hq.platform.application.run_pages import run_diffs, workflow_for
from hq.platform.application.security import Capability, web_principal
from hq.platform.application.tables import Piece
from hq.platform.application.work_runs import run_url
from hq.platform.core.notification_views import NotificationsView
from hq.platform.core.writes import CommandPress
lazy from hq.platform.application.held_answer import request_url

# Where a held request is reached from, and where a reader with nowhere else to go returns.
NOTIFICATIONS = (NotificationsView.page_title, reverse_lazy("notifications"))


class HeldRequestView(PageMixin, TemplateView):
    """A held request, as what it asks: its decision while it waits, then how
    it ended and the work it queued, which leads on to its workflow's page.

    Read under the audit log's capability, since it draws the request's
    entries, so whether a request exists is told only to who may read them.
    """

    required_capability = Capability.READ_AUDIT_LOG
    page_trail = (NOTIFICATIONS,)

    held: ApprovalRequest

    @cached_property
    def review(self) -> dict[str, Any]:
        return approval_review.review(self.held, web_principal(self.request.user))

    @override
    def get(self, request, *args, **kwargs):
        held = ApprovalRequest.objects.filter(pk=kwargs["approval_id"]).first()
        if held is None:
            return redirect(NOTIFICATIONS[1])
        self.held = held
        return super().get(request, *args, **kwargs)

    @override
    def get_page_title(self) -> str:
        return approval_review.title(self.held)

    @override
    def get_page_trail(self):
        leads = workflow_for(self.held, user=self.request.user)
        return (*self.page_trail, *(((leads.label, leads.url),) if leads else ()))

    @property
    @override
    def follows(self) -> str:
        return "run"

    @property
    @override
    def live(self) -> bool:
        """While the work its approval queued moves."""

        work = self.review["work"]
        return work is not None and work.live

    @override
    def body(self):
        steps, preview = chains_made(self.held), preview_of({"operation_id": self.held.baseline.get(PREVIEWED)})
        whole = chain_url(steps[0].events[0].trace) if steps else ""
        return (
            Split(
                Piece(Partial.APPROVAL_CARD, {"entry": self.review}, words=self.get_page_title()),
                (Section(ENTRIES, History(steps, whole=whole), folded=True),),
            ),
            # What the preview an apply was asked from would change, as that run's page draws it.
            *(
                run_diffs(preview)
                if preview is not None and offered(self.request.user, run_url(str(preview.pk)))
                else ()
            ),
        )


class ApprovalDecisionView(CommandPress):
    """Agree to a held change, or refuse it: the decision its route ``submits``.

    Only the browser holds ``approval.approve`` and ``approval.reject``, and
    ``application.approvals`` checks them again, so a second surface cannot
    forget to. Pressed on a list, it stays there, where the row moves.
    """

    success_url_name = "notifications"

    @override
    def went_to(self, answer: dict[str, Any]) -> str:
        back = self.get_success_url()
        decided = answer.get("approved") or answer.get("rejected")
        if not decided or urlsplit(back).path != request_url(self.kwargs["approval_id"]):
            return back
        # On the request's own page, to the workflow it is a step of.
        return approvals.leads(decided) or back
