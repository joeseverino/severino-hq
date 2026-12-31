"""The vault's manifest: what each entry becomes in HQ, and what refuses the whole import."""

import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from pydantic import ValidationError

from hq.domains.content.models import ContentItem
from hq.domains.docs_index.importer import ManifestImportError, import_manifest_data, validate_manifest_data
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.docs_index.services import (
    MAX_MANIFEST_ITEMS,
    SYNC,
    DocumentationSyncCommand,
    sync_documentation,
)
from hq.domains.projects.models import Project
from hq.platform.application.capabilities import command_spec, validate_command
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import SignedInTestCase

ENTRY = {
    "doc_id": "rb-example-service",
    "title": "Example service",
    "doc_type": "runbook",
    "status": "active",
    "system": "Example service",
    "environment": "other",
    "sensitivity": "internal",
}
ARTICLE = {
    **ENTRY,
    "doc_id": "writeup-example",
    "doc_type": "public_article_draft",
    "content_type": "portfolio_article",
    "slug": "writing-an-example",
    "published": False,
}


def without(entry, *fields):
    return {key: value for key, value in entry.items() if key not in fields}


class ManifestImportTests(TestCase):
    def test_a_docs_tags_fill_only_a_project_that_names_no_technology(self):
        for slug, held, kept in (("bare", "", "django, sqlite"), ("curated", "Go", "Go")):
            Project.objects.create(name=slug, slug=slug, technologies_used=held)
            entry = {**ENTRY, "doc_id": f"project-{slug}", "related_projects": [slug], "tags": ["django", "sqlite"]}

            import_manifest_data([entry])

            self.assertEqual(Project.objects.get(slug=slug).technologies_used, kept)

    def test_an_entry_off_the_schema_is_named_by_the_preflight_and_refused_by_the_write(self):
        for case, entry, names in (
            ("prefix", {**ENTRY, "doc_id": "wiki-complete"}, ("rb-",)),
            ("missing", without(ENTRY, "environment", "sensitivity"), ("environment", "sensitivity")),
            ("blank", {**ENTRY, "system": ""}, ("system",)),
            # The vault keeps no task notes: their type and lifecycle are refused.
            ("type", {**ENTRY, "doc_type": "task"}, ("doc_type",)),
            ("status", {**ENTRY, "status": "parked"}, ("status",)),
            ("environment", {**ENTRY, "environment": "nope"}, ("environment",)),
            # The schema's prefixes bind every vault doc: a runbook cannot pass with a writeup's id.
            ("vault doc with a content id", {**ENTRY, "doc_id": "writeup-complete"}, ()),
            # Not routed to ContentItem, so held to the schema's prefixes.
            ("article without a content type", without(ARTICLE, "content_type"), ()),
            ("content missing", without(ARTICLE, "system"), ("system",)),
            ("content without its item", without(ARTICLE, "slug", "published"), ("slug", "published")),
            ("content with a blank slug", {**ARTICLE, "slug": ""}, ("slug",)),
        ):
            with self.subTest(case):
                (problem,) = validate_manifest_data([ENTRY, entry])
                self.assertEqual(problem["doc_id"], entry["doc_id"])
                for name in names:
                    self.assertIn(name, problem["errors"][0])
                with self.assertRaises(ManifestImportError):
                    import_manifest_data([entry])
        self.assertFalse(DocumentationRecord.objects.exists())

    def test_an_article_becomes_the_content_its_slug_names_and_goes_with_its_doc(self):
        import_manifest_data([ENTRY, ARTICLE])
        self.assertEqual(import_manifest_data([ENTRY, ARTICLE])["skipped"], 2)

        record = DocumentationRecord.objects.get(doc_id="writeup-example")
        item = ContentItem.objects.get()
        self.assertEqual((item.slug, list(item.related_documentation.all())), ("writing-an-example", [record]))

        with self.assertRaises(ValueError):
            sync_documentation(DocumentationSyncCommand([ENTRY], prune_orphans=True))
        stats = import_manifest_data([ENTRY], report_orphans=True, prune_orphans=True)

        self.assertEqual((stats["orphans_pruned"], stats["content_items_pruned"]), (1, 1))
        self.assertFalse(ContentItem.objects.exists())
        self.assertEqual([doc.doc_id for doc in DocumentationRecord.objects.all()], [ENTRY["doc_id"]])


class ManifestImportViewTests(SignedInTestCase):
    def post(self, content: bytes):
        file = SimpleUploadedFile("manifest.json", content, content_type="application/json")
        return self.client.post(
            reverse("docs_index:import"), form_keyed({"manifest_file": file, "update_existing": "on"}), follow=True
        )

    def test_a_manifest_is_imported_as_who_sent_it_and_one_hq_cannot_take_says_why(self):
        for case, content, said in (
            ("no list", {"doc_id": "rb-example-service"}, "manifest"),
            ("no record", ["not a record"], "manifest"),
            ("bad entry", [{**ENTRY, "doc_type": "not-a-type"}], "doc_type"),
            ("too many", [ENTRY] * (MAX_MANIFEST_ITEMS + 1), "safety limit"),
            ("not text", b"\xff\xfe[]", "not UTF-8"),
        ):
            with self.subTest(case):
                response = self.post(content if isinstance(content, bytes) else json.dumps(content).encode())

                self.assertGreaterEqual(response.status_code, 400)
                self.assertContains(response, said, status_code=response.status_code)
        self.assertFalse(DocumentationRecord.objects.exists())

        self.assertRedirects(self.post(json.dumps([ENTRY]).encode()), reverse("docs_index:list"))
        self.assertTrue(DocumentationRecord.objects.filter(doc_id=ENTRY["doc_id"]).exists())
        imported = AuditLog.objects.get(action=AuditLog.Action.IMPORTED)
        self.assertEqual((imported.metadata["operation"], imported.metadata["interface"]), (SYNC, "web"))


class ManifestTypeTests(SimpleTestCase):
    def test_an_entry_field_sent_in_a_json_type_its_schema_does_not_give_is_refused(self):
        spec = command_spec(SYNC)
        validate_command(spec, {"manifest": [ENTRY]})
        for field, sent in (("published", 0), ("published", "true"), ("published_at", 0), ("tags", "ops")):
            with self.subTest(field=field, sent=sent), self.assertRaises(ValidationError) as refused:
                validate_command(spec, {"manifest": [{**ENTRY, field: sent}]})

            self.assertEqual(
                [error["loc"] for error in refused.exception.errors()], [("manifest", 0, "ManifestDoc", field)]
            )
