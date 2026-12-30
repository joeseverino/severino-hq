"""CSV downloads and year summaries, scoped by the caller for automated retrieval."""

import csv
import json
from collections.abc import Callable, Iterable
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from operator import attrgetter
from typing import Any

from django.db.models import Prefetch, QuerySet
from django.utils import timezone

from hq.domains.assets.models import Asset
from hq.domains.content.models import ContentItem
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.platform.application.absence import UNREPORTED, NoneHeld
from hq.platform.application.cost_sums import cost_totals, costs_by_category
from hq.platform.application.domains import is_there, there
from hq.platform.application.labels import dotted
from hq.platform.application.money import money
from hq.platform.application.projection import iso
from hq.platform.application.ui import measured

# ---------- CSV ----------------------------------------------------------------


def _csv_response(headers: list[str], rows: Iterable[Iterable]) -> str:
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_csv_cell(v) for v in row])
    return buf.getvalue()


def _csv_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, (date, datetime)):
        return iso(value)
    return str(value)


# A column is a field name, read as that attribute, or (header, reader) where
# the cell is derived. Each export states its columns once; the header row and
# every data row come from the same tuple, so they cannot drift apart.
Column = str | tuple[str, Callable[[Any], Any]]


def _readers(columns: tuple[Column, ...]) -> list[tuple[str, Callable[[Any], Any]]]:
    return [(column, attrgetter(column)) if isinstance(column, str) else column for column in columns]


def _csv_of(records: Iterable[Any], columns: tuple[Column, ...]) -> str:
    readers = _readers(columns)
    return _csv_response(
        [header for header, _ in readers],
        ([read(record) for _, read in readers] for record in records),
    )


def _slug_of(relation: str, field: str = "slug") -> tuple[str, Callable[[Any], Any]]:
    """A related record's handle, or blank when there is none."""

    def read(record):
        if not getattr(record, f"{relation}_id"):
            return ""
        return getattr(getattr(record, relation), field)

    return relation, read


EXPENSE_COLUMNS: tuple[Column, ...] = (
    "id",
    "date",
    "vendor",
    "item",
    "category",
    "total_cost",
    "business_use_percentage",
    "estimated_deductible_amount",
    "payment_method",
    "business_purpose",
    _slug_of("related_project"),
    _slug_of("related_asset"),
    _slug_of("related_content"),
    _slug_of("related_documentation", "doc_id"),
    "notes",
)
ASSET_COLUMNS: tuple[Column, ...] = (
    "id",
    "slug",
    "item_name",
    "vendor",
    "category",
    "purchase_date",
    "total_cost",
    "business_use_percentage",
    "estimated_deductible_amount",
    "payment_method",
    "serial_number",
    "warranty_date",
    "status",
    "notes",
)
CONTENT_COLUMNS: tuple[Column, ...] = (
    "id",
    "slug",
    "title",
    "content_type",
    "status",
    "topic",
    "tags",
    "published_url",
    "published_at",
)
PROJECT_COLUMNS: tuple[Column, ...] = (
    "id",
    "slug",
    "name",
    "category",
    "status",
    "repository_url",
    "public_url",
    "technologies_used",
)
DOCUMENTATION_COLUMNS: tuple[Column, ...] = (
    "doc_id",
    "title",
    "doc_type",
    "system_service",
    "environment",
    "status",
    "sensitivity",
    "obsidian_path",
    "github_path",
    "external_url",
    "last_reviewed",
)


def expenses_csv(year: int | None = None) -> str:
    qs = Expense.objects.all()
    if year:
        qs = qs.filter(date__year=year)
    qs = qs.order_by("date").select_related(
        "related_project",
        "related_asset",
        "related_content",
        "related_documentation",
    )
    return _csv_of(qs, EXPENSE_COLUMNS)


def assets_csv(year: int | None = None) -> str:
    qs = Asset.objects.all()
    if year:
        qs = qs.filter(purchase_date__year=year)
    return _csv_of(qs.order_by("-purchase_date"), ASSET_COLUMNS)


def content_csv() -> str:
    return _csv_of(there(ContentItem.objects).order_by("title"), CONTENT_COLUMNS)


def projects_csv() -> str:
    return _csv_of(there(Project.objects).order_by("name"), PROJECT_COLUMNS)


def documentation_csv() -> str:
    return _csv_of(there(DocumentationRecord.objects).order_by("doc_id"), DOCUMENTATION_COLUMNS)


# ---------- Year summary -------------------------------------------------------


def _money(value) -> str:
    return f"{(value or Decimal('0.00')):.2f}"


def _read(name: str, attribute: str, shape: Callable[[Any], Any] = lambda value: value) -> Column:
    """A field read from another attribute, shaped for the summary."""

    return name, lambda record: shape(getattr(record, attribute))


