"""Opting a project in to dependency updates: one audited switch, held to its
precondition, and what its page and its record say of what updates it."""

from datetime import UTC, datetime, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.projects.dashboard import updates_reading
from hq.domains.projects.models import Project
from hq.domains.projects.services import PROJECTS
from hq.domains.projects.views import run_now_ask
from hq.platform.application import cadence
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.command_routes import command_url
from hq.platform.application.dependency_updates import DEPENDENCY_UPDATES, KIND as RUN_KIND, asked_at
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.markup_testing import all_elements, hrefs, select, within
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.plugins import records_of
from hq.platform.application.security import Capability, Principal, cli_principal
from hq.platform.application.tests import test_github_estate as github
from hq.platform.application.tests.test_github_estate import kept, store
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import SignedInTestCase

URL = "https://github.com/example/alpha"
# A repository whose workflows the App read, with nothing in them that updates it.
WORKFLOWS = {"pins": [], "called_workflows": []}
# A repository's own Renovate workflow, as GitHub lists its newest run.
RENOVATE_RUN = {
    "name": "Renovate",
    "url": "https://github.com/example/alpha/actions/runs/9",
    "status": "completed",
    "conclusion": "success",
    "event": "schedule",
    "branch": "main",
    "sha": "abc",
}
DEPENDABOT_PULL = {**github.BUMP, "author": "dependabot[bot]", "branch": "dependabot/pip/example-lib-2.0"}


class DependencyUpdatesTests(TestCase):
    def switched(self, on: bool) -> dict:
        return execute_capability(
            DEPENDENCY_UPDATES, {"dependency_updates": on}, principal=cli_principal(), target="alpha"
        )

    def test_only_a_repository_read_to_have_alerts_on_and_no_updater_is_opted_in(self):
        project = Project.objects.create(name="Alpha", slug="alpha", repository_url=URL)
        for case, read, named in (
            ("the App does not read it", None, ""),
            ("alerts are off", {"access": kept(vulnerability_alerts=False), **WORKFLOWS}, "Dependabot alerts"),
            ("it is archived", {"access": kept(), "archived": True, **WORKFLOWS}, "archived"),
            ("its workflows were not read", {"access": kept()}, ""),
            ("its own workflow updates it", {"access": kept(), "runs": [RENOVATE_RUN]}, "Renovate"),
        ):
            with self.subTest(case):
                if read is not None:
                    store(**read)

                error = self.switched(True)["error"]

                self.assertEqual(error["code"], "precondition")
                self.assertIn(named, error["message"])
                project.refresh_from_db()
                self.assertFalse(project.dependency_updates)

        store(access=kept(), **WORKFLOWS)
        edits = AuditLog.objects.filter(object_id=str(project.pk), action=AuditLog.Action.UPDATED)
        for on in (True, False):
            before = edits.count()
            self.assertIs(self.switched(on)["project"]["dependency_updates"], on)
            self.assertGreater(edits.count(), before)


