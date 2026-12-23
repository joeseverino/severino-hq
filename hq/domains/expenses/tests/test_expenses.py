"""Expenses and assets: what their lists add up to, and what their pages lead to."""

from decimal import Decimal
from unittest import mock

from django.urls import reverse

from hq.domains.assets.models import Asset
from hq.domains.expenses.models import Expense
from hq.domains.receipts.models import Receipt
from hq.platform.application.markup_testing import hrefs, links, text
from hq.platform.core.testing import SignedInTestCase


class ListTotalTests(SignedInTestCase):
    def test_a_list_adds_up_each_expense_it_shows_once_and_what_each_category_comes_to(self):
        hosting = {"vendor": "Example Host", "item": "Hosting", "category": "hosting"}
        with_receipts = Expense.objects.create(date="2030-01-02", total_cost=Decimal("12.00"), **hosting)
        for _ in range(2):
            Receipt.objects.create(vendor="Example Host", related_expense=with_receipts)
        Expense.objects.create(date="2030-01-09", total_cost=Decimal("5.00"), **hosting)
        Expense.objects.create(
            date="2030-02-02", vendor="Example Registrar", item="Domain", category="domains", total_cost=Decimal("8.00")
        )

        for asked, said, figures in (
            ({}, "Total $25.00", [("$17", "?category=hosting"), ("$8", "?category=domains")]),
            (
                {"year": "2030", "page": "1"},
                "Matching: $25.00 total",
                [("$17", "?year=2030&category=hosting"), ("$8", "?year=2030&category=domains")],
            ),
            # The toggle joins the receipts, which must not count an expense twice.
            (
                {"no_receipts": "1"},
                "Matching: $13.00 total",
                [("$8", "?no_receipts=1&category=domains"), ("$5", "?no_receipts=1&category=hosting")],
            ),
            # A list already narrowed to one category is not divided by category.
            ({"category": "hosting"}, "Matching: $17.00 total", []),
        ):
            with self.subTest(asked=asked):
                page = self.client.get(reverse("expenses:list"), asked)

                self.assertIn(said, text(page))
                found = [link for link in links(page) if link[0].startswith("$") and "category=" in link[1]]
                self.assertEqual(found, figures)


class AssetPageTests(SignedInTestCase):
    def test_a_domain_asset_links_the_domain_hq_manages(self):
        asset = Asset.objects.create(item_name="Example.com", slug="example-com", category="domain")
        other = Asset.objects.create(item_name="example.com", slug="example-server", category="server_hardware")
        domain = reverse("zones:detail", args=["example.com"])

        with mock.patch("hq.platform.application.zones.zone_names", return_value=("example.com",)):
            self.assertIn(domain, hrefs(self.client.get(asset.get_absolute_url())))
            self.assertNotIn(domain, hrefs(self.client.get(other.get_absolute_url())))
