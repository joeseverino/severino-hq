"""The Mac's release reports: each marked by its neighbors, and one kept as
its release's snapshot beside the example estate's releases."""

from django.test import SimpleTestCase, TestCase

from hq.platform.application import releases
from hq.platform.application.release_reports import CONFLICT, FEWER, ImportedReport, MacRun, marks
from hq.platform.core import seeds
from hq.platform.core.example_estate import rehearsals
from hq.platform.core.example_estate.testing import as_production, throwaway_media
from hq.platform.core.models import ReleaseSnapshot


def of(release: str, base: str, pages: int = 43, base_queries: int = 558) -> ImportedReport:
    """A report of ``release`` beside ``base``, both measured over ``pages`` pages."""

    return ImportedReport(
        release=release,
        base=base,
        mac=MacRun(pages=pages, queries=559, repeated_queries=79),
        mac_base=MacRun(pages=pages, queries=base_queries, repeated_queries=78),
        markdown=f"# Release {release}\n",
    )


class MarksTests(SimpleTestCase):
    def test_a_report_is_marked_by_the_reports_beside_it(self):
        older = of("aaaaaaaa1111", "ba9876543210")
        fewer = of("bbbbbbbb2222", "aaaaaaaa1111", pages=40)
        # The next report measured its base on the same pages with other counts.
        recounted = of("cccccccc3333", "bbbbbbbb2222", pages=40, base_queries=548)

        found = marks([older, fewer, recounted])

        self.assertEqual(found, {"aaaaaaaa1111": (), "bbbbbbbb2222": (FEWER, CONFLICT), "cccccccc3333": ()})


class ImportedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("standard"):
            pass

    def setUp(self):
        # HQ finds its own container, so the GitHub reading of its releases is read.
        self.enterContext(as_production())

    def test_an_imported_release_is_listed_and_compared_with_nothing(self):
        def listed() -> dict[str, dict]:
            return {item["commit"]: item for item in releases.list_releases()["items"]}

        found = listed()
        commits = list(found)
        after = commits[commits.index(rehearsals.IMPORTED_SHA) - 1]
        ReleaseSnapshot.objects.filter(commit=rehearsals.IMPORTED_SHA).delete()

        # The release after it draws the verdict it would with no report kept.
        self.assertEqual(found[after]["verdict"], listed()[after]["verdict"])
