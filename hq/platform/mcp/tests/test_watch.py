"""The shell's watch: the address it asks for is the one HQ's template reads,
and each line says what moved."""

from django.test import SimpleTestCase

from hq.platform import watch

from ..resources import record_template


class WatchTests(SimpleTestCase):
    def test_a_kind_and_identifier_are_the_address_hqs_template_reads(self):
        uri = watch.address("pull_requests", "example.app.12")

        self.assertEqual(record_template("pull_requests", "key").match(uri), {"key": "example.app.12"})
        self.assertEqual(watch.address(uri), uri)

    def test_a_line_says_each_value_that_moved_by_its_path(self):
        was = {"checks": "Checks running", "failures": {}, "title": "Example"}
        now = {"checks": "Checks failed", "failures": {"lint": {"step": "Check"}}, "title": "Example"}

        line = watch.said("hq://pull_requests/x", watch.moved(was, now))

        self.assertNotIn("\n", line)
        self.assertIn('checks="Checks failed"', line)
        self.assertIn('failures.lint={"step":"Check"}', line)
        self.assertNotIn("title", line)
