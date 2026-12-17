"""Opting a project in to dependency updates: one audited switch, held to its precondition."""

from datetime import UTC, datetime, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.projects.models import Project
from hq.domains.projects.services import DEPENDENCY_UPDATES, get_project
from hq.domains.projects.views import run_now_ask
from hq.platform.application import cadence
from hq.platform.application.capabilities import command_spec, execute_capability
from hq.platform.application.command_routes import command_url
from hq.platform.application.dependency_updates import KIND as RUN_KIND, RUN_NOW, asked_at
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.domains import records_of
from hq.platform.application.markup_testing import Element, all_elements, hrefs, select, text, with_class, within
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.security import Capability, Principal, cli_principal
from hq.platform.application.tests import test_github_estate as estate
from hq.platform.application.tests.test_github_estate import store
from hq.platform.application.tests.test_github_posture import kept
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator

URL = "https://github.com/example/alpha"
# A repository whose workflows the App read, with nothing in them that updates it.
WORKFLOWS = {"pins": [], "called_workflows": []}


def switch(slug: str, payload: dict, *, principal: Principal | None = None) -> dict:
    return execute_capability(DEPENDENCY_UPDATES, payload, principal=principal or cli_principal(), target=slug)


class DependencyUpdatesTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Alpha", slug="alpha", repository_url=URL)

    def test_a_repository_with_alerts_on_is_opted_in_and_the_switch_is_audited(self):
        store(access=kept(), **WORKFLOWS)
        edits = AuditLog.objects.filter(object_id=str(self.project.pk), action=AuditLog.Action.UPDATED)
        before = edits.count()

        result = switch("alpha", {"dependency_updates": True})

        self.assertTrue(result["ok"], result)
        self.assertIs(result["project"]["dependency_updates"], True)
        self.project.refresh_from_db()
        self.assertTrue(self.project.dependency_updates)
        self.assertGreater(edits.count(), before)

        self.assertTrue(switch("alpha", {"dependency_updates": False})["ok"])
        self.project.refresh_from_db()
        self.assertFalse(self.project.dependency_updates)

    def test_alerts_off_refuses_and_names_the_check(self):
        store(access=kept(vulnerability_alerts=False), **WORKFLOWS)

        result = switch("alpha", {"dependency_updates": True})

        self.assertEqual(result["error"]["code"], "precondition")
        self.assertIn("vulnerability-alerts", result["error"]["message"])
        self.project.refresh_from_db()
        self.assertFalse(self.project.dependency_updates)

    def test_a_repository_the_app_does_not_read_cannot_be_opted_in(self):
        result = switch("alpha", {"dependency_updates": True})

        self.assertEqual(result["error"]["code"], "precondition")

    def test_a_repository_whose_workflows_were_not_read_is_not_said_to_have_no_updater_nor_opted_in(self):
        store(access=kept())

        result = switch("alpha", {"dependency_updates": True})

        self.assertEqual(result["error"]["code"], "precondition")
        self.assertIsNone(get_project("alpha")["updates"]["updated_by"])
        self.project.refresh_from_db()
        self.assertFalse(self.project.dependency_updates)

    def test_a_project_with_no_repository_is_refused(self):
        Project.objects.create(name="Notes", slug="notes")

        for enabled in (True, False):
            self.assertEqual(switch("notes", {"dependency_updates": enabled})["error"]["code"], "precondition")

    def test_an_unknown_project_is_not_found(self):
        self.assertEqual(switch("example-missing", {"dependency_updates": True})["error"]["code"], "not_found")

    def test_a_stale_read_is_a_conflict(self):
        store(access=kept(), **WORKFLOWS)

        result = execute_capability(
            DEPENDENCY_UPDATES,
            {"dependency_updates": True},
            principal=cli_principal(),
            target="alpha",
            expected_updated_at="2000-01-01T00:00:00+00:00",
        )

        self.assertEqual(result["error"]["code"], "conflict")

    def test_the_generic_project_update_cannot_set_the_switch(self):
        result = execute_capability(
            "project.update", {"name": "Alpha", "dependency_updates": True}, principal=cli_principal(), target="alpha"
        )

        self.assertEqual(result["error"]["code"], "invalid_input")

    def test_a_repository_its_own_workflow_updates_cannot_be_opted_in(self):
        store(access=kept(), runs=[RENOVATE_RUN])

        result = switch("alpha", {"dependency_updates": True})

        self.assertEqual(result["error"]["code"], "precondition")
        self.assertIn("Renovate", result["error"]["message"])
        self.project.refresh_from_db()
        self.assertFalse(self.project.dependency_updates)

    def test_the_page_says_what_updates_it_and_offers_hq_s_run_only_where_nothing_does(self):
        operator(self.client)
        spec = command_spec(DEPENDENCY_UPDATES)
        dependabot = {**estate.BUMP, "author": "dependabot[bot]", "branch": "dependabot/pip/example-lib-2.0"}
        for opted_in, read, said, offered in (
            (True, {}, "HQ's run", "off"),
            (False, {"runs": [RENOVATE_RUN]}, "Renovate", None),
            # Renovate's app runs no workflow here: its pull requests say it.
            (False, {"pull_requests": [estate.UPDATE]}, "Renovate", None),
            (False, {"pull_requests": [dependabot]}, "Dependabot", None),
            (False, {"pull_requests": [estate.BUMP], **WORKFLOWS}, "Off", "on"),
        ):
            with self.subTest(said=said, read=read):
                Project.objects.filter(pk=self.project.pk).update(dependency_updates=opted_in)
                store(**read)

                response = self.client.get(reverse("projects:detail", args=["alpha"]))

                (state,) = select(response, "data-updates-state")
                self.assertTrue(state.words.startswith(said), state.words)
                pressed = {variant for variant in ("on", "off") if spec.words(variant) in text(response)}
                self.assertEqual(pressed, {offered} - {None})
                self.assertEqual(command_url(DEPENDENCY_UPDATES, "alpha") in hrefs(response), offered is not None)
                self.assertEqual(get_project("alpha")["updates"]["updated_by"], _UPDATED_BY[said])

    def test_a_repository_the_app_does_not_read_says_nothing_of_its_updates(self):
        operator(self.client)

        response = self.client.get(reverse("projects:detail", args=["alpha"]))

        self.assertEqual(select(response, "data-updates-state"), [])
        self.assertNotIn(command_url(DEPENDENCY_UPDATES, "alpha"), hrefs(response))
        self.assertIsNone(get_project("alpha")["updates"]["updated_by"])


