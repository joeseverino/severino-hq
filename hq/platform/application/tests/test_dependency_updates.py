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
from hq.platform.core.testing import managing_everything

from .. import dependency_updates
from ..cadence import ask
from ..capabilities import execute_capability
from ..derivation_testing import frozen
from ..freshness import RETRY_AFTER, cadence
from ..read_requests import forced_reads
from ..report_testing import bridged, refused_part
from ..security import cli_principal, internal_principal
from .test_app_updates import arranged

KIND = dependency_updates.KIND


# A branch Renovate holds for one app's newer release, as its run reports it.
HELD = {
    "repository": "example/alpha",
    "branch": "renovate/app",
    "result": "pending",
    "upgrades": [{"file": "compose/app/compose.yaml", "image": "ghcr.io/example/app", "tag": "v1.3.0"}],
}


def opted_in(slug: str, repository_url: str, *, enabled: bool = True) -> Project:
    return Project.objects.create(name=slug, slug=slug, repository_url=repository_url, dependency_updates=enabled)


def run_of(*repositories: str, started=None, outcome: str = "ok", branches=()) -> dict:
    return {
        "owner": repositories[0].partition("/")[0],
        "repositories": list(repositories),
        "outcome": outcome,
        "exit_code": None if outcome == "handed_off" else 0,
        "started_at": (started or timezone.now()).isoformat(),
        "branches": [{"pull_request": None, **each} for each in branches],
    }


def reading(*records: dict, tried=None, reachable: bool = True) -> None:
    """Hold ``records`` as the one ``github.dependency_run`` reading, last tried at ``tried``."""

    held = {"records": list(records), "observed_at": timezone.now(), "reachable": reachable}
    row, _ = ProviderInventory.objects.update_or_create(kind=KIND, defaults=held)
    ProviderInventory.objects.filter(pk=row.pk).update(read_at=tried or timezone.now())


def ran(*branches: dict) -> None:
    """The latest run of example/alpha, as its report left ``branches``."""

    reading(run_of("example/alpha", branches=branches))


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
        for case, run, held, due_at in (
            ("run", {}, {}, now + every),
            ("handed off, not finished", {"outcome": "handed_off"}, {}, None),
            ("a hand-off that failed", {"started": now - 2 * every}, {"reachable": False}, now + RETRY_AFTER),
        ):
            with self.subTest(case):
                reading(run_of("example/app", **{"started": now, **run}), tried=now, **held)
                self.assertFalse(dependency_updates.plan()["due"])
                if due_at is not None:
                    with frozen(due_at):
                        self.assertTrue(dependency_updates.plan()["due"])

    def test_asking_makes_it_due_whatever_its_age_and_reading_a_run_s_end_does_not(self):
        opted_in("app", "https://github.com/example/app")
        reading(run_of("example/app"))
        # As the run's unit tells it ended, and as the host's listener asks each time it reconnects.
        for subject in ("example-renovate.service", ""):
            ask(reads=(KIND,), subject=subject)
            self.assertEqual((dependency_updates.plan()["due"], dependency_updates.asked_at()), (False, None))

        result = execute_capability(dependency_updates.RUN_NOW, {}, principal=cli_principal())

        self.assertTrue(result["ok"], result)
        self.assertTrue(dependency_updates.plan()["due"])

    def test_opening_an_app_s_held_update_asks_its_branch_of_its_repository_alone_and_once(self):
        for name in ("alpha", "beta"):
            opted_in(name, f"https://github.com/example/{name}")
        managing_everything()
        arranged()
        ran(HELD)

        def press():
            app = {"repository": "example/alpha", "app": "app"}
            return execute_capability("app_update.open", app, principal=cli_principal())

        self.assertTrue(press()["ok"])
        asked = {"owner": "example", "repositories": ["example/alpha"], "branches": ["renovate/app"]}
        plan = dependency_updates.plan()
        self.assertEqual((plan["owners"], plan["due"]), ([asked], True))
        # Its run is under way, so its update offers no second press.
        self.assertEqual(press()["error"]["code"], "precondition")


class ReadingTests(TestCase):
    def test_a_record_with_an_unknown_outcome_or_repository_is_refused(self):
        good = run_of("example/app")
        self.assertTrue(OBSERVATIONS[KIND].record.clean([good])[0])
        for bad in (
            {**good, "outcome": "great"},
            {**good, "repositories": ["example/app; rm"]},
            {**good, "owner": "Example Org"},
            {key: value for key, value in good.items() if key != "exit_code"},
        ):
            kept, refused = OBSERVATIONS[KIND].record.clean([bad])
            self.assertEqual((kept, bool(refused)), ([], True), bad)

    def test_a_hand_off_leaves_the_runs_it_does_not_replace(self):
        now = timezone.now()

        def report(*records, **said):
            bridged(
                "inventory",
                {KIND: {"ok": True, "records": [{"finished_at": None, **each} for each in records], **said}},
            )

        held = {**HELD, "upgrades": []}
        report(
            run_of("example/alpha", started=now - timedelta(days=1), branches=[held]),
            run_of("example-org/site", started=now - timedelta(days=1), outcome="failed"),
        )
        refused = refused_part("", scope="example-org", connection_ref="example", reason="not installed")
        for minutes in (2, 1):
            report(
                run_of("example/alpha", started=now - timedelta(minutes=minutes), outcome="handed_off"),
                refused_parts=[refused],
            )
        run, other = (dependency_updates.last_run(name) for name in ("example/alpha", "example-org/site"))
        self.assertEqual((run.outcome, [each.branch for each in run.branches]), ("handed_off", [HELD["branch"]]))
        self.assertEqual(other.outcome if other else None, "failed")
        self.assertEqual(len(ProviderInventory.objects.get(kind=KIND).records), 3)

    def test_a_repository_s_last_run_is_the_latest_that_named_it_whatever_its_case(self):
        now = timezone.now()
        reading(
            run_of("example/app", "example/tool", started=now - timedelta(hours=1), outcome="handed_off"),
            run_of("example/app", started=now - timedelta(days=1), outcome="failed"),
            run_of("example-org/site", started=now - timedelta(days=3)),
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
        opted_in("alpha", "https://github.com/example/alpha")
        arranged()

    def ring(self, before):
        with bindings.audit_operation(operation="registry.refresh", principal=internal_principal(SCHEDULER)):
            return dependency_updates.ring_runs(before)

    def asks(self):
        return [read.subject for read in forced_reads() if read.kind == KIND]

    def test_a_new_tag_asks_one_run_of_its_repository_and_none_more_while_that_one_is_asked(self):
        before = {"ghcr.io/example/app": frozenset({"v1.2.0"}), "docker.io/example/kuma": frozenset({"1"})}

        self.assertEqual(self.ring(before), ("example/alpha",))
        self.assertEqual(self.ring(before), ())
        self.assertEqual(self.asks(), ["example/alpha"])
        (row,) = AuditLog.objects.filter(object_type=dependency_updates.RUN_NOW)
        self.assertEqual(row.metadata["actor"], SCHEDULER)
        self.assertEqual(row.metadata["released"], {"ghcr.io/example/app": ["v1.2.1"]})

    def test_a_run_under_way_or_an_image_read_for_the_first_time_asks_nothing(self):
        self.assertEqual(self.ring({}), ())
        reading(run_of("example/alpha", outcome="handed_off"))

        self.assertEqual(self.ring({"ghcr.io/example/app": frozenset({"v1.2.0"})}), ())
        self.assertEqual(self.asks(), [])
