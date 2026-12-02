import json
import math
from datetime import date, timedelta
from decimal import Decimal

from django.db import connection
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.platform.application.derivation_testing import uncached
from hq.platform.application.markup_testing import all_elements, elements, links, select, text, with_class
from hq.platform.application.security import cli_principal
from hq.platform.application.tests.host_only import host_only
from hq.platform.core.bindings import operation_context
from hq.platform.core.testing import declare

from ..cadence_chart import Cadence, CadenceMatrix, CadenceRow, CadenceWeek
from ..card_items import Timeline, TimelineItem
from ..chart_numbers import fitted_range
from ..dashboard import operating_snapshot
from ..money import money
from ..projection import projection_scope, read_once
from ..resource_context import get_managed_resource
from ..ui import (
    PLOT_HEIGHT,
    PLOT_LEFT,
    PLOT_WIDTH,
    ActivityCalendar,
    CalendarDay,
    ChartSeries,
    PageNavigation,
    PageSection,
    PlannedDay,
    WeekPlan,
    line_chart,
    stacked_bar_chart,
)


class UiProjectionTests(TestCase):
    def test_page_navigation_is_a_stable_accessible_fragment_map(self):
        navigation = PageNavigation(
            (
                PageSection("overview", "Overview"),
                PageSection("recent-work", "Recent work"),
            )
        )

        rendered = render_to_string("partials/_page_navigation.html", {"navigation": navigation})

        self.assertIn('aria-label="On this page"', rendered)
        self.assertIn('href="#recent-work"', rendered)

    def test_page_navigation_rejects_ambiguous_or_unsafe_destinations(self):
        with self.assertRaisesMessage(ValueError, "only lowercase"):
            PageSection("Recent work", "Recent work")
        with self.assertRaisesMessage(ValueError, "must be unique"):
            PageNavigation((PageSection("overview", "Overview"), PageSection("overview", "Again")))

    def test_timeline_requires_chronological_items_and_renders_links(self):
        item = TimelineItem(
            date(2026, 11, 1),
            "Enrollment opens",
            "Available on this date",
            "/tasks/enroll/",
            "good",
            "opens",
        )
        timeline = Timeline("Next", "The planning horizon.", (item,))

        rendered = render_to_string("partials/_timeline.html", {"timeline": timeline})

        self.assertIn('datetime="2026-11-01"', rendered)
        self.assertIn('href="/tasks/enroll/"', rendered)

    def test_an_empty_timeline_draws_nothing(self):
        rendered = render_to_string("partials/_timeline.html", {"timeline": Timeline("Next", "", ())})

        self.assertEqual(rendered.strip(), "")

    def test_timeline_rejects_unsorted_events(self):
        with self.assertRaisesMessage(ValueError, "chronologically"):
            Timeline(
                "Next",
                "",
                (
                    TimelineItem(date(2027, 1, 1), "Later"),
                    TimelineItem(date(2026, 1, 1), "Sooner"),
                ),
            )

    def test_stacked_chart_projects_aligned_series_once(self):
        chart = stacked_bar_chart(
            "Training",
            "Weekly minutes",
            ("Aug 3", "Aug 10"),
            (
                ChartSeries("Run", (30.0, 45.0), 1),
                ChartSeries("Strength", (60.0, 30.0), 2),
            ),
            unit="minutes",
        )

        self.assertFalse(chart.empty)
        self.assertEqual(chart.rows[1].values, (45.0, 30.0))
        self.assertEqual(len(chart.bars), 4)
        rendered = render_to_string("partials/_chart.html", {"chart": chart})
        self.assertIn("Training", rendered)
        self.assertIn("View chart data", rendered)
        # The tooltip names its period as well as its series: hovering a bar
        # without being told which week it is answers half a question.
        self.assertIn("Aug 10\xa0· Run: 45 minutes", [mark.attrs["data-tip"] for mark in select(rendered, "data-tip")])
        # No SVG <title>: that is the browser's own tooltip, which waits a
        # second or two and would double up with the host's.
        self.assertEqual(elements(rendered, "title"), [])

    def test_stacked_chart_rejects_misaligned_series(self):
        with self.assertRaises(ValueError):
            stacked_bar_chart(
                "Training",
                "Weekly minutes",
                ("Aug 3",),
                (ChartSeries("Run", (30.0, 45.0), 1),),
                unit="minutes",
            )

    def test_stacked_chart_rejects_a_slot_outside_the_palette(self):
        with self.assertRaises(ValueError):
            stacked_bar_chart("Training", "", ("Aug 3",), (ChartSeries("Run", (30.0,), 6),), unit="minutes")

    def test_stacked_chart_rejects_values_that_cannot_stack(self):
        for value in (-1.0, math.inf, math.nan):
            with self.subTest(value=value), self.assertRaises(ValueError):
                stacked_bar_chart("Training", "", ("Aug 3",), (ChartSeries("Run", (value,), 1),), unit="minutes")

    def test_a_stacked_chart_of_zeros_is_empty_and_draws_flat_bars(self):
        chart = stacked_bar_chart("Training", "", ("Aug 3", "Aug 10"), (ChartSeries("Run", (0.0, 0.0), 1),), unit="m")
        self.assertTrue(chart.empty)
        self.assertEqual({bar.height for bar in chart.bars}, {0.0})

    def test_a_known_maximum_fixes_the_axis_top(self):
        chart = stacked_bar_chart("Share", "", ("Aug 3",), (ChartSeries("Done", (40.0,), 1),), unit="%", maximum=100.0)
        self.assertAlmostEqual(chart.bars[0].height, PLOT_HEIGHT * 0.4)


