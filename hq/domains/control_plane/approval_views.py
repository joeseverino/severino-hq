"""Held changes and the decision on each."""

from hq.platform.core.writes import CommandPress


class ApprovalDecisionView(CommandPress):
    """Agree to a held change, or refuse it: the decision its route ``submits``.

    Only the browser holds ``approval.approve`` and ``approval.reject``, and
    ``application.approvals`` checks them again, so a second surface cannot
    forget to. A decision goes back to the held request's own entry.
    """

    success_url_name = "core:approval_entry"
