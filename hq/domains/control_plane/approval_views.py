"""The address a held request is known by, which leads to the one page it is decided on."""

from typing import Any, override

from django.views.generic import RedirectView

from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.application.instances import workflow_of
from hq.platform.application.routes import reverse
from hq.platform.application.security import Capability


class HeldRequestView(RedirectView):
    """A held request, as the page of the workflow it is a step of; Notifications for one in none.

    Who may open it is who reads every held request (``held_answer.reads_every_hold``),
    so whether one exists is told only to them.
    """

    required_capability = Capability.READ_AUDIT_LOG
    http_method_names = ("get", "head")

    @override
    def get_redirect_url(self, *args: Any, **kwargs: Any) -> str:
        held = ApprovalRequest.objects.select_related("instance").filter(pk=kwargs["approval_id"]).first()
        link = workflow_of(held) if held is not None else None
        return link.url if link is not None else reverse("notifications")