class LineChartTests(TestCase):
    """A measure over time, on an axis fitted to the measure."""

    SERIES = (
        (
            "Resting heart rate",
            (
                (date(2026, 1, 1), 52.0),
                (date(2026, 1, 15), 54.0),
                (date(2026, 2, 1), 51.0),
            ),
            1,
        ),
    )

    def test_the_axis_is_fitted_to_the_data_not_to_zero(self):
        # A zero-based axis draws 51, 52 and 54 as three identical heights and
        # the chart then says nothing happened. That is the whole reason this
        # primitive exists beside the bar chart.
        axis = fitted_range([52.0, 54.0, 51.0], None, None)
        self.assertGreater(axis.low, 45.0)
        self.assertLess(axis.low, 51.0)

    def test_dates_are_placed_by_the_calendar_not_by_index(self):
        chart = line_chart("Resting", "", self.SERIES, unit="bpm")
        points = chart.series[0].points
        first, middle, last = (p.x for p in points)
        # Jan 1 → Jan 15 is a fortnight and Jan 15 → Feb 1 is longer, so the
        # second gap has to be the wider one. Plotted against index they would
        # be equal, which would restate the calendar.
        self.assertLess(middle - first, last - middle)

    def test_ticks_count_in_round_steps_and_say_the_unit(self):
        # Pace across a run, steps across a month, a balance and a share: each
        # axis counts in a round step, every tick a distinct figure with its
        # unit's sign, and the axis says its unit's words once.
        for values, unit, sign, words in (
            ((10.6, 11.2, 11.8), "min/mi", "", "min/mi"),
            ((2000.0, 18000.0), "steps", "", "steps"),
            ((42100.0, 44800.0, 47300.0), "$", "$", ""),
            ((30.0, 80.0), "% of time", "%", "of time"),
        ):
            with self.subTest(unit=unit):
                points = tuple((date(2026, 1, 1) + timedelta(days=at), value) for at, value in enumerate(values))
                chart = line_chart("Example", "", (("Example", points, 1),), unit=unit)
                labels = [tick.label for tick in chart.ticks]
                axis = fitted_range(list(values), None, None)
                self.assertIn(axis.step / 10 ** math.floor(math.log10(axis.step)), (1, 2, 5))
                self.assertTrue(all(value / axis.step == round(value / axis.step) for value in axis.values))
                self.assertEqual(len(set(labels)), len(labels))
                self.assertTrue(all(sign in label for label in labels), labels)
                self.assertEqual(chart.axis_unit, words)

    def test_each_day_is_stamped_once(self):
        # Readings timed within one day still stamp the axis with that day alone.
        from datetime import UTC, datetime

        points = ((datetime(2026, 10, 21, 8, tzinfo=UTC), 52.0), (datetime(2026, 10, 21, 20, tzinfo=UTC), 54.0))
        labels = [item.label for item in line_chart("Example", "", (("Example", points, 1),), unit="bpm").categories]
        self.assertEqual(len(set(labels)), len(labels))

    def test_the_axis_does_not_pad_below_a_natural_floor(self):
        # Walking asymmetry is a share of steps. Padding 0.1 down by 8% of the
        # range draws an axis reaching below zero, which is a region no reading
        # can occupy.
        self.assertEqual(fitted_range([0.1, 1.4, 3.0], None, None).low, 0.0)

    def test_a_series_that_does_go_negative_still_gets_its_room(self):
        self.assertLess(fitted_range([-4.0, 6.0], None, None).low, -4.0)

    def test_a_flat_series_is_still_drawn_inside_the_plot(self):
        chart = line_chart(
            "Flat",
            "",
            (("Steady", ((date(2026, 1, 1), 7.0), (date(2026, 1, 2), 7.0)), 1),),
            unit="h",
        )
        self.assertFalse(chart.empty)
        for point in chart.series[0].points:
            self.assertGreater(point.y, 12.0)
            self.assertLess(point.y, 214.0)

    def test_one_reading_is_not_a_chart(self):
        chart = line_chart("Lonely", "", (("Only", ((date(2026, 1, 1), 7.0),), 1),), unit="h")
        self.assertTrue(chart.empty)

    def test_a_mark_lands_on_its_own_date(self):
        chart = line_chart(
            "Resting",
            "",
            self.SERIES,
            unit="bpm",
            marks=((date(2026, 1, 15), "Care"),),
        )
        self.assertEqual(len(chart.marks), 1)
        self.assertAlmostEqual(chart.marks[0].x, chart.series[0].points[1].x, places=1)

    def test_a_marks_label_is_drawn_unscaled_over_its_rule(self):
        chart = line_chart("Resting", "", self.SERIES, unit="bpm", marks=((date(2026, 1, 15), "Care"),))
        rendered = render_to_string("partials/_chart.html", {"chart": chart})
        # The drawing is stretched to its card, so lettering inside it would
        # be pulled wide; the label goes in the layer with no viewBox, at the
        # share of the width its rule is drawn at.
        (label,) = [element for element in all_elements(rendered) if element.words == "Care"]
        layer = next(ancestor for ancestor in label.ancestors if ancestor.tag == "svg")
        self.assertIn("chart-labels", layer.classes)
        self.assertNotIn("viewbox", layer.attrs)
        self.assertAlmostEqual(float(label.attrs["x"].rstrip("%")), chart.marks[0].x / chart.width * 100, places=1)

    def test_a_mark_outside_the_window_is_dropped(self):
        chart = line_chart("Resting", "", self.SERIES, unit="bpm", marks=((date(2025, 1, 1), "Old"),))
        self.assertEqual(chart.marks, ())

    def test_the_line_and_its_trend_carry_their_series_slot(self):
        chart = line_chart("Resting", "", self.SERIES, unit="bpm", trend=True)
        rendered = render_to_string("partials/_chart.html", {"chart": chart})
        paths = elements(rendered, "path")
        self.assertEqual(len(paths), 2)
        for path in paths:
            self.assertIn("series-1", path.classes)
        self.assertTrue(with_class(rendered, "chart-trend"))
        self.assertIn("View chart data", text(rendered))
        self.assertEqual(elements(rendered, "title"), [])

    def test_each_point_has_a_target_big_enough_to_hit(self):
        chart = line_chart("Resting", "", self.SERIES, unit="bpm")
        rendered = render_to_string("partials/_chart.html", {"chart": chart})
        # The visible dot is smaller than a pointer can be aimed: the tip
        # belongs to an invisible target of its own, one per point.
        drawn = [element for element in all_elements(rendered) if element.tag in {"path", "line"}]
        targets = [index for index, element in enumerate(drawn) if "data-tip" in element.attrs]
        self.assertEqual(len(targets), len(chart.series[0].points))
        self.assertFalse(any("chart-dot" in drawn[index].classes for index in targets))
        # And the target has to be drawn after the lines, or a line crossing it
        # takes the pointer first.
        lines = [index for index, element in enumerate(drawn) if element.tag == "path"]
        self.assertGreater(min(targets), max(lines))

    def test_every_point_carries_the_hosts_own_tooltip(self):
        chart = line_chart("Resting", "", self.SERIES, unit="bpm")
        rendered = render_to_string("partials/_chart.html", {"chart": chart})
        self.assertIn(
            "Jan\xa01,\xa02026\xa0· Resting heart rate: 52 bpm",
            [mark.attrs["data-tip"] for mark in select(rendered, "data-tip")],
        )
        # No browser tooltip of its own: the chart's data table titles its cells.
        self.assertEqual(elements(rendered, "title"), [])
        self.assertEqual([mark for mark in select(rendered, "data-tip") if "title" in mark.attrs], [])

    def test_a_slot_outside_the_palette_is_refused(self):
        with self.assertRaises(ValueError):
            line_chart(
                "Resting",
                "",
                (("Resting", ((date(2026, 1, 1), 1.0), (date(2026, 1, 2), 2.0)), 9),),
                unit="bpm",
            )

    def test_two_series_sharing_a_color_are_refused(self):
        points = ((date(2026, 1, 1), 1.0), (date(2026, 1, 2), 2.0))
        with self.assertRaises(ValueError):
            line_chart("Resting", "", (("One", points, 2), ("Two", points, 2)), unit="bpm")

    def test_a_percentage_is_not_padded_past_its_whole(self):
        chart = line_chart(
            "Adherence",
            "",
            (("Adherence", ((date(2026, 1, 1), 40.0), (date(2026, 1, 2), 100.0)), 1),),
            unit="%",
        )
        self.assertEqual(fitted_range([40.0, 100.0], None, None).high, 100.0)
        self.assertAlmostEqual(min(point.y for point in chart.series[0].points), chart.plot_top)

    def test_the_plot_rectangle_is_shared_with_the_bar_chart(self):
        line = line_chart("Resting", "", self.SERIES, unit="bpm")
        bars = stacked_bar_chart("Training", "", ("a", "b"), (ChartSeries("Run", (1.0, 2.0), 1),), unit="m")
        # Two charts stacked in a column have to share an axis position, or the
        # page reads as two unrelated drawings. A bar is centered in its own
        # column so its x is not the plot's left edge; the axis is what has to
        # line up, and the line does start at the edge.
        self.assertEqual(line.ticks[0].y, bars.ticks[0].y)
        self.assertEqual(line.ticks[-1].y, bars.ticks[-1].y)
        # Against the constants, not against 48 and 702. Literals would pin a
        # copy of the geometry rather than the geometry, so moving the plot
        # would break the test that exists to prove the plot moved everywhere
        # at once.
        self.assertAlmostEqual(line.series[0].points[0].x, PLOT_LEFT, places=1)
        self.assertAlmostEqual(line.series[0].points[-1].x, PLOT_LEFT + PLOT_WIDTH, places=1)
        self.assertAlmostEqual(line.plot_right, bars.plot_right, places=1)
        self.assertAlmostEqual(line.plot_left, bars.plot_left, places=1)


