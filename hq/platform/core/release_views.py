"""HQ's releases, each measure they kept across them, and one of them whole:
what changed since the release before it, its findings, its readings across
the releases HQ read, and its pages."""

from collections.abc import Iterator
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
from hq.platform.application.labels import Commit, capfirst, short_commit
from hq.platform.application.linked import Linked
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import Span, moment
from hq.platform.application.page_body import Band, Section
from hq.platform.application.page_drawings import tabbed
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.release_measures import Testbed
from hq.platform.application.releases import RELEASES
from hq.platform.application.tables import Cell, DataTable, Fact, Field, codes, facts, quiet
from hq.platform.application.tone import Phrase, Tone
from hq.platform.application.ui import counted, measured
from hq.platform.application.web_addresses import web_url
lazy from hq.platform.application import (
    error_reads,
    release_trend,
    release_verdicts,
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


def _charts(strips) -> Iterator[Section]:
    """Each strip of charts under its testbed's name."""

    for group, heading, drawn in strips:
        yield Section(heading, tabbed(heading, drawn, group))


class ReleaseListView(ListPageMixin, TemplateView):
    """HQ's releases, newest first: the ``releases`` list read, under each
    measure they kept across them."""

    resource = RELEASES
    # The rows are the GitHub reading's; a kept snapshot is the one row of
    # HQ's own a derived page can fill.
    model = ReleaseSnapshot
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
    def body(self):
        """DORA's delivery measures over the last thirty days, then each
        measure HQ kept across its releases, a strip of charts per testbed."""

        ended = releases.delivery(timezone.now())
        failing, recovery = ended.fail_percent, ended.recovery_seconds
        delivery = Band(
            (
                Fact("Live in 30 days", counted(ended.live, "release")),
                Fact(
                    "Change fail rate",
                    None if failing is None else measured(failing, "%", 0),
                    None if failing is None else f"{ended.failed} of {counted(ended.tried, 'deploy')}",
                ),
                Fact("Recovery time", None if recovery is None else Span(timedelta(seconds=recovery))),
            )
        )
        return (
            Section("Delivery", delivery) if ended.tried or ended.live else None,
            *_charts(release_trend.charts(releases.history(), (Testbed.REHEARSAL, Testbed.PRODUCTION))),
        )


class ReleaseView(RecordPageMixin, TemplateView):
    """One release: what changed since the release production ran before it,
    its findings, its figures beside the previous release's and across
    releases on each testbed it was measured on, what each page cost in its
    rehearsal, and the server errors while it was live."""

    resource = RELEASES
    page_trail = (("HQ", reverse_lazy("hq_self")), ("Releases", reverse_lazy("releases:list")))

    @override
    def get_page_title(self) -> str:
        return f"Release {short_commit(self.record['commit'])}"

    @override
    def problems(self):
        url = self.record["url"]
        about = About(urls=(url,), under=(url,), parts=(self.record["commit"],))
        return problems_of(about, web_principal(self.request.user))

    @override
    def body(self):
        record, verdict = self.record, self.record["verdict"]
        image, pull, previous = ImageRef.parse(record["image"]), record["pull_request"], record["previous"]
        compared = verdict["compared_with"]
        band = (
            *facts(record, *STANDS),
            Fact(
                "Since the release before",
                Phrase(verdict["said"], verdict["tone"]),
                Commit(compared, previous["url"]) if verdict["said"] and compared else None,
            ),
        )
        deployment = (
            Fact("Commit", Commit(record["commit"], web_url(record["commit_url"])), Quoted(record["subject"])),
            Fact("Pull request", pull and Linked(f"#{pull['number']}", web_url(pull["url"]))),
            Fact("Deploy run", record["run_url"] and Linked("GitHub Actions", web_url(record["run_url"]))),
            Fact("Approved by", Quoted(record["approved_by"])),
            Fact("Previous release", previous and Commit(previous["commit"], previous["url"])),
            Fact("Failed units", codes(record["failed"])),
            Fact("Extensions", codes(f"{each['id']} {each['version']}" for each in record["extensions"])),
            Fact(
                "Image",
                Quoted(image.short) if image else None,
                Cell(Code(Truncator(image.digest).chars(20)), cut=True, tip=Code(image.exact)) if image else None,
            ),
        )
        unread = Cell("Not read while it ran" if record["replaced"] else unswept()) if record["live_from"] else Cell()
        testbeds = list(dict.fromkeys(Testbed(each["testbed"]) for each in record["figures"]))
        still, unsettled = release_verdicts.table(record), release_verdicts.unsettled_table(record)
        pages: tuple[DataTable | Section, ...] = (
            release_verdicts.moved_table(record),
            *((Section(unsettled.label, unsettled),) if unsettled.rows else ()),
            Section(still.label, still, folded=True),
        )
        # Who else may read an error reads it in the log, so only they are told of these.
        audited = web_principal(self.request.user).permits(Capability.READ_AUDIT_LOG)
        return (
            Section("Release", Band(band)),
            Section("Measures", release_trend.figures_table(record) if record["figures"] else unread),
            *_charts(release_trend.charts(record["history"], testbeds, record["commit"])),
            Section(
                "Pages",
                pages if record["pages"] else Cell(capfirst(record["pages_unread"])),
            ),
            Section("Server errors while live", DataTable.of("", RAISED, error_reads.while_live(record)), id="errors")
            if audited
            else None,
            Section("Deployment", deployment),
        )
