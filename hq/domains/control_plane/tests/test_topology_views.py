"""What the map page offers for following a trace, and for leaving one."""

from urllib.parse import parse_qs, urlsplit

from django.test import TestCase
from django.urls import reverse

from hq.platform.application.markup_testing import elements, select, within
from hq.platform.application.tests.host_only import host_only
from hq.platform.application.topology_lenses import TRACE_DIRECTIONS
from hq.platform.core.testing import declare, operator


def asks(url: str) -> dict[str, str]:
    """What a link's query asks for, one value per name."""

    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}


class TraceLinkTests(TestCase):
    def setUp(self):
        operator(self.client)
        declare("internal-name", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})

    def page(self, **params):
        with host_only():
            return self.client.get(reverse("control_plane:topology"), params)

    def test_a_trace_s_links_keep_its_focus_and_its_view(self):
        context = self.page(lens="unobserved-resources", focus="resource:internal-name", direction="inbound").context

        self.assertEqual(context["topology_trace_focus"].identity, "internal-name")
        self.assertEqual(context["topology_trace_label"], "Dependents")
        directions = [asks(link["url"]) for link in context["trace_direction_links"]]
        depths = [asks(link["url"]) for link in context["trace_depth_links"]]
        for asked in (*directions, *depths):
            self.assertEqual((asked["focus"], asked["lens"]), ("resource:internal-name", "unobserved-resources"))
        self.assertEqual({asked["direction"] for asked in directions}, set(TRACE_DIRECTIONS))
        self.assertEqual({asked["direction"] for asked in depths}, {"inbound"})
        self.assertEqual(
            [asked["depth"] for asked in depths], [str(link["depth"]) for link in context["trace_depth_links"]]
        )
        self.assertEqual(asks(context["trace_reset_url"]), {"lens": "unobserved-resources"})

    def test_the_whole_map_asked_for_offers_no_trace_and_resets_to_itself(self):
        context = self.page(lens="everything").context

        self.assertEqual(context["topology_view"], "everything")
        self.assertIsNone(context["topology_trace"])
        self.assertIsNone(context["topology_trace_focus"])
        self.assertEqual(context["topology_trace_label"], "")
        self.assertIsNone(context["topology_links"])
        for unasked in ("trace_direction_links", "trace_depth_links"):
            self.assertEqual(context[unasked], ())
        self.assertEqual(asks(context["trace_reset_url"]), {"lens": "everything"})


class MapBarTests(TestCase):
    """The map's view and its count never say everything and a part at once:
    the view chosen is the one the count describes, and the one link to what
    is held back lands on the view that holds nothing back."""

    def setUp(self):
        operator(self.client)
        declare("internal-name", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})

    def bar(self, url=None, **params):
        """The view the bar's select has chosen, the number it says is shown
        out of how many, its link to what is held back, and its Clear."""

        with host_only():
            response = self.client.get(url or reverse("control_plane:topology"), params)
        options = [option for option in within(response, "name", "lens") if option.tag == "option"]
        chosen = next((option for option in options if "selected" in option.attrs), options[0])
        (shown,) = select(response, "data-filter-bar-shown")
        # The page's own status, beside the announcer every page carries.
        (summary,) = [line for line in select(response, "role", "status") if "data-announcer" not in line.attrs]
        held = [link.attrs["href"] for link in elements(response, "a") if summary in link.ancestors]
        clear = [link.attrs["href"] for link in elements(response, "a") if link.words == "Clear filters"]
        cards = len(select(response, "data-topology-node"))
        return {
            "view": chosen.attrs["value"],
            "shown": int(shown.words),
            "total": response.context["topology_total"],
            "cards": cards,
            "held": held,
            "clear": clear,
        }

    def test_the_main_lanes_name_what_they_hold_back_and_link_to_everything(self):
        main = self.bar()

        self.assertEqual(main["view"], "")
        self.assertEqual(main["shown"], main["cards"])
        self.assertLess(main["shown"], main["total"])
        self.assertEqual(main["clear"], [])
        (more,) = main["held"]
        everything = self.bar(more)
        self.assertEqual(everything["view"], "everything")
        self.assertEqual((everything["shown"], everything["cards"]), (main["total"], main["total"]))
        self.assertEqual(everything["held"], [])
        (back,) = everything["clear"]
        self.assertEqual(self.bar(back)["view"], "")

    def test_a_lens_holds_nothing_back(self):
        lens = self.bar(lens="unobserved-resources")

        self.assertEqual(lens["view"], "unobserved-resources")
        self.assertEqual(lens["shown"], lens["total"])
        self.assertEqual(lens["held"], [])


class RecordStandingTests(TestCase):
    """A node kept as several records says what they agree on once, for the
    node, and under each record only what that record says apart."""

    def test_agreed_facts_are_said_once_and_the_rest_under_their_record(self):
        from hq.platform.core.part_examples.graph import topology_map

        item = topology_map("machine:example-host-01")["topology_detail"]
        declared, device = (held["standing"] for held in item["records"])

        self.assertEqual(item["standing"].applied, "Applied and checked")
        self.assertEqual((item["standing"].read_only, item["standing"].unchecked), (False, ()))
        self.assertEqual((declared.applied, declared.read_only, declared.unchecked), (None, False, ()))
        self.assertEqual((device.applied, device.read_only, device.unchecked), (None, True, ("hostname",)))
