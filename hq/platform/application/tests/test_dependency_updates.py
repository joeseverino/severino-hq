"""The dependency update run as HQ plans it: which repositories, by owner, and when."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.jobs.runner import SCHEDULER
from hq.domains.projects.models import Project
from hq.platform.core import bindings
from hq.platform.core.models import AuditLog

from .. import dependency_updates
from ..cadence import ask
from ..capabilities import execute_capability
from ..derivation_testing import frozen
from ..freshness import RETRY_AFTER, cadence
from ..security import cli_principal, internal_principal

KIND = dependency_updates.KIND


def opted_in(slug: str, repository_url: str, *, enabled: bool = True) -> Project:
    return Project.objects.create(name=slug, slug=slug, repository_url=repository_url, dependency_updates=enabled)


def ran(*, started, outcome="ok", reachable=True, tried=None):
    """Hold a ``github.dependency_run`` reading as a sweep would have stored it."""

    record = {
        "owner": "example",
        "repositories": ["example/app"],
        "outcome": outcome,
        "exit_code": None if outcome == "handed_off" else 0,
        "started_at": started.isoformat(),
        "finished_at": "",
    }
    row = ProviderInventory.objects.create(kind=KIND, records=[record], observed_at=started, reachable=reachable)
    if tried is not None:
        ProviderInventory.objects.filter(pk=row.pk).update(read_at=tried)


class PlanTests(TestCase):
    def test_opted_in_github_repositories_are_grouped_by_owner(self):
        opted_in("off", "https://github.com/example/off", enabled=False)
        opted_in("notes", "")
        opted_in("elsewhere", "https://git.example.com/example/app")
        self.assertEqual(dependency_updates.plan(), {"owners": [], "due": False, "last_started_at": ""})

        opted_in("app", "https://github.com/Example/App")
        opted_in("tool", "https://github.com/example/tool")
        opted_in("site", "https://github.com/example-org/site")

        self.assertEqual(
            dependency_updates.plan()["owners"],
            [
                {"owner": "example", "repositories": ["example/app", "example/tool"], "branches": []},
                {"owner": "example-org", "repositories": ["example-org/site"], "branches": []},
            ],
        )

    def test_a_run_is_due_a_day_after_the_last_and_a_failed_hand_off_after_its_rest(self):
        opted_in("app", "https://github.com/example/app")
        self.assertTrue(dependency_updates.plan()["due"], "a repository never run")
        now = timezone.now()
        every = cadence(KIND).every
        for case, held, due_at in (
            ("run", {"started": now}, now + every),
            ("handed off, not finished", {"started": now, "outcome": "handed_off"}, None),
            (
                "a hand-off that failed",
                {"started": now - 2 * every, "reachable": False, "tried": now},
                now + RETRY_AFTER,
            ),
        ):
            with self.subTest(case):
                ProviderInventory.objects.all().delete()
                ran(**held)
                self.assertFalse(dependency_updates.plan()["due"])
                if due_at is not None:
                    with frozen(due_at):
                        self.assertTrue(dependency_updates.plan()["due"])

    def test_asking_makes_it_due_whatever_its_age_and_reading_a_run_s_end_does_not(self):
        opted_in("app", "https://github.com/example/app")
        ran(started=timezone.now())
        ask(reads=(KIND,), subject="example-renovate.service")
        self.assertFalse(dependency_updates.plan()["due"])

        result = execute_capability(dependency_updates.RUN_NOW, {}, principal=cli_principal())

        self.assertTrue(result["ok"], result)
        self.assertTrue(dependency_updates.plan()["due"])


class ReadingTests(TestCase):
    def test_a_record_with_an_unknown_outcome_or_repository_is_refused(self):
        good = {"owner": "example", "repositories": ["example/app"], "outcome": "ok", "exit_code": 0}
        for bad in (
            {**good, "outcome": "great"},
            {**good, "repositories": ["example/app; rm"]},
            {**good, "owner": "Example Org"},
            {key: value for key, value in good.items() if key != "exit_code"},
        ):
            kept, refused = OBSERVATIONS[KIND].record.clean([bad])
            self.assertEqual((kept, bool(refused)), ([], True), bad)


def reading(*records: dict) -> None:
    ProviderInventory.objects.create(kind=KIND, records=list(records), observed_at=timezone.now())


def run_of(owner: str, repositories: list[str], started, *, outcome: str = "ok") -> dict:
    return {
        "owner": owner,
        "repositories": repositories,
        "outcome": outcome,
        "exit_code": 0,
        "started_at": started.isoformat(),
        "finished_at": (started + timedelta(minutes=5)).isoformat(),
    }


class LastRunTests(TestCase):
    def test_a_repository_s_last_run_is_the_latest_that_named_it_whatever_its_case(self):
        now = timezone.now()
        reading(
            run_of("example", ["example/app", "example/tool"], now - timedelta(hours=1), outcome="handed_off"),
            run_of("example", ["example/app"], now - timedelta(days=1), outcome="failed"),
            run_of("example-org", ["example-org/site"], now - timedelta(days=3)),
        )

        for url, outcome in (
            ("https://github.com/Example/App", "handed_off"),
            ("https://github.com/example-org/site", "ok"),
            ("https://github.com/example/none", None),
            ("https://git.example.com/example/app", None),
            ("", None),
        ):
            with self.subTest(url):
                run = dependency_updates.last_run(url)
                self.assertEqual(run.outcome if run else None, outcome)


class RingTests(TestCase):
    """A tag the registry reading lists anew asks the run of the repository that manages its image."""

    def setUp(self):
        from .test_app_updates import arranged

        opted_in("alpha", "https://github.com/example/alpha")
        arranged()

    def ring(self, before):
        with bindings.audit_operation(operation="registry.refresh", principal=internal_principal(SCHEDULER)):
            return dependency_updates.ring_runs(before)

    def asks(self):
        from ..read_requests import forced_reads

        return [read.subject for read in forced_reads() if read.kind == KIND]

    def test_a_new_tag_asks_one_run_of_its_repository_and_none_more_while_that_one_is_asked(self):
        before = {"ghcr.io/example/app": frozenset({"v1.2.0"}), "docker.io/example/kuma": frozenset({"1"})}

        self.assertEqual(self.ring(before), ("example/alpha",))
        self.assertEqual(self.ring(before), ())
        self.assertEqual(self.asks(), ["example/alpha"])
        (row,) = AuditLog.objects.filter(object_type=dependency_updates.RUN_NOW)
        self.assertEqual(row.metadata["actor"], SCHEDULER)
        self.assertEqual(row.metadata["released"], {"ghcr.io/example/app": ["v1.2.1"]})

    def test_a_repository_whose_run_is_under_way_is_not_asked(self):
        record = {"owner": "example", "repositories": ["example/alpha"], "outcome": "handed_off", "exit_code": None}
        ProviderInventory.objects.create(kind=KIND, records=[{**record, "started_at": timezone.now().isoformat()}])

        self.assertEqual(self.ring({"ghcr.io/example/app": frozenset({"v1.2.0"})}), ())
        self.assertEqual(self.asks(), [])

    def test_an_image_read_for_the_first_time_asks_nothing(self):
        self.assertEqual(self.ring({}), ())
        self.assertEqual(self.asks(), [])
