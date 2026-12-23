"""An expiry is said from its moment, by the days left until it or the day it fell on."""

from datetime import UTC, date, datetime, timedelta

from django.test import SimpleTestCase

from ..derivation_testing import frozen
from ..expiry import days_until, renewal_window
from ..moments import expiry_words

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)
# NOW is 6 AM in Chicago, HQ's day in tests. How far off a moment lies, and the words for it.
CASES = {
    timedelta(days=400): "expires in 1\u00a0year",
    timedelta(days=91): "expires in 3\u00a0months",
    timedelta(days=90): "expires in 90\u00a0days",
    timedelta(hours=20): "expires in 1\u00a0day",
    timedelta(hours=2): "expires today",
    timedelta(0): "expired today",
    -timedelta(hours=5): "expired today",
    # Hours ago, and the evening before.
    -timedelta(hours=8): "expired yesterday",
    -timedelta(days=4): "expired 4\u00a0days ago",
    -timedelta(days=91): "expired 3\u00a0months ago",
}


class ExpiryTests(SimpleTestCase):
    def test_each_moment_reads_in_its_words(self):
        for away, words in CASES.items():
            with self.subTest(away=away), frozen(NOW):
                self.assertEqual(expiry_words(NOW + away), words)

    def test_a_day_runs_out_as_it_starts(self):
        with frozen(NOW):
            self.assertEqual(
                [expiry_words(date(2026, 1, day)) for day in (12, 10, 9)],
                ["expires in 2\u00a0days", "expired today", "expired yesterday"],
            )

    def test_a_naive_moment_is_utc_and_a_window_that_is_no_number_is_the_default(self):
        with frozen(NOW):
            self.assertEqual(days_until(datetime(2026, 1, 20, 12)), 10)  # noqa: DTZ001 - the naive moment is under test
        self.assertEqual(
            [renewal_window(spec) for spec in ({}, {"renewal_window_days": "14"}, {"renewal_window_days": "soon"})],
            [30, 14, 30],
        )
