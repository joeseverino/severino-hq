"""The web shell's pages: what search offers, what the dashboard says, and the bar that says where you are."""

from datetime import timedelta
from unittest.mock import call, patch

from django.test import RequestFactory
from django.urls import NoReverseMatch, resolve, reverse
from django.utils import timezone

from hq.domains.content.models import ContentItem
from hq.domains.control_plane.models import DashboardMachine, DashboardRefreshRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.projects.models import Project
from hq.platform.application.cadence_testing import controller_arrived
from hq.platform.application.command_routes import command_url
from hq.platform.application.domains import domain_navigation, page_name
from hq.platform.application.markup_testing import followed, hrefs, select
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.context_processors import nav
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import SignedInTestCase, connection, declare, managing_everything


class SearchPageTests(SignedInTestCase):
    def test_a_query_finds_pages_commands_and_records_by_their_names(self):
        project = Project.objects.create(name="Project record", description="A uniquely indexed result.")
        item = ContentItem.objects.create(title="Project content", notes="A uniquely indexed piece.")
        named = {command_url("project.create"), reverse("projects:list")}

        found = set(hrefs(self.client.get("/search/", {"q": "project"}, HTTP_X_FRAGMENT="results")))

        self.assertLessEqual(named | {project.get_absolute_url(), item.get_absolute_url()}, found)
        self.assertNotIn(command_url("expense.create"), found)

    def test_the_palette_reads_a_few_per_scope_and_no_message(self):
        with (
            patch("hq.platform.core.views.global_search", return_value={"groups": [], "total": 0}) as records,
            patch("hq.domains.contacts.inbox.search") as contacts,
        ):
            self.client.get("/search/", {"q": "certificate"}, HTTP_X_FRAGMENT="results")

        self.assertEqual(records.call_args.kwargs["limit_per_scope"], 3)
        contacts.assert_not_called()

    def test_the_empty_palette_offers_every_page_and_nothing_to_do(self):
        response = self.client.get("/search/", HTTP_X_FRAGMENT="results")

        offered = [option.attrs["href"] for option in select(response, "data-command-center-option")]
        self.assertLessEqual({reverse("projects:list"), reverse("control_plane:connections")}, set(offered))
        self.assertFalse([url for url in offered if url.startswith("/commands/")])


class DashboardWorkflowTests(SignedInTestCase):
    def test_a_refresh_is_one_request_for_each_panel_answered_with_the_strip_that_follows_it(self):
        machine = declare("example-host", "machine", {"name": "example-host"})
        DashboardMachine.objects.create(machine=machine)
        connection(
            "portainer",
            "example-portainer",
            controller_id="example-host",
            endpoint="https://portainer.example.test",
            reaches=["example-host"],
        )

        with (
            patch("hq.platform.application.cadence._ring") as ring,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                "/dashboard/glance/", form_keyed(), headers={"X-Requested-With": "XMLHttpRequest"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("dashboard", followed(response))
        self.assertEqual(
            list(DashboardRefreshRequest.objects.values_list("panel_id", flat=True)), [f"machine-{machine.pk}"]
        )
        self.assertEqual(ring.call_args_list.count(call("glance")), 1)
        # Filed as a read request that calls the panel by its head's name.
        (row,) = AuditLog.objects.filter(object_type="Read request")
        self.assertIn("example-host", f"{row.object_repr} {row.message}")
        self.assertNotIn(f"machine-{machine.pk}", f"{row.object_repr} {row.message}")

    def test_it_says_of_the_controller_and_the_inbox_only_what_is_known(self):
        """A dot green while the controller arrives, the attention color once
        it has gone quiet and neither where it has never run; a card of
        messages only once some were read."""

        def said():
            page = self.client.get("/")
            controller = page.context["controller"]
            return controller.known, controller.silent, "3 unread" in page.content.decode()

        self.assertEqual(said(), (False, False, False))
        controller_arrived()
        rows = [{"id": number, "status": "unread", "database_id": "example"} for number in (7, 6, 5)]
        ProviderInventory.objects.create(kind="cloudflare.contact_submission", records=rows, observed_at=timezone.now())
        self.assertEqual(said(), (True, False, True))
        controller_arrived(ago=timedelta(hours=1))
        self.assertEqual(said(), (True, True, True))

    def test_output_a_project_lacks_is_not_queued(self):
        """A shape of the portfolio, not a decision waiting on anyone.

        Nothing clears "active work with nothing written about it yet" except
        months of work, so as a queue entry it would be permanently the largest and
        permanently unactionable. The count still shows on the projects card.
        """

        Project.objects.create(name="Documentable lab", status=Project.Status.ACTIVE)

        queue = self.client.get(reverse("action_items"))
        self.assertNotIn(f"{reverse('projects:list')}?needs_output=1", hrefs(queue))

    def test_a_search_that_matches_nothing_is_an_empty_table_not_an_error(self):
        """A search matching nothing still carries `_search_rank`.

        The table layer orders by it, and Django resolves an ordering name
        against the model whether or not a row is built, so a bare `.none()`
        would answer 500 on every list page to a misspelt vendor."""

        Project.objects.create(name="Something else entirely")

        for path in ("/projects/", "/expenses/", "/docs/", "/audit/", "/receipts/"):
            with self.subTest(path=path):
                self.assertNotContains(self.client.get(path, {"q": "zzzznomatchhere"}), "Something else entirely")


class NavigationTests(SignedInTestCase):
    """The bar has to say where you are, and only where you are."""

    def entries(self, url):
        request = RequestFactory().get(url)
        request.resolver_match = resolve(url)
        request.user = self.user
        return nav(request)["nav_entries"]

    def test_every_entry_lights_itself_and_its_own_group_and_no_other(self):
        """Checked for every entry the registry declares, so a new one cannot
        claim someone else's section: one outside every namespace would light
        its group on every root page, the dashboard included."""

        managing_everything()
        for entry in domain_navigation():
            try:
                url = reverse(entry.route)
            except NoReverseMatch:
                continue
            with self.subTest(route=entry.route):
                entries = self.entries(url)
                lit = {each["label"] for each in entries if each["kind"] == "group" and each["active"]}
                self.assertEqual(lit, {entry.group} if entry.group else set())
                active = [
                    each["label"] for held in entries for each in held.get("items") or [held] if each.get("active")
                ]
                self.assertEqual(active, [page_name(entry.route)])

    def test_a_page_with_no_entry_lights_the_section_that_holds_it_and_system_is_last(self):
        holder = next(item.group for item in domain_navigation() if item.route == "expenses:list")
        entries = self.entries(reverse("expenses:create"))

        self.assertEqual([each["label"] for each in entries if each["kind"] == "group" and each["active"]], [holder])
        self.assertEqual(entries[-1]["label"], "System")
