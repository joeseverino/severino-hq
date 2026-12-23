"""What a reading has to survive between Cloudflare and a page.

The shapes here are the ones the live API actually returns (verified against
it) with synthetic values, because this repository is public and a real site
tag and its traffic are not things to publish alongside the code that reads
them.
"""

from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.domains.analytics import services as service
from hq.domains.analytics.models import AnalyticsCoverage, AnalyticsSite, RumDaily, VitalsDaily
from hq.domains.content.models import ContentItem
from hq.platform.application.report_testing import bridged
from hq.platform.core.sqlite import base as sqlite
from hq.platform.core.testing import SignedInTestCase
from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow

SITE_TAG = "0" * 32
HOST = "example.test"


def _day(offset: int) -> str:
    return (timezone.now().date() - timedelta(days=offset + 1)).isoformat()


def _payload(rows=None, vitals=None) -> dict:
    rows = rows if rows is not None else []
    vitals = vitals if vitals is not None else []
    dates = [item["date"] for item in (*rows, *vitals) if item.get("date")]
    start = min(dates, default=_day(0))
    end = max(dates, default=_day(0))
    return {
        "sites": [
            {
                "site_tag": SITE_TAG,
                "host": HOST,
                "connection_ref": "example-api",
                "start": start,
                "end": end,
                "rows": rows,
                "vitals": vitals,
            }
        ]
    }


def _site_payload(*, site_tag=SITE_TAG, host=HOST, connection_ref="example-api", rows=None) -> dict:
    rows = rows if rows is not None else []
    dates = [item["date"] for item in rows if item.get("date")]
    return {
        "site_tag": site_tag,
        "host": host,
        "connection_ref": connection_ref,
        "start": min(dates, default=_day(0)),
        "end": max(dates, default=_day(0)),
        "rows": rows,
        "vitals": [],
    }


def _row(dimension="path", value="/about/", offset=0, pageviews=20, visits=10):
    return {
        "dimension": dimension,
        "value": value,
        "date": _day(offset),
        "pageviews": pageviews,
        "visits": visits,
        "sample_interval": 10,
    }


A_DAY_OF_VITALS = {
    "sample_interval": 1,
    "cumulative_layout_shift": 0.05,
    "largest_contentful_paint_ms": 1800,
    "interaction_to_next_paint_ms": 120,
    "first_contentful_paint_ms": 900,
    "time_to_first_byte_ms": 200,
    **{f"{vital}_{bucket}": 1 for vital in ("lcp", "inp", "cls") for bucket in ("good", "needs_improvement", "poor")},
}


class IngestTests(TestCase):
    """A report is stored in one statement per table, however many rows it has."""

    def ingest(self, rows, vitals=None):
        with CaptureQueriesContext(connection) as captured:
            result = bridged("analytics", _payload(rows, vitals))
        return result, [query["sql"] for query in captured.captured_queries]

    def test_its_statements_do_not_grow_with_the_rows(self):
        tables = {AnalyticsSite, AnalyticsCoverage, RumDaily, VitalsDaily}
        vitals = [{"date": _day(0), **A_DAY_OF_VITALS}]

        def report(size):
            return [_row(value=f"/page-{index}/") for index in range(size)]

        def arrange(size):
            RumDaily.objects.all().delete()
            self.ingest(report(size), vitals)

        def restate(size):
            _result, restated = self.ingest(report(size), vitals)
            written = [sql for sql in restated if sqlite.writes(sql)]
            self.assertLessEqual(len(written), len(tables), written)

        assert_cost_does_not_grow(
            self, sizes=(50, 300), arrange=arrange, draw=restate, rows=lambda _drawn: RumDaily.objects.count()
        )

    def test_a_restated_day_keeps_its_row_and_takes_what_was_last_said(self):
        """A replayed sweep restates a day, a later one corrects it, and a grain
        said twice in one report is stored as said last. A day the window has
        moved past stays, and a percentile nobody sampled stays absent."""

        self.ingest([_row(value="/old/", offset=90)])
        self.ingest([_row()], [{"date": _day(0), **A_DAY_OF_VITALS, "interaction_to_next_paint_ms": None}])
        row, vitals = RumDaily.objects.get(value="/about/"), VitalsDaily.objects.get()
        self.assertIsNone(vitals.interaction_to_next_paint_ms)

        result, _statements = self.ingest(
            [_row(pageviews=1), _row(pageviews=31, visits=12)],
            [{"date": _day(0), **A_DAY_OF_VITALS, "largest_contentful_paint_ms": None, "lcp_good": 9}],
        )

        self.assertEqual(result["recorded"]["rows"], 2)
        restated, measured = RumDaily.objects.get(value="/about/"), VitalsDaily.objects.get()
        self.assertEqual((restated.pk, restated.pageviews, restated.visits), (row.pk, 31, 12))
        self.assertGreater(restated.observed_at, row.observed_at)
        self.assertEqual((measured.pk, measured.lcp_good, measured.inp_good), (vitals.pk, 9, 1))
        self.assertIsNone(measured.largest_contentful_paint_ms)
        self.assertEqual(measured.interaction_to_next_paint_ms, 120)
        self.assertTrue(RumDaily.objects.filter(value="/old/").exists())

    def test_inserting_and_restating_both_move_the_tables_revision(self):
        from hq.platform.core import revisions

        table = RumDaily._meta.db_table
        start = revisions.read().counts.get(table, 0)
        self.ingest([_row(value="/a/"), _row(value="/b/")])
        inserted = revisions.read().counts[table]
        self.ingest([_row(value="/a/"), _row(value="/b/")])
        restated = revisions.read().counts[table]

        self.assertEqual((inserted - start, restated - inserted), (2, 2))


