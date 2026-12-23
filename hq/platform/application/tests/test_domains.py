"""Invariants the domain registry has to hold for the composition to be safe."""

from datetime import date
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, tag
from django.urls import get_urlconf, path, set_urlconf
from django.views import View

from hq.domains.assets.services import AssetCommand
from hq.domains.calendars.services import EntryCommand
from hq.domains.content.models import ContentItem
from hq.domains.docs_index.services import SYNC, DocumentationSyncCommand, sync_documentation
from hq.domains.expenses.models import Expense
from hq.domains.expenses.services import ExpenseCommand, save_expense
from hq.domains.projects.github import GitHubMetadataError, fetch_last_push
from hq.domains.projects.models import Project
from hq.platform.application.security import Capability, Principal, cli_principal

from ..capabilities import execute_capability
from ..domains import (
    all_domains,
    domain_dashboard_cards,
    domain_navigation,
)
from ..host_sections import HOST_DOMAINS
from ..integration_specs import command_adapter


class DomainRegistryTests(SimpleTestCase):
    def test_navigation_follows_the_active_resolver_and_the_first_matching_route(self):
        class First(View):
            page_title = "First page"

        class Second(View):
            page_title = "Second page"

        class Untitled(View):
            pass

        def title():
            return next(item.label for item in domain_navigation() if item.route == "dashboard")

        original = get_urlconf()
        self.addCleanup(set_urlconf, original)
        before = title()
        first = path("first/", First.as_view(), name="dashboard")
        second = path("second/", Second.as_view(), name="dashboard")
        set_urlconf((first, second))
        self.assertEqual(title(), First.page_title)
        set_urlconf((second, first))
        self.assertEqual(title(), Second.page_title)
        declared = next(
            item.label for domain in all_domains() for item in domain.navigation if item.route == "dashboard"
        )
        set_urlconf((path("untitled/", Untitled.as_view(), name="dashboard"), first))
        self.assertEqual(title(), declared)
        set_urlconf(original)
        self.assertEqual(title(), before)

    @tag("source")
    def test_apps_and_urls_are_read_off_the_declarations(self):
        """settings and the root urlconf name no domain; each declares itself."""
        root = Path(settings.BASE_DIR) / "hq/config"
        settings_source = (root / "settings.py").read_text()
        urls_source = (root / "urls.py").read_text()
        for descriptor in HOST_DOMAINS:
            for app in descriptor.apps:
                self.assertIn(app, settings.INSTALLED_APPS)
                self.assertNotIn(f'"{app}"', settings_source)
            for mount in descriptor.mounts:
                self.assertNotIn(f'"{mount.urlconf}"', urls_source)


class ComposedQueueTests(TestCase):
    """The queue has to speak for every domain, not just the host's."""

    def test_the_card_row_reads_in_the_same_order_as_the_bar(self):
        ContentItem.objects.create(title="Half-written", slug="half-written", status=ContentItem.Status.DRAFT)
        Project.objects.create(
            name="Live", slug="live", repository_url="https://github.com/example/live", dependency_updates=True
        )

        cards = domain_dashboard_cards(cli_principal())
        ids = [card["id"] for card in cards]

        # Build (100) before Web (110), matching the nav, so the row does not
        # tell a different story about what matters than the bar above it.
        self.assertLess(ids.index("hq.projects.updates"), ids.index("hq.content.drafts"))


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
