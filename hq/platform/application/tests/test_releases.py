"""What a release says of itself once a later one replaced it, and of the
errors raised while it ran, read from the example estate's releases."""

from django.test import SimpleTestCase, TestCase

from hq.platform.application import error_reads, release_trend, releases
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

    def test_the_running_release_names_each_unit_yet_to_run_and_when(self):
        found = releases.get_release(rehearsals.RUNNING.sha)

        self.assertTrue(found["runs"])
        for run in found["runs"]:
            self.assertTrue((run["ended_at"] is not None and run["ended_at"] > found["live_from"]) or run["next_at"])


class TrendTests(SimpleTestCase):
    def test_a_measure_one_release_kept_draws_no_trend(self):
        one = {"commit": "a" * 40, "short": "aaaaaaa", "went_live_at": "2026-01-05T10:00:00+00:00", "pages": 3}

        self.assertEqual(release_trend.charts([{**one, "measures": {"memory": 1e8, "memory_peak": 2e8}}]), ())
