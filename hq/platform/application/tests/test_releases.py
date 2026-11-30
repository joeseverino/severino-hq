"""What a release says of itself once a later one replaced it, and of the
errors raised while it ran, read from the example estate's releases."""

from django.test import SimpleTestCase, TestCase

from hq.platform.application import error_reads, release_trend, releases
from hq.platform.application.release_measures import ANONYMOUS, Testbed
from hq.platform.core import seeds
from hq.platform.core.example_estate import rehearsals
from hq.platform.core.example_estate.testing import as_production, throwaway_media


class ReleaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("standard"):
            pass

    def setUp(self):
        self.enterContext(as_production())

    def test_only_the_release_production_runs_says_it_is_live(self):
        said = {item["commit"]: item["outcome_said"] for item in releases.list_releases()["items"]}

        self.assertTrue(said.pop(rehearsals.RUNNING.sha).startswith("Live"))
        self.assertNotIn("Live", {words.split(",")[0] for words in said.values()})

    def test_an_error_names_the_release_since_which_none_raised_it(self):
        redeploy = next(release for release in rehearsals.RELEASES if release.name == "redeploy")
        previous = next(release for release in rehearsals.RELEASES if release.name == "previous")

        raised = error_reads.while_live(releases.get_release(redeploy.sha))

        self.assertEqual([item["fixed_by"]["commit"] for item in raised], [previous.sha])

    def test_a_release_measured_on_another_testbed_is_compared_with_nothing(self):
        found = {item["commit"]: item for item in releases.list_releases()["items"]}
        commits = list(found)
        after = commits[commits.index(rehearsals.IMPORTED_SHA) - 1]

        self.assertEqual(
            [found[commit]["verdict"]["compared_with"] for commit in (rehearsals.IMPORTED_SHA, after)], ["", ""]
        )


class ChangeTests(SimpleTestCase):
    def test_a_change_is_the_difference_of_the_figures_as_written(self):
        mb = 1_048_576

        self.assertEqual(ANONYMOUS.change(87.4 * mb, 87.6 * mb), "\u2212\u20601 MB")
        self.assertEqual(ANONYMOUS.change(87.4 * mb, 87.2 * mb), "")


class TrendTests(SimpleTestCase):
    def test_a_measure_one_release_kept_draws_no_trend(self):
        figure = {"measure": "hq.container.memory.peak", "subject": "", "value": 2e8, "testbed": "production"}
        one = {"commit": "a" * 40, "short": "aaaaaaa", "went_live_at": "2026-01-05T10:00:00+00:00"}

        self.assertEqual(release_trend.charts([{**one, "measurements": [figure]}], [Testbed.PRODUCTION]), ())
