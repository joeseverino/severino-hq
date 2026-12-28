"""Where a thing's page draws a problem that is not urgent: under the part it
is about, in that part's card, or in the problems' place above the page;
never loose between the page's cards."""

from django.test import TestCase, tag
from django.urls import reverse

from hq.platform.application.markup_testing import Element, all_elements
from hq.platform.application.notifications import row_value
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.problems import problem_counts
from hq.platform.application.projection import projection_scope
from hq.platform.application.security import cli_principal, web_principal
from hq.platform.core import seeds
from hq.platform.core.example_estate import docker, infra
from hq.platform.core.example_estate.names import MACHINE
from hq.platform.core.example_estate.sweep import amend
from hq.platform.core.example_estate.testing import throwaway_media

# The rule whose finding is about a container its machine started by tag alone.
_ABOUT_A_CONTAINER = "container-image-unpinned"


def _in_card(element: Element) -> Element | None:
    return next((ancestor for ancestor in reversed(element.ancestors) if "card" in ancestor.classes), None)


@tag("walk")
class ProblemRowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("standard") as owner:
            cls.owner = owner
            ((name, image),) = ((name, image) for name, _port, image in docker.CONTAINERS if name == docker.FRONT_DOOR)
            amend(docker.CONTAINER_KIND, change={"image": image}, name=name)
            infra.root_filled()

    def setUp(self):
        self.client.force_login(self.owner)

    def test_a_row_about_a_container_sits_in_the_machines_containers_card(self):
        page = all_elements(self.client.get(reverse("control_plane:machine", kwargs={"name": MACHINE})))

        # A row's address holds its key, which opens with the rule that raised it.
        rows = [element for element in page if _ABOUT_A_CONTAINER in element.attrs.get("data-origin", "")]
        self.assertTrue(rows)
        for row in rows:
            self.assertIsNotNone(_in_card(row))
            section = next(ancestor for ancestor in reversed(row.ancestors) if "aria-labelledby" in ancestor.attrs)
            self.assertEqual(section.attrs["aria-labelledby"], "containers-heading")

    def test_no_row_on_a_things_page_sits_loose_between_its_cards(self):
        with projection_scope():
            pages = sorted(problem_counts(cli_principal()))
        self.assertIn(reverse("control_plane:machine", kwargs={"name": MACHINE}), pages)

        for url in pages:
            with self.subTest(page=url):
                page = all_elements(self.client.get(url))
                cards = [at for at, element in enumerate(page) if "card" in element.classes]
                first = min((at for at in cards if page[at].attrs.get("id") != "problems-here"), default=len(page))
                for at, element in enumerate(page):
                    if "data-notification-row" in element.attrs and _in_card(element) is None:
                        self.assertLess(at, first, f"{element.words[:80]} sits outside a card, below one")

    def test_a_count_of_problems_is_the_list_its_link_opens(self):
        # Each page's count of problems, beside Notifications narrowed to that
        # page, before and after the reader dismisses one of them.
        def counted():
            with projection_scope():
                return problem_counts(web_principal(self.owner))

        def listed(url):
            return self.client.get(reverse("notifications"), {"about": url}).context["view"].waiting[0]

        counts = counted()
        self.assertTrue(counts)
        for url, count in counts.items():
            with self.subTest(page=url):
                self.assertEqual(count, len(listed(url)))
        url, count = next(iter(counts.items()))
        self.client.post(reverse("notifications_dismiss"), form_keyed({"key": row_value(listed(url)[0])}))
        self.assertEqual(len(listed(url)), count - 1)
        self.assertEqual(counted().get(url, 0), count - 1)
