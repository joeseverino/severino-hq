"""Expenses' own figures for the dashboard: the fiscal year's totals and its card."""

from typing import Any

from django.conf import settings

from hq.platform.application.cost_sums import cost_totals
from hq.platform.application.moments import today as local_today
from hq.platform.application.money import money
from hq.platform.application.projection import read_once
from hq.platform.application.routes import reverse
from hq.platform.application.sections import Card, card

from .models import Expense


def fiscal_year_start(today=None):
    """The first day of the fiscal year containing ``today``.

    Defined here rather than at each call site: the year-to-date totals and any
    report that has to agree with them must start counting on the same day.
    """

    today = today or local_today()
    start_month = settings.SEVERINO_FISCAL_YEAR_START_MONTH
    start = today.replace(month=start_month, day=1)
    if start > today:
        start = start.replace(year=today.year - 1)
    return start


def _expenses_reading() -> dict[str, Any]:
    today = local_today()
    totals = cost_totals(Expense.objects.filter(date__range=(fiscal_year_start(today), today)))
    return {"count": totals.count, "total": totals.total, "deductible": totals.deductible, "year": today.year}


def expenses_reading() -> dict[str, Any]:
    return read_once("sections.expenses", _expenses_reading)


def expenses() -> tuple[Card, ...]:
    reading = expenses_reading()
    if not reading["count"]:
        return ()
    return card(
        id="hq.expenses.ytd",
        label=f"Expenses {reading['year']}",
        value=money(reading["total"]),
        url=reverse("expenses:list"),
        detail=_deductible(reading),
    )


def _deductible(reading: dict[str, Any]) -> str:
    # Don't repeat the total when all of it is deductible.
    if reading["deductible"] == reading["total"]:
        return "All deductible est."
    return f"{money(reading['deductible'])} deductible est."
