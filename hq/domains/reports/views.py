"""Reports dashboard + exports."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, override

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Count
from django.http import HttpResponseBadRequest
from django.utils import timezone
from django.views.generic import TemplateView, View

from hq.domains.assets.models import ASSET_CATEGORY_CHOICES, Asset
from hq.domains.content.models import ContentItem
from hq.domains.expenses.models import EXPENSE_CATEGORY_CHOICES, Expense
from hq.domains.projects.models import Project
from hq.domains.reports.services import YEAR_SUMMARY, ExportFormat, exported
from hq.platform.application.card_items import ListRow, RowTitle
from hq.platform.application.cost_sums import cost_totals, costs_by_category
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import Listed, dotted
from hq.platform.application.linked import Linked
from hq.platform.application.money import money
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.projection import years_of
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import Cell, DataTable, Fact, Field
from hq.platform.application.ui import counted
from hq.platform.application.url_query import with_query
from hq.platform.core.writes import Answer, CommandPress, attachment

from . import exports as exporters


def status_counts(model, list_url: str) -> list[dict]:
    """How many of ``model`` are in each status, each count opening that list."""

    labels = dict(model.Status.choices)
    counted = dict(model.objects.values_list("status").annotate(n=Count("id")))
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
    Field("Deductible (est.)", kind="numeric", value=lambda row: Cell(money(row["totals"].deductible))),
)


class ReportsView(PageMixin, TemplateView):
    template_name = "reports/reports.html"
    page_title = "Reports"

    @override
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        try:
            year = int(self.request.GET.get("year") or timezone.localdate().year)
        except ValueError:
            year = timezone.localdate().year

        expenses = Expense.objects.filter(date__year=year)
        assets = Asset.objects.filter(purchase_date__year=year)

        spent = cost_totals(expenses)
        bought = cost_totals(assets)
        expenses_url = with_query(reverse("expenses:list"), {"year": year})

        ctx.update(
            figures=(
                Fact(
                    f"Expenses {year}",
                    money(spent.total),
                    Linked(counted(spent.count, "expense"), expenses_url if spent.count else ""),
                ),
                Fact(f"Deductible (est.) {year}", money(spent.deductible)),
                Fact(f"Assets {year}", money(bought.total), counted(bought.count, "asset")),
            ),
            year=year,
            exports=_exports(year),
            available_years=sorted(
                {*years_of(Expense, "date"), *years_of(Asset, "purchase_date"), timezone.localdate().year},
                reverse=True,
            ),
            expenses_by_category=DataTable.of(
                "Expenses by category",
                EXPENSE_CATEGORIES,
                by_category(
                    costs_by_category(expenses),
                    EXPENSE_CATEGORY_CHOICES,
                    reverse("expenses:list"),
                    {"year": year},
                ),
            ),
            largest_expenses=[
                ListRow(
                    entity_link("expense", str(expense.pk), label=expense.label),
                    detail=expense.get_category_display(),
                    meta=money(expense.total_cost),
                    at=expense.date,
                )
                for expense in expenses.order_by("-total_cost")[:10]
            ],
            assets_by_category=[
                ListRow(
                    RowTitle(row["label"], row["url"]),
                    detail=counted(row["totals"].count, "asset"),
                    meta=money(row["totals"].total) if row["totals"].total else "",
                )
                for row in by_category(
                    costs_by_category(Asset.objects.all()),
                    ASSET_CATEGORY_CHOICES,
                    reverse("assets:list"),
                )
            ],
            status_groups=[
                Fact(
                    label,
                    Listed(*(Linked(f"{each['label']} {each['count']}", each["url"]) for each in counts), join="dots"),
                )
                for label, counts in (
                    ("Writeups and pages", status_counts(ContentItem, reverse("content:list"))),
                    ("Projects", status_counts(Project, reverse("projects:list"))),
                )
                if counts
            ],
        )
        return ctx


def _exports(year: int) -> tuple[Fact, ...]:
    """Each export once, by what it holds, its files beside it."""

    def files(route: str) -> Listed[Linked]:
        address = reverse(route)
        return dotted(Linked(f"{year} CSV", with_query(address, {"year": year})), Linked("All years CSV", address))

    # Each press posts the year shown, as the file its words name.
    offers = (
        PageAction.post(YEAR_SUMMARY, sends={"year": str(year), "format": form}, variant=form)
        for form in SUMMARY_FORMATS
    )
    summaries = tuple(offer for offer in offers if offer)
    return (
        Fact("Expenses", files("reports:expenses_csv")),
        Fact("Assets", files("reports:assets_csv")),
        Fact(f"{year} summary", press=summaries),
        Fact("Writeups and pages", Linked("CSV", reverse("reports:content_csv"))),
        Fact("Projects", Linked("CSV", reverse("reports:projects_csv"))),
        Fact("Documents", Linked("CSV", reverse("reports:documentation_csv"))),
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

    def filename(self, year: int | None) -> str:
        suffix = f"-{year}" if year else ""
        return f"{self.stem}{suffix}.{self.extension}"


EXPORTS = (
    Export("expenses_csv", "export/expenses.csv", exporters.expenses_csv, "expenses", "csv", yearly=True),
    Export("assets_csv", "export/assets.csv", exporters.assets_csv, "assets", "csv", yearly=True),
    Export("content_csv", "export/content.csv", exporters.content_csv, "content", "csv"),
    Export("projects_csv", "export/projects.csv", exporters.projects_csv, "projects", "csv"),
    Export("documentation_csv", "export/documentation.csv", exporters.documentation_csv, "documentation", "csv"),
)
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
