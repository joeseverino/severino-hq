"""Infrastructure findings."""

from functools import cached_property
from typing import override

from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.platform.application.cadence import controller_possible
from hq.platform.application.dashboard import estate_rows, waiting
from hq.platform.application.findings.derived import estate_findings
from hq.platform.application.findings.rule_table import rule_table
from hq.platform.application.findings.rules import coverage, finding_rules, rule_for
from hq.platform.application.labels import Listed
from hq.platform.application.page_body import Empty, Filters, Section, Select
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import Piece
from hq.platform.application.ui import counted, urgencies
from hq.platform.core import notification_table


class FindingsView(PageMixin, TemplateView):
    """Evidence and safe existing actions for claims from the live topology."""

    page_title = "Findings"

    @cached_property
    def _shown(self):
        """Every problem, those of the rule viewed, and those as notification rows."""

        principal = web_principal(self.request.user)
        active_rule = rule_for(self.request.GET.get("rule", "").strip())
        # Every problem, so the bar counts the shown ones out of all of them
        # and offers each rule that raised one, whichever is viewed.
        every = estate_findings(principal=principal)
        raised = tuple(finding for finding in every if not active_rule or finding.rule == active_rule.name)
        # The notification cards: one renderer for a problem wherever it is drawn.
        return principal, active_rule, every, raised, estate_rows(raised, principal)

    @override
    def get_page_actions(self):
        principal, *_, entries = self._shown
        refresh = notification_table.refresh(entries, principal, self.request.get_full_path())
        return (
            *((refresh,) if refresh else ()),
            PageAction("Notifications", reverse("notifications")),
            PageAction("Map", reverse("control_plane:topology")),
            PageAction("Finding rules", reverse("control_plane:finding-rules")),
        )

    @override
    def body(self):
        principal, active_rule, every, raised, entries = self._shown
        found: Section | Empty
        if entries:
            # The notification table, so a problem reads the same wherever it is drawn.
            found = Section("Findings", Piece(Partial.NOTIFICATIONS, {"items": entries, "grouped": True}, "Findings"))
        elif active_rule:
            found = Empty("No problems of this type.")
        else:
            found = _none_found(waiting(principal))
        return (self._filters(active_rule, every, raised, len(entries)) if entries or active_rule else None, found)

    def _filters(self, active_rule, every, raised, shown: int) -> Filters:
        raising = {finding.rule for finding in every}
        return Filters(
            clear=reverse("control_plane:findings"),
            filtered=bool(active_rule),
            shown=shown,
            total=len(every),
            selects=(
                Select(
                    "rule",
                    # A choice for every rule HQ knows is a list of what is fine.
                    tuple((r.name, r.title) for r in finding_rules() if r.name in raising or r is active_rule),
                    active_rule.name if active_rule else "",
                    "Problem type",
                    "problem",
                ),
            ),
            says=Listed(*urgencies(finding.urgency for finding in raised)),
        )


def _none_found(elsewhere: int) -> Empty:
    """How far a page with no problem goes: one over nothing read is not
    clear, and what else waits on the reader is in Notifications, linked here so
    this page never reads as all clear while it is not."""

    read = coverage()
    if read.absent:
        start = PageAction("Start the controller", reverse("control_plane:controller"))
        return Empty(read.absent, remedy=start if controller_possible() else None)
    waits = counted(elsewhere, "other notification", "other notifications")
    return Empty(
        "The checks found no problems.",
        why=read.sentence,
        remedy=PageAction(waits, reverse("notifications")) if elsewhere else None,
    )


class FindingRulesView(PageMixin, TemplateView):
    """Every rule the findings come from, with its bars and how many are open."""

    page_title = "Finding rules"
    # Below the findings it explains, whose own action opens it.
    page_trail = (("Findings", reverse_lazy("control_plane:findings")),)

    @override
    def body(self):
        return (rule_table(web_principal(self.request.user)),)
