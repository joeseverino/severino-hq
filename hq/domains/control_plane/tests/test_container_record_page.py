"""A declared container's record page, whether or not the reading has it running."""

from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape

from hq.platform.application.containers.running import EXAMPLES
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import declare, operator

ON_BOX = {"host": "example-box", "host_address": "192.0.2.10", "connection_ref": "example-portainer"}
MARK = "Mark as intended"


def pressed(row: dict) -> list[dict]:
    return [step["link"] for step in row["steps"] if step["kind"] == "press"]


class ContainerRecordPageTests(TestCase):
    def setUp(self):
        operator(self.client)
        declare("example-box", "machine", {"name": "example-box", "addresses": ["192.0.2.10"]})
        for name in ("web", "gone"):
            spec = {"host": "example-box", "name": name, "connection_ref": "example-portainer"}
            declare(f"example-box-{name}", "portainer.container", spec)
        # The sweep reads the machine and finds only one of the two declared.
        store(
            "portainer.container",
            {**ON_BOX, "name": "web", "stack": "web", "image": "example/web:1.0.0", "state": "running", "ports": []},
        )

    def open(self, name: str = "web", **runtime):
        store("portainer.runtime", {**ON_BOX, **EXAMPLES.kept, "container": "web", **runtime})
        self.url = reverse("control_plane:detail", args=[f"example-box-{name}"])
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response

    def test_a_container_the_reading_lacks_still_has_its_page(self):
        gone, web = self.open("gone").context, self.open("web").context

        # Nothing runs, so the page keeps the record's own status.
        self.assertIsNone(gone["view"].container.standing)
        self.assertTrue(gone["page_status"])
        self.assertIsNotNone(web["view"].container.standing)

    def test_each_check_it_fails_is_marked_intended_from_its_own_row_and_each_press_stands_once(self):
        page = self.open(privileged=True, pid_mode="host")
        problems = page.context["view"].container.problems

        marks = [press["url"] for row in problems["runtime"] for press in pressed(row) if press["label"] == MARK]
        self.assertEqual(len(set(marks)), 2)
        self.assertTrue(all("by_design" in url for url in marks))
        # Above the page stands one row for them all, leading nowhere it already is.
        (above,) = problems["page"]
        led = [press["url"] for press in pressed(above)]
        self.assertNotIn(self.url, led)
        drawn = page.content.decode()
        for row in problems["runtime"]:
            for press in pressed(row):
                with self.subTest(press["label"], url=press["url"]):
                    self.assertEqual(drawn.count(escape(press["url"])), 1 + (press["url"] in led))