class UpdatesSurfaceTests(SignedInTestCase):
    def setUp(self):
        super().setUp()
        self.project = Project.objects.create(name="Alpha", slug="alpha", repository_url=URL, dependency_updates=True)
        # A controller reports to this HQ, so a run asked for is one it takes.
        cadence.note_controller()

    def page(self):
        return self.client.get(reverse("projects:detail", args=["alpha"]))

    def ran(self, outcome: str) -> dict:
        """A ``github.dependency_run`` reading whose one run covered alpha, as its record tells it."""

        started = timezone.now() - timedelta(hours=2)
        finished = None if outcome == "handed_off" else (started + timedelta(minutes=4)).isoformat()
        told = {"outcome": outcome, "started_at": started.isoformat(), "finished_at": finished}
        record = {
            **told,
            "finished_at": finished or "",
            "owner": "example",
            "repositories": ["example/alpha"],
            "exit_code": None if outcome == "handed_off" else 0,
        }
        ProviderInventory.objects.update_or_create(
            kind=RUN_KIND, defaults={"records": [record], "observed_at": started, "reachable": True}
        )
        return told

    def test_hqs_run_is_offered_only_where_nothing_else_updates_the_repository(self):
        for opted_in, read, updater, switch in (
            (True, {}, "hq", True),
            (False, {"runs": [RENOVATE_RUN]}, "renovate", False),
            # Renovate's app runs no workflow here: its pull requests say it.
            (False, {"pull_requests": [github.UPDATE]}, "renovate", False),
            (False, {"pull_requests": [DEPENDABOT_PULL]}, "dependabot", False),
            (False, {"pull_requests": [github.BUMP], "access": kept(), **WORKFLOWS}, "none", True),
            # One archived takes no pull request.
            (False, {"access": kept(), "archived": True, **WORKFLOWS}, "none", False),
            # Workflows not read are not said to hold no updater.
            (False, {}, None, False),
        ):
            with self.subTest(updater=updater, read=read):
                Project.objects.filter(pk=self.project.pk).update(dependency_updates=opted_in)
                store(**read)

                self.assertEqual(PROJECTS.detail.reader("alpha")["updates"]["updated_by"], updater)
                self.assertEqual(command_url(DEPENDENCY_UPDATES, "alpha") in hrefs(self.page()), switch)

    def test_the_page_and_the_record_tell_the_updates_and_the_alerts_none_answers(self):
        self.assertIsNone(
            PROJECTS.detail.reader("alpha")["updates"]["open_pulls"], "a repository not read counts nothing"
        )
        store(pull_requests=[github.UPDATE], dependabot_alerts=None)
        updates = PROJECTS.detail.reader("alpha")["updates"]
        self.assertEqual((updates["open_pulls"], updates["unmatched_alerts"]), (1, None))

        store(
            pull_requests=[github.UPDATE, github.BUMP],
            dependabot_alerts=[github.ANSWERED, github.UNANSWERED],
        )
        page = self.page()

        # The updates and the alert none answers, and never the answered one or a person's own.
        listed = [element.attrs["href"] for element in within(page, "id", "updates") if element.tag == "a"]
        self.assertEqual(listed, [github.UPDATE["url"], github.UNANSWERED["url"]])
        self.assertIn(github.BUMP["url"], hrefs(page))
        with frozen(datetime(2030, 1, 10, tzinfo=UTC)):
            self.assertEqual(
                PROJECTS.detail.reader("alpha")["updates"],
                {"updated_by": "hq", "open_pulls": 1, "oldest_pull_days": 7, "unmatched_alerts": 1, "last_run": None},
            )

    def test_the_dashboard_counts_the_updates_whatever_opens_them(self):
        Project.objects.filter(pk=self.project.pk).update(dependency_updates=False)
        store(pull_requests=[github.UPDATE])

        self.assertEqual((updates_reading()["open"], PROJECTS.detail.reader("alpha")["updates"]["open_pulls"]), (1, 1))

    def test_the_last_run_shows_how_it_ended(self):
        store()
        for outcome in ("ok", "failed", "timeout", "handed_off"):
            with self.subTest(outcome):
                told = self.ran(outcome)

                (run,) = select(self.page(), "data-updates-run")

                self.assertEqual(run.attrs["data-updates-run"], outcome)
                self.assertEqual(PROJECTS.detail.reader("alpha")["updates"]["last_run"], told)

    def test_a_run_is_asked_for_from_the_page_of_a_project_opted_in_by_one_who_may(self):
        store()
        url = reverse("projects:updates_run", args=["alpha"])

        def offered():
            return [button for button in all_elements(self.page()) if button.attrs.get("formaction") == url]

        self.assertTrue(offered())
        self.client.post(url, form_keyed())
        self.assertIsNotNone(asked_at())
        self.assertEqual(len(select(self.page(), "data-run-requested")), 1)

        Project.objects.filter(pk=self.project.pk).update(dependency_updates=False)
        self.assertEqual(offered(), [])
        writer = Principal("example-writer", "web", frozenset({Capability.READ, records_of("projects").write}))
        self.assertIsNotNone(run_now_ask("alpha", cli_principal(), None))
        self.assertIsNone(run_now_ask("alpha", writer, None))