def _amount(name: str) -> Column:
    return _read(name, name, _money)


def _handles(relation: str, field: str = "slug") -> Column:
    """Each related record's handle, read from the prefetch: a ``values_list``
    on the relation asks the database again for every row."""

    return _read(relation, relation, lambda related: [getattr(item, field) for item in related.all()])


PROJECT_FIELDS: tuple[Column, ...] = (
    "slug",
    "name",
    "category",
    "status",
    _read("technologies", "tech_list"),
    "repository_url",
    "public_url",
)
CONTENT_FIELDS: tuple[Column, ...] = (
    "slug",
    "title",
    _read("type", "content_type"),
    "status",
    "topic",
    _read("tags", "tag_list"),
    "published_url",
    _read("published_at", "published_at", iso),
    _handles("related_projects"),
    _handles("related_assets"),
    _handles("related_documentation", "doc_id"),
)
DOCUMENTATION_FIELDS: tuple[Column, ...] = (
    "doc_id",
    "title",
    _read("type", "doc_type"),
    "system_service",
    "environment",
    "status",
    "sensitivity",
    "obsidian_path",
    "github_path",
    "external_url",
    _read("last_reviewed", "last_reviewed", iso),
    _read("safe_for_ai_export", "is_safe_for_ai_export"),
    _handles("related_projects"),
    _handles("related_assets"),
)
ASSET_FIELDS: tuple[Column, ...] = (
    "slug",
    "item_name",
    "vendor",
    "category",
    _read("purchase_date", "purchase_date", iso),
    _amount("total_cost"),
    "business_use_percentage",
    _amount("estimated_deductible_amount"),
    "status",
    _handles("related_projects"),
)


def _records(records: Iterable[Any], fields: tuple[Column, ...]) -> list[dict[str, Any]]:
    readers = _readers(fields)
    return [{name: read(record) for name, read in readers} for record in records]


def year_summary(year: int, *, documentation: QuerySet[DocumentationRecord] | None = None) -> dict:
    documentation = there(DocumentationRecord.objects if documentation is None else documentation)
    expenses = Expense.objects.filter(date__year=year)
    assets = Asset.objects.filter(purchase_date__year=year)
    return {
        "generated_at": iso(timezone.now()),
        "year": year,
        "disclaimer": ("Estimated deductible = cost × business-use %. Estimate, not tax advice."),
        "totals": _year_totals(expenses, assets),
        "expenses_by_category": _expenses_by_category(expenses),
        "largest_expenses": _largest_expenses(expenses),
        "projects": _records(there(Project.objects).order_by("name"), PROJECT_FIELDS),
        "content": _records(
            there(ContentItem.objects)
            .prefetch_related(
                "related_projects", "related_assets", Prefetch("related_documentation", queryset=documentation)
            )
            .order_by("title"),
            CONTENT_FIELDS,
        ),
        "documentation": _records(
            documentation.prefetch_related("related_projects", "related_assets").order_by("doc_id"),
            DOCUMENTATION_FIELDS,
        ),
        "assets": _records(assets.prefetch_related("related_projects"), ASSET_FIELDS),
    }


def _year_totals(expenses, assets) -> dict[str, Any]:
    """How many expenses and assets the year holds, what they cost and what
    of that is estimated deductible."""

    spent, bought = cost_totals(expenses), cost_totals(assets)
    return {
        "expenses_count": spent.count,
        "expenses_total": _money(spent.total),
        "expenses_deductible_total": _money(spent.deductible),
        "assets_count": bought.count,
        "assets_total": _money(bought.total),
        "assets_deductible_total": _money(bought.deductible),
    }


def _expenses_by_category(expenses) -> list[dict[str, Any]]:
    """Each category's cost and deductible part, the costliest first."""

    return [
        {"category": category, "total": _money(totals.total), "deductible": _money(totals.deductible)}
        for category, totals in costs_by_category(expenses)
    ]


def largest(expenses: QuerySet[Expense]) -> QuerySet[Expense]:
    """The ten costliest of ``expenses``; a refund cost nothing."""

    return expenses.filter(total_cost__gt=0).order_by("-total_cost")[:10]


def _largest_expenses(expenses) -> list[dict[str, Any]]:
    rows = largest(expenses).only("id", "date", "vendor", "item", "category", "total_cost")
    return [
        {
            "id": row.pk,
            "date": iso(row.date),
            "vendor": row.vendor,
            "item": row.item,
            "category": row.category,
            "total_cost": _money(row.total_cost),
        }
        for row in rows
    ]