# Each state's word on the page, and the value a read of the record answers.
_UPDATED_BY = {"HQ's run": "hq", "Renovate": "renovate", "Dependabot": "dependabot", "Off": "none"}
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


# What the reading holds for a repository with updates open: a long update
# title as Renovate writes one, a person's pull request, an alert the update
# answers and one it does not.
LONG_TITLE = "Update dependency example-lib to v2.14.3 [SECURITY] (example/alpha web workspace)"
UPDATE = {**estate.UPDATE, "title": LONG_TITLE}
OPEN = {
    "pull_requests": [UPDATE, estate.BUMP],
    "dependabot_alerts": [estate.ANSWERED, estate.UNANSWERED],
}


class UpdatesSurfaceTests(TestCase):
    def setUp(self):
        operator(self.client)
        self.project = Project.objects.create(
            name="Alpha", slug="alpha", repository_url=URL, dependency_updates=True, status=Project.Status.ACTIVE
        )

    def test_the_project_page_lists_updates_and_the_alerts_none_answers(self):
        store(**OPEN)

        response = self.client.get(reverse("projects:detail", args=["alpha"]))

        # The updates and the alert none answers, and never the answered one.
        listed = [element.attrs["href"] for element in within(response, "id", "updates") if element.tag == "a"]
        self.assertEqual(listed, [UPDATE["url"], estate.UNANSWERED["url"]])
        self.assertIn(LONG_TITLE, text(response))
        self.assertIn("Checks failed", text(response))
        self.assertIn("no fixed version yet", text(response))
        # A person's pull request is listed with the others, never as an update.
        self.assertIn(estate.BUMP["url"], hrefs(response))
        self.assertEqual(len(select(response, "id", "updates")), 1)
        (state,) = select(response, "data-updates-state")
        self.assertIn("1 open update", state.words)
        self.assertIn("#updates", [element.attrs.get("href") for element in within(response, "data-updates-state")])

    def test_a_project_with_nothing_open_draws_no_empty_lists(self):
        Project.objects.filter(pk=self.project.pk).update(dependency_updates=False)
        store()

        response = self.client.get(reverse("projects:detail", args=["alpha"]))

        self.assertEqual(select(response, "id", "updates"), [])

    def test_the_list_says_whether_updates_are_on_and_filters_on_it(self):
        store(**OPEN, alerts={"dependabot": {"critical": 1, "high": 1}})
        Project.objects.create(name="Beta", slug="beta", repository_url="https://github.com/example/beta")
        Project.objects.create(name="Notes", slug="notes")

        response = self.client.get(reverse("projects:list"))
        filtered = self.client.get(reverse("projects:list"), {"updates_on": "1"})

        self.assertIn("/projects/alpha/#updates", hrefs(response))
        self.assertIn("1 open update", text(response))
        # The alert count is a figure, so its state is its ink, never a chip.
        self.assertIn("2 serious alerts", [figure.words for figure in with_class(response, "tone-serious")])
        self.assertEqual({project["slug"] for project in filtered.context["object_list"]}, {"alpha"})

    def test_the_record_carries_the_update_state_when_it_names_a_repository(self):
        store(**OPEN)
        Project.objects.create(name="Notes", slug="notes")

        with frozen(datetime(2030, 1, 10, tzinfo=UTC)):
            alpha = get_project("alpha")
        notes = get_project("notes")

        self.assertEqual(
            alpha["updates"],
            {"updated_by": "hq", "open_pulls": 1, "oldest_pull_days": 7, "unmatched_alerts": 1, "last_run": None},
        )
        self.assertNotIn("updates", notes)
        # The switch is the project's own, whether or not it names a repository.
        self.assertIs(alpha["dependency_updates"], True)
        self.assertIs(notes["dependency_updates"], False)

    def test_a_repository_the_app_does_not_read_or_whose_alerts_were_refused_counts_nothing(self):
        Project.objects.create(name="Beta", slug="beta", repository_url="https://github.com/example/beta")
        store(pull_requests=[UPDATE], dependabot_alerts=None)

        self.assertEqual(get_project("beta")["updates"]["open_pulls"], None)
        self.assertEqual(get_project("alpha")["updates"]["unmatched_alerts"], None)
        self.assertEqual(get_project("alpha")["updates"]["open_pulls"], 1)


