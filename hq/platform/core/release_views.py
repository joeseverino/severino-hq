"""HQ's releases, each measure they kept across them, and one of them whole:
what changed since the release before it, its findings, its readings across
the releases HQ read, and its pages."""

from dataclasses import replace
from typing import override

from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import TemplateView

from hq.platform.application.freshness import unswept
from hq.platform.application.images import ImageRef
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import moment
from hq.platform.application.pages import RecordPageMixin
from hq.platform.application.release_measures import SETTLE, Testbed
from hq.platform.application.releases import RELEASES
from hq.platform.application.tables import Cell, DataTable, TableColumn
from hq.platform.application.tone import Phrase
lazy from hq.platform.application import (
    deploy_outcomes,
    error_reads,
    release_delivery,
    release_pages,
    release_trend,
    releases,
)
lazy from hq.platform.application.problems import About, problems_of
lazy from hq.platform.application.security import Capability, web_principal

from .error_log_views import COLUMNS
from .models import ReleaseSnapshot

# Each error once (``alike``), how often and since when, and the release since which it was not raised.
RAISED = (
    TableColumn(
        "Error",
        kind="prose",
        cell=lambda row: replace(
            COLUMNS[0].cell(row),
            lines=(
                *((Cell(row["repeated"], muted=True),) if row["repeated"] else ()),
                *(
                    (Cell(f"Fixed by {row['fixed_by']['short']}", row["fixed_by"]["url"], muted=True),)
                    if row["fixed_by"]
                    else ()
                ),
            ),
        ),
    ),
    *COLUMNS[1:3],
    COLUMNS[-1],
)


def _outcome(row) -> Cell:
    return Cell.toned(row["outcome_said"], deploy_outcomes.said(row)[1])


def _release(row) -> Cell:
    """The release by its commit's subject, its commit under it."""

    if not row["subject"]:
        return Cell(row["commit"][:7], row["url"], readout=True)
    again = " (redeploy)" if row["verdict"]["redeploy"] else " (retry)" if row["retry"] else ""
    return Cell(row["subject"], row["url"], after=again, lines=(Cell(row["commit"][:7], readout=True, muted=True),))


def _verdict(row) -> Cell:
    """What moved since the release before, a phrase in its tone, never a pill."""

    verdict = row["verdict"]
    return Cell.toned(verdict["said"], verdict["tone"])


class ReleaseListView(ListPageMixin, TemplateView):
    """HQ's releases, newest first: the ``releases`` list read, under each
    measure they kept across them."""

    resource = RELEASES
    # The rows are the GitHub reading's; a kept snapshot is the one row of
    # HQ's own a derived page can fill.
    model = ReleaseSnapshot
    template_name = "core/release_list.html"
    page_title = "Releases"
    page_trail = (("HQ", reverse_lazy("hq_self")),)
    table_empty = "No release read yet."
    table_empty_remedy = False
    table_columns = (
        TableColumn("Release", kind="prose", cell=_release),
        TableColumn("Since the release before", kind="prose", css="key-col", cell=_verdict),
        TableColumn("Outcome", kind="status", cell=_outcome),
        TableColumn("Deployed", cell=lambda row: Cell(moment=moment(row["ended_at"] or row["created_at"]))),
    )

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["delivery"] = release_delivery.delivery(timezone.now())
        context["charts"] = release_trend.charts(releases.history(), (Testbed.REHEARSAL, Testbed.PRODUCTION))
        return context


class ReleaseView(RecordPageMixin, TemplateView):
    """One release: what changed since the release production ran before it,
    its findings, its figures beside the previous release's and across
    releases on each testbed it was measured on, what each page cost in its
    rehearsal, and the server errors while it was live."""

    resource = RELEASES
    context_object_name = "release"
    template_name = "core/release_detail.html"
    page_trail = (("HQ", reverse_lazy("hq_self")), ("Releases", reverse_lazy("releases:list")))

    @override
    def get_page_title(self) -> str:
        return f"Release {self.record['commit'][:7]}"

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        principal = web_principal(self.request.user)
        url = self.record["url"]
        context["outcome"] = Phrase(self.record["outcome_said"], deploy_outcomes.said(self.record)[1])
        context["image"] = ImageRef.parse(self.record["image"])
        pull = self.record["pull_request"]
        context["pull"] = f"#{pull['number']}" if pull else ""
        # What a release's readings and pages wait on before any is taken:
        # the first sweep once it has run ``SETTLE``.
        began = moment(self.record["live_from"])
        context["unread"] = unswept(began + SETTLE if began is not None else None)
        testbeds = list(dict.fromkeys(Testbed(each["testbed"]) for each in self.record["figures"]))
        context["charts"] = release_trend.charts(self.record["history"], testbeds, self.record["commit"])
        context["figures"] = release_trend.figures_table(self.record)
        context["verdict"] = Phrase(self.record["verdict"]["said"], self.record["verdict"]["tone"])
        context["extensions"] = [f"{each['id']} {each['version']}" for each in self.record["extensions"]]
        context["moved"] = release_pages.moved_table(self.record)
        context["pages"] = release_pages.table(self.record)
        context["problems"] = problems_of(About(urls=(url,), under=(url,), parts=(self.record["commit"],)), principal)
        if principal.permits(Capability.READ_AUDIT_LOG):
            context["errors"] = DataTable.of("Server errors while live", RAISED, error_reads.while_live(self.record))
        return context