class ChartDataTableTests(TestCase):
    """The table under a chart says each value as the chart's tooltip does."""

    def table(self, template, chart):
        """The words in each cell of the table under the chart."""

        rendered = render_to_string(template, {"chart": chart})
        return [cell.words for cell in elements(rendered, "td") + elements(rendered, "th")]

    def test_a_line_charts_table_rounds_as_its_tooltip_does(self):
        chart = line_chart(
            "Resting",
            "",
            (("Resting heart rate", ((date(2026, 1, 1), 52.25), (date(2026, 1, 2), 1250.0)), 1),),
            unit="bpm",
        )

        table = self.table("partials/_chart.html", chart)

        # Half away from zero, as measured rounds every figure.
        self.assertIn("52.3", table)
        self.assertIn("1,250", table)
        self.assertNotIn("52.25", table)
        self.assertIn("Resting heart rate (bpm)", table)
        for point, row in zip(chart.series[0].points, chart.table_rows, strict=False):
            self.assertIn(f": {row.cells[0]} bpm", point.tooltip)

    def test_a_bar_charts_table_shows_no_raw_float(self):
        chart = stacked_bar_chart(
            "Training",
            "",
            ("Aug 3", "Aug 10"),
            (ChartSeries("Run", (30.0, 45.5), 1),),
            unit="minutes",
        )

        table = self.table("partials/_chart.html", chart)

        self.assertIn("30", table)
        self.assertIn("45.5", table)
        self.assertNotIn("30.0", table)
        self.assertIn("Run (minutes)", table)

    def test_money_is_whole_and_signed_in_every_cell_and_in_the_tooltip(self):
        chart = line_chart(
            "Balance",
            "",
            (("Balance", ((date(2026, 1, 1), 12345.678), (date(2026, 1, 2), -980.4)), 1),),
            unit="$",
        )

        table = self.table("partials/_chart.html", chart)

        self.assertIn("$12,346", table)
        self.assertIn(money(-980, cents=False), table)
        self.assertIn("Balance", table)
        self.assertIn("Balance: $12,346", chart.series[0].points[0].tooltip)

    def test_a_unit_the_series_already_names_is_said_once(self):
        chart = stacked_bar_chart("Distance", "", ("Aug 3",), (ChartSeries("Miles", (12.0,), 1),), unit="miles")

        self.assertEqual(chart.table_headings, ("Miles",))

    def test_the_table_keeps_every_row(self):
        chart = line_chart(
            "Resting",
            "",
            (("Resting", tuple((date(2026, 1, day), 50.0 + day) for day in range(1, 29)), 1),),
            unit="bpm",
        )

        self.assertEqual(len(chart.table_rows), 28)
        self.assertEqual([row.label for row in chart.table_rows], [row.label for row in chart.rows])


