"""A document's record offers the canonical frontmatter's choices, and lists the documents beside it."""

from django.test import SimpleTestCase, TestCase

from hq.domains.docs_index.services import related_documents
from hq.domains.projects.models import Project

from .. import frontmatter_schema
from ..models import DocumentationRecord


def _values(choices) -> set[str]:
    return {value for value, _label in choices}


class ModelChoicesMatchSchemaTests(SimpleTestCase):
    def test_model_choices_cover_canonical_schema(self) -> None:
        cases = {
            "doc_type": (
                _values(DocumentationRecord.DocType.choices),
                frontmatter_schema.DOC_TYPES,
            ),
            "environment": (
                _values(DocumentationRecord.Environment.choices),
                frontmatter_schema.ENVIRONMENTS,
            ),
            "status": (
                _values(DocumentationRecord.Status.choices),
                frontmatter_schema.STATUSES,
            ),
            "sensitivity": (
                _values(DocumentationRecord.Sensitivity.choices),
                frontmatter_schema.SENSITIVITIES,
            ),
        }
        for field, (model_values, schema_values) in cases.items():
            self.assertEqual(
                model_values,
                set(schema_values),
                f"DocumentationRecord {field} choices have drifted from the "
                f"canonical schema. Update the TextChoices to match "
                f"docs_index/schema.json.",
            )


class RelatedDocumentsTests(TestCase):
    """A record's documents as its page lists them: by type, by title."""

    def _document(self, doc_id, title, doc_type="runbook", status="active"):
        return DocumentationRecord.objects.create(doc_id=doc_id, title=title, doc_type=doc_type, status=status)

    def test_documents_group_by_type_and_a_project_note_is_the_project_said_once(self):
        project = Project.objects.create(name="Example Tool", slug="example-tool")
        note = self._document("project-example-tool", "Example Tool notes", "architecture_note")
        records = [
            self._document("note-example-design", "Example design", "architecture_note"),
            self._document("rb-example-b", "Back up the example"),
            self._document("rb-example-a", "Add an example"),
            note,
            # A note for a project HQ does not hold stays a document.
            self._document("project-example-gone", "Example gone", "architecture_note"),
        ]

        found = related_documents(records)

        self.assertEqual(
            [(group.heading, [item.link.label for item in group.items]) for group in found.groups],
            [
                ("Runbooks", ["Add an example", "Back up the example"]),
                ("Architecture notes", ["Example design", "Example gone"]),
            ],
        )
        self.assertEqual(found.groups[0].items[0].link.title, "rb-example-a")
        self.assertEqual([link.label for link in found.projects], ["Example Tool"])
        self.assertEqual(related_documents([note], listed=[project]).projects, ())
        self.assertEqual(related_documents([note], about=project).projects, ())
