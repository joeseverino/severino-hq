"""Expense commands shared by web, MCP, and CLI."""

from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import Annotated, Any, TypedDict

from django.db.models import QuerySet
from pydantic import Field

from hq.domains.assets.services import PaymentMethod
from hq.domains.expenses.models import DEFAULT_CATEGORY, EXPENSE_CATEGORY_CHOICES, Expense
from hq.platform.application.answer_fields import DeductibleAmount, PageUrl, TotalCostAmount, UpdatedAt
from hq.platform.application.business_use import BusinessUseShare
from hq.platform.application.command_fields import Day, Describe, Names, Refers
from hq.platform.application.cost_sums import cost_totals, costs_by_category
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import Listed
from hq.platform.application.money import money
from hq.platform.application.projection import listing
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.records.fields import Notes, OneOf, TotalCost
from hq.platform.application.records.saves import Link, linked_saver, row
from hq.platform.application.references import Kind
from hq.platform.application.security import Principal
from hq.platform.application.sensitivity import shared_doc
from hq.platform.application.tables import Cell, Fact
from hq.platform.application.url_query import with_query

# An expense's fields as its command writes them and its row reads them back, each said once.
_CATEGORY = OneOf(EXPENSE_CATEGORY_CHOICES)
type ExpenseDate = Annotated[Day, Describe(api="When it was spent.")]
type ExpenseVendor = Annotated[str, Describe(api="Who was paid.")]
type ExpenseItem = Annotated[str, Describe(api="What was bought.")]
type ExpenseCategory = Annotated[str, _CATEGORY, Describe(api="What type of expense it is.")]
type BusinessPurpose = Annotated[str, Describe(api="Why the business needed it. Empty when not recorded.")]
type ExpenseProject = Annotated[
    str | None, Names("projects"), Describe(api="The project this was spent on. Its slug; null for none.")
]
type ExpenseAsset = Annotated[
    str | None,
    Names("assets"),
    Describe(api="The asset this bought or kept running. Its slug; null for none."),
]
type ExpenseContent = Annotated[
    str | None,
    Names("content", key="slug"),
    Describe(api="The writeup or page this paid for. Its slug; null for none."),
]
type ExpenseDoc = Annotated[
    str | None,
    Names("documentation", key="doc_id"),
    Describe(
        api="The doc that records this expense. Its vault doc ID; null for none, or for one too sensitive to share."
    ),
]
type PaidFrom = Annotated[
    str,
    Refers(Expense, "paid_from"),
    Describe(api="The account that paid. A `type:key` reference; empty when not recorded."),
]
type ExpenseAbout = Annotated[
    str,
    Refers(Expense, "about"),
    Describe(
        "The record it was for, if no related record already says.",
        api="A `type:key` reference; empty for none.",
    ),
]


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

    categories: Annotated[list[CategorySums], Describe("Spending by category, highest first.")]


def list_totals(rows: QuerySet) -> ListTotals:
    """What the rows a list read matched cost, which it answers beside its page."""

    categories = [row(sums, CategorySums, category=category) for category, sums in costs_by_category(rows)]
    return row(cost_totals(rows), ListTotals, categories=categories)


def said_totals(totals: ListTotals, *, narrowed: bool) -> Cell | None:
    """A list read's ``totals`` as its page says them, of what matches where it
    is ``narrowed``; None with nothing to add up."""

    total, deductible = (Cell(amount=Decimal(sum_), name=True) for sum_ in (totals["total"], totals["deductible"]))
    if not (total.amount or deductible.amount):
        return None
    said = ("Matching:", total, "total") if narrowed else ("Total", total)
    return Cell.saying(Listed(Listed(*said, join="spaced"), Listed("deductible (est.)", deductible, join="spaced")))


def category_figures(categories: list[CategorySums], *, query, choices) -> tuple[Fact, ...]:
    """Each category's total as a figure linking to the list narrowed to it,
    said only where two or more divide the list, which a list narrowed to one
    category never is. ``query`` is the request's own, which each link keeps."""

    if len(categories) < 2:
        return ()
    labels = dict(choices)
    kept = query.copy()
    kept.pop("page", None)

    def figure(sums: CategorySums) -> Fact:
        category = kept["category"] = sums["category"]
        return Fact(
            labels.get(category, category), money(Decimal(sums["total"]), cents=False), url=with_query("", kept)
        )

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
    label: Annotated[str, Describe("Expense label, from who was paid and for what.")]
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
