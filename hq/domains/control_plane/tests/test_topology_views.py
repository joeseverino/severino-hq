"""What the map page offers for following a trace, and what it says it holds back."""

from urllib.parse import parse_qsl, urlsplit

from django.test import TestCase
from django.urls import reverse

from hq.platform.application.markup_testing import elements, select, within
from hq.platform.application.tests.host_only import host_only
from hq.platform.application.topology_lenses import TRACE_DIRECTIONS
from hq.platform.core.part_examples.graph import topology_map
from hq.platform.core.testing import declare, operator

LENS = "unobserved-resources"


def asks(link) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(link.attrs["href"]).query))


class MapTests(TestCase):
    def setUp(self):
        operator(self.client)
        declare("internal-name", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})

    def page(self, url="", **params):
        with host_only():
            return self.client.get(url or reverse("control_plane:topology"), params)

    def test_a_traces_links_keep_its_focus_and_its_view(self):
        kept = {"lens": LENS, "focus": "resource:internal-name"}
        page = self.page(**kept, direction="inbound")

        directions, depths = (
            [asks(link) for link in within(page, "aria-label", switch) if link.tag == "a"]
            for switch in ("Direction", "Steps")
        )
        for asked in (*directions, *depths):
            self.assertLessEqual(kept.items(), asked.items())
        self.assertEqual({asked["direction"] for asked in directions}, set(TRACE_DIRECTIONS))
        self.assertEqual({asked["direction"] for asked in depths}, {"inbound"})
        self.assertEqual([asked["depth"] for asked in depths], list("12345"))
        (clear,) = (link for link in elements(page, "a") if link.words == "Clear")
        self.assertEqual(asks(clear), {"lens": LENS})

    def bar(self, page):
        """The view the bar's select has chosen, how many it says are shown,
        how many cards are drawn, and its links to what is held back and out."""

        options = [option for option in within(page, "name", "lens") if option.tag == "option"]
        chosen = next((option for option in options if "selected" in option.attrs), options[0])
        (shown,) = select(page, "data-filter-bar-shown")
        # The page's own status, beside the announcer every page carries.
        (summary,) = (line for line in select(page, "role", "status") if "data-announcer" not in line.attrs)
        links = elements(page, "a")
        return (
            chosen.attrs["value"],
            int(shown.words),
            len(select(page, "data-topology-node")),
            [link.attrs["href"] for link in links if summary in link.ancestors],
            [link.attrs["href"] for link in links if link.words == "Clear filters"],
        )

    def test_the_count_is_of_the_view_chosen_and_the_held_back_link_lands_on_all_of_it(self):
        """The bar never says everything and a part at once."""

        main = self.page()
        total = main.context["topology_total"]
        view, shown, cards, (more,), clear = self.bar(main)
        self.assertEqual((view, shown, clear), ("", cards, []))
        self.assertLess(shown, total)

        view, shown, cards, held, (back,) = self.bar(self.page(more))
        self.assertEqual((view, shown, cards, held), ("everything", total, total, []))
        self.assertEqual(self.bar(self.page(back))[0], "")

        lens = self.page(lens=LENS)
        view, shown, _cards, held, _clear = self.bar(lens)
        self.assertEqual((view, shown, held), (LENS, lens.context["topology_total"], []))

    def test_a_node_kept_as_several_records_says_what_they_agree_on_once(self):
        item = topology_map("machine:example-host-01")["topology_detail"]
        said = [
            [fact.label for fact in each if not fact.said.says_nothing]
            for each in (item["facts"], *(held["facts"] for held in item["records"]))
        ]

        self.assertEqual(said, [["Settings", "Reading"], [], ["Changes", "HQ could not check"]])
