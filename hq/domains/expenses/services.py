"""Expense commands shared by web, MCP, and CLI."""

from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import Annotated, Any, TypedDict

from django.db.models import Count, QuerySet, Sum
from pydantic import Field

from hq.domains.assets.services import PaymentMethod
from hq.domains.expenses.models import DEFAULT_CATEGORY, EXPENSE_CATEGORY_CHOICES, Expense
from hq.platform.application.answer_fields import DeductibleAmount, PageUrl, TotalCostAmount, UpdatedAt
from hq.platform.application.business_use import BusinessUseShare
from hq.platform.application.card_items import Kpi
from hq.platform.application.command_fields import Day, Describe, Names, Refers
from hq.platform.application.entity_links import entity_link
from hq.platform.application.money import money
from hq.platform.application.projection import listing
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.record_fields import Notes, TotalCost, one_of
from hq.platform.application.record_saves import Held, Link, linked_saver, row
from hq.platform.application.references import Kind
from hq.platform.application.security import Principal
from hq.platform.application.sensitivity import shared_doc
from hq.platform.application.url_query import with_query

# An expense's fields as its command writes them and its row reads them back, each said once.
_CATEGORY = one_of(EXPENSE_CATEGORY_CHOICES)
type ExpenseDate = Annotated[Day, Describe("When it was spent.")]
type ExpenseVendor = Annotated[str, Describe("Who was paid.")]
type ExpenseItem = Annotated[str, Describe("What was bought.")]
type ExpenseCategory = Annotated[_CATEGORY, Describe("What type of expense it is.")]
type BusinessPurpose = Annotated[str, Describe("Why the business needed it.", api="Empty when not recorded.")]
type ExpenseProject = Annotated[
    str | None, Names("projects"), Describe("The project this was spent on.", api="Its slug; null for none.")
]
type ExpenseAsset = Annotated[
    str | None,
    Names("assets"),
    Describe("The asset this bought or kept running.", api="Its slug; null for none."),
]
type ExpenseContent = Annotated[
    str | None,
    Names("content", key="slug"),
    Describe("The writeup or page this paid for.", api="Its slug; null for none."),
]
type ExpenseDoc = Annotated[
    str | None,
    Names("documentation", key="doc_id"),
    Describe(
        "The doc that records this expense.",
        api="Its vault doc ID; null for none, or for one too sensitive to share.",
    ),
]
type PaidFrom = Annotated[
    str,
    Refers(Expense, "paid_from"),
    Describe("The account that paid.", api="A `type:key` reference; empty when not recorded."),
]
type ExpenseAbout = Annotated[
    str,
    Refers(Expense, "about"),
    Describe(
        "What it was for, where none of the related records says it.",
        api="A `type:key` reference; empty for none.",
    ),
]


ZERO = Decimal("0.00")


@dataclass(frozen=True, slots=True)
class CostTotals:
    """What a list of costs adds up to, over every row its filters leave."""

    total: Decimal = ZERO
    deductible: Decimal = ZERO
    count: int = 0
    # A search or a filter is on, so the sums are of what matches.
    narrowed: bool = False

    def __bool__(self) -> bool:
        return bool(self.total or self.deductible)


# Each sum in the database, in the whole cents each row already holds.
_SUMS = {"count": Count("pk"), "total": Sum("total_cost"), "deductible": Sum("estimated_deductible_amount")}


def _summed(sums: dict[str, Any]) -> CostTotals:
    return CostTotals(sums["total"] or ZERO, sums["deductible"] or ZERO, sums["count"])


def _each_once(rows: QuerySet) -> QuerySet:
    # A filter that joins (a search) can repeat a row,
    # so the sums read each row of ``rows`` once.
    return rows.model.objects.filter(pk__in=rows.order_by().values("pk")).order_by()


def cost_totals(rows: QuerySet) -> CostTotals:
    """What ``rows``, expenses or assets as their filters leave them, add up to."""

    return _summed(_each_once(rows).aggregate(**_SUMS))


def costs_by_category(rows: QuerySet) -> tuple[tuple[str, CostTotals], ...]:
    """What each category of ``rows`` (as ``cost_totals`` reads them) adds up to, the costliest first."""

    grouped = _each_once(rows).values("category").annotate(**_SUMS).order_by("-total", "category")
    return tuple((row["category"], _summed(row)) for row in grouped)


class CostSums(TypedDict):
    """What a list's matching records cost."""

    count: Annotated[int, Describe("How many records matched.")]
    total: Annotated[str, Describe("What they cost in all, a decimal string with two places.", examples=("12.50",))]
    deductible: Annotated[str, Describe("An estimate of what of that may be deducted, a decimal string.")]


class CategorySums(CostSums):
    """What one category of a list's matching records cost."""

    category: Annotated[str, Describe("The category, as each record's `category` says it.")]


class ListTotals(CostSums):
    """What a list's matching records cost, whole and by category."""

    categories: Annotated[list[CategorySums], Describe("What each category cost, the costliest first.")]


def list_totals(rows: QuerySet) -> ListTotals:
    """What the rows a list read matched cost, which it answers beside its page."""

    categories = [row(sums, CategorySums, category=category) for category, sums in costs_by_category(rows)]
    return row(cost_totals(rows), ListTotals, categories=categories)


