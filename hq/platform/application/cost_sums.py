"""What rows of costs add up to: expenses or assets, whatever filters leave them.

Both models store ``total_cost`` and the deductible ``business_use`` derives
from it, so one sum serves every list, report and dashboard figure of either.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby
from operator import attrgetter
from typing import Any

from django.db.models import Count, QuerySet, Sum

from hq.platform.core.demo_mode import showing_demo

ZERO = Decimal("0.00")


@dataclass(frozen=True, slots=True)
class CostTotals:
    """What a list of costs adds up to, over every row its filters leave."""

    total: Decimal = ZERO
    deductible: Decimal = ZERO
    count: int = 0


# Each sum in the database, in the whole cents each row already holds.
_SUMS = {"count": Count("pk"), "total": Sum("total_cost"), "deductible": Sum("estimated_deductible_amount")}


def _summed(sums: dict[str, Any]) -> CostTotals:
    return CostTotals(sums["total"] or ZERO, sums["deductible"] or ZERO, sums["count"])


def _added(rows: Iterable[Any]) -> CostTotals:
    """The rows' costs as each shows its own, so a demo's total is its rows'."""

    found = list(rows)
    return CostTotals(
        sum((row.total_cost or ZERO for row in found), ZERO),
        sum((row.estimated_deductible_amount or ZERO for row in found), ZERO),
        len(found),
    )


def _each_once(rows: QuerySet) -> QuerySet:
    # A filter that joins (a search) can repeat a row,
    # so the sums read each row of ``rows`` once.
    return rows.model.objects.filter(pk__in=rows.order_by().values("pk")).order_by()


def cost_totals(rows: QuerySet) -> CostTotals:
    """What ``rows``, expenses or assets as their filters leave them, add up to."""

    if showing_demo():
        return _added(_each_once(rows))
    return _summed(_each_once(rows).aggregate(**_SUMS))


def costs_by_category(rows: QuerySet) -> tuple[tuple[str, CostTotals], ...]:
    """What each category of ``rows`` (as ``cost_totals`` reads them) adds up to, the costliest first."""

    if showing_demo():
        of = groupby(sorted(_each_once(rows), key=attrgetter("category")), key=attrgetter("category"))
        return tuple(sorted(((name, _added(found)) for name, found in of), key=lambda each: -each[1].total))
    grouped = _each_once(rows).values("category").annotate(**_SUMS).order_by("-total", "category")
    return tuple((row["category"], _summed(row)) for row in grouped)
