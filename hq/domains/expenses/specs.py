"""The expenses resource, declared on its domain in application/domains.py."""

from django.db.models import Q

from hq.domains.expenses import services as expenses
from hq.domains.expenses.services import ExpenseRecord
from hq.platform.application.integration_specs import (
    DetailRead,
    ListFilter,
    ListRead,
    ListSort,
    ListToggle,
    ResourceSpec,
)
from hq.platform.application.projection import years_of
from hq.platform.application.records.fields import RecordId
from hq.platform.application.resources import BoundedQuery, SearchText
from hq.platform.application.search_contracts import SearchDefinition
from hq.platform.application.security import Capability

from .models import EXPENSE_CATEGORY_CHOICES, Expense


class ExpenseQuery(BoundedQuery):
    query: SearchText = None


# Each order the list is read in, the first where none is asked.
SORTS = (
    *ListSort.both("-date", "Newest expense", "Oldest expense"),
    *ListSort.both("vendor", "Vendor"),
    *ListSort.both("item", "Item"),
    *ListSort.both("category", "Category"),
    *ListSort.both("total_cost", "Lowest cost", "Highest cost"),
    *ListSort.both("business_use_percentage", "Lowest business use", "Highest business use"),
    *ListSort.both("estimated_deductible_amount", "Lowest deductible", "Highest deductible"),
)
FILTERS = (
    ListFilter("category", "Category", EXPENSE_CATEGORY_CHOICES),
    # The years the expenses are dated in, each a number.
    ListFilter(
        "year",
        "Year",
        lambda: [(year, str(year)) for year in years_of(Expense, "date")],
        lookup="date__year",
        pattern=r"^[0-9]{1,4}(?:,[0-9]{1,4})*$",
    ),
)


def _receiptless() -> tuple[tuple[int, ...], tuple[int, ...]]:
    """An expense with no receipt, kept, and one with its receipt, left out."""

    kept = Expense.objects.create(date="2030-01-02", vendor="Example Host", item="Hosting")
    proved = Expense.objects.create(date="2030-01-03", vendor="Example Host", item="Hosting")
    proved.receipts.create(vendor="Example Host")
    return (kept.pk,), (proved.pk,)


NO_RECEIPT = ListToggle(
    "no_receipts", "No receipt", "True for only the expenses with no receipt.", Q(receipts__isnull=True), _receiptless
)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "expenses",
            "Expenses",
            "Expense records with stable relationship identifiers.",
            Capability.READ,
            listing=ListRead(
                expenses.list_expenses,
                ExpenseQuery,
                ExpenseRecord,
                sorts=SORTS,
                filters=FILTERS,
                toggles=(NO_RECEIPT,),
                totals=expenses.list_totals,
            ),
            detail=DetailRead(expenses.get_expense, ExpenseRecord, example=1),
            identifier="id",
            identifier_type=RecordId,
            pass_principal=True,
            search=SearchDefinition.of(
                Expense,
                "pk",
                ("category", "business_purpose", "notes"),
                timestamp_field="date",
            ),
            web_route="expenses:list",
        ),
    )
