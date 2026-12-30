"""A year's summary: what it counts, what each record is named by, and which
documents its reader may read, linked identifiers included."""

import csv
import json
from decimal import Decimal
from io import StringIO

from django.test import TestCase
from django.urls import reverse

from hq.domains.assets.models import Asset
from hq.domains.content.models import ContentItem
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.markup_testing import links
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.security import Capability, Principal
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import SignedInTestCase
from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow

from .. import exports
from ..services import YEAR_SUMMARY

READER = Principal("example-export-reader", "mcp", frozenset({Capability.READ}))
WHOLE = Principal("example-whole-reader", "web", frozenset({Capability.READ, Capability.READ_SENSITIVE_DOCUMENTATION}))


class ExportSensitivityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.docs = [
            DocumentationRecord.objects.create(
                doc_id=f"example-{level}",
                title=f"Example {level} document",
                sensitivity=level,
                obsidian_path=f"example/{level}.md",
            )
            for level in DocumentationRecord.Sensitivity.values
        ]
        cls.post("example-post")

    @classmethod
    def post(cls, slug):
        ContentItem.objects.create(slug=slug, title=slug).related_documentation.add(*cls.docs)

    def exported(self, output_format, principal=READER):
        answer = execute_capability(YEAR_SUMMARY, {"year": 2026, "format": output_format}, principal=principal)
        return answer["content"]

    def test_a_reader_is_exported_only_the_documents_they_may_read_in_either_format(self):
        for principal, told in (
            (READER, {"example-public", "example-internal"}),
            (WHOLE, {d.doc_id for d in self.docs}),
        ):
            data, body = json.loads(self.exported("json", principal)), self.exported("md", principal)

            self.assertEqual({doc["doc_id"] for doc in data["documentation"]}, told)
            self.assertEqual(set(data["content"][0]["related_documentation"]), told)
            for doc in self.docs:
                with self.subTest(principal=principal.actor, sensitivity=doc.sensitivity):
                    self.assertEqual(doc.title in body, doc.doc_id in told)
                    if doc.doc_id not in told:
                        for withheld in (doc.title, doc.doc_id, doc.obsidian_path):
                            self.assertNotIn(withheld, body + json.dumps(data))

        # With none a reader may read, none is told, never all of them.
        DocumentationRecord.objects.filter(sensitivity__in=("public", "internal")).delete()
        data = json.loads(self.exported("json"))
        self.assertEqual((data["documentation"], data["content"][0]["related_documentation"]), ([], []))

    def test_more_content_with_document_links_adds_no_queries(self):
        def arrange(size):
            for index in range(ContentItem.objects.count(), size):
                self.post(f"example-extra-{index}")

        assert_cost_does_not_grow(
            self,
            sizes=(1, 9),
            arrange=arrange,
            draw=lambda _size: json.loads(self.exported("json")),
            rows=lambda data: len(data["content"]),
        )