class RecordingTests(TestCase):
    def test_a_site_is_kept_per_connection_with_the_days_read_whether_or_not_it_had_visits(self):
        """One site tag read through two connections is two sites, and a day read
        with no traffic is covered. A row that names nothing is not kept."""

        bridged(
            "analytics",
            {
                "sites": [
                    _site_payload(host="one.example", connection_ref="account-one", rows=[_row(), _row(value="  ")]),
                    _site_payload(host="two.example", connection_ref="account-two"),
                ]
            },
        )

        self.assertEqual(
            set(AnalyticsSite.objects.values_list("site_tag", "connection_ref", "host")),
            {(SITE_TAG, "account-one", "one.example"), (SITE_TAG, "account-two", "two.example")},
        )
        self.assertEqual(list(RumDaily.objects.values_list("site__host", "value")), [("one.example", "/about/")])
        self.assertEqual(
            {(host, day.isoformat()) for host, day in AnalyticsCoverage.objects.values_list("site__host", "date")},
            {("one.example", _day(0)), ("two.example", _day(0))},
        )

    def test_the_contract_allows_exactly_the_dimensions_stored(self):
        from hq.domains.control_plane.bridge_contract import contract

        row = contract()["components"]["schemas"]["AnalyticsRow"]["properties"]
        self.assertEqual(row["dimension"]["enum"], RumDaily.Dimension.values)
        self.assertEqual(row["value"]["maxLength"], RumDaily._meta.get_field("value").max_length)


class CoveragePlanningTests(TestCase):
    def test_a_new_site_is_offered_one_bounded_quarter_in_queries_that_do_not_grow(self):
        identities = [{"connection_ref": "example-api", "site_tag": f"site-{index}"} for index in range(30)]

        assert_cost_does_not_grow(
            self,
            sizes=(1, len(identities)),
            draw=lambda count: service.analytics_plan(identities[:count]),
            rows=lambda plan: len(plan["windows"]),
        )
        windows = service.analytics_plan(identities)["windows"]

        self.assertEqual(len(windows), len(identities))
        for plan in windows:
            self.assertEqual(plan["reason"], "backfill")
            self.assertEqual(
                service.date.fromisoformat(plan["end"]) - service.date.fromisoformat(plan["start"]),
                timedelta(days=service.BACKFILL_DAYS - 1),
            )

    def test_a_complete_site_reads_its_last_days_and_a_hole_reopens_only_the_span_that_fills_it(self):
        payload = _payload()
        payload["sites"][0]["start"] = _day(service.BACKFILL_DAYS - 1)
        bridged("analytics", payload)

        def window():
            (plan,) = service.analytics_plan([{"connection_ref": "example-api", "site_tag": SITE_TAG}])["windows"]
            return plan["reason"], plan["start"], plan["end"]

        self.assertEqual(window(), ("refresh", _day(service.REFRESH_DAYS - 1), _day(0)))
        AnalyticsCoverage.objects.filter(date=_day(20)).delete()
        self.assertEqual(window(), ("backfill", _day(20), _day(0)))