class CadenceTests(TestCase):
    """A period with no data is drawn as that and is in no total."""

    WEEKS = (
        CadenceWeek("Sep 1", hit=True, count=2, detail="2 sessions"),
        CadenceWeek("Sep 8", hit=False, detail="None"),
        CadenceWeek("Sep 15", hit=True, count=1, detail="1 session"),
        CadenceWeek("Sep 22", hit=False, no_data=True),
        CadenceWeek("Sep 29", hit=False, no_data=True),
    )

    def test_totals_count_only_periods_with_data(self):
        cadence = Cadence("", "", self.WEEKS)

        self.assertEqual(cadence.hits, 2)
        self.assertEqual(cadence.tally, "2/3")
        # The newest period with data was a hit: periods with none do not end the run.
        self.assertEqual(cadence.streak, 1)

    def test_a_row_with_no_data_at_all_has_no_total(self):
        row = CadenceRow("Legs", tuple(CadenceWeek(str(n), hit=False, no_data=True) for n in range(3)))

        self.assertEqual(row.tally, "No weeks with data")

    def test_a_period_cannot_have_no_data_and_a_hit(self):
        with self.assertRaises(ValueError):
            CadenceWeek("Sep 1", hit=True, no_data=True)

    def test_the_strip_draws_no_data_apart_from_a_miss(self):
        rendered = render_to_string("partials/_cadence.html", {"cadence": Cadence("", "", self.WEEKS)})

        self.assertEqual(len(with_class(rendered, "is-no-data")), 2)
        self.assertEqual(len(with_class(rendered, "is-hit")), 2)
        self.assertEqual(text(rendered).count("No data"), 2)
        self.assertIn("2/3", text(rendered))

    def test_the_matrix_draws_no_data_apart_from_a_miss(self):
        matrix = CadenceMatrix(tuple(week.label for week in self.WEEKS), (CadenceRow("Chest", self.WEEKS),))

        rendered = render_to_string("partials/_cadence_matrix.html", {"matrix": matrix})

        self.assertEqual(len(with_class(rendered, "is-no-data")), 2)
        self.assertEqual(text(rendered).count("No data"), 2)
        self.assertIn("2/3", [cell.words for cell in elements(rendered, "td")])

    def test_the_owners_own_words_for_a_period_are_kept(self):
        week = CadenceWeek("Sep 22", hit=False, detail="No data for the week of Sep 22", no_data=True)

        self.assertEqual(week.said, "No data for the week of Sep 22")


