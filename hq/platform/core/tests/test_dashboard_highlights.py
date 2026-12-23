"""The dashboard composes each section's contributions without knowing their
domains, and a figure's drawing says what its value does."""

from unittest.mock import Mock, patch

from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

from hq.platform.application.card_items import Counted
from hq.platform.application.dashboard import dashboard_highlights
from hq.platform.application.derivation_testing import uncached
from hq.platform.application.domains import Domain, domain_dashboard_cards
from hq.platform.application.drawings import Dot, Dots, Trend
from hq.platform.application.markup_testing import hrefs, with_class
from hq.platform.application.plugins import DashboardPlace, NavigationItem, PluginIntegration
from hq.platform.application.projection import projection_scope
from hq.platform.application.security import cli_principal
from hq.platform.application.tables import Fact
from hq.platform.application.ui import ChartSeries, DomainOverview, stacked_bar_chart


def contributor(number, *, cards=3, overview=None, **placed):
    return Domain(
        id=f"example.section{number}",
        label=f"Example {number}",
        origin="extension",
        navigation=(NavigationItem(f"Example {number}", "dashboard", "", number),),
        integration=PluginIntegration(
            dashboard=Mock(
                return_value=tuple(
                    {"id": f"example-{number}-{at}", "label": Counted(at, "First", "First"), "url": "/"}
                    for at in range(cards)
                )
            ),
            overview=overview,
            **placed,
        ),
    )


def highlights_of(*domains):
    with (
        patch("hq.platform.application.domains.all_domains", return_value=domains),
        patch("hq.platform.application.dashboard.all_domains", return_value=domains),
        projection_scope(),
        # What composing costs, apart from keeping the answer.
        uncached(),
    ):
        return domain_dashboard_cards(cli_principal()), dashboard_highlights(cli_principal())


class DashboardHighlightTests(TestCase):
    def test_a_section_is_drawn_under_its_own_name_where_it_asks_to_be(self):
        first = contributor(1)
        cards, drawn = highlights_of(first, contributor(2, dashboard_place=DashboardPlace.BOTTOM), contributor(3))

        self.assertEqual([section["label"] for section in drawn["highlights"]], ["Example 1", "Example 3"])
        self.assertEqual([section["label"] for section in drawn["below"]], ["Example 2"])
        self.assertEqual(drawn["highlights"][0]["cards"], cards[:3])
        with self.assertRaises(ImproperlyConfigured):
            highlights_of(first, first)

    def test_a_section_holds_a_card_only_for_three_figures_or_a_chart(self):
        two = DomainOverview("Example", "/example/", (Fact("One", "1"), Fact("Two", "2")))
        charted = DomainOverview(
            "Example",
            "/example/",
            (Fact("One", "1"),),
            charts=(stacked_bar_chart("Example", "", ("One",), (ChartSeries("Example", (1,), 1),), unit="units"),),
        )
        for case, section, held in (
            ("three cards", contributor(1), True),
            ("two cards", contributor(1, cards=2), False),
            ("an overview's two figures", contributor(1, overview=Mock(return_value=two)), False),
            ("an overview's chart", contributor(1, overview=Mock(return_value=charted)), True),
        ):
            with self.subTest(case):
                self.assertEqual(bool(highlights_of(section)[1]["highlights"]), held)
        unread = Mock()
        self.assertEqual(len(highlights_of(contributor(1, cards=1, overview=unread))[1]["compact"]), 1)
        unread.assert_not_called()

    def test_overview_queries_grow_once_per_contributor_not_per_metric(self):
        def overview():
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return DomainOverview("Example", "/", (Fact("Reading", "1"),))

        for count in (1, 8):
            domains = tuple(contributor(i, overview=overview) for i in range(count))
            with CaptureQueriesContext(connection) as queries:
                highlights_of(*domains)
            self.assertEqual(len(queries), count)
            for domain in domains:
                domain.integration.dashboard.assert_called_once()


class FigureDrawingTests(SimpleTestCase):
    """What stands beside a value: dots for a part of a whole, a line for a direction."""

    def test_the_dots_that_need_a_reader_are_the_last_to_go(self):
        # Of a whole, the filled lead, and one nothing read is last, neither filled nor hollow.
        whole = Dots((Dot(filled=None), Dot(filled=False), Dot(filled=True, url="/example/", tip="alpha")))
        self.assertEqual([dot.filled for dot in whole.shown], [True, False, None])
        # Two rows hold a run, so where they cannot hold all, a row of one
        # keeps the hollow and the unread, and the filled needs a row of two.
        fact = Fact("Machines", "1", url="/machines/", drawing=whole)
        drawn = Template("{% facts items=items %}").render(Context({"items": (fact,)}))
        self.assertEqual([dot.attrs["data-need"] for dot in with_class(drawn, "figure-dot")], ["2", "1", "1"])
        self.assertEqual(hrefs(drawn), ["/machines/", "/example/"])
        self.assertEqual([need for _dot, need in Dots(whole.dots[:2] * 3, ordered=True).drawn], [3, 3, 2, 2, 1, 1])
        # Of a history, every run, in its order.
        history = Dots(tuple(Dot(filled=index % 2 == 0, tip=f"run {index}") for index in range(9)), ordered=True)
        self.assertEqual([dot.tip for dot in history.shown], [f"run {index}" for index in range(9)])

    def test_a_trend_runs_from_the_oldest_reading_to_the_newest(self):
        for values, points in (
            # Rising, since SVG's y grows downward; flat, mid box; one or none, no line.
            ((1.0, 2.0, 3.0), [(0.0, 0), (50.0, 1), (100.0, 2)]),
            ((2.0, 2.0), [(0.0, 0), (100.0, 0)]),
            ((4.0,), []),
            ((), []),
        ):
            with self.subTest(values=values):
                drawn = [tuple(map(float, point.split(","))) for point in Trend(values).points.split()]
                heights = sorted({height for _x, height in drawn}, reverse=True)
                self.assertEqual([(x, heights.index(height)) for x, height in drawn], points)
                self.assertTrue(all(0 <= height <= Trend.HEIGHT for height in heights))
        # A reading without words names its number, and the strips meet in the middle.
        marks = [(mark["tip"], mark["left"], mark["width"]) for mark in Trend((4.0, 5.5)).marks]
        self.assertEqual(marks, [("4", "0.0", "50.0"), ("5.5", "50.0", "50.0")])

    def test_what_a_drawing_cannot_say_is_refused(self):
        for made in (
            lambda: Dots.of(6, 5),
            lambda: Dots.of(-1, 5),
            lambda: Trend((1.0, 3.0), ("Sep 1 · $1",)),
        ):
            with self.subTest(made), self.assertRaises(ValueError):
                made()
