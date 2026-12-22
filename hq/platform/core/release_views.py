"""HQ's releases, each measure they kept across them, and one of them whole:
what changed since the release before it, its findings, its readings across
the releases HQ read, and its pages."""

from dataclasses import replace
from datetime import timedelta
from typing import override

from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.text import Truncator
from django.views.generic import TemplateView

from hq.platform.application.display_words import Code
from hq.platform.application.error_reads import MESSAGE, RAISED as ERROR, REQUEST, WHEN, RaisedWhileLive
from hq.platform.application.freshness import unswept
from hq.platform.application.images import ImageRef
from hq.platform.application.labels import Commit, Listed, short_commit
from hq.platform.application.linked import Linked
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import Span, moment
from hq.platform.application.pages import RecordPageMixin
from hq.platform.application.quoted import Quoted
from hq.platform.application.release_measures import Testbed
from hq.platform.application.releases import RELEASES
from hq.platform.application.tables import Cell, DataTable, Fact, Field, facts, quiet
from hq.platform.application.tone import Phrase, Tone
from hq.platform.application.ui import counted, measured
from hq.platform.application.web_addresses import web_url
lazy from hq.platform.application import (
    error_reads,
    release_delivery,
    release_pages,
    release_trend,
    releases,
)
lazy from hq.platform.application.problems import About, problems_of
lazy from hq.platform.application.security import Capability, web_principal

from .models import ReleaseSnapshot

# Each error once (``alike``), how often and since when, and the release since which it was not raised.
RAISED = (
    Field[RaisedWhileLive](
        "Exception",
        lambda row: replace(
            ERROR.cell(row),
            lines=(
                *quiet(row["repeated"]),
                *(
                    (Cell(f"Fixed by {row['fixed_by']['short']}", row["fixed_by"]["url"], muted=True),)
                    if row["fixed_by"]
                    else ()
                ),
            ),
        ),
        kind="prose",
    ),
    MESSAGE,
    REQUEST,
    WHEN,
)


# How a release ended, and when production ran it.
STANDS = (
    Field("Outcome", lambda row: Cell.toned(row["outcome_said"], Tone(row["outcome_tone"])), kind="status"),
    Field("Deployed", lambda row: moment(row["live_from"])),
)


def _release(row) -> Cell:
    """The release by its commit's subject, its commit under it."""

    if not row["subject"]:
        return Cell(short_commit(row["commit"]), row["url"], readout=True)
    again = " (redeploy)" if row["verdict"]["redeploy"] else " (retry)" if row["retry"] else ""
    return Cell(
        row["subject"], row["url"], after=again, lines=(Cell(short_commit(row["commit"]), readout=True, muted=True),)
    )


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
        Field("Release", kind="prose", value=_release),
        Field("Since the release before", kind="prose", css="key-col", value=_verdict),
        *STANDS,
    )

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        ended = release_delivery.delivery(timezone.now())
        failing, recovery = ended.fail_percent, ended.recovery_seconds
        context["delivery"] = (
            Fact("Live in 30 days", counted(ended.live, "release")),
            Fact(
                "Change fail rate",
                None if failing is None else measured(failing, "%", 0),
                None if failing is None else f"{ended.failed} of {counted(ended.tried, 'deploy')}",
            ),
            Fact("Recovery time", None if recovery is None else Span(timedelta(seconds=recovery))),
        )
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
        return f"Release {short_commit(self.record['commit'])}"

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        principal = web_principal(self.request.user)
        url = self.record["url"]
        record, verdict = self.record, self.record["verdict"]
        image, pull, previous = ImageRef.parse(record["image"]), record["pull_request"], record["previous"]
        compared = verdict["compared_with"]
        context["band"] = (
            *facts(record, *STANDS),
            Fact(
                "Since the release before",
                Phrase(verdict["said"], verdict["tone"]),
                Commit(compared, previous["url"]) if verdict["said"] and compared else None,
            ),
        )
        context["deployment"] = (
            Fact("Commit", Commit(record["commit"], web_url(record["commit_url"])), Quoted(record["subject"])),
            Fact("Pull request", pull and Linked(f"#{pull['number']}", web_url(pull["url"]))),
            Fact("Deploy run", record["run_url"] and Linked("GitHub Actions", web_url(record["run_url"]))),
            Fact("Approved by", Quoted(record["approved_by"])),
            Fact("Previous release", previous and Commit(previous["commit"], previous["url"])),
            Fact("Failed units", Listed(*map(Code, record["failed"]), join="spaced")),
            Fact(
                "Extensions",
                Listed(*(Code(f"{each['id']} {each['version']}") for each in record["extensions"]), join="spaced"),
            ),
            Fact(
                "Image",
                image.short if image else None,
                Cell(Code(Truncator(image.digest).chars(20)), cut=True, tip=Code(image.exact)) if image else None,
            ),
        )
        context["unread"] = unswept()
        testbeds = list(dict.fromkeys(Testbed(each["testbed"]) for each in self.record["figures"]))
        context["charts"] = release_trend.charts(self.record["history"], testbeds, self.record["commit"])
        context["figures"] = release_trend.figures_table(self.record)
        context["moved"] = release_pages.moved_table(self.record)
        context["pages"] = release_pages.table(self.record)
        context["problems"] = problems_of(About(urls=(url,), under=(url,), parts=(self.record["commit"],)), principal)
        if principal.permits(Capability.READ_AUDIT_LOG):
            context["errors"] = DataTable.of("Server errors while live", RAISED, error_reads.while_live(self.record))
        return context