def year_summary_json(year: int, *, documentation: QuerySet[DocumentationRecord] | None = None) -> str:
    return json.dumps(year_summary(year, documentation=documentation), indent=2, sort_keys=False)


def _section(title, rows, line, empty, intro=()) -> list[str]:
    """One markdown section: a heading, a line per row, or the empty note."""

    body = [line(row) for row in rows] or [empty]
    return [f"## {title}", "", *intro, *body, ""]


def _totals_section(totals) -> list[str]:
    return [
        "## Totals",
        "",
        (
            _item(
                f"Expenses: {totals['expenses_count']} records",
                f"{money(totals['expenses_total'])} total, "
                f"{money(totals['expenses_deductible_total'])} estimated deductible",
            )
        ),
        (
            _item(
                f"Assets purchased this year: {totals['assets_count']}",
                f"{money(totals['assets_total'])} total, "
                f"{money(totals['assets_deductible_total'])} estimated deductible",
            )
        ),
        "",
    ]


def _item(*parts: object) -> str:
    """A list item of the export: its parts on one line, a dot between each."""

    return f"- {dotted(*parts)!s}"


def _category_line(row) -> str:
    return f"- **{row['category']}** {money(row['total'])} ({money(row['deductible'])} deductible)"


def _expense_line(row) -> str:
    return (
        _item(row["date"] or UNREPORTED, row["vendor"], row["item"])
        + f" (`{row['category']}`) **{money(row['total_cost'])}**"
    )


def _project_line(p) -> str:
    techs = ", ".join(p["technologies"]) or NoneHeld("technologies").words
    return _item(f"**{p['name']}** (`{p['slug']}`, {p['category']}, {p['status']})", techs)


def _content_line(c) -> str:
    bits = [f"`{c['type']}`", c["status"]]
    if c["published_at"]:
        bits.append(f"published {c['published_at']}")
    if c["related_projects"]:
        bits.append("projects=" + ",".join(c["related_projects"]))
    if c["related_documentation"]:
        bits.append("docs=" + ",".join(c["related_documentation"]))
    return _item(f"**{c['title']}** (`{c['slug']}`)", *bits)


def _documentation_line(d) -> str:
    bits = [
        f"`{d['type']}`",
        d["environment"],
        d["status"],
        f"sensitivity={d['sensitivity']}",
    ]
    if d["obsidian_path"]:
        bits.append(f"obsidian=`{d['obsidian_path']}`")
    if d["github_path"]:
        bits.append(f"github=`{d['github_path']}`")
    if d["last_reviewed"]:
        bits.append(f"changed {d['last_reviewed']}")
    return _item(f"**{d['doc_id']}**", d["title"], *bits)


def _asset_line(a) -> str:
    return _item(
        f"**{a['item_name']}** (`{a['slug']}`, {a['category']}, {a['status']})",
        f"{money(a['total_cost'])} on {a['purchase_date'] or UNREPORTED} "
        f"({measured(a['business_use_percentage'], '%')} business, "
        f"{money(a['estimated_deductible_amount'])} deductible)",
    )


RECORD_HOMES = [
    "## Where records live",
    "",
    "- Public website pages/writeups: ContentItem.published_url + related documentation",
    "- Runbooks & infra detail: DocumentationRecord.obsidian_path (Obsidian vault)",
    "- Source repos: Project.repository_url / DocumentationRecord.github_path",
    "- Receipts: Severino HQ only (sign-in required, never exported)",
    "",
]


def year_summary_markdown(year: int, *, documentation: QuerySet[DocumentationRecord] | None = None) -> str:
    data = year_summary(year, documentation=documentation)
    no_expenses = "_No expenses recorded._"
    lines = [
        f"# Severino HQ year summary {year}",
        "",
        f"_Generated: {data['generated_at']}_",
        "",
        f"> {data['disclaimer']}",
        "",
        *_totals_section(data["totals"]),
        *_section("Expenses by category", data["expenses_by_category"], _category_line, no_expenses),
        *_section("Largest expenses", data["largest_expenses"], _expense_line, no_expenses),
        *(
            _section("Projects", data["projects"], _project_line, "_No projects recorded._")
            if is_there(Project)
            else ()
        ),
        *(
            _section("Writeups and pages", data["content"], _content_line, "_No writeups or pages recorded._")
            if is_there(ContentItem)
            else ()
        ),
        *(
            _section(
                "Documentation index",
                data["documentation"],
                _documentation_line,
                "_No documentation records._",
                intro=("_Pointers only. Doc bodies stay in the vault._", ""),
            )
            if is_there(DocumentationRecord)
            else ()
        ),
        *_section("Assets purchased this year", data["assets"], _asset_line, "_No assets purchased this year._"),
        *RECORD_HOMES,
    ]
    return "\n".join(lines)
