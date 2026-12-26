"""An amount is written one way on every page, and the deductible one a table
derives is rounded as Python rounds it."""

from datetime import date
from decimal import Decimal

from django.template import Context, Template
from django.test import SimpleTestCase, TestCase

from hq.domains.assets.models import Asset
from hq.domains.expenses.models import Expense
from hq.platform.application.markup_testing import text

from ..absence import DoesNotApply
from ..money import quantize_money


class MoneyTests(SimpleTestCase):
    def test_an_amount_says_its_sign_and_a_missing_one_its_mark(self):
        drawn = Template("{{ a|money }} {{ nothing|money }}").render(Context({"a": Decimal("-1234.5")}))

        self.assertEqual(text(drawn), f"\u2212\u2060$1,234.50 {DoesNotApply().words}")


EDGES = (
    ("0.00", 50),
    ("123.45", 0),
    ("12.35", 100),
    ("0.02", 75),  # 0.015: a double holds it just under half a cent
    ("0.03", 50),
    ("1.01", 50),
    ("12.35", 30),
    ("0.01", 49),  # 0.0049
    ("0.01", 50),  # 0.005
    ("9.99", 1),  # 0.0999
    ("9999999999.99", 50),
    ("9999999999.99", 99),
    ("9999999999.99", 100),
    ("-0.03", 50),  # a refund rounds away from zero
    ("-9999999999.99", 33),
)


class DeductibleTests(TestCase):
    """The table derives the deductible amount, rounded as ``quantize_money`` rounds, on every write path."""

    def _assert_matches(self, model, rows: list[tuple[Decimal, int]]) -> None:
        stored = model.objects.order_by("pk").values_list(
            "total_cost", "business_use_percentage", "estimated_deductible_amount"
        )
        wrong = [
            (cost, pct, amount)
            for cost, pct, amount in stored
            if amount != quantize_money(cost * Decimal(pct) / Decimal(100))
        ]
        self.assertEqual(wrong, [])
        self.assertEqual(len(stored), len(rows))

    def test_a_bulk_insert_rounds_half_up_like_quantize_money(self):
        edges = [(Decimal(cost), pct) for cost, pct in EDGES]
        rows = edges + [(Decimal(cents) / 100, pct) for cents in range(100) for pct in range(101)]
        Asset.objects.bulk_create(
            Asset(item_name="Example asset", slug=f"example-{n}", total_cost=cost, business_use_percentage=pct)
            for n, (cost, pct) in enumerate(edges)
        )
        Expense.objects.bulk_create(
            Expense(date=date(2026, 7, 25), vendor="V", item="I", total_cost=cost, business_use_percentage=pct)
            for cost, pct in rows
        )
        self._assert_matches(Asset, edges)
        self._assert_matches(Expense, rows)
