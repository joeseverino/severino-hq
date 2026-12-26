import json
import math
from contextvars import copy_context
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.platform.application.derivation_testing import uncached
from hq.platform.application.security import cli_principal
from hq.platform.core.bindings import operation_context
from hq.platform.core.testing import declare
from hq_sdk.ui import AllocationBar, Share

from ..cadence_chart import Cadence, CadenceRow, CadenceWeek
from ..chart_numbers import fitted_range
from ..dashboard import operating_snapshot
from ..money import money
from ..projection import projection_scope, read_once
from ..resource_context import get_managed_resource
from ..ui import (
    PLOT_HEIGHT,
    PLOT_LEFT,
    PLOT_WIDTH,
    ChartSeries,
    PageNavigation,
    PageSection,
    line_chart,
    stacked_bar_chart,
)


class UiProjectionTests(TestCase):
    def test_page_navigation_rejects_ambiguous_or_unsafe_destinations(self):
        with self.assertRaisesMessage(ValueError, "only lowercase"):
            PageSection("Recent work", "Recent work")
        with self.assertRaisesMessage(ValueError, "must be unique"):
            PageNavigation((PageSection("overview", "Overview"), PageSection("overview", "Again")))


class ChartTests(SimpleTestCase):
    """What a chart works out before it is drawn: its axis, where each reading stands, and its words."""

    def line(self, *readings, unit="bpm", **options):
        """A line of ``readings``, each a day counted from the start of 2026 and its value."""
        points = tuple((date(2026, 1, 1) + timedelta(days=day), value) for day, value in readings)
        return line_chart("Example", "", (("Measure", points, 1),), unit=unit, **options)

    def bars(self, labels, values, *, unit="minutes", series="Run", **options):
        return stacked_bar_chart("Example", "", labels, (ChartSeries(series, values, 1),), unit=unit, **options)

    def test_an_axis_fits_its_readings_and_never_reaches_where_none_can_be(self):
        # From zero, 51 and 54 stand at one height and the chart says nothing happened.
        for values, low, high in (
            ((52.0, 54.0, 51.0), (45.0, 51.0), (54.0, 60.0)),
            ((0.1, 1.4, 3.0), (0.0, 0.0), (3.0, 4.0)),
            ((-4.0, 6.0), (-10.0, -4.01), (6.0, 10.0)),
            ((40.0, 100.0), (0.0, 40.0), (100.0, 100.0)),
        ):
            with self.subTest(values=values):
                axis = fitted_range(list(values), None, None)
                self.assertTrue(low[0] <= axis.low <= low[1], axis)
                self.assertTrue(high[0] <= axis.high <= high[1], axis)

    def test_ticks_count_in_round_steps_and_say_the_unit(self):
        for values, unit, sign, words in (
            ((10.6, 11.2, 11.8), "min/mi", "", "min/mi"),
            ((2000.0, 18000.0), "steps", "", "steps"),
            ((42100.0, 44800.0, 47300.0), "$", "$", ""),
            ((30.0, 80.0), "% of time", "%", "of time"),
        ):
            with self.subTest(unit=unit):
                chart = self.line(*enumerate(values), unit=unit)
                labels = [tick.label for tick in chart.ticks]
                axis = fitted_range(list(values), None, None)
                self.assertIn(axis.step / 10 ** math.floor(math.log10(axis.step)), (1, 2, 5))
                self.assertTrue(all(value / axis.step == round(value / axis.step) for value in axis.values))
                self.assertEqual(len(set(labels)), len(labels))
                self.assertTrue(all(sign in label for label in labels), labels)
                self.assertEqual(chart.axis_unit, words)

    def test_readings_and_marks_stand_where_the_calendar_puts_them(self):
        chart = self.line(
            (0, 52.0), (14, 54.0), (31, 51.0), marks=((date(2026, 1, 15), "Care"), (date(2025, 1, 1), "Old"))
        )
        first, middle, last = (point.x for point in chart.series[0].points)

        # A fortnight, then longer: placed by index the two gaps would be equal.
        self.assertLess(middle - first, last - middle)
        # A mark outside the window is dropped.
        (mark,) = chart.marks
        self.assertAlmostEqual(mark.x, middle, places=1)

    def test_a_line_and_a_bar_chart_share_one_plot(self):
        line, bars = self.line((0, 52.0), (31, 51.0)), self.bars(("a", "b"), (1.0, 2.0))

        self.assertEqual(
            (line.plot_left, line.plot_right, line.ticks[0].y, line.ticks[-1].y),
            (bars.plot_left, bars.plot_right, bars.ticks[0].y, bars.ticks[-1].y),
        )
        self.assertAlmostEqual(line.series[0].points[0].x, PLOT_LEFT, places=1)
        self.assertAlmostEqual(line.series[0].points[-1].x, PLOT_LEFT + PLOT_WIDTH, places=1)

    def test_readings_that_never_move_are_still_drawn(self):
        flat, zeros = self.line((0, 7.0), (1, 7.0)), self.bars(("Aug 3", "Aug 10"), (0.0, 0.0))

        self.assertFalse(flat.empty)
        self.assertTrue(all(flat.plot_top < point.y < flat.plot_top + PLOT_HEIGHT for point in flat.series[0].points))
        # One reading is no line, and zeros are no bars.
        self.assertTrue(self.line((0, 7.0)).empty)
        self.assertTrue(zeros.empty)
        self.assertEqual({bar.height for bar in zeros.bars}, {0.0})

    def test_a_known_maximum_fixes_the_axis_top(self):
        chart = self.bars(("Aug 3",), (40.0,), unit="%", maximum=100.0)
        self.assertAlmostEqual(chart.bars[0].height, PLOT_HEIGHT * 0.4)

    def test_a_series_that_cannot_be_drawn_truly_is_refused(self):
        points = ((date(2026, 1, 1), 1.0), (date(2026, 1, 2), 2.0))
        for name, draw in {
            "more values than labels": lambda: self.bars(("Aug 3",), (30.0, 45.0)),
            "a negative part": lambda: self.bars(("Aug 3",), (-1.0,)),
            "an infinite part": lambda: self.bars(("Aug 3",), (math.inf,)),
            "a part that is no number": lambda: self.bars(("Aug 3",), (math.nan,)),
            "two series of one color": lambda: line_chart(
                "Example", "", (("One", points, 2), ("Two", points, 2)), unit="bpm"
            ),
            "a negative share": lambda: AllocationBar("Example", (Share("Cash", -1.0, 1),)),
            "a share that is no number": lambda: AllocationBar("Example", (Share("Cash", math.nan, 1),)),
        }.items():
            with self.subTest(name), self.assertRaises(ValueError):
                draw()

    def test_an_allocations_part_with_nothing_is_neither_drawn_nor_heard(self):
        bar = AllocationBar("Example whole", (Share("Cash", 5.0, 1), Share("None", 0.0, 2)))

        self.assertEqual([part["slot"] for part in bar.drawn], [1])
        self.assertNotIn("None", bar.spoken)

    def test_a_date_on_the_axis_says_what_the_span_leaves_in_doubt(self):
        for days, said, unsaid in ((90, "15", "2020"), (365 * 6, "202", None)):
            start = date(2020, 1, 15)
            points = tuple((start + timedelta(days=at), 1.0 + at / 100) for at in range(0, days, max(1, days // 40)))
            labels = [item.label for item in line_chart("Span", "", (("Measure", points, 1),), unit="u").categories]
            with self.subTest(days=days):
                self.assertTrue(any(said in label for label in labels), labels)
                self.assertFalse(unsaid and any(unsaid in label for label in labels), labels)
        # Readings timed within one day stamp it once.
        points = ((datetime(2026, 10, 21, 8, tzinfo=UTC), 52.0), (datetime(2026, 10, 21, 20, tzinfo=UTC), 54.0))
        labels = [item.label for item in line_chart("Example", "", (("Example", points, 1),), unit="bpm").categories]
        self.assertEqual(len(set(labels)), len(labels))

    def test_labels_that_would_touch_in_a_narrow_card_say_where_they_thin(self):
        terms = tuple(f"{season} {year}" for year in (2025, 2026, 2027) for season in ("Spring", "Summer", "Fall"))
        chart = self.bars(terms, (1.0,) * 9)
        self.assertIn(chart.half_at, ("300", "460"))
        self.assertEqual(chart.ends_at, "")
        few = self.bars(("Aug 3", "Aug 10", "Aug 17", "Aug 24"), (1.0,) * 4)
        self.assertEqual((few.half_at, few.ends_at), ("", ""))

    def test_the_table_under_a_chart_says_each_value_as_its_tooltip_does(self):
        for unit, values, heading, cells in (
            # Half away from zero, as every figure rounds.
            ("bpm", (52.25, 1250.0), "Measure (bpm)", ("52.3", "1,250")),
            ("$", (12345.678, -980.4), "Measure", ("$12,346", money(-980, cents=False))),
        ):
            with self.subTest(unit=unit):
                chart = self.line(*enumerate(values), unit=unit)
                self.assertEqual(tuple(chart.table_headings), (heading,))
                self.assertEqual(tuple(row.cells[0] for row in chart.table_rows), cells)
                for point, cell in zip(chart.series[0].points, cells, strict=True):
                    self.assertIn(f": {cell}", point.tooltip)
        # A unit the series already names is said once.
        self.assertEqual(self.bars(("Aug 3",), (12.0,), unit="miles", series="Miles").table_headings, ("Miles",))


class CadenceTests(TestCase):
    """A period with no data is drawn as that and is in no total."""

    WEEKS = (
        CadenceWeek("Sep 1", "hit", count=2, detail="2 sessions"),
        CadenceWeek("Sep 8", "miss", detail="None"),
        CadenceWeek("Sep 15", "hit", count=1, detail="1 session"),
        CadenceWeek("Sep 22", "no-data"),
        CadenceWeek("Sep 29", "no-data"),
    )

    def test_totals_count_only_periods_with_data(self):
        cadence = Cadence("", "", self.WEEKS)

        self.assertEqual(cadence.hits, 2)
        self.assertEqual(cadence.tally, "2/3")
        # The newest period with data was a hit: periods with none do not end the run.
        self.assertEqual(cadence.streak, 1)
        row = CadenceRow("Legs", tuple(CadenceWeek(str(n), "no-data") for n in range(3)))
        self.assertEqual(row.tally, "No weeks with data")


class DashboardProjectionTests(TestCase):
    def test_snapshot_is_json_safe_and_owns_priority_counts(self):
        Project.objects.create(
            name="Needs output",
            slug="needs-output",
            status=Project.Status.ACTIVE,
        )

        from hq.domains.control_plane.provider_inventory import ProviderInventory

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
                                "consumer": "caddy",
                                "domain": "hq.example.com",
                                "fingerprint_sha256": "observed",
                                "matches_expected": False,
                            }
                        ],
                    },
                },
            )

        (result,) = get_managed_resource("certificate", principal=cli_principal())["operations"]

        self.assertEqual(result["headline"], "One consumer serves the previous certificate.")
        self.assertEqual(result["condition"]["reason"], "VerificationFailed")
        self.assertEqual(result["affected"][0]["domain"], "hq.example.com")
        self.assertEqual(result["requested_interface"], "controller")
        json.dumps(get_managed_resource("certificate", principal=cli_principal()))