class SharedPartialLabelTests(TestCase):
    def test_a_week_plans_link_says_what_it_changes(self):
        plan = WeekPlan(
            "Weekly plan",
            tuple(PlannedDay(label, label) for label in "MTWTFSS"),
            url="/example/plan/",
        )

        rendered = render_to_string("partials/_week_plan.html", {"plan": plan})

        self.assertIn(("Change plan", "/example/plan/"), links(rendered))
        self.assertNotIn("&rarr;", rendered)
        self.assertNotIn("\u2192", rendered)

    def test_a_calendar_jumps_back_to_today(self):
        calendar = ActivityCalendar(
            "Example calendar",
            "",
            (tuple(CalendarDay(date(2026, 1, 5) + timedelta(days=day)) for day in range(7)),),
            previous_url="/example/calendar/?month=2025-12",
            current_url="/example/calendar/",
        )

        rendered = render_to_string("partials/_activity_calendar.html", {"calendar": calendar})

        self.assertIn(("Today", "/example/calendar/"), links(rendered))
        self.assertNotIn("Now", dict(links(rendered)))


class ChartAxisSpanTests(TestCase):
    """What the axis calls a date depends on how much time the chart covers."""

    def _chart(self, days):
        start = date(2020, 1, 15)
        points = tuple((start + timedelta(days=step), 1.0 + step / 100) for step in range(0, days, max(1, days // 40)))
        return line_chart("Span", "", (("Measure", points, 1),), unit="u")

    def test_a_short_range_labels_the_day(self):
        labels = [item.label for item in self._chart(90).categories]

        self.assertTrue(any("15" in label for label in labels), labels)
        self.assertFalse(any("2020" in label for label in labels), labels)

    def test_a_multi_year_range_labels_the_year(self):
        # Six years of monthly readings on an axis reading "Sep 15" is an axis
        # that looks like one year. A clinician cannot tell 2021 from 2026,
        # which is the entire content of a long-run chart.
        labels = [item.label for item in self._chart(365 * 6).categories]

        self.assertTrue(all(any(ch.isdigit() for ch in label) for label in labels))
        self.assertTrue(any("202" in label for label in labels), labels)


class ChartDensityTests(SimpleTestCase):
    """An axis whose labels would touch in the narrowest card says so."""

    def _bars(self, labels):
        return stacked_bar_chart("Share", "", labels, (ChartSeries("Done", (1.0,) * len(labels), 1),), unit="m")

    def test_six_months_with_their_years_are_dense(self):
        # Each "Aug 2026" is about fifty pixels at the axis' size, and a
        # phone's card leaves six of them less than that apart.
        months = ("Jun 2026", "Jul 2026", "Aug 2026", "Sep 2026", "Oct 2026", "Nov 2026")

        self.assertTrue(self._bars(months).dense)

    def test_a_few_short_days_are_not(self):
        self.assertFalse(self._bars(("Aug 3", "Aug 10", "Aug 17", "Aug 24")).dense)


# What the host's own dashboard is allowed to cost, and what each installed
# extension may add on top. Two numbers because the dashboard composes every
# domain: a single fixed budget is wrong the moment an extension is installed.
# Raised only deliberately: a budget nudged up whenever something exceeds it
# measures nothing.
HOST_QUERY_BUDGET = 34
PER_EXTENSION_QUERY_BUDGET = 10


class DashboardProjectionTests(TestCase):
    @staticmethod
    def _snapshot_queries():
        with (
            CaptureQueriesContext(connection) as queries,
            # What the snapshot costs to derive; a stored answer costs less.
            uncached(),
        ):
            operating_snapshot(principal=cli_principal())
        return queries

    def test_snapshot_stays_within_its_query_budget(self):
        """HQ's own cost, measured without whatever happens to be installed.

        Extensions are patched out rather than tolerated. The number this
        guards is what the host spends assembling its own page, and letting an
        installed extension move it means the guard reports on the environment
        instead of on the code.
        """
        Project.objects.create(
            name="Query budget",
            slug="query-budget",
            status=Project.Status.ACTIVE,
        )

        # The snapshot assembles the whole page (KPIs, the composed queue, the
        # card row and the recent lists) in one call, so this covers all of it.
        with host_only():
            queries = self._snapshot_queries()

        # Counts only. This assertion runs in the composed image too, where the
        # captured SQL names the private extensions' tables and columns, and
        # a failing public CI job prints its message into a world-readable log.
        self.assertLessEqual(
            len(queries),
            HOST_QUERY_BUDGET,
            f"Host dashboard used {len(queries)} queries against a budget of "
            f"{HOST_QUERY_BUDGET}. Run this locally to see them.",
        )

    def test_each_installed_extension_costs_a_bounded_amount(self):
        """The composed page has to stay affordable as domains are added.

        Trivially true with none installed, which is the point: the same
        assertion is meaningful in the composed image and silent in host-only
        CI, instead of a fixed number that is simply wrong in one of them.
        """
        from hq.platform.application.domains import extension_domains

        installed = len(extension_domains())
        allowed = HOST_QUERY_BUDGET + installed * PER_EXTENSION_QUERY_BUDGET

        used = len(self._snapshot_queries())

        self.assertLessEqual(
            used,
            allowed,
            f"Composed dashboard used {used} queries; {installed} extension(s) "
            f"allow {allowed}. Run this locally to see them.",
        )

    def test_snapshot_is_json_safe_and_owns_priority_counts(self):
        Project.objects.create(
            name="Needs output",
            slug="needs-output",
            status=Project.Status.ACTIVE,
        )

        from hq.domains.control_plane.models import ProviderInventory

        ProviderInventory.objects.create(
            kind="cloudflare.contact_submission",
            records=[{"id": number, "status": "unread", "database_id": "example"} for number in (1, 2)],
            observed_at=timezone.now(),
        )
        snapshot = operating_snapshot(principal=cli_principal())

        json.dumps(snapshot)
        # Keyed by the domain that raised it; the link travels with the entry.
        items = {item["source_id"]: item for item in snapshot["priority"]}
        self.assertEqual(items["hq.contacts"]["count"], 2)
        self.assertTrue(items["hq.contacts"]["url"])
        # What a project has not produced yet is no queue entry.
        self.assertNotIn("hq.projects", items)
        # Items, not the numbers they carry.
        self.assertEqual(snapshot["priority_count"], len(snapshot["priority"]))

    def test_expense_kpis_respect_fiscal_year_start(self):
        today = timezone.localdate()
        Expense.objects.create(
            date=today,
            vendor="Now",
            item="This fiscal year",
            category="hosting",
            total_cost=Decimal("10.00"),
        )
        Expense.objects.create(
            date=today - timedelta(days=45),
            vendor="Then",
            item="Before the fiscal year started",
            category="hosting",
            total_cost=Decimal("7.00"),
        )
        Expense.objects.create(
            date=today + timedelta(days=1),
            vendor="Future",
            item="Not year-to-date yet",
            category="hosting",
            total_cost=Decimal("99.00"),
        )

        # A setting is the deployment's and holds for the life of a process, so
        # no stored answer varies by it: each half derives with the store bypassed.
        # Fiscal year starting this month: the 45-day-old expense falls outside.
        with (
            override_settings(SEVERINO_FISCAL_YEAR_START_MONTH=today.month),
            uncached(),
        ):
            snapshot = operating_snapshot(principal=cli_principal())
        self.assertEqual(snapshot["kpis"]["expenses_count"], 1)
        self.assertEqual(Decimal(snapshot["kpis"]["expenses_total"]), Decimal("10.00"))

        # Fiscal year starting next month began ~11 months ago: both past
        # expenses fall inside, while the future expense remains excluded.
        with (
            override_settings(SEVERINO_FISCAL_YEAR_START_MONTH=today.month % 12 + 1),
            uncached(),
        ):
            snapshot = operating_snapshot(principal=cli_principal())
        self.assertEqual(snapshot["kpis"]["expenses_count"], 2)


class ProjectionScopeTests(TestCase):
    def test_one_projection_reuses_a_read_and_the_next_reads_fresh(self):
        values = iter(("first", "second"))

        def loader():
            return next(values)

        with projection_scope():
            self.assertEqual(read_once("example", loader), "first")
            self.assertEqual(read_once("example", loader), "first")
        with projection_scope():
            self.assertEqual(read_once("example", loader), "second")

    def test_a_read_outside_a_projection_shares_what_it_is_built_from_and_the_next_reads_fresh(self):
        loads = []

        def part():
            loads.append("part")

        def whole():
            read_once("example.part", part)
            read_once("example.part", part)

        read_once("example.whole", whole)
        read_once("example.whole", whole)
        self.assertEqual(loads, ["part", "part"])


class OperationProjectionTests(TestCase):
    def test_failed_operation_separates_guidance_and_affected_evidence(self):
        resource = declare("certificate", "tls.certificate")
        with operation_context(interface="controller", actor="example-controller", operation="example.ask"):
            OperationRequest.objects.create(
                resource=resource,
                action=OperationRequest.Action.RECONCILE,
                state=OperationRequest.State.FAILED,
                completed_at=timezone.now(),
                requested_actor="example-controller",
                requested_interface="controller",
                idempotency_key="failed-projection",
                result={
                    "message": "Verification did not converge.",
                    "conditions": [
                        {
                            "type": "Degraded",
                            "status": True,
                            "reason": "VerificationFailed",
                            "message": "One consumer serves the previous certificate.",
                        }
                    ],
                    "status": {
                        "expected_fingerprint_sha256": "expected",
                        "consumers": [
                            {
                                "consumer": "npm",
                                "domain": "hq.example.com",
                                "fingerprint_sha256": "observed",
                                "matches_expected": False,
                            }
                        ],
                    },
                },
            )

        (result,) = get_managed_resource("certificate")["operations"]

        self.assertEqual(result["headline"], "One consumer serves the previous certificate.")
        self.assertEqual(result["condition"]["reason"], "VerificationFailed")
        self.assertEqual(result["affected"][0]["domain"], "hq.example.com")
        self.assertEqual(result["requested_interface"], "controller")
        json.dumps(get_managed_resource("certificate"))


class SerializedReadsTests(TestCase):
    """What a capability reads is read once between its writes, and afresh after each."""

    def test_a_read_is_shared_between_the_works_writes(self):
        from hq.platform.application.projection import read_once, serialized_reads

        loads = []

        def write():
            slug = f"example-{len(loads)}"
            Project.objects.create(name=slug, slug=slug)

        def written_while_read():
            write()
            read_once("example.after", lambda: None)
            loads.append("written while read")

        def work():
            for _ in range(3):
                read_once("example.read", lambda: loads.append("read"))
            write()
            for _ in range(3):
                read_once("example.read", lambda: loads.append("after a write"))
            for _ in range(2):
                read_once("example.writes", written_while_read)

        serialized_reads(work)
        self.assertEqual(loads, ["read", "after a write", "written while read", "written while read"])
