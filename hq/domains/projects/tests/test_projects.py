"""A project and what it is tied to: the section of HQ built from its repository,
where it runs, and the repositories that become one."""

from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.bridge_actions import CONTROLLER
from hq.domains.control_plane.observations.github import RepositoryRecord
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.projects import services as projects
from hq.domains.projects.models import Project
from hq.platform.application.entity_links import EntityLink
from hq.platform.application.github_estate import Repository
from hq.platform.application.markup_testing import hrefs, links, select
from hq.platform.application.plugin_testing import ComposedPluginTestCase, sibling
from hq.platform.application.plugins import NavigationItem
from hq.platform.application.projection import projection_scope
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_errors import RecordConflict
from hq.platform.application.security import CONTROLLER_INTERFACE, cli_principal, internal_principal
from hq.platform.application.tests.test_github_estate import store
from hq.platform.application.tests.test_relationships import estate
from hq.platform.application.where_it_runs import named_links, where_it_runs
from hq.platform.core.bindings import operation_context
from hq.platform.core.testing import connection, declare, operator
from hq_sdk.pages import built_from


class ProjectSectionTests(ComposedPluginTestCase, TestCase):
    """An extension names the repository it is built from, and so does a project."""

    siblings = (
        sibling(
            identifier="example.alpha",
            name="Alpha",
            navigation=(NavigationItem("projects:list"),),
        ),
    )

    def test_a_project_and_the_section_built_from_its_repository_lead_to_each_other(self):
        operator(self.client)
        Project.objects.create(
            name="Example Tool", slug="example-tool", repository_url="https://github.com/example/tool"
        )
        self.assertIsNone(built_from("example.alpha"))
        self.assertIsNone(built_from("example.missing"))
        # A repository is itself whatever the case or the ending its address is written with.
        built = Project.objects.create(
            name="Example Alpha", slug="example-alpha", repository_url="https://github.com/Example/example-alpha.git"
        )

        link = built_from("example.alpha")

        self.assertEqual((link.label, link.url), ("Example Alpha", built.get_absolute_url()))
        section = ("Alpha in HQ", reverse("projects:list"))
        for slug, tied in (("example-alpha", True), ("example-tool", False)):
            with self.subTest(slug=slug):
                page = self.client.get(reverse("projects:detail", args=[slug]))
                self.assertEqual(section in links(page), tied)


class WhereItRunsTests(TestCase):
    def test_a_project_names_the_service_and_machine_that_answer_at_its_address(self):
        operator(self.client)
        estate(1)
        project = Project.objects.create(name="Example Tool", slug="example-tool", public_url="https://s0.example.com/")
        with projection_scope():
            runs = where_it_runs(project.public_url)

        page = self.client.get(project.get_absolute_url())

        # Each is said once on the whole page.
        for said in (runs.service.url, runs.machine.url, "https://s0.example.com/"):
            self.assertEqual(hrefs(page).count(said), 1, said)

        project.public_url = "https://elsewhere.example.org/"
        project.save()
        head = self.client.get(project.get_absolute_url()).context["page_facts"]
        self.assertEqual(hrefs(head), ["https://elsewhere.example.org/"])

    def test_a_machine_and_a_document_a_note_names_are_links(self):
        declare("example-box", "machine", {"name": "example-box"})
        DocumentationRecord.objects.create(doc_id="deploy-the-example", title="Deploy the example")
        DocumentationRecord.objects.create(doc_id="restart", title="Restart")
        note = "Runs on example-box. See deploy the example, then restart."

        with projection_scope():
            parts = named_links(note)
            self.assertEqual(named_links(Quoted(note)), (note,))

        self.assertEqual(
            [(part.label, part.kind) if isinstance(part, EntityLink) else part for part in parts],
            ["Runs on ", ("example-box", "machine"), ". See ", ("deploy the example", "document"), ", then restart."],
        )