class YearSummaryTests(TestCase):
    def test_a_record_names_what_it_relates_to_by_its_handle(self):
        project = Project.objects.create(name="Example project", slug="example-project", technologies_used="Go, SQL")
        doc = DocumentationRecord.objects.create(doc_id="rb-example", title="Example runbook")
        doc.related_projects.add(project)
        post = ContentItem.objects.create(title="Example post", slug="example-post", tags="ops, dns")
        post.related_projects.add(project)
        post.related_documentation.add(doc)
        asset = Asset.objects.create(item_name="Example switch", slug="example-switch", purchase_date="2030-05-01")
        asset.related_projects.add(project)
        post.related_assets.add(asset)

        summary = json.loads(exports.year_summary_json(2030))

        (exported_project,) = summary["projects"]
        (exported_post,) = summary["content"]
        (exported_doc,) = summary["documentation"]
        (exported_asset,) = summary["assets"]
        self.assertEqual(exported_project["technologies"], ["Go", "SQL"])
        self.assertEqual((exported_post["tags"], exported_post["published_at"]), (["ops", "dns"], None))
        self.assertEqual(
            (exported_post["related_projects"], exported_post["related_assets"]),
            (["example-project"], ["example-switch"]),
        )
        self.assertEqual(exported_post["related_documentation"], ["rb-example"])
        self.assertEqual((exported_doc["related_projects"], exported_doc["related_assets"]), (["example-project"], []))
        self.assertEqual(exported_asset["related_projects"], ["example-project"])

    def test_a_year_counts_only_the_expenses_and_assets_it_holds(self):
        expense = {"vendor": "Example Host", "item": "Hosting", "business_use_percentage": 50}
        Expense.objects.create(date="2030-01-02", category="hosting", total_cost=Decimal("12.00"), **expense)
        Expense.objects.create(date="2030-03-02", category="domains", total_cost=Decimal("30.00"), **expense)
        # A refund lowers the total and is never one of the largest.
        Expense.objects.create(date="2030-04-02", category="hosting", total_cost=Decimal("-2.00"), **expense)
        Expense.objects.create(date="2031-01-02", category="hosting", total_cost=Decimal("99.00"), **expense)
        Asset.objects.create(item_name="Example switch", purchase_date="2030-05-01", total_cost=Decimal("80.00"))
        Asset.objects.create(item_name="Example router", purchase_date="2031-05-01", total_cost=Decimal("70.00"))

        summary = exports.year_summary(2030)

        totals = summary["totals"]
        self.assertEqual((totals["expenses_count"], totals["expenses_total"]), (3, "40.00"))
        self.assertEqual(totals["expenses_deductible_total"], "20.00")
        self.assertEqual((totals["assets_count"], totals["assets_total"]), (1, "80.00"))
        self.assertEqual([row["category"] for row in summary["expenses_by_category"]], ["domains", "hosting"])
        self.assertEqual([row["total_cost"] for row in summary["largest_expenses"]], ["30.00", "12.00"])
        self.assertEqual([asset["item_name"] for asset in summary["assets"]], ["Example switch"])
        self.assertEqual(set(exports.year_summary(2029)["totals"].values()), {0, "0.00"})


class ReportsPageTests(SignedInTestCase):
    def test_every_export_downloads_what_it_names_and_a_year_that_is_none_exports_nothing(self):
        spent = {"vendor": "Example Host", "item": "Hosting", "total_cost": Decimal("12.00")}
        project = Project.objects.create(name="Example Tool", slug="example-tool")
        Expense.objects.create(date="2030-01-02", related_project=project, **spent)
        for name in ("expenses", "assets", "content", "projects", "documentation"):
            with self.subTest(export=name):
                header, *rows = csv.reader(StringIO(self.client.get(f"/reports/export/{name}.csv").content.decode()))
                self.assertTrue(header)
                if name == "expenses":
                    (row,) = rows
                    told = dict(zip(header, row, strict=True))
                    self.assertEqual((told["vendor"], told["related_project"]), ("Example Host", "example-tool"))

        summary = reverse("reports:year_summary")
        told = self.client.post(summary, form_keyed({"year": 2030, "format": "json"})).json()
        self.assertIn("not tax advice", told["disclaimer"].lower())
        self.assertContains(self.client.post(summary, form_keyed({"year": 2030, "format": "md"})), "Example Host")

        exported = AuditLog.objects.filter(action=AuditLog.Action.EXPORTED)
        before = exported.count()
        refused = self.client.post(summary, form_keyed({"year": "soon", "format": "md"}))
        self.assertRedirects(refused, reverse("reports:dashboard"))
        self.assertEqual(exported.count(), before)

    def test_every_count_opens_the_list_it_counts(self):
        Project.objects.create(name="Example Tool", slug="example-tool", status=Project.Status.ACTIVE)
        ContentItem.objects.create(title="Example writeup", slug="example-writeup")
        spent = {"vendor": "Example Host", "item": "Hosting", "category": "content_production"}
        Expense.objects.create(date="2030-01-02", total_cost=Decimal("12.00"), **spent)
        Asset.objects.create(item_name="Example Switch", slug="example-switch", category="networking")

        found = links(self.client.get(reverse("reports:dashboard"), {"year": 2030}))

        for link in (
            ("Active 1", f"{reverse('projects:list')}?status=active"),
            ("Draft 1", f"{reverse('content:list')}?status=draft"),
            ("Content production", f"{reverse('expenses:list')}?category=content_production&year=2030"),
            ("Networking gear", f"{reverse('assets:list')}?category=networking"),
        ):
            with self.subTest(link=link):
                self.assertIn(link, found)
                self.assertEqual(len(self.client.get(link[1]).context["object_list"]), 1)