class SerializedReadsTests(TestCase):
    """What a capability reads, in its checks and in its transaction, is read
    once between its writes, and afresh after each."""

    def test_a_read_is_shared_between_the_works_writes(self):
        from hq.platform.application.projection import read_once, serialized_reads, shared_until_written

        def checked(work):
            with shared_until_written():
                work()

        for door in (serialized_reads, checked):
            with self.subTest(door.__name__):
                self._shared_between_writes(door, read_once)

    def test_a_transaction_reads_nothing_its_checks_read_before_it_began(self):
        from hq.platform.application.projection import read_once, serialized_reads, shared_until_written

        loads = []
        with shared_until_written():
            read_once("example.read", lambda: loads.append("checked"))
            serialized_reads(lambda: read_once("example.read", lambda: loads.append("in its transaction")))
        self.assertEqual(loads, ["checked", "in its transaction"])

    def test_a_read_after_rollback_cannot_reuse_a_row_that_never_committed(self):
        from ..projection import serialized_reads, shared_until_written

        def work():
            rows = Project.objects.filter(slug="temporary")
            with transaction.atomic():
                Project.objects.create(name="Temporary", slug="temporary")
                self.assertTrue(read_once("example.exists", rows.exists))
                transaction.set_rollback(True)
            self.assertFalse(read_once("example.exists", rows.exists))

        with self.subTest("checking"), shared_until_written():
            work()
        with self.subTest("acting"):
            serialized_reads(work)

    def test_a_copied_context_cannot_keep_a_completed_projections_reads(self):
        from ..projection import serialized_reads, shared_until_written

        def remember():
            read_once("example.read", lambda: "old")
            return copy_context()

        with shared_until_written():
            checked = remember()
        for context in (checked, serialized_reads(remember), read_once("example.outer", remember)):
            with self.subTest(context=context):
                self.assertEqual(context.run(read_once, "example.read", lambda: "new"), "new")
                self.assertEqual(context.run(read_once, "example.read", lambda: "later"), "later")

    def _shared_between_writes(self, door, read_once):
        loads = []

        def write():
            slug = f"example-{door.__name__}-{len(loads)}"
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

        door(work)
        self.assertEqual(loads, ["read", "after a write", "written while read", "written while read"])