class RepositoryReadTests(TestCase):
    def test_only_a_repository_the_app_reads_has_a_last_push_and_a_refresh_of_its_connection(self):
        operator(self.client)
        connection("github_app", "github")
        store(pushed_at="2030-01-04T00:00:00+00:00")
        for name, pushed, reads in (("alpha", "2030-01-04T00:00:00+00:00", {"github"}), ("other", None, set())):
            Project.objects.create(name=name, slug=name, repository_url=f"https://github.com/example/{name}")
            with self.subTest(name):
                self.assertEqual(projects.PROJECTS.detail.reader(name)["last_push_at"], pushed)
                page = self.client.get(reverse("projects:detail", args=[name]))
                asked = [parse_qs(urlsplit(each.attrs["formaction"]).query) for each in select(page, "formaction")]
                self.assertEqual({ref for sent in asked for ref in sent.get("connection_ref", ())}, reads)


class ArchivedRepositoryTests(TestCase):
    """A project follows its repository in and out of the archive, until someone chooses its status."""

    def swept(self, *, archived: bool) -> str:
        store(archived=archived)
        with operation_context(interface=CONTROLLER_INTERFACE, actor=CONTROLLER, operation="bridge.sweep"):
            projects.sync_repositories(principal=internal_principal(CONTROLLER))
        return Project.objects.get().status

    def test_a_project_is_archived_and_active_again_as_its_repository_is(self):
        Project.objects.create(name="Alpha", slug="alpha", repository_url="https://github.com/example/alpha")
        self.assertEqual(
            [self.swept(archived=each) for each in (True, False, True)], ["archived", "active", "archived"]
        )

    def test_a_status_someone_chose_stays(self):
        made = Project.objects.create(
            name="Alpha", slug="alpha", repository_url="https://github.com/example/alpha", status="archived"
        )
        self.assertEqual(self.swept(archived=False), "archived", "it was made archived")
        for chosen, archived in (("active", True), ("archived", False), ("paused", True)):
            with self.subTest(chosen):
                made.refresh_from_db()
                made.status = chosen
                made.save()
                self.assertEqual(self.swept(archived=archived), chosen)


class RenamedRepositoryTests(TestCase):
    def read(self, **numbers: int) -> dict[str, str]:
        """The projects by slug, each with its URL's name, once HQ read each
        of ``numbers``, a repository of example's by GitHub's number for it."""

        found = {
            f"example/{name}": Repository(
                f"example/{name}", RepositoryRecord(connection_ref="", repository=f"example/{name}", id=number), None
            )
            for name, number in numbers.items()
        }
        with mock.patch.object(projects, "repositories", return_value=found):
            projects.sync_repositories(principal=internal_principal(CONTROLLER))
        return {
            slug: url.removeprefix("https://github.com/example/")
            for slug, url in Project.objects.values_list("slug", "repository_url")
        }

    def test_a_name_another_repository_took_is_a_project_of_its_own(self):
        self.read(alpha=1, beta=2)
        self.assertEqual(self.read(alpha=2, beta=1), {"alpha": "beta", "beta": "alpha"})
        self.assertEqual(self.read(alpha=3, beta=1, gamma=2), {"alpha": "beta", "beta": "gamma", "alpha-2": "alpha"})

    def test_an_address_someone_changed_stays_as_they_set_it(self):
        self.read(alpha=1)
        project = Project.objects.get()
        project.repository_url = "https://github.com/example/unread"
        project.save()
        self.assertEqual(self.read(alpha=1), {"alpha": "unread", "alpha-2": "alpha"})


class RefusedRepositoryTests(TestCase):
    def test_a_repository_that_cannot_be_a_project_is_logged_and_the_rest_are_taken_on(self):
        found = {
            name: Repository(name, RepositoryRecord(connection_ref="", repository=name), None)
            for name in ("example/refused", "example/taken")
        }
        save_project = projects.save_project

        def refusing(command, **kwargs):
            if command.repository_url.endswith("/example/refused"):
                raise RecordConflict("A project already holds that slug.")
            return save_project(command, **kwargs)

        with (
            mock.patch.object(projects, "repositories", return_value=found),
            mock.patch.object(projects, "save_project", refusing),
            self.assertLogs("severino.projects", "WARNING") as logged,
        ):
            result = projects.sync_repositories(principal=cli_principal())

        self.assertEqual(result["created"], ["taken"])
        (said,) = logged.output
        self.assertIn("example/refused", said)
        self.assertIn("A project already holds that slug.", said)
