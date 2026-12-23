"""A project's Refresh asks the GitHub App for a fresh read of its repository.

Where the App reads the repository, Refresh makes the same request the
Connections page's Refresh makes, through the same capability, so the pull
requests, checks and workflows on the project page follow on the controller's
next pass. Where it does not, the anonymous public read is the fallback.
"""

from datetime import UTC, datetime

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ReadRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.projects.models import Project
from hq.domains.projects.services import refresh_project
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import connection

from ..security import OPERATOR_CAPABILITIES, Capability, Principal

REF = "example-github"
PUSHED = "2026-09-27T12:00:00Z"
OPERATOR = Principal("operator", "web", OPERATOR_CAPABILITIES)


def read_by_app(repository: str = "example/alpha") -> None:
    connection("github_app", REF)
    ProviderInventory.objects.update_or_create(
        kind="github.repository",
        defaults={
            "records": [{"connection_ref": REF, "repository": repository, "pushed_at": PUSHED}],
            "reachable": True,
            "connected": True,
            "observed_at": timezone.now(),
        },
    )


class Fetcher:
    """The anonymous public read, counted."""

    def __init__(self, pushed_at=datetime(2026, 7, 31, 20, 0, tzinfo=UTC)):
        self.asked: list[str] = []
        self.pushed_at = pushed_at

    def __call__(self, repository_url, **kwargs):
        self.asked.append(repository_url)
        return self.pushed_at


class RefreshAsksTheAppTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(
            name="Alpha", slug="alpha", repository_url="https://github.com/example/alpha"
        )

    def refresh(self, principal=OPERATOR):
        fetcher = Fetcher()
        result = refresh_project(self.project.slug, principal=principal, github_fetcher=fetcher)
        return result, fetcher

    def test_the_app_reads_a_repository_it_holds_and_the_public_read_answers_for_any_other(self):
        writer = Principal("agent", "mcp", frozenset({Capability.READ, "write_projects"}))
        for case, held, principal, by_app in (
            ("held by the App", "example/alpha", OPERATOR, True),
            ("asked by one who may not wake the controller", "example/alpha", writer, False),
            ("not held by it", "example/other", OPERATOR, False),
            ("no App reading at all", "", OPERATOR, False),
        ):
            with self.subTest(case), transaction.atomic():
                if held:
                    read_by_app(held)

                result, fetcher = self.refresh(principal)

                asked = list(ReadRequest.objects.values_list("connection_ref", "kind"))
                self.assertEqual(asked, [(REF, "")] if by_app else [])
                self.assertEqual(fetcher.asked, [] if by_app else [self.project.repository_url])
                self.assertTrue(result["github"]["ok"])
                self.project.refresh_from_db()
                if not by_app:
                    self.assertEqual(self.project.last_push_at, fetcher.pushed_at)
                if principal is writer:
                    # Refused where every capability is refused, and recorded there.
                    refused = AuditLog.objects.filter(metadata__capability="infrastructure.controller.refresh")
                    self.assertTrue(refused.exists())
                transaction.set_rollback(True)
