"""A declared container's record page, whether or not the reading has it running."""

from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape

from hq.platform.application.containers.running import EXAMPLES
from hq.platform.application.decisions import decision
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import declare, operator

ON_BOX = {"host": "example-box", "host_address": "192.0.2.10", "connection_ref": "example-portainer"}


def running(name: str) -> dict:
    return {
        **ON_BOX, "name": name, "stack": name, "image": "example/web:1.0.0", "state": "running",
        "status": "Up 2 days (healthy)", "ports": [], "network_mode": "bridge", "portainer_managed": False, "id": "",
    }  # fmt: skip


class ContainerRecordPageTests(TestCase):
    def setUp(self):
        operator(self.client)
        declare("example-box", "machine", {"name": "example-box", "addresses": ["192.0.2.10"]})
        for name in ("web", "gone"):
            declare(
                f"example-box-{name}",
                "portainer.container",
                {"host": "example-box", "name": name, "connection_ref": "example-portainer"},
            )
        # The sweep reads the machine and finds only one of the two declared,
        # meeting every check but running as root.
        store("portainer.container", running("web"))
        store("portainer.runtime", {**ON_BOX, **EXAMPLES.kept, "container": "web", "user": "root"})

    def open(self, name: str):
        return self.client.get(reverse("control_plane:detail", args=[f"example-box-{name}"]))

    def test_a_container_the_reading_lacks_still_has_its_page(self):
        response = self.open("gone")

        self.assertEqual(response.status_code, 200)
        # Nothing runs, so the page has no running band and keeps the record's status beside it.
        self.assertIsNone(response.context["container"]["standing"])
        self.assertEqual(response.context["page_aside"], "control_plane/_record_status.html")

    def test_a_running_container_is_summarized_by_what_it_runs(self):
        response = self.open("web")

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context["container"]["standing"])

    def test_a_check_it_fails_offers_to_mark_it_intended_on_its_page(self):
        response = self.open("web")

        presses = [
            step["link"]
            for row in response.context["container"]["problems"]["runtime"]
            for step in row["steps"]
            if step["kind"] == "press"
        ]
        self.assertIn("Mark as intended", [press["label"] for press in presses])
        marked = next(press for press in presses if press["label"] == "Mark as intended")
        self.assertIn("by_design", marked["url"])
        # The press is its button alone, never said again as words beneath it.
        rows = [decision(row) for row in response.context["container"]["problems"]["runtime"]]
        self.assertNotIn("Mark as intended", [row["advice"] for row in rows])

    def test_a_serious_check_above_the_page_keeps_one_press_and_repeats_no_other_or_a_list(self):
        store("portainer.runtime", {**ON_BOX, **EXAMPLES.kept, "container": "web", "privileged": True})
        response = self.open("web")
        problems = response.context["container"]["problems"]

        # Its card offers every press it has, and above the page it keeps its first.
        (above,) = problems["page"]
        (kept,) = [step["link"]["url"] for step in above["steps"] if step["kind"] == "press"]
        page = response.content.decode()
        for row in problems["runtime"]:
            for step in row["steps"]:
                if step["kind"] == "press":
                    url = step["link"]["url"]
                    self.assertEqual(page.count(escape(url)), 2 if url == kept else 1, step["link"]["label"])
        # On its own page, nothing leads back to the list of every container.
        self.assertNotContains(response, "Open containers")
        # A page of another kind that names no one record is still offered
        # from it, beside its press as a link below.
        errors = reverse("errors:list")
        led = decision({**above, "action": "Open errors", "url": errors, "lists_its_kind": False}, here=True)
        self.assertIn(errors, [link.url for link in led["links"]])

    def test_a_row_failing_several_checks_leads_to_its_page_where_each_offers_its_own(self):
        runtime = {**ON_BOX, **EXAMPLES.kept, "container": "web", "privileged": True, "pid_mode": "host"}
        store("portainer.runtime", runtime)
        response = self.open("web")
        problems = response.context["container"]["problems"]
        page = reverse("control_plane:detail", args=["example-box-web"])

        marks = [
            step["link"]["url"]
            for row in problems["runtime"]
            for step in row["steps"]
            if step["kind"] == "press" and step["link"]["label"] == "Mark as intended"
        ]
        self.assertEqual(len(set(marks)), 2)
        # Above the page, nothing leads back to the page it stands on.
        (above,) = problems["page"]
        self.assertNotIn(page, [step["link"]["url"] for step in above["steps"] if step["kind"] == "press"])
