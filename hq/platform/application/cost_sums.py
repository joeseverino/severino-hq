"""What rows of costs add up to: expenses or assets, whatever filters leave them.

Both models store ``total_cost`` and the deductible ``business_use`` derives
from it, so one sum serves every list, report and dashboard figure of either.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.db.models import Count, QuerySet, Sum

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
