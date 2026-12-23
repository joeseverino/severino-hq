from django.test import TestCase
from django.utils import timezone

from hq.platform.application.inventory_testing import store

from ..upgrades import MAJOR, PATCH, change_between, plans
from .test_containers import estate

TARGET = "sha256:" + "9" * 64


def published(app_tags=("v1.2.0", "v1.2.1"), digests=None):
    now = timezone.now().isoformat()
    store(
        "registry.image",
        *[
            {
                "image": "ghcr.io/example/app",
                "tags": list(app_tags),
                "digests": {"v1.2.1": TARGET} if digests is None else digests,
                "source": "https://github.com/example/app",
                "read_at": now,
            },
            {"image": "docker.io/example/web", "tags": ["1.0.0"], "read_at": now},
            {"image": "docker.io/example/kuma", "tags": ["1", "2"], "digests": {"2": TARGET}, "read_at": now},
        ],
    )


class ChangeTests(TestCase):
    def test_the_first_number_that_differs_is_the_size_of_the_move(self):
        self.assertEqual(change_between("v1.2.0", "v1.2.1"), PATCH)
        self.assertEqual(change_between("1.31.3-alpine", "1.32.0-alpine"), "minor")
        self.assertEqual(change_between("1", "2"), MAJOR)
        self.assertEqual(change_between("latest", "2"), "unknown")


class PlanTests(TestCase):
    def plan(self, name):
        return next(plan for plan in plans() if plan.container.running.name == name)

    def test_hq_itself_is_never_planned_as_an_upgrade(self):
        from .test_github_estate import store as github

        github(repository="example/app", url="https://github.com/example/app")
        estate()
        published()

        self.assertIn("own-pipeline", {blocker.id for blocker in self.plan("app").blockers})
