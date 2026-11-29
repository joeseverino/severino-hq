"""The Mac's release reports: each era read as its example says, and one
imported as its release's snapshot beside the example estate's releases."""

from uuid import uuid4

from django.test import SimpleTestCase, TestCase

from hq.platform.application import release_imports, releases
from hq.platform.application.capabilities import run_capability
from hq.platform.application.refusal_status import refused
from hq.platform.application.release_reports import CONFLICT, EXAMPLES, FEWER, NotAReport, marks, parse
from hq.platform.application.release_snapshots import loaded
from hq.platform.application.security import cli_principal
from hq.platform.core import seeds
from hq.platform.core.example_estate import rehearsals
from hq.platform.core.example_estate.testing import as_production, throwaway_media
from hq.platform.core.models import ReleaseSnapshot

_, REPORT, *_ = EXAMPLES[2]
SHORT = "0123456789ab"


def of(release: str, base: str = "ba9876543210", pages: int = 43) -> str:
    """The example report, of ``release`` beside ``base`` over ``pages`` pages."""

    return REPORT.replace(SHORT, release).replace("ba9876543210", base).replace("of 43 pages", f"of {pages} pages")


class ParseTests(SimpleTestCase):
    def test_each_era_reads_as_its_example_says(self):
        for name, markdown, kind, said in EXAMPLES:
            with self.subTest(name):
                report = parse(markdown)
                self.assertEqual((report.kind, report.marks, report.markdown), (kind, said, markdown))

    def test_a_file_that_is_no_report_is_refused(self):
        for markdown in ("# Notes\n\nNothing measured.\n", "# Release 0123456789ab\n\nNo verdict.\n"):
            with self.subTest(markdown), self.assertRaises(NotAReport):
                parse(markdown)

    def test_a_report_is_marked_by_the_reports_beside_it(self):
        older = parse(of("aaaaaaaa1111"))
        fewer = parse(of("bbbbbbbb2222", "aaaaaaaa1111", pages=40))
        # The next report measured its base on the same pages with other counts.
        recounted = parse(of("cccccccc3333", "bbbbbbbb2222", pages=40).replace("| 480 | 480 |", "| 470 | 480 |"))

        found = marks([older, fewer, recounted])

        self.assertEqual(found, {"aaaaaaaa1111": (), "bbbbbbbb2222": (FEWER, CONFLICT), "cccccccc3333": ()})


class ImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("standard"):
            pass

    def setUp(self):
        # HQ finds its own container, so the GitHub reading of its releases is read.
        self.enterContext(as_production())

    def imported(self, markdown: str, **named) -> dict:
        payload = {"markdown": markdown, **named}
        return run_capability(
            release_imports.IMPORT, payload, principal=cli_principal(), idempotency_key=uuid4().hex
        ).answer

    def test_a_report_imported_again_changes_nothing(self):
        kept = ReleaseSnapshot.objects.get(commit=rehearsals.IMPORTED_SHA).readings

        answer = self.imported(REPORT, commit=rehearsals.IMPORTED_SHA, committed_at="2026-10-01T09:00:00+00:00")

        self.assertEqual((answer["created"], answer["commit"]), (False, rehearsals.IMPORTED_SHA))
        self.assertEqual(ReleaseSnapshot.objects.get(commit=rehearsals.IMPORTED_SHA).readings, kept)

    def test_a_release_hq_kept_keeps_its_own_snapshot(self):
        running = rehearsals.RUNNING.sha

        # GitHub's reading holds the release, so the call need not name it.
        answer = self.imported(of(running[:12]))

        self.assertEqual((answer["created"], answer["commit"]), (False, running))
        self.assertIsNone(loaded(ReleaseSnapshot.objects.get(commit=running)).imported)

    def test_a_report_hq_cannot_place_is_refused_saying_why(self):
        for name, markdown, named, says in (
            ("no report", "# Notes\n", {}, "no title"),
            ("neither named nor held", of("fedcba987654"), {}, "does not hold the report's release"),
            (
                "another release's commit",
                of("fedcba987654"),
                {"commit": rehearsals.IMPORTED_SHA},
                "not the report's release",
            ),
        ):
            with self.subTest(name):
                answer = self.imported(markdown, **named)

                self.assertTrue(refused(answer))
                self.assertIn(says, str(answer["error"]))

    def test_an_imported_release_is_listed_and_compared_with_nothing(self):
        def listed() -> dict[str, dict]:
            return {item["commit"]: item for item in releases.list_releases()["items"]}

        found = listed()
        commits = list(found)
        after = commits[commits.index(rehearsals.IMPORTED_SHA) - 1]
        ReleaseSnapshot.objects.filter(commit=rehearsals.IMPORTED_SHA).delete()

        # The release after it draws the verdict it would with no report kept.
        self.assertEqual(found[after]["verdict"], listed()[after]["verdict"])