class VitalsTests(TestCase):
    def _record(self, **overrides):
        reading = {
            "date": _day(0),
            "sample_interval": 10,
            "largest_contentful_paint_ms": 2888,
            "interaction_to_next_paint_ms": None,
            "first_contentful_paint_ms": 1200,
            "time_to_first_byte_ms": 1721,
            "cumulative_layout_shift": 0.0,
            "lcp_good": 0,
            "lcp_needs_improvement": 100,
            "lcp_poor": 0,
            "inp_good": 0,
            "inp_needs_improvement": 0,
            "inp_poor": 0,
            "cls_good": 100,
            "cls_needs_improvement": 0,
            "cls_poor": 0,
        } | overrides
        bridged("analytics", _payload(vitals=[reading]))

    def test_buckets_are_summed_across_days_and_no_samples_is_no_rate(self):
        """A quiet day must not weigh the same as a busy one, and a metric
        nobody sampled has no rate rather than a rate of zero."""

        self._record(date=_day(0), lcp_good=0, lcp_needs_improvement=2, lcp_poor=0)
        self._record(date=_day(1), lcp_good=98, lcp_needs_improvement=0, lcp_poor=0)

        summary = service.vitals_summary(days=7)
        # Averaging the two daily rates would give 0.5.
        self.assertEqual(summary["lcp"]["rate"], 0.98)
        self.assertIsNone(summary["inp"]["rate"])
        self.assertEqual(summary["cls"]["rate"], 1.0)


class TrafficTests(TestCase):
    """What a published address earned is what its own site counted at its path."""

    def item(self, slug: str, url: str) -> ContentItem:
        return ContentItem.objects.create(title=slug, slug=slug, published_url=url)

    def test_an_address_is_credited_with_its_own_hosts_visits_and_nothing_unmeasured_reads_as_zero(self):
        elsewhere = {"site_tag": "1" * 32, "host": "other.example", "connection_ref": "other-api"}
        bridged(
            "analytics",
            {
                "sites": [
                    _site_payload(rows=[_row(value="/portfolio/read/", pageviews=412)]),
                    _site_payload(**elsewhere, rows=[_row(value="/portfolio/read/", pageviews=999)]),
                ]
            },
        )
        items = [
            self.item("read", f"https://{HOST}/portfolio/read/"),
            # The site is measured whole, so a path with no visits is a real zero.
            self.item("unread", f"https://{HOST}/portfolio/unread/"),
            # The site serves one form of a path and redirects the other.
            self.item("no-slash", f"https://{HOST}/portfolio/read"),
            self.item("unmeasured", "https://unmeasured.example.test/portfolio/read/"),
            self.item("draft", ""),
        ]

        listed = service.attach_traffic([{"slug": item.slug, "published_url": item.published_url} for item in items])

        self.assertEqual(
            [item["pageviews"] for item in listed], [412, 0, 0, service.NOT_MEASURED, service.NOT_PUBLISHED]
        )
        self.assertEqual(service.item_traffic(items[0].published_url)["pageviews"], 412)
        self.assertFalse(service.item_traffic(items[1].published_url)["measured"])

    def test_a_window_sums_its_days_at_the_least_precise_sampling(self):
        self.assertIsNone(service.latest_reading())
        self.assertEqual(service.site_totals()["pageviews"], 0)
        bridged(
            "analytics",
            {
                "sites": [
                    _site_payload(
                        rows=[
                            _row(pageviews=20) | {"sample_interval": 1},
                            _row(offset=1, pageviews=30),
                            _row(offset=400, pageviews=999),
                        ]
                    ),
                    _site_payload(
                        site_tag="1" * 32,
                        host="other.example",
                        connection_ref="other-api",
                        rows=[_row(offset=1, pageviews=5) | {"sample_interval": 100}],
                    ),
                ]
            },
        )

        path = RumDaily.Dimension.PATH
        self.assertEqual(
            service.breakdowns((path,), days=7), {path: [{"value": "/about/", "pageviews": 55, "visits": 30}]}
        )
        totals = service.site_totals(days=7)
        self.assertEqual((totals["pageviews"], totals["sample_interval"]), (55, 100))
        # The same path on two sites is two paths measured.
        self.assertEqual(service.measured_path_count(days=7), 2)
        self.assertEqual(service.latest_reading().isoformat(), _day(0))


class OverviewPageTests(SignedInTestCase):
    def test_a_window_it_does_not_offer_falls_back_to_the_default(self):
        for asked in ("banana", "99999"):
            with self.subTest(asked=asked):
                response = self.client.get(f"/analytics/?days={asked}")

                self.assertEqual(response.context["view"].found["days"], service.DEFAULT_WINDOW_DAYS)
