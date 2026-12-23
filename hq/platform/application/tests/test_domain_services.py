"""Each domain's application service, reached the same way from every adapter."""

from datetime import date

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase

from hq.domains.assets.services import AssetCommand
from hq.domains.calendars.services import EntryCommand
from hq.domains.docs_index.services import SYNC, DocumentationSyncCommand, sync_documentation
from hq.domains.expenses.models import Expense
from hq.domains.expenses.services import ExpenseCommand, save_expense
from hq.domains.projects.github import GitHubMetadataError, fetch_last_push
from hq.domains.projects.models import Project

from ..capabilities import execute_capability
from ..integration_specs import command_adapter
from ..security import Capability, Principal, cli_principal


class ProjectApplicationServiceTests(TestCase):
    def test_github_gateway_rejects_non_repository_urls_before_network_access(self):
        with self.assertRaises(GitHubMetadataError):
            fetch_last_push("https://example.com/example/hq")


class DocumentationSyncTests(TestCase):
    manifest = [
        {
            "doc_id": "rb-shared-service",
            "title": "Shared service",
            "doc_type": "runbook",
            "status": "active",
            "system": "Example service",
            "environment": "other",
            "sensitivity": "internal",
        }
    ]

    def test_sync_is_idempotent_and_prune_fails_closed(self):
        first = sync_documentation(DocumentationSyncCommand(self.manifest))
        second = sync_documentation(DocumentationSyncCommand(self.manifest))

        self.assertTrue(first["ok"])
        self.assertEqual(first["stats"]["created"], 1)
        self.assertEqual(second["stats"]["skipped"], 1)
        with self.assertRaises(ValueError):
            sync_documentation(DocumentationSyncCommand([], prune_orphans=True))

    def test_a_sync_that_prunes_takes_the_authority_to_prune(self):
        syncs = Principal("example-agent", "cli", frozenset({Capability.SYNC_DOCUMENTATION}))
        pruning = {"manifest": [], "prune_orphans": True, "confirm_prune": True}

        self.assertTrue(execute_capability(SYNC, {"manifest": []}, principal=syncs)["ok"])
        self.assertEqual(execute_capability(SYNC, pruning, principal=syncs)["error"]["code"], "forbidden")


class ExpenseApplicationServiceTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Ops", slug="ops")

    def test_relationship_failure_rolls_back(self):
        with self.assertRaises(ValidationError):
            save_expense(
                ExpenseCommand(
                    date=date(2026, 7, 25),
                    vendor="Vendor",
                    item="Invalid",
                    related_project="missing",
                ),
                principal=cli_principal(),
            )
        self.assertEqual(Expense.objects.count(), 0)


class StoredColumnTests(SimpleTestCase):
    def test_a_command_field_whose_column_rule_the_save_satisfies_is_left_to_the_save(self):
        # A slug left empty is derived from the name, and the weekdays are a list the save joins into text.
        for command_type, payload in (
            (AssetCommand, {"item_name": "x", "slug": ""}),
            (EntryCommand, {"title": "x", "starts_on": "2026-07-01", "weekdays": [0, 2]}),
        ):
            with self.subTest(command_type.__name__):
                command_adapter(command_type).validate_python(payload)
