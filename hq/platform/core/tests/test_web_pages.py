"""The web shell's pages: what search offers, what the dashboard says, and the bar that says where you are."""

from datetime import timedelta
from unittest.mock import call, patch

from django.test import RequestFactory
from django.urls import NoReverseMatch, resolve, reverse
from django.utils import timezone

from hq.domains.content.models import ContentItem
from hq.domains.control_plane.models import DashboardMachine
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.projects.models import Project
from hq.platform.application.cadence_testing import controller_arrived
from hq.platform.application.capabilities import command_spec
from hq.platform.application.command_routes import command_url
from hq.platform.application.dashboard import operating_snapshot
from hq.platform.application.domains import domain_navigation, page_name
from hq.platform.application.entity_links import entity_link
from hq.platform.application.inventory_testing import asked_kinds
from hq.platform.application.markup_testing import followed, hrefs, select, within
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.resources import list_resource
from hq.platform.application.security import cli_principal
from hq.platform.core.context_processors import nav
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import READER, SignedInTestCase, connection, declare, managing_everything


class SearchPageTests(SignedInTestCase):
    def test_a_query_finds_pages_commands_and_records_by_their_names(self):
        project = Project.objects.create(name="Project record", description="A uniquely indexed result.")
        item = ContentItem.objects.create(title="Project content", notes="A uniquely indexed piece.")
        named = {command_url("project.create"), reverse("projects:list")}

        found = set(hrefs(self.client.get("/search/", {"q": "project"}, HTTP_X_FRAGMENT="results")))

        self.assertLessEqual(named | {project.get_absolute_url(), item.get_absolute_url()}, found)
        self.assertNotIn(command_url("expense.create"), found)

    def test_a_thing_searched_by_its_name_leads_the_box_and_the_page_alike(self):
        managing_everything()
        declare("example-host", "machine", {"name": "example-host"})
        named = Project.objects.create(name="Example ledger")
        for each in range(12):
            Project.objects.create(
                name=f"Example ledger {each}", description="Example ledger. Example host. Controller."
            )
        connection("adguard", "example-dns", reachable=False)

        for query, url in (
            ("controller", reverse("control_plane:controller")),
            ("Example ledger", named.get_absolute_url()),
            ("example-host", reverse("control_plane:machine", args=["example-host"])),
            (command_spec("project.create").title, command_url("project.create")),
            ("unreachable", entity_link("connection", "example-dns").url),
        ):
            with self.subTest(query):
                box = self.client.get("/search/", {"q": query}, HTTP_X_FRAGMENT="results")
                page = self.client.get("/search/", {"q": query})
                offered = [option.attrs["href"] for option in select(box, "data-command-center-option")]
                listed = [each.attrs["href"] for each in within(page, "class", "section") if each.tag == "a"]

                self.assertEqual((offered[0], listed[0]), (url, url))
                self.assertEqual(
                    [each for each in dict.fromkeys(listed) if each in offered], list(dict.fromkeys(offered))
                )
        for query, name in (("Example ledger", named.slug), ("example-host", "example-host")):
            with self.subTest(resource=query):
                self.assertEqual(list_resource("search", {"query": query}, principal=READER)["items"][0]["name"], name)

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
        self.assertEqual(asked_kinds(), ["machine.telemetry"])
        self.assertEqual(ring.call_args_list.count(call("glance")), 1)
        # Filed as a read request that calls the panel by its head's name.
        (row,) = AuditLog.objects.filter(object_type="Read request")
        self.assertIn("example-host", f"{row.object_repr} {row.message}")
        self.assertNotIn(f"machine-{machine.pk}", f"{row.object_repr} {row.message}")

    def test_it_says_of_the_controller_and_the_inbox_only_what_is_known(self):
        """Whether the controller is set up, arrives or has gone quiet, and a
        count of unread messages only once some were read."""

        def said():
            page = self.client.get("/")
            links = {link.text.strip().lower() for link in select(page, "href", reverse("control_plane:controller"))}
            return links & {"not set up", "online", "silent"}, "3 unread" in page.content.decode()

        self.assertEqual(said(), ({"not set up"}, False))
        controller_arrived()
        rows = [{"id": number, "status": "unread", "database_id": "example"} for number in (7, 6, 5)]
        ProviderInventory.objects.create(kind="cloudflare.contact_submission", records=rows, observed_at=timezone.now())
        self.assertEqual(said(), ({"online"}, True))
        waiting = operating_snapshot(principal=cli_principal())["notifications"]
        self.assertEqual([item["count"] for item in waiting if item["source_id"] == "hq.contacts"], [3])
        controller_arrived(ago=timedelta(hours=1))
        self.assertEqual(said(), ({"silent"}, True))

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