def ran(outcome: str, *, hours_ago: int = 2) -> datetime:
    """Hold a ``github.dependency_run`` reading whose one run covered alpha."""

    started = timezone.now() - timedelta(hours=hours_ago)
    record = {
        "owner": "example",
        "repositories": ["example/alpha"],
        "outcome": outcome,
        "exit_code": None if outcome == "handed_off" else 0,
        "started_at": started.isoformat(),
        "finished_at": "" if outcome == "handed_off" else (started + timedelta(minutes=4)).isoformat(),
    }
    ProviderInventory.objects.update_or_create(
        kind=RUN_KIND, defaults={"records": [record], "observed_at": started, "reachable": True}
    )
    return started


def run_controls(response) -> list[Element]:
    """Each ask on the page whose button posts a run."""

    url = reverse("projects:updates_run", args=["alpha"])
    return [
        next(ancestor for ancestor in button.ancestors if "data-ask" in ancestor.attrs)
        for button in all_elements(response)
        if button.attrs.get("formaction") == url
    ]


class LastRunSurfaceTests(TestCase):
    """The project page and record say when the last run was and how it ended."""

    def setUp(self):
        operator(self.client)
        self.project = Project.objects.create(name="Alpha", slug="alpha", repository_url=URL, dependency_updates=True)
        store()
        # A controller reports to this HQ, so a run asked for is one it takes.
        cadence.note_controller()

    def state(self):
        response = self.client.get(reverse("projects:detail", args=["alpha"]))
        (state,) = select(response, "data-updates-state")
        return response, state

    def test_a_repository_never_run_says_so(self):
        _, state = self.state()

        self.assertIn("Not run yet", state.words)

    def test_the_last_run_shows_its_outcome_in_the_run_tables_word_and_tone(self):
        from hq.domains.jobs.models import JobState

        for outcome, seen in (
            ("ok", None),
            ("failed", JobState.FAILED),
            ("timeout", JobState.LOST),
            ("handed_off", JobState.RUNNING),
        ):
            with self.subTest(outcome):
                ran(outcome)
                response, state = self.state()

                (run,) = select(response, "data-updates-run")
                self.assertEqual(run.attrs["data-updates-run"], outcome)
                self.assertIn(seen.label if seen else "Last ran", run.words)
                tones = {name for element in within(response, "data-updates-run") for name in element.classes}
                if seen:
                    self.assertIn(f"tone-{seen.tone}", tones)
                self.assertIn("2 hours ago", state.words)

    def test_a_run_asked_for_and_not_yet_handed_off_says_so(self):
        ran("ok", hours_ago=30)
        self.assertTrue(execute_capability(RUN_NOW, {}, principal=cli_principal())["ok"])

        response, _ = self.state()

        self.assertEqual(len(select(response, "data-run-requested")), 1)
        asks = run_controls(response)
        self.assertTrue(asks)
        for ask in asks:
            self.assertEqual(ask.attrs["data-ask-refresh"], "#updates-state")

    def test_the_control_posts_the_run(self):
        response, _ = self.state()
        self.assertTrue(run_controls(response))

        posted = self.client.post(
            reverse("projects:updates_run", args=["alpha"]), form_keyed(), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )

        # Answered with the page it asked from.
        self.assertEqual(posted.status_code, 302)
        self.assertIsNotNone(asked_at())

    def test_a_project_not_opted_in_offers_no_run(self):
        Project.objects.filter(pk=self.project.pk).update(dependency_updates=False)

        response, state = self.state()

        self.assertEqual(run_controls(response), [])
        self.assertNotIn("Not run yet", state.words)

    def test_the_control_is_drawn_only_for_a_principal_the_capability_permits(self):
        writer = Principal("example-writer", "web", frozenset({Capability.READ, records_of("projects").write}))

        self.assertIsNotNone(run_now_ask(self.project.slug, cli_principal(), None))
        self.assertIsNone(run_now_ask(self.project.slug, writer, None))

    def test_the_record_carries_the_last_run(self):
        self.assertIsNone(get_project("alpha")["updates"]["last_run"])
        started = ran("failed")

        self.assertEqual(
            get_project("alpha")["updates"]["last_run"],
            {
                "outcome": "failed",
                "started_at": started.isoformat(),
                "finished_at": (started + timedelta(minutes=4)).isoformat(),
            },
        )
