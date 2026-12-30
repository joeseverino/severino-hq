"""Reports dashboard + exports."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any, override

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Count, Model
from django.http import Http404, HttpResponseBadRequest
from django.utils import timezone
from django.views.generic import TemplateView, View

from hq.domains.assets.models import ASSET_CATEGORY_CHOICES, Asset
from hq.domains.content.models import ContentItem
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.expenses.models import EXPENSE_CATEGORY_CHOICES, Expense
from hq.domains.projects.models import Project
from hq.domains.reports.services import YEAR_SUMMARY, ExportFormat, exported
from hq.platform.application.action_links import Press
from hq.platform.application.cost_sums import cost_totals, costs_by_category
from hq.platform.application.domains import is_there, there
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import Listed, dotted
from hq.platform.application.linked import Linked
from hq.platform.application.moments import when_day
from hq.platform.application.money import money
from hq.platform.application.page_body import Band, Filters, Section, Select
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.projection import years_of
from hq.platform.application.routes import reverse, reverse_if_there
from hq.platform.application.security import web_principal
from hq.platform.application.short_lists import short_list
from hq.platform.application.tables import Cell, DataTable, Fact, Field
from hq.platform.application.ui import counted
from hq.platform.application.url_query import with_query
from hq.platform.core.writes import Answer, CommandPress, attachment

from . import exports as exporters


def status_counts(model, list_url: str) -> list[dict]:
    """How many of ``model`` are in each status, each count opening that list."""

    labels = dict(model.Status.choices)
    counted = dict(there(model.objects).values_list("status").annotate(n=Count("id")))
    return [
        {"label": labels[status], "count": counted[status], "url": with_query(list_url, {"status": status})}
        for status in labels
        if counted.get(status)
    ]


def by_category(categories, choices, list_url: str, query: Mapping[str, Any] | None = None) -> list[dict]:
    """Each category's totals (``costs_by_category``), named as the forms name
    it and linked to the list filtered to it."""

    labels = dict(choices)
    return [
        {
            "label": labels.get(category, category),
            "url": with_query(list_url, {"category": category, **(query or {})}),
            "totals": totals,
        }
        for category, totals in categories
    ]


EXPENSE_CATEGORIES = (
    Field("Category", value=lambda row: Cell(row["label"], row["url"])),
    Field("Total", kind="numeric", css="key-col", value=lambda row: Cell(money(row["totals"].total))),
    Field("Deductible (est.)", kind="numeric", css="key-col", value=lambda row: Cell(money(row["totals"].deductible))),
)


class ReportsView(PageMixin, TemplateView):
    page_title = "Reports"

    @cached_property
    def year(self) -> int:
        try:
            return int(self.request.GET.get("year") or timezone.localdate().year)
        except ValueError:
            return timezone.localdate().year

    @override
    def body(self):
        year = self.year
        expenses = Expense.objects.filter(date__year=year)
        spent, bought = cost_totals(expenses), cost_totals(Asset.objects.filter(purchase_date__year=year))
        expenses_url = with_query(reverse("expenses:list"), {"year": year}) if spent.count else ""
        years = {*years_of(Expense, "date"), *years_of(Asset, "purchase_date"), timezone.localdate().year}
        return (
            Filters((Select("year", sorted(years, reverse=True), year, "Year", at_once=True),)),
            Section(
                f"{year} totals",
                Band(
                    (
                        Fact(
                            f"Expenses {year}",
                            money(spent.total),
                            Linked(counted(spent.count, "expense"), expenses_url),
                        ),
                        Fact(f"Deductible (est.) {year}", money(spent.deductible)),
                        Fact(f"Assets {year}", money(bought.total), counted(bought.count, "asset")),
                    ),
                    size="large",
                ),
            ),
            # A year with no expenses is said by the count above; its breakdowns do not draw.
            Section(
                f"Expenses by category, {year}",
                DataTable.of(
                    "",
                    EXPENSE_CATEGORIES,
                    by_category(
                        costs_by_category(expenses),
                        EXPENSE_CATEGORY_CHOICES,
                        reverse("expenses:list"),
                        {"year": year},
                    ),
                ),
                counted=False,
            ),
            Section(
                f"Largest expenses, {year}",
                short_list(
                    "",
                    (
                        (
                            Cell.of(entity_link("expense", str(expense.pk), label=expense.label)).beside(
                                expense.get_category_display()
                            ),
                            str(dotted(money(expense.total_cost), when_day(expense.date))),
                        )
                        for expense in exporters.largest(expenses)
                    ),
                ),
                counted=False,
            ),
            Section(
                "By status, all years",
                tuple(
                    Fact(
                        label,
                        dotted(*(Linked(f"{each['label']} {each['count']}", each["url"]) for each in counts)),
                    )
                    for label, counts in (
                        ("Writeups and pages", status_counts(ContentItem, reverse_if_there("content:list"))),
                        ("Projects", status_counts(Project, reverse_if_there("projects:list"))),
                    )
                    if counts
                ),
            ),
            Section(
                "Assets by category, all years",
                short_list(
                    "",
                    (
                        (
                            Cell(row["label"], row["url"]).beside(counted(row["totals"].count, "asset")),
                            row["totals"].total or None,
                        )
                        for row in by_category(
                            costs_by_category(Asset.objects.all()), ASSET_CATEGORY_CHOICES, reverse("assets:list")
                        )
                    ),
                ),
                counted=False,
            ),
            Section(
                "Exports",
                _exports(year),
                lede="Includes your notes, serial numbers and the title of every document. Leaves out files and document text.",
            ),
        )


def _exports(year: int) -> tuple[Fact, ...]:
    """Each export once, by what it holds, its files beside it."""

    def files(route: str) -> Listed[Linked]:
        address = reverse(route)
        return dotted(Linked(f"{year} CSV", with_query(address, {"year": year})), Linked("All years CSV", address))

    # Each press posts the year shown, as the file its words name.
    offers = (
        PageAction.of(Press(YEAR_SUMMARY, sends={"year": str(year), "format": form}, variant=form))
        for form in SUMMARY_FORMATS
    )
    summaries = tuple(offer for offer in offers if offer)
    return (
        Fact("Expenses", files("reports:expenses_csv")),
        Fact("Assets", files("reports:assets_csv")),
        Fact(f"{year} summary", press=summaries),
        *(
            Fact(label, Linked("CSV", reverse(f"reports:{export.name}")))
            for label, export in _OF_OTHERS
            if export.of is not None and is_there(export.of)
        ),
    )


@dataclass(frozen=True, slots=True)
class Export:
    """One downloadable report, declared rather than written out.

    Every export does the same four things (build a body, name a file, record
    that it was taken, and return it as an attachment) and differs only in
    which builder and which name, so those differences are data and the four
    things happen once.
    """

    name: str
    path: str
    build: Callable[..., str]
    stem: str
    extension: str
    # Whether a year narrows it; without one asked, it covers all time.
    yearly: bool = False
    # What it lists of another section, gone while that one is disabled.
    of: type[Model] | None = None

    def filename(self, year: int | None) -> str:
        suffix = f"-{year}" if year else ""
        return f"{self.stem}{suffix}.{self.extension}"


EXPORTS = (
    Export("expenses_csv", "export/expenses.csv", exporters.expenses_csv, "expenses", "csv", yearly=True),
    Export("assets_csv", "export/assets.csv", exporters.assets_csv, "assets", "csv", yearly=True),
    Export("content_csv", "export/content.csv", exporters.content_csv, "content", "csv", of=ContentItem),
    Export("projects_csv", "export/projects.csv", exporters.projects_csv, "projects", "csv", of=Project),
    Export(
        "documentation_csv",
        "export/documentation.csv",
        exporters.documentation_csv,
        "documentation",
        "csv",
        of=DocumentationRecord,
    ),
)
_OF_OTHERS = tuple(zip(("Writeups and pages", "Projects", "Documents"), EXPORTS[2:], strict=True))
# The files a year summary is offered as.
SUMMARY_FORMATS: tuple[ExportFormat, ...] = ("json", "md")


YEAR_REFUSAL = "year must be a four-digit year."


class BadYear(Exception):
    """A ``year`` that is not one."""


def _asked_year(request) -> int | None:
    raw = request.GET.get("year", "").strip()
    if raw and not raw.isdigit():
        # Answered rather than ignored. Silently exporting all time (or this
        # year) for a request that named neither hands back a document that
        # is not the one asked for, and nothing says so.
        raise BadYear
    return int(raw) if raw else None


class ExportView(View):
    """Serve one declared export.

    Bound to its ``Export`` through ``as_view(export=...)``, so the URL table
    is the only place the set is enumerated.
    """

    export: Export | None = None

    def get(self, request):
        if (spec := self.export) is None:
            raise ImproperlyConfigured("An export's route names the export it serves.")
        if spec.of is not None and not is_there(spec.of):
            raise Http404
        try:
            year = _asked_year(request) if spec.yearly else None
        except BadYear:
            return HttpResponseBadRequest(YEAR_REFUSAL)
        body = spec.build(year) if spec.yearly else spec.build()
        filename = spec.filename(year)
        exported(filename, body, principal=web_principal(request.user))
        return attachment(body, filename)


class YearSummaryView(CommandPress):
    """A year's summary as a file, run as the capability every door runs.

    Posted, since each export is recorded: a GET is prefetched on press.
    """

    submits = YEAR_SUMMARY
    answers = Answer.FILE
    success_url_name = "reports:dashboard"
