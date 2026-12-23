"""An expiry reads the same said from its moment or from the days left until it."""

from datetime import UTC, datetime, timedelta

from django.test import SimpleTestCase

from ..derivation_testing import frozen
from ..expiry import days_until, renewal_window
from ..moments import expiry_words

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)
# The days left as ``days_until`` counts them, and the words for them.
CASES = {
    400: "expires in 1\u00a0year",
    120: "expires in 3\u00a0months",
    91: "expires in 3\u00a0months",
    90: "expires in 90\u00a0days",
    3: "expires in 3\u00a0days",
    1: "expires in 1\u00a0day",
    0: "expires today",
    -1: "expired today",
    -2: "expired 1\u00a0day ago",
    -5: "expired 4\u00a0days ago",
    -91: "expired 90\u00a0days ago",
    -92: "expired 3\u00a0months ago",
    -401: "expired 1\u00a0year ago",
}


class ExpiryTests(SimpleTestCase):
    def test_each_count_of_days_reads_in_its_words(self):
        for days, words in CASES.items():
            with self.subTest(days=days):
                self.assertEqual(expiry_words(days), words)

    def test_a_count_of_days_reads_as_its_moment_does(self):
        for offset in (
            timedelta(days=3),
            timedelta(hours=20),
            timedelta(0),
            -timedelta(hours=2),
            -timedelta(days=1, hours=2),
            -timedelta(days=4, hours=1),
        ):
            when = NOW + offset
            with self.subTest(offset=offset), frozen(NOW):
                self.assertEqual(expiry_words(days_until(when)), expiry_words(when))

    def test_a_naive_moment_is_utc_and_a_window_that_is_no_number_is_the_default(self):
        with frozen(NOW):
            self.assertEqual(days_until(datetime(2026, 1, 20, 12)), 10)  # noqa: DTZ001 - the naive moment is under test
        self.assertEqual(
            [renewal_window(spec) for spec in ({}, {"renewal_window_days": "14"}, {"renewal_window_days": "soon"})],
            [30, 14, 30],
        )