def said_totals(totals: ListTotals, *, narrowed: bool) -> CostTotals:
    """A list read's ``totals`` as its page says them."""

    return CostTotals(Decimal(totals["total"]), Decimal(totals["deductible"]), totals["count"], narrowed)


def category_figures(categories: list[CategorySums], *, query, choices) -> tuple[Kpi, ...]:
    """Each category's total as a figure linking to the list narrowed to it,
    said only where two or more divide the list, which a list narrowed to one
    category never is. ``query`` is the request's own, which each link keeps."""

    if len(categories) < 2:
        return ()
    labels = dict(choices)
    kept = query.copy()
    kept.pop("page", None)

    def figure(sums: CategorySums) -> Kpi:
        category = kept["category"] = sums["category"]
        return Kpi(labels.get(category, category), money(Decimal(sums["total"]), cents=False), url=with_query("", kept))

    return tuple(figure(sums) for sums in categories)


@dataclass(frozen=True, slots=True)
class ExpenseCommand:
    date: ExpenseDate
    vendor: ExpenseVendor
    item: ExpenseItem
    category: ExpenseCategory = DEFAULT_CATEGORY
    total_cost: TotalCost = Decimal("0.00")
    business_use_percentage: BusinessUseShare = 100
    payment_method: PaymentMethod = ""
    paid_from: PaidFrom = ""
    business_purpose: BusinessPurpose = ""
    notes: Notes = ""
    related_project: Annotated[ExpenseProject, Field(title="Project")] = None
    related_asset: Annotated[ExpenseAsset, Field(title="Asset")] = None
    related_content: Annotated[ExpenseContent, Field(title="Writeup or page")] = None
    related_documentation: Annotated[ExpenseDoc, Field(title="Document")] = None
    about: Annotated[ExpenseAbout, Field(title="Also for")] = ""


# What an expense's row reads of the records it is linked to.
_LINKED = ("related_project", "related_asset", "related_content", "related_documentation")


def list_expenses(*, limit: int = 50, principal: Principal | None = None) -> dict[str, Any]:
    """List expense records whole, each doc as ``principal`` may read it."""

    rows = Expense.objects.select_related(*_LINKED)
    return listing(rows, partial(serialize_expense, principal=principal), order=(), limit=limit)


def serialize_expense(expense: Expense, *, principal: Principal | None = None) -> ExpenseRecord:
    """``expense`` whole, with the names its related records are said by, as
    ``principal`` may read it; None is an AI-facing surface's reader."""

    document = shared_doc(expense.related_documentation, principal)
    # The saved names of what ``paid_from`` and ``about`` refer to stay out: a
    # reference's owner says who may read its name.
    fields: ExpenseRow = row(expense, ExpenseRow, related_documentation=document.doc_id if document else None)
    return {
        **fields,
        "url": entity_link(Kind.EXPENSE, str(expense.pk)).url,
        "category_label": expense.get_category_display(),
        "payment_method_label": expense.get_payment_method_display() if expense.payment_method else "",
        "project_name": expense.related_project.name if expense.related_project else "",
        "asset_name": expense.related_asset.item_name if expense.related_asset else "",
        "content_title": expense.related_content.title if expense.related_content else "",
        "document_title": document.title if document else "",
    }


def get_expense(identifier: int, *, principal: Principal | None = None) -> ExpenseRecord:
    """One expense by its id."""

    expense = Expense.objects.select_related(*_LINKED).filter(pk=identifier).first()
    if expense is None:
        raise RecordNotFound("No expense has that id.")
    return serialize_expense(expense, principal=principal)


save_expense = linked_saver(
    "expenses",
    serialize_expense,
    refusals=Held("That expense was not found.", "That expense changed after it was read."),
    links={
        "related_project": Link("slug", "A related project was not found."),
        "related_asset": Link("slug", "A related asset was not found."),
        "related_content": Link("slug", "A related writeup or page was not found."),
        "related_documentation": Link("doc_id", "A related documentation record was not found."),
    },
)


class ExpenseRow(TypedDict):
    """One expense; each related record by its slug or id, or null."""

    id: Annotated[int, Describe("The expense's id, which its page and the records linked to it name it by.")]
    label: Annotated[str, Describe("What the expense is called wherever it is named: who was paid, and for what.")]
    date: ExpenseDate
    vendor: ExpenseVendor
    item: ExpenseItem
    category: ExpenseCategory
    total_cost: TotalCostAmount
    business_use_percentage: BusinessUseShare
    estimated_deductible_amount: DeductibleAmount
    payment_method: PaymentMethod
    business_purpose: BusinessPurpose
    notes: Notes
    related_project: ExpenseProject
    related_asset: ExpenseAsset
    related_content: ExpenseContent
    related_documentation: ExpenseDoc
    paid_from: PaidFrom
    about: ExpenseAbout
    updated_at: UpdatedAt


class ExpenseRecord(ExpenseRow):
    """One expense with the words and names its related records are said by."""

    url: PageUrl
    category_label: Annotated[str, Describe("Its category, in words.")]
    payment_method_label: Annotated[str, Describe("How it was paid for, in words; empty when not recorded.")]
    project_name: Annotated[str, Describe("The related project's name; empty for none.")]
    asset_name: Annotated[str, Describe("The related asset's name; empty for none.")]
    content_title: Annotated[str, Describe("The related writeup's or page's title; empty for none.")]
    document_title: Annotated[
        str, Describe("The related doc's title; empty for none, or for one too sensitive to share.")
    ]
